"""Random operation sequences: the books must balance and no account may go negative, ever."""

from hypothesis import given, settings
from hypothesis import strategies as st

from nomad_mcp.constants import Account
from nomad_mcp.db import connect
from nomad_mcp.ledger import InsufficientFunds, Ledger, LedgerInvariantError

SESSION = "fuzz"
HOLD_REFS = ("h1", "h2", "h3")
BOOKING_REFS = ("b1", "b2", "b3")
AMOUNT = st.integers(min_value=1, max_value=5_000)

OPERATION = st.one_of(
    st.tuples(st.just("hold"), st.sampled_from(HOLD_REFS), AMOUNT),
    st.tuples(st.just("release"), st.sampled_from(HOLD_REFS)),
    st.tuples(st.just("commit"), st.sampled_from(HOLD_REFS), st.sampled_from(BOOKING_REFS)),
    st.tuples(st.just("cancel"), st.sampled_from(BOOKING_REFS), AMOUNT, st.integers(0, 5_000)),
    st.tuples(st.just("confirm_refund"), st.sampled_from(BOOKING_REFS), AMOUNT),
    st.tuples(st.just("set_budget"), st.integers(0, 20_000)),
)


def assert_books_balance(ledger: Ledger) -> None:
    balances = ledger.balances(SESSION)
    assert all(amount >= 0 for amount in balances.values()), balances
    assert sum(balances.values()) == ledger.budget(SESSION), balances


@settings(max_examples=300, deadline=None)
@given(budget=st.integers(1, 20_000), operations=st.lists(OPERATION, max_size=40))
def test_random_operations_never_break_the_books(budget, operations):
    conn = connect(":memory:")
    ledger = Ledger(conn)
    ledger.fund(SESSION, budget)
    try:
        for operation in operations:
            before = ledger.balances(SESSION), ledger.budget(SESSION)
            name, args = operation[0], operation[1:]
            if name == "hold":
                spendable = ledger.spendable(SESSION)
                try:
                    ledger.hold(SESSION, *args)
                except InsufficientFunds:
                    assert args[1] > spendable, "refused a hold that fit"
                else:
                    assert args[1] <= spendable, "accepted an over-budget hold"
            else:
                try:
                    getattr(ledger, name)(SESSION, *args)
                except InsufficientFunds:
                    pass
                except LedgerInvariantError:
                    raise
                except ValueError:
                    assert (ledger.balances(SESSION), ledger.budget(SESSION)) == before, "a refused call changed state"
            assert_books_balance(ledger)
    finally:
        conn.close()


@settings(max_examples=100, deadline=None)
@given(budget=st.integers(1, 10_000), overshoot=st.integers(1, 10_000))
def test_a_hold_above_the_budget_is_always_refused(budget, overshoot):
    conn = connect(":memory:")
    ledger = Ledger(conn)
    ledger.fund(SESSION, budget)
    try:
        try:
            ledger.hold(SESSION, "h", budget + overshoot)
        except InsufficientFunds as error:
            assert error.shortfall_paise == overshoot
        else:
            raise AssertionError("over-budget hold was accepted")
        assert ledger.balances(SESSION)[Account.AVAILABLE] == budget
    finally:
        conn.close()
