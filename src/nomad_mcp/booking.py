"""BookingService: the only module that composes ledger, sessions, suppliers, itinerary rules,
recommendations and receipts.

Every public tool method returns a JSON-ready dict, never raises for a domain refusal:
    success  {"ok": True,  ...payload, "say", "display", "receipt"}
    failure  {"ok": False, "error": <ErrorCode>, "say", "display", ["receipt"], ...extra}
`say` is the sentence an agent must speak (amounts in words), `display` the same with digits. Every
amount in either appears in a signed receipt, which is what the voice checker matches against.

Money moves only through the Ledger, in this order, so a crash can never leave money in limbo:
supplier calls first, then one database transaction that books the ledger entries, the booking rows,
the single-use token burn, the receipt and the idempotency record together.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import secrets
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from nomad_mcp.config import Settings, traveller_today
from nomad_mcp.constants import (
    Account,
    Action,
    Confirmation,
    ErrorCode,
    EventKind,
    OptionKind,
    PreferenceKey,
    ReceiptKind,
    Status,
)
from nomad_mcp.db import DEFAULT_CLOCK, Clock, NomadConnection, connect, from_iso, to_iso, transaction
from nomad_mcp.itinerary import (
    ItineraryBooking,
    Resolution,
    Rule,
    Violation,
    check_itinerary,
    new_violations,
)
from nomad_mcp.ledger import InsufficientFunds, Ledger
from nomad_mcp.money import PAISE_PER_RUPEE, amount_words, fmt_inr, require_paise, rupees
from nomad_mcp.receipts import Receipt, ReceiptLine, ReceiptSigner, ReceiptStore
from nomad_mcp.recommend import Candidate, RankedOption, RecommendProfile, parse_wants
from nomad_mcp.recommend import recommend as rank_options
from nomad_mcp.sessions import (
    ConfirmationReason,
    ConfirmationResult,
    ConfirmationSubject,
    SessionStore,
    Utterance,
    hash_token,
    is_decline,
    is_valid_confirmation,
    new_token,
)
from nomad_mcp.speech import phonetic, say_date, say_time
from nomad_mcp.suppliers import Attr, Option, PolicyKey, Supplier, SupplierBooking, available_flight_sources, get_supplier
from nomad_mcp.suppliers.base import OptionNotFound, SupplierError, TimeOfDay, UnknownPlace
from nomad_mcp.suppliers.places import is_known_city
from nomad_mcp.voice.checker import extract_amounts, spoken_rupees

logger = logging.getLogger(__name__)

HOLD_ID_PREFIX = "hold-"
BOOKING_ID_PREFIX = "bk-"
CHANGE_ID_PREFIX = "chg-"
_ID_BYTES = 4
MAX_OPTIONS_PER_HOLD = 10
EVENT_TAIL_LENGTH = 10
SAY_AT_MOST_OPTIONS = 3
UNVERIFIED_SOURCE = "unverified"
NEW_BOOKING_PLACEHOLDER = "new:"
MAX_BUDGET_PAISE = 100_000_000 * PAISE_PER_RUPEE  # ten crore rupees: far above any trip, far below SQLite's limit
BUDGET_UTTERANCE_WINDOW = 3  # the budget may come from any of the traveller's last few sentences

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class Tool:
    """Names used as the idempotency table's `tool` column."""

    HOLD = "hold"
    COMMIT = "commit"
    APPLY_CHANGE = "apply_change"


class SubjectKind:
    """What a confirmation is for."""

    HOLD = "hold"
    CHANGE = "change"


class DiffKind:
    CANCEL = "cancel"
    BOOK = "book"


Money = Callable[[int], str]
Sentence = Callable[[Money], str]
Remember = Callable[[dict[str, Any]], None]


def _both(sentence: Sentence) -> tuple[str, str]:
    """Render one sentence twice: amounts in words for the ear, in digits for the screen."""
    return sentence(amount_words), sentence(fmt_inr)


# ---- failures --------------------------------------------------------------------------


class ToolFailure(Exception):
    """A refusal the caller should hear about: becomes {"ok": False, "error": code, ...}."""

    def __init__(
        self,
        code: str,
        say: str,
        display: str | None = None,
        *,
        receipt: Receipt | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(f"{code}: {say}")
        self.code = code
        self.say = say
        self.display = display or say
        self.receipt = receipt
        self.extra = extra

    def to_response(self) -> dict[str, Any]:
        response: dict[str, Any] = {"ok": False, "error": self.code, "say": self.say, "display": self.display}
        if self.receipt is not None:
            response["receipt"] = self.receipt.to_dict()
        return {**response, **self.extra}


def _tool(method: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Turn every domain refusal into a failure response instead of an exception.

    LedgerInvariantError is deliberately not caught here: books that stop balancing must surface.
    """

    @functools.wraps(method)
    def wrapper(self: BookingService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return method(self, *args, **kwargs)
        except ToolFailure as failure:
            return failure.to_response()
        except OptionNotFound as error:
            return ToolFailure(ErrorCode.NOT_FOUND, f"I couldn't find that: {error}").to_response()
        except SupplierError as error:
            logger.warning("supplier error in %s: %s", method.__name__, error)
            return ToolFailure(ErrorCode.SUPPLIER_ERROR, f"The supplier refused: {error}").to_response()
        except (ValueError, TypeError) as error:
            logger.warning("bad input to %s: %s", method.__name__, error)
            return ToolFailure(ErrorCode.BAD_INPUT, f"That request isn't valid: {error}").to_response()

    return wrapper


# ---- small pure helpers ----------------------------------------------------------------


def resolve_date(value: object, today: date, name: str) -> date:
    """ISO date, 'today', 'tomorrow' or a weekday name ('friday' = next one strictly after today)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a date such as 2026-12-04, 'tomorrow' or 'friday'")
    text = " ".join(value.lower().split())
    text = text.removeprefix("next ")
    if text == "today":
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    if text in _WEEKDAYS:
        return today + timedelta(days=(_WEEKDAYS.index(text) - today.weekday()) % 7 or 7)
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"{name} must be YYYY-MM-DD, today, tomorrow or a weekday, got {value!r}") from error


def _require_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _fingerprint(*parts: Any) -> str:
    return hashlib.sha256(_json(parts).encode("utf-8")).hexdigest()


def _zone_name(moment: datetime) -> str:
    return getattr(moment.tzinfo, "key", "")


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _describe(option: Option) -> str:
    if option.kind == OptionKind.STAY:
        return f"{option.title} for {_plural(len(option.nights), 'night')} from {say_date(option.start)}"
    return f"{option.title} on {say_date(option.start)} at {say_time(option.start)}"


def _nights_phrase(nights: Sequence[str]) -> str:
    days = [say_date(date.fromisoformat(night)).split(",")[0] + "'s" for night in nights]
    if len(days) == 1:
        return f"{days[0]} night"
    return f"{', '.join(days[:-1])} and {days[-1]} nights"


def _capitalise(sentence: str) -> str:
    # str.capitalize() would lowercase the rest of the sentence.
    return sentence[:1].upper() + sentence[1:]


def _fee_clause(m: Money, fee: int) -> str:
    return f"a fee of {m(fee)}" if fee else "no fee"


def _refund_clause(m: Money, refund: int) -> str:
    return f", and {m(refund)} will come back to you" if refund else ""


def _option_view(option: Option) -> dict[str, Any]:
    end_label = {OptionKind.FLIGHT: "arrives", OptionKind.STAY: "check_out", OptionKind.ACTIVITY: "ends"}
    return {
        "option_id": option.id,
        "kind": option.kind,
        "title": option.title,
        "supplier": option.supplier,
        "city": option.city,
        "start": option.start.isoformat(),
        "end": option.end.isoformat(),
        "when": f"{say_date(option.start)} at {say_time(option.start)}",
        end_label[option.kind]: f"{say_date(option.end)} at {say_time(option.end)}",
        "price_paise": option.price_paise,
        "price": fmt_inr(option.price_paise),
        "details": {key: value for key, value in option.attrs.items()},
        "fees": dict(option.policy),
    }


def _violation_view(violation: Violation) -> dict[str, Any]:
    return violation.to_dict()


# ---- internal records ------------------------------------------------------------------


@dataclass(frozen=True)
class _BookingRecord:
    id: str
    hold_id: str | None
    option: Option
    supplier_ref: str
    pnr: str | None
    status: str
    amount_paise: int
    nights: tuple[str, ...]

    def supplier_booking(self) -> SupplierBooking:
        return SupplierBooking(self.option, self.supplier_ref, self.pnr)

    def view(self) -> dict[str, Any]:
        return {
            "booking_id": self.id,
            "option_id": self.option.id,
            "kind": self.option.kind,
            "title": self.option.title,
            "city": self.option.city,
            "supplier": self.option.supplier,
            "status": self.status,
            "amount_paise": self.amount_paise,
            "amount": fmt_inr(self.amount_paise),
            "start": self.option.start.isoformat(),
            "end": self.option.end.isoformat(),
            **({
                "origin_city": self.option.attrs.get(Attr.ORIGIN_CITY),
                "destination_city": self.option.attrs.get(Attr.DESTINATION_CITY),
            } if self.option.kind == OptionKind.FLIGHT else {}),
            "when": f"{say_date(self.option.start)} at {say_time(self.option.start)}",
            "connection_summary": self.option.attrs.get("connection_summary"),
            "pnr": self.pnr,
            "nights": list(self.nights),
        }


@dataclass
class _Leg:
    """One option of a hold on its way to becoming a booking."""

    option: Option
    ref: str
    booking_id: str = field(default_factory=lambda: BOOKING_ID_PREFIX + secrets.token_hex(_ID_BYTES))
    supplier_ref: str = ""
    pnr: str | None = None

    def supplier_booking(self) -> SupplierBooking:
        return SupplierBooking(self.option, self.supplier_ref, self.pnr)


@dataclass(frozen=True)
class _Plan:
    """What a change would do, priced exactly as the supplier will charge it."""

    action: str
    booking: _BookingRecord
    new_option: Option | None
    nights: tuple[str, ...]
    cancelled_paise: int
    fee_paise: int
    new_price_paise: int

    @property
    def refund_paise(self) -> int:
        return self.cancelled_paise - self.fee_paise


_REFUSALS = {
    ConfirmationReason.TOKEN_MISMATCH: "That confirmation code isn't right, so I haven't done anything.",
    ConfirmationReason.NOT_ACTIVE: "That was already used or is no longer open, so I haven't done anything.",
    ConfirmationReason.EXPIRED: "That quote has expired, so I've released the money. Shall we start again?",
    ConfirmationReason.EMPTY_TEXT: "I need the words you said to confirm.",
    ConfirmationReason.NO_UTTERANCE: "I haven't heard you confirm yet. Please say yes if you want to go ahead.",
    ConfirmationReason.NEGATED: "You said no or to wait, so I won't go ahead.",
    ConfirmationReason.NOT_AFFIRMATIVE: "I didn't hear a clear yes, so I won't go ahead.",
    ConfirmationReason.NOT_QUOTED: "Those aren't the words you said, so I won't go ahead. Please confirm in your own words.",
}
_SEVERAL_WAITING_SAY = (
    "I have more than one thing waiting for your yes, so I haven't done anything. "
    "Say no to clear them, then tell me which one you want."
)
_BUDGET_NOT_SPOKEN_SAY = "I can only set a budget you have just said out loud. Please tell me your budget."


class BookingService:
    def __init__(
        self,
        conn: NomadConnection,
        ledger: Ledger,
        sessions: SessionStore,
        receipts: ReceiptStore,
        signer: ReceiptSigner,
        supplier: Supplier,
        settings: Settings,
        clock: Clock | None = None,
        today: Callable[[], date] = traveller_today,
    ) -> None:
        for name, value in (
            ("conn", conn), ("ledger", ledger), ("sessions", sessions), ("receipts", receipts),
            ("signer", signer), ("supplier", supplier), ("settings", settings),
        ):  # fmt: skip
            if value is None:
                raise ValueError(f"{name} is required")
        self._conn = conn
        self._lock = conn.lock
        self.ledger = ledger
        self.sessions = sessions
        self.receipts = receipts
        self._signer = signer
        self.supplier = supplier
        self._flight_suppliers = {settings.flights_source: supplier}
        self.settings = settings
        self.clock = clock or DEFAULT_CLOCK
        self._today = today

    def _supplier_for(self, session_id: str) -> Supplier:
        source = self.sessions.flight_source(session_id)
        if source is None:
            return self.supplier
        if source not in available_flight_sources(self.settings):
            raise SupplierError("The flight source chosen for this session is unavailable.")
        with self._lock:
            if source not in self._flight_suppliers:
                self._flight_suppliers[source] = get_supplier(replace(self.settings, flights_source=source))
            return self._flight_suppliers[source]

    @classmethod
    def create(
        cls,
        settings: Settings,
        *,
        conn: NomadConnection | None = None,
        clock: Clock | None = None,
        supplier: Supplier | None = None,
        signer: ReceiptSigner | None = None,
        today: Callable[[], date] = traveller_today,
    ) -> BookingService:
        """Wire the real collaborators from settings; tests pass their own clock and supplier."""
        clock = clock or DEFAULT_CLOCK
        conn = conn or connect(settings.database_path)
        signer = signer or ReceiptSigner.from_base64(settings.receipt_signing_key)
        return cls(
            conn,
            Ledger(conn, clock),
            SessionStore(conn, clock),
            ReceiptStore(conn, signer, clock),
            signer,
            supplier or get_supplier(settings),
            settings,
            clock,
            today,
        )

    def receipt_public_key(self) -> str:
        """Base64 raw Ed25519 key that verifies every receipt; served at /.well-known/nomad-receipt-key."""
        return self._signer.public_key_base64()

    # =====================================================================================
    # Search and advice (read-only; prices are quoted in receipts so they can be spoken)
    # =====================================================================================

    @_tool
    def search_flights(
        self,
        session_id: str,
        origin: str,
        destination: str,
        date: str,
        time_of_day: str = TimeOfDay.ANY,
        return_date: str | None = None,
        wants: str | None = None,
        offset: int = 0,
        limit: int = 5,
    ) -> dict[str, Any]:
        _require_text(origin, "origin")
        _require_text(destination, "destination")
        today = self._today()
        day = resolve_date(date, today, "date")
        back = resolve_date(return_date, today, "return_date") if return_date is not None else None
        if day < today or (back is not None and back < today):
            raise ValueError("Flight dates must be today or later.")
        if back is not None and back < day:
            raise ValueError("The return date must be on or after departure.")
        supplier = self._supplier_for(session_id)
        results = [{"date": day.isoformat(), "date_say": say_date(day), "options": supplier.search(
            OptionKind.FLIGHT, origin=origin, destination=destination, date=day, time_of_day=time_of_day,
        )}]
        if back is not None:
            results.append({"date": back.isoformat(), "date_say": say_date(back), "options": supplier.search(
                OptionKind.FLIGHT, origin=destination, destination=origin, date=back, time_of_day=time_of_day,
            )})
        return self._search_response(session_id, "flight", results, wants, offset, limit)

    @_tool
    def search_stays(
        self, session_id: str, city: str, check_in: str, check_out: str, beach_facing: bool | None = None,
        wants: str | None = None, offset: int = 0, limit: int = 5,
    ) -> dict[str, Any]:
        _require_text(city, "city")
        arrive = resolve_date(check_in, self._today(), "check_in")
        leave = resolve_date(check_out, self._today(), "check_out")
        supplier = self._supplier_for(session_id)
        try:
            options = supplier.search(OptionKind.STAY, city=city, check_in=arrive, check_out=leave, beach_facing=beach_facing)
            covered = bool(options) or (beach_facing is not None and bool(supplier.search(
                OptionKind.STAY, city=city, check_in=arrive, check_out=leave,
            )))
        except UnknownPlace:
            options, covered = [], False
        label = f"{say_date(arrive)} to {say_date(leave)}"
        return self._search_response(
            session_id, "stay", [{"date": arrive.isoformat(), "date_say": label, "options": options}],
            wants, offset, limit, empty_message=None if covered else f"Hotels aren't available for {city} in Nomad yet.",
        )

    @_tool
    def search_activities(
        self, session_id: str, city: str, date_from: str, date_to: str, query: str | None = None,
        wants: str | None = None, offset: int = 0, limit: int = 5,
    ) -> dict[str, Any]:
        _require_text(city, "city")
        first = resolve_date(date_from, self._today(), "date_from")
        last = resolve_date(date_to, self._today(), "date_to")
        options = self._supplier_for(session_id).search(OptionKind.ACTIVITY, city=city, date_from=first, date_to=last, query=query)
        label = say_date(first) if first == last else f"{say_date(first)} to {say_date(last)}"
        return self._search_response(session_id, "activity", [
            {"date": first.isoformat(), "date_say": label, "options": options},
        ], wants, offset, limit)

    def _rank_options(self, session_id: str, options: list[Option], wants: str | None) -> list[RankedOption]:
        profile = self.sessions.get_profile(session_id)
        loyalty = profile.preferences.get(PreferenceKey.LOYALTY, {})
        return rank_options(
            [Candidate(o.id, o.kind, o.title, o.price_paise, o.start, o.attrs, end=o.end) for o in options],
            spendable_paise=self.ledger.spendable(session_id),
            wants=parse_wants(wants),
            profile=RecommendProfile(bool(profile.preferences.get(PreferenceKey.NO_RED_EYE, False)), dict(loyalty)),
        )

    def _search_response(
        self, session_id: str, noun: str, results: list[dict[str, Any]],
        wants: str | None, offset: int, limit: int, *, empty_message: str | None = None,
    ) -> dict[str, Any]:
        """Rank and page each leg separately. Quote only the options returned on this page."""
        if offset < 0 or not 1 <= limit <= 10:
            raise ValueError("Use a non-negative offset and a limit from 1 to 10.")
        self._sweep_locked(session_id)
        views, page_options = [], []
        plural = "activities" if noun == "activity" else f"{noun}s"
        for result in results:
            options = result["options"]
            by_id = {o.id: o for o in options}
            ranked = self._rank_options(session_id, list(by_id.values()), wants)
            page = [by_id[r.option_id] for r in ranked[offset:offset + limit]]
            page_options.append(page)
            views.append({
                "date": result["date"], "date_say": result["date_say"], "count": len(ranked),
                "options": [_option_view(o) for o in page],
            })
        count = sum(view["count"] for view in views)
        next_offset = offset + limit if any(view["count"] > offset + limit for view in views) else None
        payload = {"ok": True, "results": views, "count": count, "next_offset": next_offset}
        if not any(page_options):
            say = empty_message or (f"No more {plural} on this page." if count else
                f"I couldn't find any {plural} for {' and '.join(r['date_say'] for r in results)}.")
            return {**payload, "say": say, "display": say, "receipt": None}

        def sentence(m: Money) -> str:
            parts = []
            for view, page in zip(views, page_options):
                shown = page[:SAY_AT_MOST_OPTIONS]
                if not shown:
                    parts.append(f"No {plural} on this page for {view['date_say']}.")
                    continue
                items = "; ".join(f"{_describe(o)} for {m(o.price_paise)}" for o in shown)
                count = view["count"]
                quantity = f"{count} {noun if count == 1 else plural}"
                label = "Here are the top matches" if offset == 0 else "Here are more matches"
                parts.append(f"For {view['date_say']} I found {quantity}. {label}: {items}.")
            return " ".join(parts)

        say, display = _both(sentence)
        lines = [ReceiptLine(o.title, o.price_paise) for page in page_options for o in page]
        receipt = self._issue(session_id, ReceiptKind.QUOTE, lines, say, display)
        return self._ok(payload, say, display, receipt)

    @_tool
    def recommend(self, session_id: str, option_ids: list[str], wants: str | None = None) -> dict[str, Any]:
        ids = self._require_option_ids(option_ids)
        self._sweep_locked(session_id)
        supplier = self._supplier_for(session_id)
        options, skipped = [], []
        for option_id in ids:
            try:
                options.append(supplier.get(option_id))
            except OptionNotFound:
                skipped.append(option_id)
        if not options:
            raise ToolFailure(
                ErrorCode.NOT_FOUND, "None of those options are available. Search again for current options.",
                skipped_option_ids=skipped,
            )
        ranked = self._rank_options(session_id, options, wants)
        top = ranked[0]
        runner_up = ranked[1] if len(ranked) > 1 else None

        by_id = {option.id: option for option in options}

        def why(m: Money) -> str:
            reasons = [p.reason for p in top.parts if p.points > 0]
            if not reasons and not top.shortfall_paise:
                reasons.append("fits the remaining budget")
            if runner_up and runner_up.price_paise != top.price_paise:
                difference = runner_up.price_paise - top.price_paise
                direction = "less" if difference > 0 else "more"
                reasons.append(f"costs {m(abs(difference))} {direction} than {runner_up.title}")
            if runner_up:
                first, other = by_id[top.option_id], by_id[runner_up.option_id]
                if "layovers" in first.attrs and "layovers" in other.attrs:
                    saved = other.attrs[Attr.DURATION_MIN] - first.attrs[Attr.DURATION_MIN]
                    if saved:
                        reasons.append(f"takes {abs(saved)} minutes {'less' if saved > 0 else 'more'} overall")
            if top.shortfall_paise:
                reasons.append(f"is {m(top.shortfall_paise)} above the remaining budget")
            if len(reasons) < 2:
                return next(iter(reasons), "is the only available option in this comparison")
            return ", ".join(reasons[:-1]) + (" and " if len(reasons) == 2 else ", and ") + reasons[-1]

        def sentence(m: Money) -> str:
            note = " I skipped unavailable options." if skipped else ""
            return f"My top pick is {top.title} at {m(top.price_paise)} because it {why(m)}.{note}"

        say, display = _both(sentence)
        lines = [ReceiptLine(option.title, option.price_paise) for option in options]
        for ranked_option in ranked:
            reasons = [part.reason for part in ranked_option.parts] + [ranked_option.label]
            lines.extend(self._amount_lines(f"{ranked_option.title}: price comparison", reasons))
        receipt = self._issue(session_id, ReceiptKind.QUOTE, lines, say, display)
        return self._ok({
            "ranked": [r.to_dict() for r in ranked], "top_option_id": top.option_id,
            "why": _capitalise(why(fmt_inr)) + ".", "skipped_option_ids": skipped,
        }, say, display, receipt)

    @staticmethod
    def _amount_lines(label: str, texts: Sequence[str]) -> list[ReceiptLine]:
        """Receipt lines for every rupee amount written inside `texts`, so speaking them is allowed."""
        return [ReceiptLine(label, amount.paise) for text in texts for amount in extract_amounts(text)]

    # =====================================================================================
    # Profile and budget
    # =====================================================================================

    @_tool
    def get_profile(self, session_id: str) -> dict[str, Any]:
        self._sweep_locked(session_id)
        profile = self.sessions.get_profile(session_id)
        budget = self.ledger.budget(session_id)
        city = f" Your home city is {profile.home_city}." if profile.home_city else ""

        def sentence(m: Money) -> str:
            return (f"Your budget is {m(budget)}." if budget else "No budget is set yet.") + city

        say, display = _both(sentence)
        receipt = self._issue(session_id, ReceiptKind.QUOTE, [ReceiptLine("budget", budget)], say, display)
        payload = {
            "home_city": profile.home_city,
            "preferences": dict(profile.preferences),
            "budget_paise": budget,
            "spendable_paise": self.ledger.spendable(session_id),
        }
        return self._ok(payload, say, display, receipt)

    @_tool
    def update_profile(
        self,
        session_id: str,
        budget_inr: int | None = None,
        home_city: str | None = None,
        preferences: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if budget_inr is None and home_city is None and preferences is None:
            raise ValueError("give at least one of budget_inr, home_city or preferences")
        if home_city is not None and not is_known_city(home_city):
            raise ValueError(f"I couldn't recognize {home_city!r} as a home city. Give a city name or airport code.")
        allowed = {PreferenceKey.SEAT, PreferenceKey.MEAL, PreferenceKey.NO_RED_EYE, PreferenceKey.LOYALTY}
        ignored = sorted(set(preferences or {}) - allowed)
        preferences = {key: value for key, value in (preferences or {}).items() if key in allowed}
        with self._lock:
            new_budget = None if budget_inr is None else self._validated_budget(budget_inr)
            if new_budget is not None:
                self._refuse_unspoken_budget(session_id, new_budget)
            try:
                with transaction(self._conn):
                    if new_budget is not None:
                        self.ledger.set_budget(session_id, new_budget)
                    self.sessions.update_profile(session_id, home_city=home_city, preferences=preferences)
            except InsufficientFunds as error:
                available = self.ledger.balances(session_id)[Account.AVAILABLE]
                raise self._insufficient_failure(session_id, error.requested_paise, available) from error
            profile = self.sessions.get_profile(session_id)
            budget = self.ledger.budget(session_id)

            def sentence(m: Money) -> str:
                parts = []
                if new_budget is not None:
                    parts.append(f"Your budget is now {m(budget)}.")
                if home_city is not None:
                    parts.append(f"Your home city is {profile.home_city}.")
                if preferences:
                    parts.append("I've saved your preferences.")
                if ignored:
                    parts.append("I skipped unsupported preference keys.")
                return " ".join(parts)

            say, display = _both(sentence)
            receipt = self._issue(session_id, ReceiptKind.QUOTE, [ReceiptLine("budget", budget)], say, display)
            payload = {"home_city": profile.home_city, "preferences": dict(profile.preferences), "budget_paise": budget,
                       "ignored_preference_keys": ignored}
            return self._ok(payload, say, display, receipt)

    # =====================================================================================
    # Hold -> commit
    # =====================================================================================

    @_tool
    def hold(self, session_id: str, option_ids: list[str], idempotency_key: str) -> dict[str, Any]:
        ids = self._require_option_ids(option_ids)
        key = _require_text(idempotency_key, "idempotency_key")
        fingerprint = _fingerprint(sorted(ids))
        with self._lock:
            replay = self._replay(session_id, Tool.HOLD, key, fingerprint)
            if replay is not None:
                return replay
            self._sweep(session_id)
            options = [self._supplier_for(session_id).get(option_id) for option_id in ids]
            remember = functools.partial(self._remember, session_id, Tool.HOLD, key, fingerprint)
            return self._create_hold(session_id, options, key, remember)

    def _create_hold(
        self, session_id: str, options: list[Option], idempotency_key: str | None, remember: Remember | None = None
    ) -> dict[str, Any]:
        """Hold the money and sign the quote. `remember` runs inside the same transaction."""
        self._refuse_already_booked(session_id, options)
        total = sum(option.price_paise for option in options)
        added = [self._itinerary_for_option(option, NEW_BOOKING_PLACEHOLDER + option.id) for option in options]
        violations = self._new_violations(session_id, added=added)
        self._refuse_outside_trip_activities(violations)
        unresolved = [v for v in violations if v.resolution is None]
        if unresolved:
            say = f"I can't hold that. {unresolved[0].say}"
            raise ToolFailure(ErrorCode.RULE_VIOLATION, say, violations=[_violation_view(v) for v in unresolved])

        hold_id = HOLD_ID_PREFIX + secrets.token_hex(_ID_BYTES)
        token = new_token()
        now = self.clock.now()
        expires_at = to_iso(now + timedelta(minutes=self.settings.hold_minutes))
        items_to_confirm = ", ".join(option.title for option in options)
        confirm_phrase = f"Say yes to book {items_to_confirm}, or no to leave it."
        try:
            with transaction(self._conn):
                if self._conn.execute(
                    "SELECT 1 FROM holds WHERE session_id = ? AND status = ?",
                    (session_id, Status.ACTIVE),
                ).fetchone():
                    raise ToolFailure(
                        ErrorCode.BAD_INPUT,
                        "A booking hold is already waiting. Confirm or decline that hold before starting another.",
                    )
                for option in options:
                    self.ledger.hold(session_id, self._hold_ref(hold_id, option.id), option.price_paise)
                self._conn.execute(
                    "INSERT INTO holds (id, session_id, status, token_hash, confirm_phrase, option_ids_json, "
                    "total_paise, quote_json, idempotency_key, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        hold_id, session_id, Status.ACTIVE, hash_token(token), confirm_phrase,
                        _json([o.id for o in options]), total, _json([o.to_dict() for o in options]),
                        idempotency_key, to_iso(now), expires_at,
                    ),
                )  # fmt: skip
                self._log_event(session_id, EventKind.HELD, None, hold_id=hold_id, options=[o.id for o in options])
                left = self.ledger.spendable(session_id)

                notes = " ".join(f"Heads up: {v.message}" for v in violations)

                def sentence(m: Money) -> str:
                    items = "; ".join(f"{_describe(o)} for {m(o.price_paise)}" for o in options)
                    text = f"I can reserve {items}. That is {m(total)} in all, leaving you {m(left)}."
                    return " ".join(part for part in (text, notes, confirm_phrase) if part)

                say, display = _both(sentence)
                lines = [ReceiptLine(o.title, o.price_paise) for o in options]
                lines += [ReceiptLine("total", total), ReceiptLine("left to spend after booking", left)]
                receipt = self._issue(session_id, ReceiptKind.HOLD, lines, say, display)
                payload = {
                    "hold_id": hold_id,
                    "token": token,
                    "confirm_phrase": confirm_phrase,
                    "expires_at": expires_at,
                    "total_paise": total,
                    "options": [_option_view(o) for o in options],
                    "knock_ons": [_violation_view(v) for v in violations],
                }
                response = self._ok(payload, say, display, receipt)
                if remember is not None:
                    remember(response)
        except InsufficientFunds as error:
            # Why: the failed transaction rolled back, so the ledger now shows what is really spendable.
            raise self._insufficient_failure(session_id, total, self.ledger.spendable(session_id)) from error
        return response

    @_tool
    def commit(
        self, session_id: str, hold_id: str, token: str, confirmation_text: str, idempotency_key: str
    ) -> dict[str, Any]:
        hold_id = _require_text(hold_id, "hold_id")
        token = _require_text(token, "token")
        confirmation_text = _require_text(confirmation_text, "confirmation_text")
        key = _require_text(idempotency_key, "idempotency_key")
        fingerprint = _fingerprint(hold_id)
        with self._lock:
            replay = self._replay(session_id, Tool.COMMIT, key, fingerprint)
            if replay is not None:
                return replay
            row = self._load_hold(session_id, hold_id)
            self._refuse_if_hold_expired(session_id, row)
            confirmation = self._require_confirmed(
                session_id, self._hold_subject(row), row["id"], token, confirmation_text
            )
            options = [Option.from_dict(entry) for entry in json.loads(row["quote_json"])]
            self._void_hold_if_already_booked(session_id, row, options)
            added = [self._itinerary_for_option(option, NEW_BOOKING_PLACEHOLDER + option.id) for option in options]
            try:
                self._refuse_outside_trip_activities(self._new_violations(session_id, added=added))
            except ToolFailure:
                with transaction(self._conn):
                    self._close_hold(session_id, row, Status.VOIDED)
                raise
            changed = self._price_changes(session_id, options)
            if changed:
                return self._requote(session_id, row, options, changed)
            remember = functools.partial(self._remember, session_id, Tool.COMMIT, key, fingerprint)
            return self._book_legs(session_id, row, options, confirmation, remember)

    def _price_changes(self, session_id: str, options: list[Option]) -> list[dict[str, Any]]:
        changes = []
        for option in options:
            current = self._supplier_for(session_id).reprice(option.id)
            if current != option.price_paise:
                changes.append({"option": option, "old_paise": option.price_paise, "new_paise": current})
        return changes

    def _requote(
        self, session_id: str, row: sqlite3.Row, options: list[Option], changed: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """The fare moved: void this token, hand the money back and offer a fresh quote."""
        with transaction(self._conn):
            self._close_hold(session_id, row, Status.VOIDED)
        fresh_options = [self._supplier_for(session_id).get(option.id) for option in options]
        try:
            new_hold = self._create_hold(session_id, fresh_options, None)
        except ToolFailure as failure:
            new_hold = {"error": failure.code, "say": failure.say}

        def sentence(m: Money) -> str:
            moves = "; ".join(
                f"{c['option'].title} was {m(c['old_paise'])} and is now {m(c['new_paise'])}" for c in changed
            )
            return f"The price changed before I could book: {moves}. I've cancelled that quote."

        say, display = _both(sentence)
        lines = [ReceiptLine(f"{c['option'].title} (was)", c["old_paise"]) for c in changed]
        lines += [ReceiptLine(f"{c['option'].title} (now)", c["new_paise"]) for c in changed]
        receipt = self._issue(session_id, ReceiptKind.QUOTE, lines, say, display)
        offer = new_hold.get("say", "")
        raise ToolFailure(
            ErrorCode.PRICE_CHANGED,
            f"{say} {offer}".strip(),
            f"{display} {new_hold.get('display', '')}".strip(),
            receipt=receipt,
            price_changes=[
                {"option_id": c["option"].id, "old_paise": c["old_paise"], "new_paise": c["new_paise"]}
                for c in changed
            ],
            new_hold=new_hold if new_hold.get("ok") else None,
        )

    def _book_legs(
        self, session_id: str, row: sqlite3.Row, options: list[Option], confirmation: str, remember: Remember
    ) -> dict[str, Any]:
        legs = [_Leg(option, self._hold_ref(row["id"], option.id)) for option in options]
        booked: list[_Leg] = []
        for leg in legs:
            try:
                result = self._supplier_for(session_id).book(leg.option, session_id)
            except Exception as error:  # noqa: BLE001 - any failure here must still undo the earlier legs
                raise self._abandon_booking(session_id, row, booked, legs[len(booked):], leg, error) from error
            leg.supplier_ref, leg.pnr = result["supplier_ref"], result["pnr"]
            booked.append(leg)
        try:
            return self._record_bookings(session_id, row, legs, confirmation, remember)
        except Exception:
            # Why: the supplier holds real bookings the ledger never saw; undo them before failing loudly.
            logger.exception("recording hold %s failed after the supplier booked; cancelling legs", row["id"])
            for leg in booked:
                try:
                    self._supplier_for(session_id).cancel(leg.supplier_booking())
                except SupplierError:
                    logger.exception("could not cancel %s (%s) at the supplier", leg.option.id, leg.supplier_ref)
            raise

    def _record_bookings(
        self, session_id: str, row: sqlite3.Row, legs: list[_Leg], confirmation: str, remember: Remember
    ) -> dict[str, Any]:
        now = self.clock.now_iso()
        with transaction(self._conn):
            for leg in legs:
                self.ledger.commit(session_id, leg.ref, leg.booking_id)
                self._insert_booking(session_id, row["id"], leg, Status.BOOKED, leg.option.price_paise, now)
                self._log_event(session_id, EventKind.COMMITTED, leg.booking_id, option_id=leg.option.id)
            self._conn.execute(
                "UPDATE holds SET status = ?, used_at = ? WHERE id = ?", (Status.COMMITTED, now, row["id"])
            )
            stored = self._bookings_of_hold(session_id, row["id"])  # read back what was really written
            if len(stored) != len(legs):
                raise RuntimeError(f"hold {row['id']}: wrote {len(stored)} bookings for {len(legs)} legs")
            total = sum(booking.amount_paise for booking in stored)
            left = self.ledger.spendable(session_id)

            def sentence(m: Money) -> str:
                items = "; ".join(f"{b.option.title} for {m(b.amount_paise)}" for b in stored)
                refs = " ".join(
                    f"Your {b.option.title} reference is {phonetic(b.pnr)}." for b in stored if b.pnr
                )
                return f"Booked: {items}. That is {m(total)} in all, and you have {m(left)} left to spend. {refs}".strip()

            say, display = _both(sentence)
            display = self._label_confirmation(display, confirmation)
            lines = [ReceiptLine(b.option.title, b.amount_paise) for b in stored]
            lines += [ReceiptLine("total booked", total), ReceiptLine("left to spend", left)]
            receipt = self._issue(session_id, ReceiptKind.COMMIT, lines, say, display)
            payload = {
                "hold_id": row["id"],
                "bookings": [b.view() for b in stored],
                "total_paise": total,
                "confirmation": confirmation,
            }
            response = self._ok(payload, say, display, receipt)
            remember(response)
            return response

    def _abandon_booking(
        self,
        session_id: str,
        row: sqlite3.Row,
        booked: list[_Leg],
        unbooked: list[_Leg],
        failed: _Leg,
        error: Exception,
    ) -> ToolFailure:
        """A later leg failed: cancel the earlier legs, record each fee, free the unbooked money."""
        logger.warning("leg %s of hold %s failed: %s", failed.option.id, row["id"], error)
        now = self.clock.now_iso()
        fees, refunds, stuck = [], [], []
        with transaction(self._conn):
            for leg in booked:
                try:
                    outcome = self._supplier_for(session_id).cancel(leg.supplier_booking())
                except SupplierError as cancel_error:
                    logger.error("could not undo %s (%s): %s", leg.option.id, leg.supplier_ref, cancel_error)
                    self.ledger.commit(session_id, leg.ref, leg.booking_id)
                    self._insert_booking(session_id, row["id"], leg, Status.BOOKED, leg.option.price_paise, now)
                    stuck.append(leg)
                    continue
                self.ledger.commit(session_id, leg.ref, leg.booking_id)
                self.ledger.cancel(session_id, leg.booking_id, leg.option.price_paise, outcome["fee_paise"])
                self._insert_booking(session_id, row["id"], leg, Status.CANCELLED, 0, now)
                self._log_event(session_id, EventKind.CANCELLED, leg.booking_id, reason="later leg failed")
                fees.append(outcome["fee_paise"])
                refunds.append(outcome["refund_paise"])
            for leg in unbooked:
                self.ledger.release(session_id, leg.ref)
            self._conn.execute("UPDATE holds SET status = ?, used_at = ? WHERE id = ?", (Status.VOIDED, now, row["id"]))
        fee, refund = sum(fees), sum(refunds)

        def sentence(m: Money) -> str:
            if stuck:
                names = ", ".join(leg.option.title for leg in stuck)
                return (
                    f"I couldn't book {failed.option.title}, and I also couldn't undo {names}, "
                    f"so that is still booked. Please check it."
                )
            cost = f"{_fee_clause(m, fee)} was charged and {m(refund)} is on its way back" if (fee or refund) else "nothing was charged"
            return f"I couldn't book {failed.option.title}, so I cancelled the rest and nothing is booked; {cost}."

        say, display = _both(sentence)
        lines = [ReceiptLine("cancellation fees", fee), ReceiptLine("refund on its way back", refund)]
        receipt = self._issue(session_id, ReceiptKind.COMMIT, lines, say, display)
        return ToolFailure(
            ErrorCode.SUPPLIER_ERROR, say, display, receipt=receipt,
            cancelled_option_ids=[leg.option.id for leg in booked if leg not in stuck],
            still_booked_option_ids=[leg.option.id for leg in stuck],
        )  # fmt: skip

    # =====================================================================================
    # Changes: propose -> apply
    # =====================================================================================

    @_tool
    def propose_change(
        self,
        session_id: str,
        action: str,
        booking_id: str,
        new_option_id: str | None = None,
        nights: list[str] | None = None,
    ) -> dict[str, Any]:
        if action not in Action.ALL:
            raise ValueError(f"action must be one of {Action.ALL}, got {action!r}")
        booking_id = _require_text(booking_id, "booking_id")
        with self._lock:
            self._sweep(session_id)
            booking = self._active_booking(session_id, booking_id)
            new_option = self._new_option_for(session_id, action, booking, new_option_id)
            plan = self._make_plan(booking, action, new_option, nights)
            self._refuse_unresolvable_knock_ons(session_id, plan)
            try:
                with transaction(self._conn):
                    # Why: a new proposal for this booking replaces the old one, whose held money
                    # would otherwise make "swap it again" fail for lack of funds.
                    self._void_waiting_changes_on(session_id, booking.id)
                    return self._create_change(session_id, plan)
            except InsufficientFunds as error:
                spendable = self.ledger.spendable(session_id)
                raise self._insufficient_failure(session_id, plan.new_price_paise, spendable) from error

    def _new_option_for(
        self, session_id: str, action: str, booking: _BookingRecord, new_option_id: str | None
    ) -> Option | None:
        if action != Action.REPLACE:
            if new_option_id is not None:
                raise ValueError(f"new_option_id only applies to {Action.REPLACE}")
            return None
        option_id = _require_text(new_option_id, "new_option_id")
        new_option = self._supplier_for(session_id).get(option_id)
        if new_option.kind != booking.option.kind:
            raise ValueError(f"cannot replace a {booking.option.kind} with a {new_option.kind}")
        self._refuse_already_booked(session_id, [new_option])
        return new_option

    def _make_plan(
        self, booking: _BookingRecord, action: str, new_option: Option | None, nights: list[str] | None
    ) -> _Plan:
        option = booking.option
        if action == Action.REPLACE:
            fee = min(option.fee(PolicyKey.CHANGE_FEE), booking.amount_paise)
            return _Plan(action, booking, new_option, (), booking.amount_paise, fee, new_option.price_paise)
        if action == Action.CANCEL:
            fee = min(option.fee(PolicyKey.CANCEL_FEE), booking.amount_paise)
            return _Plan(action, booking, None, (), booking.amount_paise, fee, 0)
        return self._plan_cancel_nights(booking, nights)

    def _plan_cancel_nights(self, booking: _BookingRecord, nights: list[str] | None) -> _Plan:
        option = booking.option
        if option.kind != OptionKind.STAY:
            raise ValueError("only stays have nights to cancel")
        if not nights or not isinstance(nights, list):
            raise ValueError("nights must be a non-empty list of ISO dates")
        if len(set(nights)) != len(nights) or not set(nights) <= set(booking.nights):
            raise ValueError(f"nights must be distinct nights still booked: {list(booking.nights)}")
        cancelled = len(nights) * option.attrs[Attr.PER_NIGHT]
        fee = min(len(nights) * option.fee(PolicyKey.PER_NIGHT_CANCEL_FEE), cancelled)
        return _Plan(Action.CANCEL_NIGHTS, booking, None, tuple(sorted(nights)), cancelled, fee, 0)

    def _plan_violations(self, session_id: str, plan: _Plan) -> list[Violation]:
        """Rule violations that applying `plan` would newly cause."""
        booking = plan.booking
        added: list[ItineraryBooking] = []
        if plan.new_option is not None:
            added.append(self._itinerary_for_option(plan.new_option, NEW_BOOKING_PLACEHOLDER + plan.new_option.id))
        if plan.action == Action.CANCEL_NIGHTS:
            left = tuple(n for n in booking.nights if n not in plan.nights)
            if left:
                added.append(self._itinerary_booking(replace(booking, nights=left)))
        return self._new_violations(session_id, removed_ids=[booking.id], added=added)

    def _refuse_unresolvable_knock_ons(self, session_id: str, plan: _Plan) -> None:
        violations = self._plan_violations(session_id, plan)
        self._refuse_outside_trip_activities(violations)
        unresolved = [v for v in violations if v.resolution is None]
        if unresolved:
            raise ToolFailure(
                ErrorCode.RULE_VIOLATION,
                f"I can't make that change. {unresolved[0].say}",
                violations=[_violation_view(v) for v in unresolved],
            )

    def _create_change(
        self,
        session_id: str,
        plan: _Plan,
        *,
        say_override: tuple[str, str] | None = None,
        parent_change_id: str | None = None,
    ) -> dict[str, Any]:
        """Store a proposal (holding the new price for a replace) and sign its receipt."""
        change_id = CHANGE_ID_PREFIX + secrets.token_hex(_ID_BYTES)
        token = new_token()
        now = self.clock.now()
        expires_at = to_iso(now + timedelta(minutes=self.settings.hold_minutes))
        hold_ref = change_id if plan.new_option is not None else None
        if hold_ref is not None:
            self.ledger.hold(session_id, hold_ref, plan.new_price_paise)
        knock_ons = [_violation_view(v) for v in self._plan_violations(session_id, plan)]
        diff = self._diff(plan)
        confirm_phrase = (
            "Say yes to do it, or keep it to leave things as they are."
            if plan.action != Action.REPLACE
            else "Say yes to make the change, or no to leave things as they are."
        )

        def sentence(m: Money) -> str:
            return self._change_sentence(m, plan, confirm_phrase)

        say, display = say_override or _both(sentence)
        self._conn.execute(
            "INSERT INTO changes (id, session_id, action, booking_id, new_option_id, nights_json, status, "
            "token_hash, confirm_phrase, diff_json, knock_ons_json, hold_ref, parent_change_id, say, "
            "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                change_id, session_id, plan.action, plan.booking.id,
                plan.new_option.id if plan.new_option else None, _json(list(plan.nights)), Status.ACTIVE,
                hash_token(token), confirm_phrase, _json(diff), _json(knock_ons), hold_ref,
                parent_change_id, say, to_iso(now), expires_at,
            ),
        )  # fmt: skip
        lines = self._diff_receipt_lines(diff)
        receipt = self._issue(session_id, ReceiptKind.PROPOSAL, lines, say, display)
        payload = {
            "change_id": change_id,
            "token": token,
            "confirm_phrase": confirm_phrase,
            "expires_at": expires_at,
            "action": plan.action,
            "diff": diff,
            "knock_ons": knock_ons,
        }
        return self._ok(payload, say, display, receipt)

    def _diff(self, plan: _Plan) -> list[dict[str, Any]]:
        label = f"Cancel {_describe(plan.booking.option)}"
        if plan.action == Action.CANCEL_NIGHTS:
            label = f"Cancel {_nights_phrase(plan.nights)} at {plan.booking.option.title}"
        lines = [
            {
                "kind": DiffKind.CANCEL,
                "label": label,
                "booking_id": plan.booking.id,
                "nights": list(plan.nights),
                "amount_paise": plan.cancelled_paise,
                "fee_paise": plan.fee_paise,
                "refund_paise": plan.refund_paise,
            }
        ]
        if plan.new_option is not None:
            lines.append(
                {
                    "kind": DiffKind.BOOK,
                    "label": f"Book {_describe(plan.new_option)}",
                    "option_id": plan.new_option.id,
                    "amount_paise": plan.new_price_paise,
                    "fee_paise": 0,
                    "refund_paise": 0,
                }
            )
        return lines

    @staticmethod
    def _diff_receipt_lines(diff: list[dict[str, Any]]) -> list[ReceiptLine]:
        lines = []
        for entry in diff:
            lines.append(ReceiptLine(entry["label"], entry["amount_paise"]))
            if entry["fee_paise"]:
                lines.append(ReceiptLine(f"{entry['label']}: fee", entry["fee_paise"]))
            if entry["refund_paise"]:
                lines.append(ReceiptLine(f"{entry['label']}: refund", entry["refund_paise"]))
        return lines

    @staticmethod
    def _change_sentence(m: Money, plan: _Plan, confirm_phrase: str) -> str:
        old = _describe(plan.booking.option)
        cost = f"{_fee_clause(m, plan.fee_paise)}{_refund_clause(m, plan.refund_paise)}"
        if plan.action == Action.REPLACE:
            return (
                f"I can swap {old} for {_describe(plan.new_option)}, which costs {m(plan.new_price_paise)}. "
                f"Cancelling the old one carries {cost}. {confirm_phrase}"
            )
        what = old if plan.action == Action.CANCEL else f"{_nights_phrase(plan.nights)} at {plan.booking.option.title}"
        return f"I can cancel {what}. That carries {cost}. {confirm_phrase}"

    @_tool
    def apply_change(
        self, session_id: str, change_id: str, token: str, confirmation_text: str, idempotency_key: str
    ) -> dict[str, Any]:
        change_id = _require_text(change_id, "change_id")
        token = _require_text(token, "token")
        confirmation_text = _require_text(confirmation_text, "confirmation_text")
        key = _require_text(idempotency_key, "idempotency_key")
        fingerprint = _fingerprint(change_id)
        with self._lock:
            replay = self._replay(session_id, Tool.APPLY_CHANGE, key, fingerprint)
            if replay is not None:
                return replay
            row = self._load_change(session_id, change_id)
            self._refuse_if_change_expired(session_id, row)
            confirmation = self._require_confirmed(
                session_id, self._change_subject(row), row["id"], token, confirmation_text
            )
            plan = self._plan_from_change(session_id, row)
            self._void_change_if_already_booked(session_id, row, plan)
            quoted = self.ledger.held_for(session_id, row["hold_ref"]) if row["hold_ref"] else 0
            if plan.new_option is not None and plan.new_price_paise != quoted:
                return self._requote_change(session_id, row, plan, quoted)
            remember = functools.partial(self._remember, session_id, Tool.APPLY_CHANGE, key, fingerprint)
            return self._execute_change(session_id, row, plan, confirmation, remember)

    def _plan_from_change(self, session_id: str, row: sqlite3.Row) -> _Plan:
        try:
            booking = self._active_booking(session_id, row["booking_id"])
            new_option = self._supplier_for(session_id).get(row["new_option_id"]) if row["new_option_id"] else None
            plan = self._make_plan(booking, row["action"], new_option, json.loads(row["nights_json"]) or None)
        except (ToolFailure, ValueError):
            with transaction(self._conn):
                self._close_change(session_id, row, Status.VOIDED)
            raise ToolFailure(
                ErrorCode.TOKEN_INVALID, "That booking has changed since I proposed this, so I've dropped the proposal."
            ) from None
        return plan

    def _requote_change(self, session_id: str, row: sqlite3.Row, plan: _Plan, quoted: int) -> dict[str, Any]:
        """The replacement's fare moved from `quoted`: void this proposal and offer a fresh one."""
        with transaction(self._conn):
            self._close_change(session_id, row, Status.VOIDED)
        fresh = plan.new_option
        try:
            with transaction(self._conn):
                new_change = self._create_change(session_id, plan)
        except InsufficientFunds:
            failure = self._insufficient_failure(session_id, plan.new_price_paise, self.ledger.spendable(session_id))
            new_change = {"error": failure.code, "say": failure.say}

        def sentence(m: Money) -> str:
            return (
                f"The price of {fresh.title} changed from {m(quoted)} to {m(fresh.price_paise)}, "
                f"so I've cancelled that proposal."
            )

        say, display = _both(sentence)
        lines = [ReceiptLine(f"{fresh.title} (was)", quoted), ReceiptLine(f"{fresh.title} (now)", fresh.price_paise)]
        receipt = self._issue(session_id, ReceiptKind.QUOTE, lines, say, display)
        raise ToolFailure(
            ErrorCode.PRICE_CHANGED,
            f"{say} {new_change.get('say', '')}".strip(),
            f"{display} {new_change.get('display', '')}".strip(),
            receipt=receipt,
            price_changes=[{"option_id": fresh.id, "old_paise": quoted, "new_paise": fresh.price_paise}],
            new_change=new_change if new_change.get("ok") else None,
        )

    def _execute_change(
        self, session_id: str, row: sqlite3.Row, plan: _Plan, confirmation: str, remember: Remember
    ) -> dict[str, Any]:
        """Supplier calls first, then one transaction for ledger, rows, token burn and follow-ups."""
        new_leg = _Leg(plan.new_option, row["hold_ref"]) if plan.new_option is not None else None
        if new_leg is not None:
            result = self._supplier_for(session_id).book(new_leg.option, session_id)
            new_leg.supplier_ref, new_leg.pnr = result["supplier_ref"], result["pnr"]
        try:
            outcome = self._supplier_cancel(session_id, plan)
        except SupplierError as error:
            if new_leg is None:
                raise
            raise self._abandon_replacement(session_id, row, plan, new_leg, error) from error
        # Why: the supplier's own numbers are what it will later confirm refunding, so those are the books.
        fee = outcome["fee_paise"]
        cancelled = fee + outcome["refund_paise"]
        if plan.action == Action.REPLACE and fee != plan.fee_paise:
            logger.warning("change %s: the supplier charged %d paise, the quote said %d", row["id"], fee, plan.fee_paise)
        return self._record_change(session_id, row, plan, new_leg, cancelled, fee, confirmation, remember)

    def _supplier_cancel(self, session_id: str, plan: _Plan) -> dict[str, int]:
        nights = list(plan.nights) if plan.action == Action.CANCEL_NIGHTS else None
        # A swap is a change, not a cancellation: suppliers price the two differently.
        return self._supplier_for(session_id).cancel(plan.booking.supplier_booking(), nights, as_change=plan.action == Action.REPLACE)

    def _abandon_replacement(
        self, session_id: str, row: sqlite3.Row, plan: _Plan, leg: _Leg, error: Exception
    ) -> ToolFailure:
        """The old booking could not be cancelled, so the new one must not be left standing.

        Undoing the new booking can cost a cancellation fee; that is booked, reported with a signed
        receipt, and the proposal is closed so a retry cannot find money that has already been spent.
        """
        logger.warning("could not cancel %s for change %s: %s", plan.booking.option.id, row["id"], error)
        now = self.clock.now_iso()
        try:
            undone = self._supplier_for(session_id).cancel(leg.supplier_booking())
        except SupplierError:
            logger.exception("could not undo replacement %s (%s)", leg.option.id, leg.supplier_ref)
            undone = None
        with transaction(self._conn):
            self.ledger.commit(session_id, leg.ref, leg.booking_id)
            if undone is None:
                self._insert_booking(session_id, None, leg, Status.BOOKED, leg.option.price_paise, now)
            else:
                self.ledger.cancel(session_id, leg.booking_id, leg.option.price_paise, undone["fee_paise"])
                self._insert_booking(session_id, None, leg, Status.CANCELLED, 0, now)
                self._log_event(session_id, EventKind.CANCELLED, leg.booking_id, reason="old booking could not be cancelled")
            self._conn.execute(
                "UPDATE changes SET status = ?, used_at = ? WHERE id = ?", (Status.VOIDED, now, row["id"])
            )
        old, new = plan.booking.option.title, leg.option.title
        fee = undone["fee_paise"] if undone else 0
        refund = undone["refund_paise"] if undone else 0

        def sentence(m: Money) -> str:
            if undone is None:
                return f"I couldn't cancel {old} and I couldn't undo {new}, so both are booked. Please check them."
            return (
                f"I couldn't cancel {old}, so I cancelled {new} again and your original booking stands. "
                f"That carried {_fee_clause(m, fee)}{_refund_clause(m, refund)}."
            )

        say, display = _both(sentence)
        lines = [ReceiptLine("cancellation fees", fee), ReceiptLine("refund on its way back", refund)]
        receipt = self._issue(session_id, ReceiptKind.CHANGE, lines, say, display)
        return ToolFailure(
            ErrorCode.SUPPLIER_ERROR, say, display, receipt=receipt,
            fee_paise=fee, refund_paise=refund, still_booked_option_ids=[leg.option.id] if undone is None else [],
        )  # fmt: skip

    def _record_change(
        self,
        session_id: str,
        row: sqlite3.Row,
        plan: _Plan,
        new_leg: _Leg | None,
        cancelled: int,
        fee: int,
        confirmation: str,
        remember: Remember,
    ) -> dict[str, Any]:
        booking = plan.booking
        now = self.clock.now_iso()
        with transaction(self._conn):
            before = check_itinerary(self._itinerary_bookings(session_id))
            if new_leg is not None:
                self.ledger.commit(session_id, new_leg.ref, new_leg.booking_id)
                self._insert_booking(session_id, None, new_leg, Status.BOOKED, new_leg.option.price_paise, now)
            self.ledger.cancel(session_id, booking.id, cancelled, fee)
            self._shrink_booking(booking, plan, cancelled, now)
            kind = EventKind.CHANGED if plan.action != Action.CANCEL else EventKind.CANCELLED
            self._log_event(
                session_id, kind, booking.id,
                action=plan.action, replaced_by=new_leg.booking_id if new_leg else None, nights=list(plan.nights),
            )  # fmt: skip
            self._conn.execute("UPDATE changes SET status = ?, used_at = ? WHERE id = ?", (Status.APPLIED, now, row["id"]))
            after = check_itinerary(self._itinerary_bookings(session_id))
            follow_ups, unresolved = self._follow_ups(session_id, new_violations(before, after), row["id"])
            refund = cancelled - fee
            left = self.ledger.spendable(session_id)

            def done(m: Money) -> str:
                return self._applied_sentence(m, plan, cancelled, fee, refund, left)

            say, display = _both(done)
            say = " ".join([say, *(f["say"] for f in follow_ups), *(v.say for v in unresolved)])
            display = " ".join([self._label_confirmation(display, confirmation), *(f["display"] for f in follow_ups)])
            lines = [ReceiptLine(f"cancelled {booking.option.title}", cancelled), ReceiptLine("fees", fee), ReceiptLine("on its way back", refund)]
            if new_leg is not None:
                lines.append(ReceiptLine(f"booked {new_leg.option.title}", new_leg.option.price_paise))
            lines.append(ReceiptLine("left to spend", left))
            receipt = self._issue(session_id, ReceiptKind.CHANGE, lines, say, display)
            payload = {
                "change_id": row["id"],
                "action": plan.action,
                "fee_paise": fee,
                "refund_paise": refund,
                "new_booking": self._booking_view(session_id, new_leg.booking_id) if new_leg else None,
                "follow_ups": follow_ups,
                "unresolved_violations": [_violation_view(v) for v in unresolved],
                "confirmation": confirmation,
            }
            response = self._ok(payload, say, display, receipt)
            remember(response)
            return response

    def _applied_sentence(self, m: Money, plan: _Plan, cancelled: int, fee: int, refund: int, left: int) -> str:
        old = _describe(plan.booking.option)
        back = f"{m(refund)} is on its way back" if refund else "nothing comes back"
        if plan.action == Action.REPLACE:
            what = f"{_describe(plan.new_option)} is booked for {m(plan.new_price_paise)}, and the old booking is cancelled"
        elif plan.action == Action.CANCEL:
            what = f"{old} is cancelled"
        else:
            verb = "is" if len(plan.nights) == 1 else "are"
            what = f"{_nights_phrase(plan.nights)} at {plan.booking.option.title} {verb} cancelled"
        return f"Done. {what} with {_fee_clause(m, fee)}; {back}. You have {m(left)} left to spend."

    def _shrink_booking(self, booking: _BookingRecord, plan: _Plan, cancelled: int, now: str) -> None:
        remaining = booking.amount_paise - cancelled
        nights = [n for n in booking.nights if n not in plan.nights]
        closed = plan.action != Action.CANCEL_NIGHTS or not nights
        self._conn.execute(
            "UPDATE bookings SET status = ?, amount_paise = ?, nights_json = ?, updated_at = ? WHERE id = ?",
            (Status.CANCELLED if closed else Status.BOOKED, remaining, _json(nights), now, booking.id),
        )

    def _follow_ups(
        self, session_id: str, violations: list[Violation], parent_change_id: str
    ) -> tuple[list[dict[str, Any]], list[Violation]]:
        """Each new violation with a resolution becomes an already-proposed change."""
        follow_ups, unresolved = [], []
        for violation in violations:
            resolution = violation.resolution
            if resolution is None:
                unresolved.append(violation)
                continue
            booking = self._active_booking(session_id, resolution.booking_id)
            plan = self._plan_for_resolution(booking, resolution)
            say, display = self._resolution_wording(violation, plan)
            follow_ups.append(
                self._create_change(session_id, plan, say_override=(say, display), parent_change_id=parent_change_id)
            )
        return follow_ups, unresolved

    def _plan_for_resolution(self, booking: _BookingRecord, resolution: Resolution) -> _Plan:
        nights = list(resolution.nights) if resolution.nights else None
        return self._make_plan(booking, resolution.action, None, nights)

    @staticmethod
    def _resolution_wording(violation: Violation, plan: _Plan) -> tuple[str, str]:
        """The rule's own sentence, unless the supplier would charge a different fee than it assumed."""
        say = violation.say
        fee_words = amount_words(plan.fee_paise)
        fee_stated = plan.fee_paise == 0 or fee_words.removesuffix("s") in say or fee_words in say
        if not fee_stated:
            opening = say.split(" Cancel ")[0]
            say = f"{opening} Cancelling carries a fee of {fee_words}. Cancel them, or keep them?"
        display = f"{say} [fee {fmt_inr(plan.fee_paise)}, refund {fmt_inr(plan.refund_paise)}]"
        return say, display

    # =====================================================================================
    # Itinerary and reconciliation
    # =====================================================================================

    @_tool
    def get_itinerary(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            self._sweep(session_id)
            records = self._load_bookings(session_id)
            active = [b for b in records if b.status == Status.BOOKED]
            violations = check_itinerary(self._itinerary_bookings(session_id))
            holds = self._conn.execute(
                "SELECT id, total_paise, expires_at, option_ids_json FROM holds WHERE session_id = ? AND status = ?",
                (session_id, Status.ACTIVE),
            ).fetchall()
            changes = self._conn.execute(
                "SELECT id, action, booking_id, say, expires_at FROM changes WHERE session_id = ? AND status = ?",
                (session_id, Status.ACTIVE),
            ).fetchall()
            committed = sum(b.amount_paise for b in active)
            left = self.ledger.spendable(session_id)

            def sentence(m: Money) -> str:
                if not active:
                    return f"You have no bookings yet and {m(left)} left to spend."
                names = ", ".join(b.option.title for b in active)
                text = f"You have {_plural(len(active), 'booking')}: {names}. That is {m(committed)} committed and {m(left)} left to spend."
                return " ".join([text, *(v.say for v in violations)])

            say, display = _both(sentence)
            lines = [ReceiptLine(b.option.title, b.amount_paise) for b in active]
            lines += [ReceiptLine("committed", committed), ReceiptLine("left to spend", left)]
            lines += self._amount_lines("itinerary rule fee", [v.say for v in violations])
            receipt = self._issue(session_id, ReceiptKind.QUOTE, lines, say, display)
            payload = {
                "bookings": [b.view() for b in active],
                "closed_bookings": [b.view() for b in records if b.status != Status.BOOKED],
                "holds": [
                    {"hold_id": h["id"], "total_paise": h["total_paise"], "expires_at": h["expires_at"], "option_ids": json.loads(h["option_ids_json"])}
                    for h in holds
                ],
                "pending_changes": [dict(c) for c in changes],
                "events": self._event_tail(session_id),
                "violations": [_violation_view(v) for v in violations],
            }
            return self._ok(payload, say, display, receipt)

    @_tool
    def reconcile(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            self._sweep(session_id)
            balances = self.ledger.balances(session_id)
            budget = self.ledger.budget(session_id)
            total = sum(balances.values())
            if total != budget:
                raise RuntimeError(f"session {session_id}: accounts sum to {total} but the budget is {budget}")
            per_booking = [self._booking_ledger_line(session_id, b) for b in self._load_bookings(session_id)]

            def sentence(m: Money) -> str:
                return self._closing_statement(m, balances, budget)

            say, display = _both(sentence)
            lines = [ReceiptLine(account.replace("_", " "), amount) for account, amount in balances.items()]
            lines += [ReceiptLine("sum of accounts", total), ReceiptLine("budget", budget)]
            for entry in per_booking:
                for label in ("committed_paise", "fees_paise", "refund_pending_paise", "refunded_paise"):
                    if entry[label]:
                        lines.append(ReceiptLine(f"{entry['title']}: {label.removesuffix('_paise')}", entry[label]))
            receipt = self._issue(session_id, ReceiptKind.RECONCILE, lines, say, display)
            payload = {
                "balances": balances,
                "sum_paise": total,
                "budget_paise": budget,
                "reconciled": total == budget,
                "bookings": per_booking,
            }
            return self._ok(payload, say, display, receipt)

    @staticmethod
    def _closing_statement(m: Money, balances: dict[str, int], budget: int) -> str:
        if budget == 0:
            return "No budget is set yet, so there is nothing to reconcile."
        parts = []
        for account, phrase in (
            (Account.COMMITTED, "committed"),
            (Account.FEES, "in fees"),
            (Account.REFUND_PENDING, "on its way back"),
            (Account.REFUNDED, "refunded"),
            (Account.HELD, "on hold"),
        ):
            if balances[account]:
                parts.append(f"{m(balances[account])} {phrase}")
        parts.append(f"{m(balances[Account.AVAILABLE])} unspent")
        text = f"{', '.join(parts)}. That's your {m(budget)}."
        return text[0].upper() + text[1:]

    def _booking_ledger_line(self, session_id: str, booking: _BookingRecord) -> dict[str, Any]:
        def balance(account: str) -> int:
            return self.ledger.booking_balance(session_id, account, booking.id)

        return {
            "booking_id": booking.id,
            "title": booking.option.title,
            "status": booking.status,
            "committed_paise": balance(Account.COMMITTED),
            "fees_paise": balance(Account.FEES),
            "refund_pending_paise": balance(Account.REFUND_PENDING),
            "refunded_paise": balance(Account.REFUNDED),
        }

    # =====================================================================================
    # Supplier-side events (not agent tools: called by the supplier webhook or the fault harness)
    # =====================================================================================

    def confirm_refund(self, session_id: str, booking_id: str, amount_paise: int) -> int:
        """The supplier confirmed it paid back `amount_paise` for `booking_id`. Returns the amount.

        The books move only when that is exactly what is pending: a supplier that pays a different
        figure is a discrepancy to look at, not something to round away.
        """
        require_paise(amount_paise, "amount_paise", allow_zero=True)
        with self._lock, transaction(self._conn):
            pending = self.ledger.booking_balance(session_id, Account.REFUND_PENDING, booking_id)
            if amount_paise != pending:
                raise ValueError(
                    f"the supplier confirmed {amount_paise} paise for {booking_id} but {pending} paise are pending"
                )
            if pending:
                self.ledger.confirm_refund(session_id, booking_id, pending)
                self._log_event(session_id, EventKind.REFUND_CONFIRMED, booking_id, amount_paise=pending)
            return pending

    def supplier_ref_for(self, session_id: str, booking_id: str) -> str:
        """The supplier's own reference for a booking: what a refund webhook names."""
        with self._lock:
            row = self._conn.execute(
                "SELECT supplier_ref FROM bookings WHERE id = ? AND session_id = ?", (booking_id, session_id)
            ).fetchone()
        if row is None:
            raise ValueError(f"no booking {booking_id!r} in this session")
        return row["supplier_ref"]

    @_tool
    def record_supplier_cancellation(self, session_id: str, booking_id: str, refund_paise: int) -> dict[str, Any]:
        """The airline or hotel cancelled `booking_id` and refunds `refund_paise` with no fee.

        Returns the new rule violations as already-proposed follow-up changes, like apply_change does.
        """
        with self._lock:
            booking = self._active_booking(session_id, booking_id)
            if refund_paise != booking.amount_paise:
                raise ValueError(f"supplier refund {refund_paise} differs from the {booking.amount_paise} committed")
            now = self.clock.now_iso()
            with transaction(self._conn):
                before = check_itinerary(self._itinerary_bookings(session_id))
                self.ledger.cancel(session_id, booking_id, booking.amount_paise, 0)
                self._conn.execute(
                    "UPDATE bookings SET status = ?, amount_paise = 0, updated_at = ? WHERE id = ?",
                    (Status.SUPPLIER_CANCELLED, now, booking_id),
                )
                self._log_event(session_id, EventKind.SUPPLIER_CANCELLED, booking_id, refund_paise=refund_paise)
                after = check_itinerary(self._itinerary_bookings(session_id))
                follow_ups, unresolved = self._follow_ups(session_id, new_violations(before, after), booking_id)

                def sentence(m: Money) -> str:
                    return f"{booking.option.title} was cancelled by the supplier. {_capitalise(m(refund_paise))} is on its way back to you."

                say, display = _both(sentence)
                say = " ".join([say, *(f["say"] for f in follow_ups), *(v.say for v in unresolved)])
                receipt = self._issue(
                    session_id, ReceiptKind.CHANGE, [ReceiptLine(booking.option.title, refund_paise)], say, display
                )
                payload = {
                    "booking_id": booking_id,
                    "refund_paise": refund_paise,
                    "follow_ups": follow_ups,
                    "unresolved_violations": [_violation_view(v) for v in unresolved],
                }
                return self._ok(payload, say, display, receipt)

    # =====================================================================================
    # Confirmation
    # =====================================================================================

    def confirmation_question(
        self, session_id: str, kind: str, subject_id: str, token: str, confirmation_text: str
    ) -> str | None:
        """The server-written yes/no question to ask the traveller, or None if asking would not help.

        Asked only when the subject is valid and open but the traveller has said nothing since it
        was created; every other refusal is final and is reported by commit/apply_change.
        """
        if self.settings.allow_unverified_confirmation:
            return None
        with self._lock:
            try:
                if kind == SubjectKind.HOLD:
                    row = self._load_hold(session_id, subject_id)
                    subject = self._hold_subject(row)
                    question = self._hold_question(row)
                else:
                    row = self._load_change(session_id, subject_id)
                    subject = self._change_subject(row)
                    question = f"{row['say']}"
            except ToolFailure:
                return None
            result = is_valid_confirmation(
                subject=subject,
                token=token,
                confirmation_text=confirmation_text,
                utterances=self.sessions.utterances(session_id),
                now=self.clock.now_iso(),
            )
            return question if result.traveller_has_not_spoken else None

    def _hold_question(self, row: sqlite3.Row) -> str:
        options = [Option.from_dict(entry) for entry in json.loads(row["quote_json"])]
        items = ", ".join(option.title for option in options)
        return f"Book {items} for {fmt_inr(row['total_paise'])} ({amount_words(row['total_paise'])})?"

    def _judge(
        self, session_id: str, subject: ConfirmationSubject, token: str, confirmation_text: str
    ) -> tuple[ConfirmationResult, str]:
        utterances = self.sessions.utterances(session_id)
        result = is_valid_confirmation(
            subject=subject, token=token, confirmation_text=confirmation_text,
            utterances=utterances, now=self.clock.now_iso(),
        )  # fmt: skip
        if result.traveller_has_not_spoken and self.settings.allow_unverified_confirmation:
            # Why: for clients with neither voice shell nor elicitation; the receipt says it was unverified.
            claimed = Utterance(confirmation_text, UNVERIFIED_SOURCE, self.clock.now_iso())
            retry = is_valid_confirmation(
                subject=subject, token=token, confirmation_text=confirmation_text,
                utterances=[claimed], now=self.clock.now_iso(),
            )  # fmt: skip
            if retry.valid:
                return retry, Confirmation.UNVERIFIED
        return result, Confirmation.VERIFIED

    def _require_confirmed(
        self, session_id: str, subject: ConfirmationSubject, subject_id: str, token: str, confirmation_text: str
    ) -> str:
        """Refuse unless the traveller really said yes to exactly this action, then spend that yes."""
        result, confirmation = self._judge(session_id, subject, token, confirmation_text)
        if not result.valid:
            raise ToolFailure(result.error_code, _REFUSALS[result.reason])
        self._refuse_if_other_actions_wait(session_id, subject_id)
        if confirmation == Confirmation.VERIFIED and not self.sessions.burn_utterance(result.utterance.id, subject_id):
            raise ToolFailure(ErrorCode.CONFIRMATION_REQUIRED, _REFUSALS[ConfirmationReason.NO_UTTERANCE])
        return confirmation

    def _refuse_if_other_actions_wait(self, session_id: str, subject_id: str) -> None:
        """One yes cannot say which of several waiting actions it was for, so it confirms none of them.

        Follow-ups the server itself proposed after a change do not count: the traveller hears them
        in the server's own words.
        """
        now = self.clock.now_iso()
        others = self._conn.execute(
            "SELECT id FROM holds WHERE session_id = ?1 AND status = ?2 AND expires_at >= ?3 AND id != ?4 "
            "UNION ALL SELECT id FROM changes WHERE session_id = ?1 AND status = ?2 AND expires_at >= ?3 "
            "AND parent_change_id IS NULL AND id != ?4",
            (session_id, Status.ACTIVE, now, subject_id),
        ).fetchall()
        if others:
            raise ToolFailure(ErrorCode.CONFIRMATION_REQUIRED, _SEVERAL_WAITING_SAY)

    @staticmethod
    def _label_confirmation(display: str, confirmation: str) -> str:
        return display if confirmation == Confirmation.VERIFIED else f"{display} (confirmation: {confirmation})"

    # =====================================================================================
    # Storage helpers
    # =====================================================================================

    @staticmethod
    def _ok(payload: dict[str, Any], say: str, display: str, receipt: Receipt | None) -> dict[str, Any]:
        return {"ok": True, **payload, "say": say, "display": display, "receipt": receipt.to_dict() if receipt else None}

    def _issue(self, session_id: str, kind: str, lines: list[ReceiptLine], say: str, display: str) -> Receipt:
        return self.receipts.issue(session_id, kind, lines, self.ledger.balances(session_id), say, display)

    def _insufficient_failure(self, session_id: str, requested: int, spendable: int) -> ToolFailure:
        shortfall = requested - spendable

        def sentence(m: Money) -> str:
            return f"That comes to {m(requested)}, but you only have {m(spendable)} left, which is {m(shortfall)} short."

        say, display = _both(sentence)
        lines = [ReceiptLine("requested", requested), ReceiptLine("left to spend", spendable), ReceiptLine("shortfall", shortfall)]
        receipt = self._issue(session_id, ReceiptKind.QUOTE, lines, say, display)
        return ToolFailure(ErrorCode.INSUFFICIENT_FUNDS, say, display, receipt=receipt, shortfall_paise=shortfall)

    @staticmethod
    def _require_option_ids(option_ids: object) -> list[str]:
        if not isinstance(option_ids, list) or not option_ids:
            raise ValueError("option_ids must be a non-empty list")
        if len(option_ids) > MAX_OPTIONS_PER_HOLD:
            raise ValueError(f"at most {MAX_OPTIONS_PER_HOLD} options at a time")
        ids = [_require_text(option_id, "option id") for option_id in option_ids]
        if len(set(ids)) != len(ids):
            raise ValueError("option_ids must not repeat")
        return ids

    @staticmethod
    def _hold_ref(hold_id: str, option_id: str) -> str:
        return f"{hold_id}:{option_id}"

    def _replay(self, session_id: str, tool: str, key: str, fingerprint: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT result_json FROM idempotency WHERE session_id = ? AND tool = ? AND key = ?",
            (session_id, tool, key),
        ).fetchone()
        if row is None:
            return None
        stored = json.loads(row["result_json"])
        if stored["fingerprint"] != fingerprint:
            raise ToolFailure(
                ErrorCode.BAD_INPUT,
                "That idempotency key was already used for a different request. Use a fresh key for a new action.",
            )
        return stored["response"]

    def _remember(self, session_id: str, tool: str, key: str, fingerprint: str, response: dict[str, Any]) -> None:
        """Only successes are remembered: a refused attempt must be retryable with the same key."""
        self._conn.execute(
            "INSERT INTO idempotency (session_id, tool, key, result_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, tool, key, _json({"fingerprint": fingerprint, "response": response}), self.clock.now_iso()),
        )

    def _log_event(self, session_id: str, kind: str, booking_id: str | None, **detail: Any) -> None:
        self._conn.execute(
            "INSERT INTO events (session_id, kind, booking_id, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, kind, booking_id, _json(detail), self.clock.now_iso()),
        )

    def _event_tail(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT kind, booking_id, detail_json, created_at FROM events WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, EVENT_TAIL_LENGTH),
        ).fetchall()
        return [
            {"kind": r["kind"], "booking_id": r["booking_id"], "detail": json.loads(r["detail_json"]), "at": r["created_at"]}
            for r in reversed(rows)
        ]

    # ---- bookings ----

    def _insert_booking(
        self, session_id: str, hold_id: str | None, leg: _Leg, status: str, amount: int, now: str
    ) -> None:
        option = leg.option
        nights = list(option.nights) if option.kind == OptionKind.STAY else []
        self._conn.execute(
            "INSERT INTO bookings (id, session_id, hold_id, option_id, kind, supplier, supplier_ref, pnr, title, "
            "city, start_at, end_at, amount_paise, status, nights_json, option_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                leg.booking_id, session_id, hold_id, option.id, option.kind, option.supplier, leg.supplier_ref,
                leg.pnr, option.title, option.city, to_iso(option.start), to_iso(option.end), amount, status,
                _json(nights), _json(option.to_dict()), now, now,
            ),
        )  # fmt: skip

    @staticmethod
    def _record_from_row(row: sqlite3.Row) -> _BookingRecord:
        return _BookingRecord(
            id=row["id"],
            hold_id=row["hold_id"],
            option=Option.from_dict(json.loads(row["option_json"])),
            supplier_ref=row["supplier_ref"],
            pnr=row["pnr"],
            status=row["status"],
            amount_paise=row["amount_paise"],
            nights=tuple(json.loads(row["nights_json"] or "[]")),
        )

    def _load_bookings(self, session_id: str) -> list[_BookingRecord]:
        rows = self._conn.execute(
            "SELECT * FROM bookings WHERE session_id = ? ORDER BY start_at, id", (session_id,)
        ).fetchall()
        return [self._record_from_row(row) for row in rows]

    def _bookings_of_hold(self, session_id: str, hold_id: str) -> list[_BookingRecord]:
        rows = self._conn.execute(
            "SELECT * FROM bookings WHERE session_id = ? AND hold_id = ? AND status = ? ORDER BY start_at, id",
            (session_id, hold_id, Status.BOOKED),
        ).fetchall()
        return [self._record_from_row(row) for row in rows]

    def _active_booking(self, session_id: str, booking_id: str) -> _BookingRecord:
        row = self._conn.execute(
            "SELECT * FROM bookings WHERE id = ? AND session_id = ?", (booking_id, session_id)
        ).fetchone()
        if row is None:
            raise ToolFailure(ErrorCode.NOT_FOUND, f"I can't find a booking {booking_id}.")
        record = self._record_from_row(row)
        if record.status != Status.BOOKED:
            raise ToolFailure(ErrorCode.NOT_FOUND, f"{record.option.title} is no longer booked.")
        return record

    def _booking_view(self, session_id: str, booking_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM bookings WHERE id = ? AND session_id = ?", (booking_id, session_id)
        ).fetchone()
        return self._record_from_row(row).view()

    def _refuse_already_booked(self, session_id: str, options: list[Option]) -> None:
        booked = {b.option.id: b for b in self._load_bookings(session_id) if b.status == Status.BOOKED}
        for option in options:
            if option.id in booked:
                raise ToolFailure(
                    ErrorCode.BAD_INPUT, f"You already have {option.title} booked, so I won't book it twice."
                )

    # ---- itinerary rules ----

    def _itinerary_bookings(self, session_id: str) -> list[ItineraryBooking]:
        return [
            self._itinerary_booking(record)
            for record in self._load_bookings(session_id)
            if record.status == Status.BOOKED
        ]

    @staticmethod
    def _itinerary_booking(record: _BookingRecord) -> ItineraryBooking:
        option = record.option
        attrs = dict(option.attrs)
        if option.kind == OptionKind.STAY:
            attrs[Attr.NIGHTS] = list(record.nights)
        return ItineraryBooking(
            booking_id=record.id, kind=option.kind, title=option.title, start=option.start, end=option.end,
            city=option.city, timezone=_zone_name(option.start), attrs=attrs, policy=option.policy,
        )  # fmt: skip

    @staticmethod
    def _itinerary_for_option(option: Option, booking_id: str) -> ItineraryBooking:
        return ItineraryBooking(
            booking_id=booking_id, kind=option.kind, title=option.title, start=option.start, end=option.end,
            city=option.city, timezone=_zone_name(option.start), attrs=dict(option.attrs), policy=option.policy,
        )  # fmt: skip

    def _new_violations(
        self, session_id: str, *, removed_ids: Sequence[str] = (), added: Sequence[ItineraryBooking] = ()
    ) -> list[Violation]:
        current = self._itinerary_bookings(session_id)
        return new_violations(
            check_itinerary(current), check_itinerary(current, removed_ids=removed_ids, added=added)
        )

    @staticmethod
    def _refuse_outside_trip_activities(violations: list[Violation]) -> None:
        for violation in violations:
            if violation.rule == Rule.ACTIVITY_INSIDE_STAY and any(
                booking_id.startswith(NEW_BOOKING_PLACEHOLDER) for booking_id in violation.booking_ids
            ):
                raise ToolFailure(
                    ErrorCode.RULE_VIOLATION,
                    f"I can't reserve that activity. {violation.message} Choose a time within your trip.",
                    violations=[_violation_view(replace(violation, say=violation.message, resolution=None))],
                )

    # ---- holds and changes ----

    def _load_hold(self, session_id: str, hold_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM holds WHERE id = ? AND session_id = ?", (hold_id, session_id)).fetchone()
        if row is None:
            raise ToolFailure(ErrorCode.NOT_FOUND, f"I can't find a hold {hold_id}.")
        return row

    def _load_change(self, session_id: str, change_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM changes WHERE id = ? AND session_id = ?", (change_id, session_id)).fetchone()
        if row is None:
            raise ToolFailure(ErrorCode.NOT_FOUND, f"I can't find a change {change_id}.")
        return row

    @staticmethod
    def _hold_subject(row: sqlite3.Row) -> ConfirmationSubject:
        return ConfirmationSubject(row["token_hash"], row["status"], row["created_at"], row["expires_at"])

    @staticmethod
    def _change_subject(row: sqlite3.Row) -> ConfirmationSubject:
        return ConfirmationSubject(
            row["token_hash"], row["status"], row["created_at"], row["expires_at"], cancels=row["action"] != Action.REPLACE
        )

    def _is_past_expiry(self, row: sqlite3.Row) -> bool:
        if row["status"] == Status.EXPIRED:
            return True
        return row["status"] == Status.ACTIVE and from_iso(self.clock.now_iso()) > from_iso(row["expires_at"])

    def _refuse_if_hold_expired(self, session_id: str, row: sqlite3.Row) -> None:
        if not self._is_past_expiry(row):
            return
        with transaction(self._conn):
            self._close_hold(session_id, row, Status.EXPIRED)
        raise ToolFailure(ErrorCode.HOLD_EXPIRED, _REFUSALS[ConfirmationReason.EXPIRED])

    def _refuse_if_change_expired(self, session_id: str, row: sqlite3.Row) -> None:
        if not self._is_past_expiry(row):
            return
        with transaction(self._conn):
            self._close_change(session_id, row, Status.EXPIRED)
        raise ToolFailure(ErrorCode.HOLD_EXPIRED, _REFUSALS[ConfirmationReason.EXPIRED])

    def _close_hold(self, session_id: str, row: sqlite3.Row, status: str) -> None:
        """Hand the money back and make the token unusable. Safe to repeat."""
        for option_id in json.loads(row["option_ids_json"]):
            self.ledger.release(session_id, self._hold_ref(row["id"], option_id))
        self._conn.execute("UPDATE holds SET status = ?, used_at = ? WHERE id = ?", (status, self.clock.now_iso(), row["id"]))

    def _close_change(self, session_id: str, row: sqlite3.Row, status: str) -> None:
        if row["hold_ref"]:
            self.ledger.release(session_id, row["hold_ref"])
        self._conn.execute("UPDATE changes SET status = ?, used_at = ? WHERE id = ?", (status, self.clock.now_iso(), row["id"]))

    def _sweep_locked(self, session_id: str) -> None:
        with self._lock:
            self._sweep(session_id)

    def _sweep(self, session_id: str) -> None:
        """Free the money of every hold and proposal that ran out of time or that the traveller turned down."""
        now = self.clock.now_iso()
        with transaction(self._conn):
            for row in self._conn.execute(
                "SELECT * FROM holds WHERE session_id = ? AND status = ? AND expires_at < ?",
                (session_id, Status.ACTIVE, now),
            ).fetchall():
                self._close_hold(session_id, row, Status.EXPIRED)
            for row in self._conn.execute(
                "SELECT * FROM changes WHERE session_id = ? AND status = ? AND expires_at < ?",
                (session_id, Status.ACTIVE, now),
            ).fetchall():
                self._close_change(session_id, row, Status.EXPIRED)
            self._release_declined(session_id)

    def _release_declined(self, session_id: str) -> None:
        """If the traveller's latest unspent words refuse, everything that was waiting for a yes is let go."""
        unspent = [u for u in self.sessions.utterances(session_id) if u.used_by is None]
        if not unspent or not is_decline(unspent[-1].text):
            return
        said_at = unspent[-1].created_at
        for row in self._conn.execute(
            "SELECT * FROM holds WHERE session_id = ? AND status = ? AND created_at < ?",
            (session_id, Status.ACTIVE, said_at),
        ).fetchall():
            self._close_hold(session_id, row, Status.VOIDED)
        for row in self._conn.execute(
            "SELECT * FROM changes WHERE session_id = ? AND status = ? AND created_at < ?",
            (session_id, Status.ACTIVE, said_at),
        ).fetchall():
            self._close_change(session_id, row, Status.VOIDED)

    def _void_waiting_changes_on(self, session_id: str, booking_id: str) -> None:
        for row in self._conn.execute(
            "SELECT * FROM changes WHERE session_id = ? AND status = ? AND booking_id = ?",
            (session_id, Status.ACTIVE, booking_id),
        ).fetchall():
            self._close_change(session_id, row, Status.VOIDED)

    def _void_hold_if_already_booked(self, session_id: str, row: sqlite3.Row, options: list[Option]) -> None:
        """Another hold, or a swap, may have booked these since the quote: booking again would charge twice."""
        try:
            self._refuse_already_booked(session_id, options)
        except ToolFailure:
            with transaction(self._conn):
                self._close_hold(session_id, row, Status.VOIDED)
            raise

    def _void_change_if_already_booked(self, session_id: str, row: sqlite3.Row, plan: _Plan) -> None:
        if plan.new_option is None:
            return
        try:
            self._refuse_already_booked(session_id, [plan.new_option])
        except ToolFailure:
            with transaction(self._conn):
                self._close_change(session_id, row, Status.VOIDED)
            raise

    def _validated_budget(self, budget_inr: object) -> int:
        paise = rupees(budget_inr)
        if paise < 0:
            raise ValueError("Your trip budget must be zero rupees or more.")
        if paise > MAX_BUDGET_PAISE:
            raise ValueError(f"a budget above {fmt_inr(MAX_BUDGET_PAISE)} is not a trip budget")
        return paise

    def _refuse_unspoken_budget(self, session_id: str, budget_paise: int) -> None:
        """The budget is the root of every guarantee, so only the traveller's own words may set it.

        A client with no voice shell has nothing to check against: it may set the first budget, and
        changing it later needs ALLOW_UNVERIFIED_CONFIRMATION or a voice shell.
        """
        if self.settings.allow_unverified_confirmation:
            return
        heard = self.sessions.utterances(session_id)
        if not heard and self.ledger.budget(session_id) == 0:
            return
        spoken = [u for u in heard[-BUDGET_UTTERANCE_WINDOW:] if budget_paise // PAISE_PER_RUPEE in spoken_rupees(u.text)]
        if not spoken:
            raise ToolFailure(ErrorCode.CONFIRMATION_REQUIRED, _BUDGET_NOT_SPOKEN_SAY)

    # =====================================================================================
    # For the voice shell and projector UI
    # =====================================================================================

    def itinerary_snapshot(self, session_id: str) -> list[dict[str, Any]]:
        """The live bookings the projector lists; read-only and issues no receipt."""
        with self._lock:
            self._sweep(session_id)
            return [
                {
                    "id": b.id,
                    "title": b.option.title,
                    "kind": b.option.kind,
                    "price_paise": b.amount_paise,
                    "start": b.option.start.isoformat(),
                    "airline": b.option.attrs.get(Attr.AIRLINE),
                    "connection_summary": b.option.attrs.get("connection_summary"),
                    "airline_logo": b.option.attrs.get(Attr.AIRLINE_LOGO),
                    "flight_no": b.option.attrs.get(Attr.FLIGHT_NO),
                    "duration_min": b.option.attrs.get(Attr.DURATION_MIN),
                    "aircraft": b.option.attrs.get(Attr.AIRCRAFT),
                    "travel_class": b.option.attrs.get(Attr.TRAVEL_CLASS),
                    "origin": b.option.attrs.get(Attr.ORIGIN),
                    "destination": b.option.attrs.get(Attr.DESTINATION),
                    "origin_city": b.option.attrs.get(Attr.ORIGIN_CITY),
                    "destination_city": b.option.attrs.get(Attr.DESTINATION_CITY),
                    "arrives": f"{say_date(b.option.end.date())}, {b.option.end:%H:%M}"
                    if b.option.kind == OptionKind.FLIGHT else None,
                    "when": f"{say_date(b.option.start.date())}, {b.option.start.strftime('%H:%M')}"
                    if b.option.kind != OptionKind.STAY
                    else f"{say_date(b.option.start.date())} to {say_date(b.option.end.date())}",
                    "reference": b.pnr or b.id,
                    "reference_label": "Airline PNR" if b.pnr and b.option.kind == OptionKind.FLIGHT else "Booking reference",
                    "notice": "Test booking only. Not valid for travel.",
                }
                for b in self._load_bookings(session_id)
                if b.status == Status.BOOKED
            ]
