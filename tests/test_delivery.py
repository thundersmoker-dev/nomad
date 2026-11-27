from nomad_mcp.voice.delivery import GmailSender, ItineraryDelivery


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
    assert "I'll email" in await delivery.respond("The itinerary looks good.", snapshot)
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
