import pytest

from nomad_mcp.constants import Account
from nomad_mcp.db import transaction
from nomad_mcp.ledger import InsufficientFunds, LedgerInvariantError
from nomad_mcp.money import rupees


def assert_row(ledger, session, *, available, held, committed, fees, refund_pending, refunded):
    expected = {
        Account.AVAILABLE: rupees(available),
        Account.HELD: rupees(held),
        Account.COMMITTED: rupees(committed),
        Account.FEES: rupees(fees),
        Account.REFUND_PENDING: rupees(refund_pending),
        Account.REFUNDED: rupees(refunded),
    }
    assert ledger.balances(session) == expected
    assert sum(expected.values()) == ledger.budget(session)


def book(ledger, session, ref, booking_ref, amount_rupees):
    ledger.hold(session, ref, rupees(amount_rupees))
    ledger.commit(session, ref, booking_ref)


class TestFinaleThroughTheLedger:
    """Section 0 of the spec, row by row, at ledger level."""

    def test_every_row_reconciles(self, ledger, funded_session):
        s = funded_session
        assert_row(ledger, s, available=50000, held=0, committed=0, fees=0, refund_pending=0, refunded=0)

        book(ledger, s, "h-flight", "b-flight", 6200)
        book(ledger, s, "h-casa", "b-casa", 12000)
        book(ledger, s, "h-kayak", "b-kayak", 2500)
        assert_row(ledger, s, available=29300, held=0, committed=20700, fees=0, refund_pending=0, refunded=0)

        ledger.hold(s, "h-sea", rupees(16500))
        ledger.cancel(s, "b-casa", rupees(12000), rupees(500))
        ledger.commit(s, "h-sea", "b-sea")
        assert_row(ledger, s, available=12800, held=0, committed=25200, fees=500, refund_pending=11500, refunded=0)

        ledger.hold(s, "h-flight2", rupees(7000))
        ledger.cancel(s, "b-flight", rupees(6200), rupees(700))
        ledger.commit(s, "h-flight2", "b-flight2")
        assert_row(ledger, s, available=5800, held=0, committed=26000, fees=1200, refund_pending=17000, refunded=0)

        ledger.cancel(s, "b-sea", rupees(5500), rupees(800))
        assert_row(ledger, s, available=5800, held=0, committed=20500, fees=2000, refund_pending=21700, refunded=0)

        ledger.cancel(s, "b-kayak", rupees(2500), rupees(300))
        assert_row(ledger, s, available=5800, held=0, committed=18000, fees=2300, refund_pending=23900, refunded=0)


class TestFund:
    def test_fund_sets_budget_and_available(self, ledger, session_id):
        ledger.fund(session_id, 1_000)
        assert ledger.budget(session_id) == 1_000
        assert ledger.balances(session_id)[Account.AVAILABLE] == 1_000

    def test_fund_again_raises_budget(self, ledger, session_id):
        ledger.fund(session_id, 1_000)
        ledger.fund(session_id, 500)
        assert ledger.budget(session_id) == 1_500

    def test_unfunded_session_is_all_zero(self, ledger, session_id):
        assert ledger.budget(session_id) == 0
        assert set(ledger.balances(session_id).values()) == {0}

    @pytest.mark.parametrize("bad", [0, -5])
    def test_non_positive_fund_is_refused(self, ledger, session_id, bad):
        with pytest.raises(ValueError):
            ledger.fund(session_id, bad)

    def test_float_amount_is_refused(self, ledger, session_id):
        with pytest.raises(TypeError):
            ledger.fund(session_id, 10.5)

    @pytest.mark.parametrize("bad", ["", "  ", None])
    def test_blank_session_is_refused(self, ledger, bad):
        with pytest.raises(ValueError):
            ledger.fund(bad, 100)


class TestSetBudget:
    def test_raise_and_lower(self, ledger, funded_session):
        ledger.set_budget(funded_session, rupees(60000))
        assert ledger.budget(funded_session) == rupees(60000)
        ledger.set_budget(funded_session, rupees(40000))
        assert ledger.budget(funded_session) == rupees(40000)
        assert ledger.balances(funded_session)[Account.AVAILABLE] == rupees(40000)

    def test_cannot_lower_below_what_is_spent(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 20000)
        with pytest.raises(InsufficientFunds):
            ledger.set_budget(funded_session, rupees(19999))  # would eat into the 20,000 already committed
        assert ledger.budget(funded_session) == rupees(50000)


class TestHold:
    def test_over_budget_hold_is_refused_and_posts_nothing(self, ledger, funded_session):
        with pytest.raises(InsufficientFunds) as error:
            ledger.hold(funded_session, "h", rupees(50001))
        assert error.value.shortfall_paise == rupees(1)
        assert ledger.balances(funded_session)[Account.HELD] == 0
        assert ledger.balances(funded_session)[Account.AVAILABLE] == rupees(50000)

    def test_hold_of_exactly_everything_is_allowed(self, ledger, funded_session):
        ledger.hold(funded_session, "h", rupees(50000))
        assert ledger.spendable(funded_session) == 0

    def test_holds_accumulate_against_spendable(self, ledger, funded_session):
        ledger.hold(funded_session, "h1", rupees(30000))
        with pytest.raises(InsufficientFunds):
            ledger.hold(funded_session, "h2", rupees(20001))

    def test_hold_draws_available_first_then_refunded(self, ledger, funded_session):
        s = funded_session
        book(ledger, s, "h1", "b1", 40000)
        ledger.cancel(s, "b1", rupees(40000), 0)
        ledger.confirm_refund(s, "b1", rupees(40000))
        book(ledger, s, "h2", "b2", 5000)  # available is 5,000, refunded 40,000
        ledger.hold(s, "h3", rupees(15000))
        balances = ledger.balances(s)
        assert balances[Account.AVAILABLE] == 0
        assert balances[Account.REFUNDED] == rupees(30000)
        assert ledger.held_for(s, "h3") == rupees(15000)

    def test_refunded_money_counts_as_spendable(self, ledger, funded_session):
        s = funded_session
        book(ledger, s, "h1", "b1", 50000)
        ledger.cancel(s, "b1", rupees(50000), 0)
        assert ledger.spendable(s) == 0  # refund is only pending
        ledger.confirm_refund(s, "b1", rupees(50000))
        assert ledger.spendable(s) == rupees(50000)

    @pytest.mark.parametrize("bad_amount", [0, -1])
    def test_non_positive_hold_is_refused(self, ledger, funded_session, bad_amount):
        with pytest.raises(ValueError):
            ledger.hold(funded_session, "h", bad_amount)

    def test_blank_ref_is_refused(self, ledger, funded_session):
        with pytest.raises(ValueError):
            ledger.hold(funded_session, " ", 100)


class TestReleaseAndCommit:
    def test_release_returns_money_to_available(self, ledger, funded_session):
        ledger.hold(funded_session, "h", rupees(1000))
        assert ledger.release(funded_session, "h") == rupees(1000)
        assert ledger.balances(funded_session)[Account.AVAILABLE] == rupees(50000)
        assert ledger.held_for(funded_session, "h") == 0

    def test_release_is_idempotent(self, ledger, funded_session):
        ledger.hold(funded_session, "h", rupees(1000))
        ledger.release(funded_session, "h")
        assert ledger.release(funded_session, "h") == 0

    def test_release_only_touches_its_own_ref(self, ledger, funded_session):
        ledger.hold(funded_session, "h1", rupees(1000))
        ledger.hold(funded_session, "h2", rupees(2000))
        ledger.release(funded_session, "h1")
        assert ledger.held_for(funded_session, "h2") == rupees(2000)

    def test_commit_moves_held_to_committed(self, ledger, funded_session):
        ledger.hold(funded_session, "h", rupees(1000))
        assert ledger.commit(funded_session, "h", "b") == rupees(1000)
        assert ledger.balances(funded_session)[Account.COMMITTED] == rupees(1000)
        assert ledger.booking_balance(funded_session, Account.COMMITTED, "b") == rupees(1000)

    def test_commit_without_a_hold_is_refused(self, ledger, funded_session):
        with pytest.raises(ValueError):
            ledger.commit(funded_session, "never-held", "b")

    def test_cannot_commit_the_same_hold_twice(self, ledger, funded_session):
        ledger.hold(funded_session, "h", rupees(1000))
        ledger.commit(funded_session, "h", "b1")
        with pytest.raises(ValueError):
            ledger.commit(funded_session, "h", "b2")

    def test_release_after_commit_releases_nothing(self, ledger, funded_session):
        ledger.hold(funded_session, "h", rupees(1000))
        ledger.commit(funded_session, "h", "b")
        assert ledger.release(funded_session, "h") == 0
        assert ledger.balances(funded_session)[Account.COMMITTED] == rupees(1000)


class TestCancelAndRefund:
    def test_cancel_splits_fee_and_refund(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 12000)
        outcome = ledger.cancel(funded_session, "b", rupees(12000), rupees(500))
        assert (outcome.fee_paise, outcome.refund_paise) == (rupees(500), rupees(11500))
        balances = ledger.balances(funded_session)
        assert balances[Account.FEES] == rupees(500)
        assert balances[Account.REFUND_PENDING] == rupees(11500)

    def test_fee_equal_to_amount_leaves_no_refund(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 1000)
        outcome = ledger.cancel(funded_session, "b", rupees(1000), rupees(1000))
        assert outcome.refund_paise == 0
        assert ledger.balances(funded_session)[Account.REFUND_PENDING] == 0

    def test_zero_fee_is_allowed(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 1000)
        ledger.cancel(funded_session, "b", rupees(1000), 0)
        assert ledger.balances(funded_session)[Account.FEES] == 0

    def test_fee_larger_than_amount_is_refused(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 1000)
        with pytest.raises(ValueError):
            ledger.cancel(funded_session, "b", rupees(500), rupees(501))

    def test_cannot_cancel_more_than_committed_on_that_booking(self, ledger, funded_session):
        book(ledger, funded_session, "h1", "b1", 1000)
        book(ledger, funded_session, "h2", "b2", 5000)
        with pytest.raises(ValueError):
            ledger.cancel(funded_session, "b1", rupees(1001), 0)

    def test_cannot_cancel_a_booking_twice(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 1000)
        ledger.cancel(funded_session, "b", rupees(1000), 0)
        with pytest.raises(ValueError):
            ledger.cancel(funded_session, "b", rupees(1000), 0)

    def test_partial_cancellation_leaves_the_rest_committed(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 16500)
        ledger.cancel(funded_session, "b", rupees(5500), rupees(800))
        assert ledger.booking_balance(funded_session, Account.COMMITTED, "b") == rupees(11000)

    def test_confirm_refund_moves_pending_to_refunded(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 12000)
        ledger.cancel(funded_session, "b", rupees(12000), rupees(500))
        ledger.confirm_refund(funded_session, "b", rupees(11500))
        balances = ledger.balances(funded_session)
        assert balances[Account.REFUND_PENDING] == 0
        assert balances[Account.REFUNDED] == rupees(11500)

    def test_cannot_confirm_more_refund_than_is_pending(self, ledger, funded_session):
        book(ledger, funded_session, "h", "b", 12000)
        ledger.cancel(funded_session, "b", rupees(12000), rupees(500))
        with pytest.raises(ValueError):
            ledger.confirm_refund(funded_session, "b", rupees(11501))

    def test_cannot_confirm_a_refund_that_belongs_to_another_booking(self, ledger, funded_session):
        book(ledger, funded_session, "h1", "b1", 1000)
        book(ledger, funded_session, "h2", "b2", 1000)
        ledger.cancel(funded_session, "b1", rupees(1000), 0)
        with pytest.raises(ValueError):
            ledger.confirm_refund(funded_session, "b2", rupees(1000))

    def test_untracked_account_has_no_booking_balance(self, ledger, funded_session):
        with pytest.raises(ValueError):
            ledger.booking_balance(funded_session, Account.AVAILABLE, "b")


class TestInvariantGuard:
    """The guard is a backstop behind every pre-check, so these tests bypass the pre-checks."""

    def test_overdrawing_an_account_raises_and_rolls_back(self, ledger, conn, funded_session):
        with pytest.raises(LedgerInvariantError):
            with transaction(conn):
                ledger._post(funded_session, Account.HELD, Account.COMMITTED, 100)
                ledger._assert_invariant(funded_session)
        count = conn.execute("SELECT COUNT(*) FROM postings WHERE memo = ''").fetchone()[0]
        assert count == 0

    def test_a_negative_budget_is_caught(self, ledger, conn, session_id):
        with pytest.raises(LedgerInvariantError):
            with transaction(conn):
                ledger._post(session_id, Account.AVAILABLE, Account.EXTERNAL, 100)
                ledger._assert_invariant(session_id)

    def test_every_public_write_runs_the_guard(self, ledger, funded_session, monkeypatch):
        calls = []
        monkeypatch.setattr(type(ledger), "_assert_invariant", lambda self, sid: calls.append(sid))
        ledger.hold(funded_session, "h", 100)
        ledger.commit(funded_session, "h", "b")
        ledger.cancel(funded_session, "b", 100, 10)
        ledger.confirm_refund(funded_session, "b", 90)
        ledger.hold(funded_session, "h2", 50)
        ledger.release(funded_session, "h2")
        ledger.fund(funded_session, 100)
        ledger.set_budget(funded_session, 200)
        assert len(calls) == 8


class TestAtomicity:
    def test_a_failure_midway_leaves_no_postings(self, ledger, conn, funded_session):
        before = conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0]
        with pytest.raises(RuntimeError):
            with transaction(conn):
                ledger.hold(funded_session, "h", rupees(100))
                raise RuntimeError("caller blew up after a successful ledger call")
        assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == before
        assert ledger.held_for(funded_session, "h") == 0

    def test_nested_failure_rolls_back_only_the_inner_part(self, ledger, conn, funded_session):
        with transaction(conn):
            ledger.hold(funded_session, "outer", rupees(100))
            with pytest.raises(InsufficientFunds):
                ledger.hold(funded_session, "inner", rupees(99999))
        assert ledger.held_for(funded_session, "outer") == rupees(100)


class TestSessionIsolation:
    def test_sessions_do_not_share_money(self, ledger, sessions):
        first, second = sessions.create_session().session_id, sessions.create_session().session_id
        ledger.fund(first, 1_000)
        assert ledger.budget(second) == 0
        with pytest.raises(InsufficientFunds):
            ledger.hold(second, "h", 100)
