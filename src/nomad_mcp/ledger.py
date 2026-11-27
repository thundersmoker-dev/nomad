"""Double-entry ledger: the one place where money moves, and where the budget is enforced.

Every posting is (from_account, to_account, amount). The six book accounts always sum to the
session budget (the negated balance of the off-book `external` account) and none may go negative.
That is checked inside the same transaction as every write, so a bad write can never be committed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from nomad_mcp.constants import Account
from nomad_mcp.db import DEFAULT_CLOCK, Clock, NomadConnection, transaction
from nomad_mcp.money import fmt_inr, require_paise

# Accounts whose money is tracked per booking rather than per hold.
_BOOKING_TRACKED = (Account.COMMITTED, Account.FEES, Account.REFUND_PENDING, Account.REFUNDED)


class LedgerError(Exception):
    """Base class for refusals that are about money rather than about bad input."""


class InsufficientFunds(LedgerError):
    def __init__(self, requested_paise: int, spendable_paise: int) -> None:
        self.requested_paise = requested_paise
        self.spendable_paise = spendable_paise
        self.shortfall_paise = requested_paise - spendable_paise
        super().__init__(
            f"{fmt_inr(requested_paise)} requested but only {fmt_inr(spendable_paise)} is spendable"
        )


class LedgerInvariantError(LedgerError):
    """The books stopped balancing. Never caught: the transaction rolls back and this propagates."""


@dataclass(frozen=True)
class CancelOutcome:
    fee_paise: int
    refund_paise: int


class Ledger:
    def __init__(self, conn: NomadConnection, clock: Clock | None = None) -> None:
        if conn is None:
            raise ValueError("conn is required")
        self._conn = conn
        self._clock = clock or DEFAULT_CLOCK

    # ---- writes -------------------------------------------------------------------------

    def fund(self, session_id: str, amount: int) -> None:
        """Bring `amount` of new budget in from outside."""
        _require_session(session_id)
        require_paise(amount, "amount")
        with transaction(self._conn):
            self._post(session_id, Account.EXTERNAL, Account.AVAILABLE, amount, memo="fund")
            self._assert_invariant(session_id)

    def set_budget(self, session_id: str, new_budget: int) -> None:
        """Raise or lower the budget; lowering is refused if the difference is not unspent."""
        _require_session(session_id)
        require_paise(new_budget, "new_budget", allow_zero=True)
        with transaction(self._conn):
            delta = new_budget - self.budget(session_id)
            if delta > 0:
                self._post(session_id, Account.EXTERNAL, Account.AVAILABLE, delta, memo="raise budget")
            elif delta < 0:
                available = self.balances(session_id)[Account.AVAILABLE]
                if -delta > available:
                    raise InsufficientFunds(-delta, available)
                self._post(session_id, Account.AVAILABLE, Account.EXTERNAL, -delta, memo="lower budget")
            self._assert_invariant(session_id)

    def hold(self, session_id: str, ref: str, amount: int) -> None:
        """Reserve `amount` under `ref`: from available first, then from confirmed refunds."""
        _require_session(session_id)
        _require_ref(ref, "ref")
        require_paise(amount, "amount")
        with transaction(self._conn):
            balances = self.balances(session_id)
            spendable = balances[Account.AVAILABLE] + balances[Account.REFUNDED]
            if amount > spendable:
                raise InsufficientFunds(amount, spendable)
            from_available = min(amount, balances[Account.AVAILABLE])
            from_refunded = amount - from_available
            if from_available:
                self._post(session_id, Account.AVAILABLE, Account.HELD, from_available, ref=ref, memo="hold")
            if from_refunded:
                self._post(session_id, Account.REFUNDED, Account.HELD, from_refunded, ref=ref, memo="hold")
            self._assert_invariant(session_id)

    def release(self, session_id: str, ref: str) -> int:
        """Give back whatever `ref` still holds. Returns the amount (0 if nothing was held)."""
        _require_session(session_id)
        _require_ref(ref, "ref")
        with transaction(self._conn):
            amount = self.held_for(session_id, ref)
            if amount:
                self._post(session_id, Account.HELD, Account.AVAILABLE, amount, ref=ref, memo="release")
            self._assert_invariant(session_id)
            return amount

    def commit(self, session_id: str, ref: str, booking_ref: str) -> int:
        """Turn everything `ref` holds into committed spend on `booking_ref`. Returns the amount."""
        _require_session(session_id)
        _require_ref(ref, "ref")
        _require_ref(booking_ref, "booking_ref")
        with transaction(self._conn):
            amount = self.held_for(session_id, ref)
            if amount == 0:
                raise ValueError(f"nothing is held under {ref!r}")
            self._post(
                session_id, Account.HELD, Account.COMMITTED, amount,
                ref=ref, booking_ref=booking_ref, memo="commit",
            )  # fmt: skip
            self._assert_invariant(session_id)
            return amount

    def cancel(self, session_id: str, booking_ref: str, amount: int, fee: int) -> CancelOutcome:
        """Cancel `amount` of a booking: `fee` is kept by the supplier, the rest awaits refund."""
        _require_session(session_id)
        _require_ref(booking_ref, "booking_ref")
        require_paise(amount, "amount")
        require_paise(fee, "fee", allow_zero=True)
        if fee > amount:
            raise ValueError(f"fee {fee} exceeds the cancelled amount {amount}")
        with transaction(self._conn):
            committed = self.booking_balance(session_id, Account.COMMITTED, booking_ref)
            if amount > committed:
                raise ValueError(f"cannot cancel {amount}: {booking_ref!r} has only {committed} committed")
            refund = amount - fee
            if fee:
                self._post(session_id, Account.COMMITTED, Account.FEES, fee, booking_ref=booking_ref, memo="cancellation fee")
            if refund:
                self._post(session_id, Account.COMMITTED, Account.REFUND_PENDING, refund, booking_ref=booking_ref, memo="refund pending")
            self._assert_invariant(session_id)
            return CancelOutcome(fee_paise=fee, refund_paise=refund)

    def confirm_refund(self, session_id: str, booking_ref: str, amount: int) -> None:
        """Money is back only once the supplier confirms it; until then it stays refund_pending."""
        _require_session(session_id)
        _require_ref(booking_ref, "booking_ref")
        require_paise(amount, "amount")
        with transaction(self._conn):
            pending = self.booking_balance(session_id, Account.REFUND_PENDING, booking_ref)
            if amount > pending:
                raise ValueError(f"cannot confirm {amount}: {booking_ref!r} has only {pending} refund pending")
            self._post(session_id, Account.REFUND_PENDING, Account.REFUNDED, amount, booking_ref=booking_ref, memo="refund confirmed")
            self._assert_invariant(session_id)

    # ---- reads --------------------------------------------------------------------------

    def balances(self, session_id: str) -> dict[str, int]:
        """The six book accounts."""
        full = self._all_balances(session_id)
        return {account: full[account] for account in Account.BOOK}

    def budget(self, session_id: str) -> int:
        return -self._all_balances(session_id)[Account.EXTERNAL]

    def spendable(self, session_id: str) -> int:
        balances = self.balances(session_id)
        return balances[Account.AVAILABLE] + balances[Account.REFUNDED]

    def held_for(self, session_id: str, ref: str) -> int:
        """What `ref` still holds."""
        _require_session(session_id)
        _require_ref(ref, "ref")
        return self._scalar(
            "SELECT COALESCE(SUM(CASE WHEN to_account = ?1 THEN amount_paise ELSE -amount_paise END), 0) "
            "FROM postings WHERE session_id = ?2 AND ref = ?3 AND (to_account = ?1 OR from_account = ?1)",
            (Account.HELD, session_id, ref),
        )

    def booking_balance(self, session_id: str, account: str, booking_ref: str) -> int:
        """One booking's history in `account`, e.g. how much of it is still committed."""
        _require_session(session_id)
        _require_ref(booking_ref, "booking_ref")
        if account not in _BOOKING_TRACKED:
            raise ValueError(f"{account!r} is not tracked per booking")
        return self._scalar(
            "SELECT COALESCE(SUM(CASE WHEN to_account = ?1 THEN amount_paise ELSE -amount_paise END), 0) "
            "FROM postings WHERE session_id = ?2 AND booking_ref = ?3 AND (to_account = ?1 OR from_account = ?1)",
            (account, session_id, booking_ref),
        )

    # ---- internals ----------------------------------------------------------------------

    def _post(
        self,
        session_id: str,
        from_account: str,
        to_account: str,
        amount: int,
        *,
        ref: str | None = None,
        booking_ref: str | None = None,
        memo: str = "",
    ) -> None:
        for account in (from_account, to_account):
            if account not in Account.ALL:
                raise ValueError(f"unknown account {account!r}")
        require_paise(amount, "amount")
        self._conn.execute(
            "INSERT INTO postings (session_id, txn_id, from_account, to_account, amount_paise, "
            "ref, booking_ref, memo, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, uuid.uuid4().hex, from_account, to_account, amount, ref, booking_ref, memo, self._clock.now_iso()),
        )

    def _assert_invariant(self, session_id: str) -> None:
        full = self._all_balances(session_id)
        budget = -full[Account.EXTERNAL]
        book_total = sum(full[account] for account in Account.BOOK)
        negative = {account: full[account] for account in Account.BOOK if full[account] < 0}
        if negative or budget < 0 or book_total != budget:
            raise LedgerInvariantError(
                f"session {session_id}: books do not balance "
                f"(budget={budget}, book_total={book_total}, negative={negative})"
            )

    def _all_balances(self, session_id: str) -> dict[str, int]:
        _require_session(session_id)
        with self._conn.lock:
            rows = self._conn.execute(
                "SELECT account, SUM(delta) AS total FROM ("
                "  SELECT to_account AS account, amount_paise AS delta FROM postings WHERE session_id = ?1"
                "  UNION ALL"
                "  SELECT from_account, -amount_paise FROM postings WHERE session_id = ?1"
                ") GROUP BY account",
                (session_id,),
            ).fetchall()
        totals = {account: 0 for account in Account.ALL}
        totals.update({row["account"]: row["total"] for row in rows})
        return totals

    def _scalar(self, sql: str, params: tuple) -> int:
        with self._conn.lock:
            return self._conn.execute(sql, params).fetchone()[0]


def _require_session(session_id: object) -> None:
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id must be a non-empty string")


def _require_ref(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
