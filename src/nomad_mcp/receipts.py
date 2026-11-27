"""Signed receipts: the only source of amounts the agent is allowed to speak.

A receipt is canonical JSON signed with Ed25519, so a judge can verify against the public key at
/.well-known/nomad-receipt-key that the numbers on screen came from the server, not the model.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from nomad_mcp.constants import Account
from nomad_mcp.db import DEFAULT_CLOCK, Clock, NomadConnection, transaction

logger = logging.getLogger(__name__)

_RECEIPT_ID_BYTES = 4  # 8 hex characters, short enough to read aloud
_KEY_BYTES = 32
_MAX_ID_ATTEMPTS = 5


@dataclass(frozen=True)
class ReceiptLine:
    label: str
    amount_paise: int


@dataclass(frozen=True)
class Receipt:
    id: str
    session_id: str
    kind: str
    lines: tuple[ReceiptLine, ...]
    balances: Mapping[str, int]
    say: str
    display: str
    created_at: str
    signature: str

    def signed_body(self) -> dict:
        """Everything the signature covers: the receipt without its signature."""
        return {
            "id": self.id,
            "session_id": self.session_id,
            "kind": self.kind,
            "lines": [{"label": line.label, "amount_paise": line.amount_paise} for line in self.lines],
            "balances": dict(self.balances),
            "say": self.say,
            "display": self.display,
            "created_at": self.created_at,
        }

    def to_dict(self) -> dict:
        return {**self.signed_body(), "signature": self.signature}

    @classmethod
    def from_dict(cls, data: Mapping) -> Receipt:
        return cls(
            id=data["id"],
            session_id=data["session_id"],
            kind=data["kind"],
            lines=tuple(ReceiptLine(line["label"], line["amount_paise"]) for line in data["lines"]),
            balances=dict(data["balances"]),
            say=data["say"],
            display=data["display"],
            created_at=data["created_at"],
            signature=data["signature"],
        )


def canonical_json(body: Mapping) -> bytes:
    """Sorted keys, no whitespace, raw unicode: byte-identical to JSON.stringify of sorted keys."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class ReceiptSigner:
    def __init__(self, private_key: Ed25519PrivateKey, *, ephemeral: bool) -> None:
        self._private_key = private_key
        self.ephemeral = ephemeral

    @classmethod
    def from_base64(cls, raw_key_b64: str | None) -> ReceiptSigner:
        """Use the configured key; with none, generate one for this run only and say so loudly."""
        if raw_key_b64 is None:
            logger.warning(
                "RECEIPT_SIGNING_KEY not set: using an EPHEMERAL receipt key; "
                "receipts will not verify after a restart"
            )
            return cls(Ed25519PrivateKey.generate(), ephemeral=True)
        try:
            raw = base64.b64decode(raw_key_b64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("RECEIPT_SIGNING_KEY is not valid base64") from error
        if len(raw) != _KEY_BYTES:
            raise ValueError(f"RECEIPT_SIGNING_KEY must decode to {_KEY_BYTES} bytes, got {len(raw)}")
        return cls(Ed25519PrivateKey.from_private_bytes(raw), ephemeral=False)

    @staticmethod
    def generate_key_base64() -> str:
        """A fresh key in the format RECEIPT_SIGNING_KEY expects."""
        raw = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        )
        return base64.b64encode(raw).decode("ascii")

    def sign(self, body: Mapping) -> str:
        return base64.b64encode(self._private_key.sign(canonical_json(body))).decode("ascii")

    def public_key_base64(self) -> str:
        """Raw 32-byte public key, base64: what /.well-known/nomad-receipt-key serves."""
        raw = self._private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        return base64.b64encode(raw).decode("ascii")


def verify_signature(body: Mapping, signature_b64: str, public_key_b64: str) -> bool:
    """True only if `signature_b64` is a valid signature of `body` under the public key."""
    try:
        public_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64, validate=True))
        public_key.verify(base64.b64decode(signature_b64, validate=True), canonical_json(body))
    except (InvalidSignature, binascii.Error, ValueError, TypeError):
        return False
    return True


class ReceiptStore:
    def __init__(self, conn: NomadConnection, signer: ReceiptSigner, clock: Clock | None = None) -> None:
        if conn is None or signer is None:
            raise ValueError("conn and signer are required")
        self._conn = conn
        self._signer = signer
        self._clock = clock or DEFAULT_CLOCK

    def issue(
        self,
        session_id: str,
        kind: str,
        lines: Sequence[ReceiptLine],
        balances: Mapping[str, int],
        say: str,
        display: str,
    ) -> Receipt:
        """Sign and store a receipt. Every figure in `lines` and `balances` becomes speakable."""
        for name, value in (("session_id", session_id), ("kind", kind), ("say", say), ("display", display)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        _validate_lines(lines)
        _validate_balances(balances)

        created_at = self._clock.now_iso()
        for _ in range(_MAX_ID_ATTEMPTS):
            unsigned = Receipt(
                id=secrets.token_hex(_RECEIPT_ID_BYTES),
                session_id=session_id,
                kind=kind,
                lines=tuple(lines),
                balances=dict(balances),
                say=say,
                display=display,
                created_at=created_at,
                signature="",
            )
            body = unsigned.signed_body()
            signature = self._signer.sign(body)
            try:
                with transaction(self._conn):
                    self._conn.execute(
                        "INSERT INTO receipts (id, session_id, kind, body_json, signature, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (unsigned.id, session_id, kind, canonical_json(body).decode("utf-8"), signature, created_at),
                    )
            except sqlite3.IntegrityError:
                continue  # 8-hex ids can collide; draw another rather than overwrite a receipt
            return Receipt.from_dict({**body, "signature": signature})
        raise RuntimeError("could not allocate a unique receipt id")

    def get(self, receipt_id: str) -> Receipt | None:
        with self._conn.lock:
            row = self._conn.execute(
                "SELECT body_json, signature FROM receipts WHERE id = ?", (receipt_id,)
            ).fetchone()
        return None if row is None else _receipt_from_row(row)

    def for_session(self, session_id: str) -> list[Receipt]:
        """The session's receipts, oldest first."""
        with self._conn.lock:
            rows = self._conn.execute(
                "SELECT body_json, signature FROM receipts WHERE session_id = ? ORDER BY created_at",
                (session_id,),
            ).fetchall()
        return [_receipt_from_row(row) for row in rows]

    def amounts(self, session_id: str, *, since: str | None = None) -> set[int]:
        """The checker's allow-list: every amount in this session's receipt lines and balances.

        With `since`, only receipts issued after that moment count: the voice shell passes the time
        of the traveller's latest words, so an amount must come from a tool call of this very turn.
        """
        allowed: set[int] = set()
        for receipt in self.for_session(session_id):
            if since is not None and receipt.created_at <= since:
                continue
            allowed.update(line.amount_paise for line in receipt.lines)
            allowed.update(receipt.balances.values())
        return allowed

    def verify(self, receipt: Receipt) -> bool:
        return verify_signature(receipt.signed_body(), receipt.signature, self._signer.public_key_base64())


def _receipt_from_row(row: sqlite3.Row) -> Receipt:
    return Receipt.from_dict({**json.loads(row["body_json"]), "signature": row["signature"]})


def _validate_lines(lines: Sequence[ReceiptLine]) -> None:
    for line in lines:
        if not isinstance(line, ReceiptLine) or not line.label.strip():
            raise ValueError(f"receipt lines must be ReceiptLine with a label, got {line!r}")
        if isinstance(line.amount_paise, bool) or not isinstance(line.amount_paise, int):
            raise TypeError(f"line amount must be integer paise, got {line.amount_paise!r}")


def _validate_balances(balances: Mapping[str, int]) -> None:
    if set(balances) != set(Account.BOOK):
        raise ValueError(f"balances must have exactly the accounts {Account.BOOK}, got {sorted(balances)}")
    for account, amount in balances.items():
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise TypeError(f"balance {account!r} must be integer paise, got {amount!r}")
