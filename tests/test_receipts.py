import base64
import json
import logging

import pytest

from nomad_mcp.constants import Account, ReceiptKind
from nomad_mcp.receipts import (
    Receipt,
    ReceiptLine,
    ReceiptSigner,
    ReceiptStore,
    canonical_json,
    verify_signature,
)

BALANCES = {
    Account.AVAILABLE: 2_930_000,
    Account.HELD: 0,
    Account.COMMITTED: 2_070_000,
    Account.FEES: 0,
    Account.REFUND_PENDING: 0,
    Account.REFUNDED: 0,
}


def issue(store, session_id, **overrides):
    arguments = {
        "kind": ReceiptKind.COMMIT,
        "lines": [ReceiptLine("IndiGo 6E 512", 620_000), ReceiptLine("Kayaking", 250_000)],
        "balances": BALANCES,
        "say": "Booked. Twenty-nine thousand three hundred rupees left.",
        "display": "Booked. ₹29,300 left.",
    }
    return store.issue(session_id, **{**arguments, **overrides})


class TestSigning:
    def test_canonical_json_is_sorted_compact_and_keeps_unicode(self):
        assert canonical_json({"b": 1, "a": "₹"}) == '{"a":"₹","b":1}'.encode()

    def test_issued_receipt_verifies(self, receipt_store, session_id):
        receipt = issue(receipt_store, session_id)
        assert receipt_store.verify(receipt)

    def test_receipt_id_is_eight_hex_characters(self, receipt_store, session_id):
        receipt = issue(receipt_store, session_id)
        assert len(receipt.id) == 8
        int(receipt.id, 16)

    @pytest.mark.parametrize(
        "tamper",
        [
            lambda d: d["lines"][0].update(amount_paise=1),
            lambda d: d["balances"].update(available=1),
            lambda d: d.update(say="Booked. Nine hundred thousand rupees left."),
            lambda d: d.update(display="x"),
            lambda d: d.update(session_id="someone-else"),
            lambda d: d.update(kind="reconcile"),
        ],
    )
    def test_any_tampering_breaks_the_signature(self, receipt_store, session_id, tamper):
        data = issue(receipt_store, session_id).to_dict()
        tamper(data)
        assert not receipt_store.verify(Receipt.from_dict(data))

    def test_a_different_key_does_not_verify(self, receipt_store, session_id):
        receipt = issue(receipt_store, session_id)
        stranger = ReceiptSigner.from_base64(ReceiptSigner.generate_key_base64())
        assert not verify_signature(receipt.signed_body(), receipt.signature, stranger.public_key_base64())

    @pytest.mark.parametrize("junk", ["", "not base64!!", "AAAA"])
    def test_junk_signatures_and_keys_fail_closed(self, receipt_store, session_id, junk):
        receipt = issue(receipt_store, session_id)
        public_key = receipt_store._signer.public_key_base64()
        assert not verify_signature(receipt.signed_body(), junk, public_key)
        assert not verify_signature(receipt.signed_body(), receipt.signature, junk)


class TestSignerKey:
    def test_configured_key_is_deterministic_across_restarts(self):
        key = ReceiptSigner.generate_key_base64()
        first, second = ReceiptSigner.from_base64(key), ReceiptSigner.from_base64(key)
        assert first.public_key_base64() == second.public_key_base64()
        assert first.sign({"a": 1}) == second.sign({"a": 1})
        assert not first.ephemeral

    def test_missing_key_is_ephemeral_and_logged(self, caplog):
        with caplog.at_level(logging.WARNING):
            signer = ReceiptSigner.from_base64(None)
        assert signer.ephemeral
        assert "EPHEMERAL" in caplog.text

    def test_public_key_is_32_raw_bytes_base64(self):
        signer = ReceiptSigner.from_base64(None)
        assert len(base64.b64decode(signer.public_key_base64())) == 32

    @pytest.mark.parametrize("bad", ["not base64!!", base64.b64encode(b"short").decode(), ""])
    def test_malformed_key_is_refused(self, bad):
        with pytest.raises(ValueError):
            ReceiptSigner.from_base64(bad)


class TestStore:
    def test_receipt_round_trips_through_the_database(self, receipt_store, session_id):
        issued = issue(receipt_store, session_id)
        loaded = receipt_store.get(issued.id)
        assert loaded == issued
        assert receipt_store.verify(loaded)

    def test_stored_body_is_the_signed_canonical_json(self, receipt_store, session_id, conn):
        issued = issue(receipt_store, session_id)
        stored = conn.execute("SELECT body_json FROM receipts WHERE id = ?", (issued.id,)).fetchone()[0]
        assert stored.encode() == canonical_json(issued.signed_body())
        assert "signature" not in json.loads(stored)

    def test_unknown_id_returns_none(self, receipt_store):
        assert receipt_store.get("deadbeef") is None

    def test_for_session_lists_oldest_first_and_only_that_session(self, receipt_store, session_id, sessions):
        first = issue(receipt_store, session_id)
        issue(receipt_store, sessions.create_session().session_id)
        second = issue(receipt_store, session_id, kind=ReceiptKind.RECONCILE)
        assert [r.id for r in receipt_store.for_session(session_id)] == [first.id, second.id]

    def test_amounts_cover_lines_and_balances_of_that_session_only(self, receipt_store, session_id, sessions):
        issue(receipt_store, session_id)
        other = sessions.create_session().session_id
        issue(receipt_store, other, lines=[ReceiptLine("Secret", 987_600)])
        amounts = receipt_store.amounts(session_id)
        assert {620_000, 250_000, 2_930_000, 2_070_000, 0} <= amounts
        assert 987_600 not in amounts

    def test_amounts_of_a_session_without_receipts_is_empty(self, receipt_store, session_id):
        assert receipt_store.amounts(session_id) == set()

    def test_id_collision_draws_another_id(self, receipt_store, session_id, monkeypatch):
        first = issue(receipt_store, session_id)
        draws = iter([first.id, "feedface"])
        monkeypatch.setattr("nomad_mcp.receipts.secrets.token_hex", lambda _: next(draws))
        second = issue(receipt_store, session_id)
        assert second.id == "feedface"
        assert receipt_store.get(first.id) == first  # the original was not overwritten

    @pytest.mark.parametrize("field", ["session_id", "kind", "say", "display"])
    def test_blank_text_fields_are_refused(self, receipt_store, session_id, field):
        overrides = {field: " "}
        if field == "session_id":
            with pytest.raises(ValueError):
                receipt_store.issue(" ", ReceiptKind.QUOTE, [], BALANCES, "s", "d")
            return
        with pytest.raises(ValueError):
            issue(receipt_store, session_id, **overrides)

    def test_float_line_amount_is_refused(self, receipt_store, session_id):
        with pytest.raises(TypeError):
            issue(receipt_store, session_id, lines=[ReceiptLine("bad", 62.5)])

    def test_blank_line_label_is_refused(self, receipt_store, session_id):
        with pytest.raises(ValueError):
            issue(receipt_store, session_id, lines=[ReceiptLine(" ", 100)])

    def test_balances_must_name_exactly_the_six_accounts(self, receipt_store, session_id):
        with pytest.raises(ValueError):
            issue(receipt_store, session_id, balances={Account.AVAILABLE: 1})

    def test_float_balance_is_refused(self, receipt_store, session_id):
        with pytest.raises(TypeError):
            issue(receipt_store, session_id, balances={**BALANCES, Account.AVAILABLE: 1.5})


class TestAmountsSince:
    def test_only_receipts_issued_after_the_moment_count(self, receipt_store, session_id):
        old = issue(receipt_store, session_id, lines=[ReceiptLine("Old fare", 111_100)])
        new = issue(receipt_store, session_id, lines=[ReceiptLine("New fare", 222_200)])

        amounts = receipt_store.amounts(session_id, since=old.created_at)

        assert 222_200 in amounts and 111_100 not in amounts
        assert new.created_at > old.created_at

    def test_without_a_moment_every_receipt_counts(self, receipt_store, session_id):
        issue(receipt_store, session_id, lines=[ReceiptLine("Old fare", 111_100)])

        assert 111_100 in receipt_store.amounts(session_id)
