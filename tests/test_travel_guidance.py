import httpx

from nomad_mcp import travel_guidance as guidance


def test_guidance_uses_airport_coordinates_and_arrival_month(monkeypatch):
    def get(url, *, params, timeout):
        assert params["latitude"] != 0 and params["longitude"] != 0
        return httpx.Response(200, request=httpx.Request("GET", url), json={"daily": {
            "time": ["2024-01-01", "2024-07-01"],
            "temperature_2m_min": [20, 5], "temperature_2m_max": [30, 13],
            "precipitation_sum": [0, 3],
        }})

    guidance.seasonal_weather.cache_clear()
    monkeypatch.setattr(guidance.httpx, "get", get)
    try:
        result = guidance.travel_guidance("CPT", "2027-07-01", "IN", ["DOH"])
        assert result["weather"]["temperature_2m_min"] == 5
        assert result["visa"]["destination_country"] == "ZA"
        assert result["visa"]["transit"] == [{"airport": "DOH", "country": "QA"}]
        assert result["visa"]["status"] == "verification_required"
    finally:
        guidance.seasonal_weather.cache_clear()
