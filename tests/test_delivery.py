from base64 import b64decode

import httpx

from nomad_mcp.voice.delivery import BrevoSender, GmailSender, ItineraryDelivery


def test_brevo_sends_html_and_confirmation_attachments(monkeypatch):
    requests = []

    def post(url, *, headers, json, timeout):
        requests.append((url, headers, json))
        return httpx.Response(201, json={"messageId": "queued"}, request=httpx.Request("POST", url))

    monkeypatch.setattr("nomad_mcp.voice.delivery.httpx.post", post)
    BrevoSender("example-key", "sender@example.com").send("traveller@example.com", [{
        "title": "IndiGo", "when": "Saturday", "reference": "DEMO123", "notice": "Test booking only.",
    }])

    [(url, headers, payload)] = requests
    assert url == "https://api.brevo.com/v3/smtp/email"
    assert headers == {"api-key": "example-key"}
    assert payload["sender"]["email"] == "sender@example.com"
    assert payload["to"] == [{"email": "traveller@example.com"}]
    assert "DEMO123" in payload["textContent"] and "DEMO123" in payload["htmlContent"]
    [attachment] = payload["attachment"]
    assert attachment["name"] == "nomad-confirmation-1.html"
    assert b"Test booking only." in b64decode(attachment["content"])


async def test_delivery_requires_approval_of_current_bookings_and_sends_confirmations(monkeypatch):
    sent = []

    class SMTP:
        def __init__(self, host, port, **kwargs):
            assert (host, port) == ("smtp.gmail.com", 465)

        def login(self, user, password):
            assert (user, password) == ("sender@example.com", "app-password")

        def send_message(self, message):
            sent.append(message)

        def close(self):
            pass

    monkeypatch.setattr("nomad_mcp.voice.delivery.smtplib.SMTP_SSL", SMTP)
    delivery = ItineraryDelivery("traveller@example.com", GmailSender("sender@example.com", "app-password"))
    original = {"title": "IndiGo Friday", "when": "Friday", "reference": "ABC123", "notice": "Test booking only."}
    replacement = {
        **original, "title": "IndiGo Saturday", "when": "Saturday", "reference": "DEF456",
        "kind": "flight", "start": "2026-12-05T07:10:00+05:30", "origin": "BLR", "destination": "GOI",
        "arrives": "Saturday, 08:30",
    }
    itinerary = [original]

    def snapshot():
        return list(itinerary)

    assert "review" in await delivery.respond("Send my itinerary", snapshot)
    assert "Itinerary approved" in await delivery.respond("The itinerary looks good.", snapshot)
    itinerary[:] = [replacement]
    assert "review" in await delivery.respond("Send my itinerary", snapshot)
    assert not sent
    await delivery.respond("I'm happy with the itinerary.", snapshot)
    assert "I've emailed" in await delivery.respond("Send my itinerary.", snapshot)
    assert "already" in await delivery.respond("Send my itinerary.", snapshot)

    [message] = sent
    assert message["To"] == "traveller@example.com"
    assert "DEF456" in message.get_body(("plain",)).get_content()
    display = message.get_body(("html",)).get_content()
    assert "IndiGo Saturday" in display and "Saturday, 5 December 2026" in display
    assert "BLR &rarr; GOI" in display and ">Arrives</strong>" in display
    [image] = [part for part in message.walk() if part.get_content_type() == "image/png"]
    assert f"cid:{image['Content-ID'][1:-1]}" in display
    [attachment] = message.iter_attachments()
    assert attachment.get_filename() == "nomad-confirmation-1.html"
    assert "Test booking only" in attachment.get_content()


async def test_conversational_email_request_status_and_confirmation():
    sent = []

    class Sender:
        def send(self, recipient, itinerary):
            sent.append((recipient, itinerary))

    delivery = ItineraryDelivery("traveller@example.com", Sender())
    itinerary = [{"reference": "ORIGINAL"}]

    def snapshot():
        return list(itinerary)

    assert await delivery.respond("Yes, yes.", snapshot) is None
    assert "review" in await delivery.respond("Can you send me a email?", snapshot)
    assert "not sent yet" in await delivery.respond("Is the email sent?", snapshot)
    assert not sent
    assert "won't email" in await delivery.respond("No, not now.", snapshot)
    assert await delivery.respond("Yes, yes.", snapshot) is None
    assert "review" in await delivery.respond("Please send me the email.", snapshot)
    itinerary[:] = [{"reference": "REPLACEMENT"}]
    assert "review" in await delivery.respond("Yes, send it.", snapshot)
    assert not sent
    assert "not sent yet" in await delivery.respond("Is the email sent?", snapshot)
    assert "I've emailed" in await delivery.respond("Yes, send it.", snapshot)
    assert "sent successfully" in await delivery.respond("Is the email sent?", snapshot)
    assert "already emailed" in await delivery.respond("Please send me the email.", snapshot)
    assert sent == [("traveller@example.com", itinerary)]


async def test_through_email_requests_prompt_once_per_turn_without_confirming():
    sent = []

    class Sender:
        def send(self, recipient, itinerary):
            sent.append((recipient, itinerary))

    delivery = ItineraryDelivery("traveller@example.com", Sender())
    itinerary = [{"reference": "BLR-UDR"}]

    def snapshot():
        return itinerary

    assert await delivery.respond("No, it's okay. Look good.", snapshot) is None
    for words in (
        "Uh, can you send me the itinerary through email?",
        "Can you send me the itinerary through email, please?",
        "Please send me my itinerary via email.",
    ):
        assert "Say yes" in await delivery.respond(words, snapshot)
        assert not sent
    assert "not sent yet" in await delivery.respond("Is the email sent?", snapshot)
    assert "I've emailed" in await delivery.respond("Yes, please send me the itinerary through email.", snapshot)
    assert sent == [("traveller@example.com", itinerary)]
