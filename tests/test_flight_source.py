from unittest.mock import Mock

from booking_harness import FRIDAY, make_world


def test_selected_source_is_used_for_search_hold_and_commit_without_changing_other_sessions(monkeypatch):
    world = make_world(SERPAPI_KEY="test-key", FLIGHTS_SOURCE="simulated")
    service = world.service
    alternate = Mock(wraps=world.supplier)
    factory = Mock(return_value=alternate)
    monkeypatch.setattr("nomad_mcp.booking.get_supplier", factory)
    selected = service.sessions.create_session("serpapi").session_id
    service.update_profile(selected, budget_inr=50_000)

    route = ("Bangalore", "Goa", FRIDAY.isoformat())
    service.search_flights(world.session_id, *route)
    alternate.search.assert_not_called()
    quote = service.search_flights(selected, *route)
    alternate.search.assert_called_once()
    option_id = quote["results"][0]["options"][0]["option_id"]
    hold = service.hold(selected, [option_id], "hold-demo")
    service.sessions.record_utterance(selected, "Yes", "voice_shell")
    result = service.commit(selected, hold["hold_id"], hold["token"], "Yes", "commit-demo")

    assert result["ok"], result
    assert factory.call_args.args[0].flights_source == "serpapi"
    alternate.reprice.assert_called_once_with(option_id)
    assert alternate.book.call_args.args[1] == selected
