"""Shared constants. Every protocol string used by more than one module lives here."""


class Account:
    """Ledger accounts. The six BOOK accounts always sum to the session budget."""

    AVAILABLE = "available"
    HELD = "held"
    COMMITTED = "committed"
    FEES = "fees"
    REFUND_PENDING = "refund_pending"
    REFUNDED = "refunded"
    # Off-book counter-party of fund(); its negated balance is the budget.
    EXTERNAL = "external"

    BOOK = (AVAILABLE, HELD, COMMITTED, FEES, REFUND_PENDING, REFUNDED)
    ALL = BOOK + (EXTERNAL,)


class ErrorCode:
    INSUFFICIENT_FUNDS = "INSUFFICIENT_FUNDS"
    HOLD_EXPIRED = "HOLD_EXPIRED"
    TOKEN_INVALID = "TOKEN_INVALID"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    PRICE_CHANGED = "PRICE_CHANGED"
    RULE_VIOLATION = "RULE_VIOLATION"
    NOT_FOUND = "NOT_FOUND"
    SUPPLIER_ERROR = "SUPPLIER_ERROR"
    BAD_INPUT = "BAD_INPUT"


class Action:
    """propose_change actions."""

    REPLACE = "replace"
    CANCEL = "cancel"
    CANCEL_NIGHTS = "cancel_nights"

    ALL = (REPLACE, CANCEL, CANCEL_NIGHTS)


class UtteranceSource:
    """Only these two writers are trusted to put words in the traveller's mouth."""

    VOICE_SHELL = "voice_shell"
    ELICITATION = "elicitation"

    ALL = (VOICE_SHELL, ELICITATION)


class Status:
    """Lifecycle of holds and changes (single-use tokens) and bookings."""

    ACTIVE = "active"
    COMMITTED = "committed"  # hold: turned into bookings
    APPLIED = "applied"  # change: executed
    EXPIRED = "expired"
    RELEASED = "released"  # hold: money handed back without booking
    VOIDED = "voided"  # re-pricing found a different amount; a fresh quote replaces it

    BOOKED = "booked"  # booking: live
    CANCELLED = "cancelled"  # booking: cancelled by the traveller
    SUPPLIER_CANCELLED = "supplier_cancelled"  # booking: cancelled by the airline/hotel


class EventKind:
    """Append-only itinerary event log."""

    HELD = "held"
    COMMITTED = "committed"
    CHANGED = "changed"
    CANCELLED = "cancelled"
    REFUND_CONFIRMED = "refund_confirmed"
    SUPPLIER_CANCELLED = "supplier_cancelled"


class OptionKind:
    FLIGHT = "flight"
    STAY = "stay"
    ACTIVITY = "activity"

    ALL = (FLIGHT, STAY, ACTIVITY)


class ReceiptKind:
    QUOTE = "quote"
    HOLD = "hold"
    COMMIT = "commit"
    PROPOSAL = "proposal"
    CHANGE = "change"
    RECONCILE = "reconcile"


class PreferenceKey:
    SEAT = "seat"
    MEAL = "meal"
    NO_RED_EYE = "no_red_eye"
    LOYALTY = "loyalty"


class AgentName:
    GEMINI = "gemini"
    OPENAI_COMPAT = "openai_compat"
    RULES = "rules"

    ALL = (GEMINI, OPENAI_COMPAT, RULES)


class FlightsSource:
    SIMULATED = "simulated"
    DUFFEL = "duffel"
    SERPAPI = "serpapi"

    ALL = (SIMULATED, DUFFEL, SERPAPI)


class Confirmation:
    """Values for the `confirmation` field a receipt carries."""

    VERIFIED = "verified"
    UNVERIFIED = "unverified"


# Duffel test-mode tokens only: this project must never spend real money.
DUFFEL_TEST_TOKEN_PREFIX = "duffel_test_"
