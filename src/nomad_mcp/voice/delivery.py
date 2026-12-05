"""Send a confirmed itinerary to the address entered before the voice session."""

from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import ssl
from base64 import b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from email.message import EmailMessage
from email.utils import make_msgid
from html import escape
from itertools import groupby
from pathlib import Path
from typing import Any, Protocol

import httpx

from nomad_mcp.money import fmt_inr
from nomad_mcp.sessions import normalise

logger = logging.getLogger(__name__)

EMAIL_PATTERN = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
APPROVAL_PHRASES = {
    "the itinerary looks good", "im happy with the itinerary", "i am happy with the itinerary",
    "im happy with this itinerary", "everything looks good", "looks good to me",
}
SEND_PHRASES = {"send my itinerary", "please send my itinerary", "send it"}
EMAIL_CONFIRMATIONS = {"yes", "yes yes", "yes please", "yeah", "yep", "haan"}
EXPLICIT_EMAIL_CONFIRMATION = re.compile(r"^yes\s+(?:(?:please\s+)?(?:send|email)\s+)")
EMAIL_REQUEST = re.compile(
    r"\b(?:send|email)\s+(?:me\s+)?(?:(?:a|an|the|my|this)\s+)?(?:mail|email|itinerary)"
    r"(?:\s+(?:by|on|through|via)\s+email|\s+to\s+(?:me|(?:my|the)\s+email))?"
    r"(?:\s+please)?$|\bemail me(?: please)?$"
)
EMAIL_DECLINE = re.compile(r"\b(?:no|dont|not|never|later|yet|wait|stop)\b")
STATUS_PHRASE = re.compile(
    r"\b(?:is|was|did|has|have)\b.*\b(?:email|itinerary)\b.*\b(?:sent|send|emailed|delivered)\b"
    r"|\b(?:did|have)\b.*\b(?:send|email)\b.*\b(?:email|itinerary|it)\b"
    r"|\b(?:email|itinerary)\b.*\b(?:sent|delivered)\b",
    re.IGNORECASE,
)
PROMPT = "Itinerary approved. To email the itinerary and booking confirmations to the address entered for this session, say “send my itinerary.”"

BOOKING_LABELS = {"flight": "Flight", "stay": "Stay", "activity": "Activity"}
FLIGHT_ART = Path(__file__).with_name("static") / "email-flight.png"


def _booking_card(item: dict[str, Any]) -> str:
    kind = BOOKING_LABELS.get(item.get("kind"), "Booking")
    title, when, reference, notice = (escape(str(item[key])) for key in ("title", "when", "reference", "notice"))
    price = item.get("price_paise")
    fare = f'<p style="margin:5px 0 0;color:#423755;font-size:15px;">Booked amount · {fmt_inr(price)}</p>' if price is not None else ""
    arrives = item.get("arrives")
    timing = (
        f'<strong>Departs</strong> {when}<br><strong>Arrives</strong> {escape(arrives)}'
        if arrives else when
    )
    if arrives and item.get("origin") and item.get("destination"):
        origin, destination = (escape(item[key]) for key in ("origin", "destination"))
        origin_city = escape(item.get("origin_city") or "")
        destination_city = escape(item.get("destination_city") or "")
        timing = f"""
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
               style="margin:12px 0;border-top:1px solid #e5def3;border-bottom:1px solid #e5def3;">
          <tr>
            <td width="46%" valign="top" style="padding:12px 4px 12px 0;">
              <strong style="font-size:12px;color:#635f77;">Departs</strong><br>
              <strong style="font-size:22px;color:#39216f;">{origin}</strong><br>
              <span style="font-size:13px;color:#423755;">{origin_city}<br>{when}</span>
            </td>
            <td width="8%" align="center" aria-hidden="true" style="color:#7651e7;">&rarr;</td>
            <td width="46%" valign="top" align="right" style="padding:12px 0 12px 4px;">
              <strong style="font-size:12px;color:#635f77;">Arrives</strong><br>
              <strong style="font-size:22px;color:#39216f;">{destination}</strong><br>
              <span style="font-size:13px;color:#423755;">{destination_city}<br>{escape(arrives)}</span>
            </td>
          </tr>
        </table>"""
    else:
        timing = f'<p style="margin:0;color:#423755;font-size:15px;">{timing}</p>'
    reference_label = escape(item.get("reference_label") or "Booking reference")
    return f"""
    <tr><td style="padding:0 0 14px;">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
             style="border:1px solid #e5def3;border-radius:16px;background:#fff;">
        <tr><td style="padding:19px 20px;">
          <p style="margin:0 0 7px;font-size:12px;letter-spacing:1px;text-transform:uppercase;color:#633daf;font-weight:bold;">{kind}</p>
          <h2 style="margin:0 0 5px;color:#221b38;font-size:20px;line-height:1.3;">{title}</h2>
          {timing}
          {fare}
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:14px;">
            <tr><td style="padding:10px 12px;background:#f1ebfd;border-radius:9px;color:#39216f;">
              <span style="font-size:12px;">{reference_label}</span><br>
              <strong style="font-family:Consolas,monospace;font-size:17px;overflow-wrap:anywhere;">{reference}</strong>
            </td></tr>
          </table>
          <p style="margin:11px 0 0;color:#635674;font-size:12px;">{notice}</p>
        </td></tr>
      </table>
    </td></tr>"""


def _itinerary_html(
    title: str, intro: str, bookings: list[dict[str, Any]], *, artwork: str = "", show_schedule: bool = True,
) -> str:
    def day(item: dict[str, Any]) -> str:
        return (item.get("start") or "")[:10]

    cards = []
    for day_key, items in groupby(bookings, key=day):
        if show_schedule and day_key:
            current = date.fromisoformat(day_key)
            label = f"{current:%A}, {current.day} {current:%B %Y}"
            cards.append(f'<tr><td style="padding:6px 3px 8px;color:#5436be;font-size:14px;font-weight:bold;">{label}</td></tr>')
        cards.extend(_booking_card(booking) for booking in items)
    first_flight = next((booking for booking in bookings if booking.get("origin") and booking.get("destination")), None)
    route = ""
    if show_schedule and first_flight:
        origin, destination = (escape(first_flight[key]) for key in ("origin", "destination"))
        route = f"""
          <p style="margin:18px 0 0;color:#635f77;font-size:12px;font-weight:bold;">First flight</p>
          <p style="margin:0;color:#39216f;font-size:23px;font-weight:bold;letter-spacing:1px;">{origin} &rarr; {destination}</p>"""
    illustration = ""
    if artwork:
        illustration = f'<td width="120" align="center" valign="middle"><img src="{escape(artwork, quote=True)}" alt="" width="120" height="80" style="display:block;width:120px;height:80px;border:0;"></td>'
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title></head>
<body style="margin:0;background:#f8f8fc;font:16px/1.5 Arial,sans-serif;color:#222039;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#f8f8fc">
    <tr><td align="center" style="padding:22px 12px;">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;text-align:left;">
        <tr><td bgcolor="#eee7ff" style="padding:24px 22px;border:1px solid #e7e5f0;border-radius:18px;color:#222039;">
          <p style="margin:0 0 14px;font-size:23px;font-weight:bold;letter-spacing:-1px;">
            <span aria-hidden="true" style="display:inline-block;background:#e0d4ff;border-radius:9px;color:#5436be;font-size:17px;padding:1px 7px;margin-right:6px;">&#10022;</span>nomad<span style="color:#7651e7;">.</span>
          </p>
          <p style="margin:0 0 7px;font-size:12px;font-weight:bold;color:#14624b;">Booking confirmed</p>
          <h1 style="margin:0;font-size:29px;line-height:1.2;letter-spacing:-1px;">{title}</h1>
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>
            <td valign="middle">{route}
              <p style="margin:10px 0 0;color:#635f77;font-size:15px;">{intro}</p>
            </td>{illustration}
          </tr></table>
        </td></tr>
        <tr><td height="16" aria-hidden="true"></td></tr>
        {"".join(cards)}
        <tr><td style="padding:4px 4px 0;color:#635674;font-size:13px;">Priya · Nomad travel concierge</td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""


EMAIL_SUBJECT = "Your Nomad itinerary and booking confirmations"
EMAIL_HEADING = "Your Nomad itinerary"


def _plain_itinerary(itinerary: list[dict[str, Any]]) -> str:
    rows = [
        f"{item['title']} · {item['when']} · Reference {item['reference']} · {item['notice']}"
        for item in itinerary
    ]
    return EMAIL_HEADING + "\n\n" + "\n".join(rows)


def _confirmation(booking: dict[str, Any]) -> str:
    return _itinerary_html("Booking confirmation", "Keep this copy with your trip details.", [booking], show_schedule=False)


class ItinerarySender(Protocol):
    def send(self, recipient: str, itinerary: list[dict[str, Any]]) -> None: ...


@dataclass(frozen=True)
class BrevoSender:
    api_key: str = field(repr=False)
    sender_email: str = field(repr=False)

    def send(self, recipient: str, itinerary: list[dict[str, Any]]) -> None:
        itinerary = sorted(itinerary, key=lambda item: item.get("start") or "")
        response = httpx.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": self.api_key},
            json={
                "sender": {"name": "Nomad", "email": self.sender_email},
                "to": [{"email": recipient}],
                "subject": EMAIL_SUBJECT,
                "textContent": _plain_itinerary(itinerary),
                "htmlContent": _itinerary_html(EMAIL_HEADING, "Your bookings, in trip order.", itinerary),
                "attachment": [
                    {
                        "name": f"nomad-confirmation-{index}.html",
                        "content": b64encode(_confirmation(booking).encode()).decode("ascii"),
                    }
                    for index, booking in enumerate(itinerary, 1)
                ],
            },
            timeout=15,
        )
        response.raise_for_status()
        if not response.json().get("messageId"):
            raise ValueError("Brevo did not return a message ID")


@dataclass(frozen=True)
class GmailSender:
    user: str = field(repr=False)
    password: str = field(repr=False)

    def send(self, recipient: str, itinerary: list[dict[str, Any]]) -> None:
        itinerary = sorted(itinerary, key=lambda item: item.get("start") or "")
        message = EmailMessage()
        message["From"] = self.user
        message["To"] = recipient
        message["Subject"] = EMAIL_SUBJECT
        message.set_content(_plain_itinerary(itinerary))
        image_id = make_msgid(domain="nomad.local") if FLIGHT_ART.is_file() and any(
            item.get("kind") == "flight" for item in itinerary
        ) else None
        message.add_alternative(_itinerary_html(
            EMAIL_HEADING, "Your bookings, in trip order.", itinerary, artwork=f"cid:{image_id[1:-1]}" if image_id else "",
        ), subtype="html")
        if image_id:
            html_part = message.get_body(("html",))
            html_part.add_related(FLIGHT_ART.read_bytes(), maintype="image", subtype="png", cid=image_id)
        for index, booking in enumerate(itinerary, 1):
            ticket = _confirmation(booking)
            message.add_attachment(ticket, subtype="html", filename=f"nomad-confirmation-{index}.html")
        smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15, context=ssl.create_default_context())
        try:
            smtp.login(self.user, self.password)
            smtp.send_message(message)
        finally:
            smtp.close()


def configured_email_sender(settings: Any) -> ItinerarySender | None:
    key = getattr(settings, "brevo_api_key", None)
    address = getattr(settings, "brevo_sender_email", None)
    if key and address:
        return BrevoSender(key, address)
    user = getattr(settings, "gmail_user", None)
    password = getattr(settings, "gmail_app_password", None)
    if user and password:
        return GmailSender(user, password.replace(" ", ""))
    return None


@dataclass
class ItineraryDelivery:
    recipient: str
    sender: ItinerarySender | None
    approved: list[dict[str, Any]] | None = None
    sent: list[dict[str, Any]] | None = None
    requested: list[dict[str, Any]] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def intent(self, transcript: str) -> str | None:
        phrase = normalise(transcript)
        if STATUS_PHRASE.search(phrase):
            return "status"
        if EMAIL_DECLINE.search(phrase):
            if (self.requested is not None or self.approved is not None) and (
                phrase in {"no", "no thanks", "no not now", "not now", "later", "wait", "stop"}
                or EMAIL_REQUEST.search(phrase)
                or phrase.endswith("send it")
            ):
                return "decline"
            return None
        request = phrase in SEND_PHRASES or EMAIL_REQUEST.search(phrase)
        explicit_yes = EXPLICIT_EMAIL_CONFIRMATION.match(phrase)
        if self.requested is not None and (
            phrase in EMAIL_CONFIRMATIONS or (explicit_yes and (request or phrase.endswith(" it")))
        ):
            return "confirm"
        if request or (explicit_yes and phrase.endswith(" it")):
            return "send"
        if phrase in APPROVAL_PHRASES:
            return "approve"
        return None

    async def respond(self, transcript: str, snapshot: Callable[[], list[dict[str, Any]]]) -> str | None:
        async with self.lock:
            intent = self.intent(transcript)
            if intent == "status":
                itinerary = snapshot()
                if itinerary and self.sent == itinerary:
                    return "Email sent successfully to the address entered for this session."
                if itinerary and self.requested == itinerary:
                    return "Email not sent yet. Please say “yes, send my itinerary” to confirm."
                return "Email not sent. Review the itinerary first, then say “send my itinerary” when you want it sent."
            pending, self.requested = self.requested, None
            if intent == "decline":
                self.approved = None
                return "Okay, I won't email the itinerary."
            if intent is None:
                return None
            itinerary = snapshot()
            if not itinerary:
                return "There are no confirmed bookings to email yet."
            if self.sent == itinerary:
                return "I've already emailed this itinerary to the address you entered."
            if self.sender is None:
                return "Your itinerary is confirmed here. Email delivery is currently unavailable."
            if intent == "approve":
                self.approved = itinerary
                return PROMPT
            if intent == "confirm" and pending == itinerary:
                self.approved = itinerary
            if self.approved != itinerary:
                self.approved = None
                self.requested = itinerary
                return "Please review the current itinerary. Does it look good, and should I email it now? Say yes to send it."
            self.approved = None
            try:
                await asyncio.to_thread(self.sender.send, self.recipient, itinerary)
            except (OSError, smtplib.SMTPException, httpx.HTTPError, ValueError) as error:
                logger.warning("Itinerary delivery failed (%s)", type(error).__name__)
                return "I couldn't confirm email delivery. Your bookings are still here in your itinerary."
            self.sent = itinerary
            return "I've emailed your itinerary and booking confirmations to the address you entered."
