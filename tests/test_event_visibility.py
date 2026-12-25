"""A private club's championships are as private as its club page.

They used to be listed for everyone (and were the default leaderboard), so
drivers who could never enter ran the stages in Time Trial and wondered where
their result went.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from tests.test_club_roles import _client, _club, _load, _user


def _event(server, event_id, name, club_id=None):
    now = datetime.now()
    server.save_event({
        "id": event_id, "name": name, "type": "monthly", "club_id": club_id,
        "location": "Poland", "car_class": "NR4/R4", "surface": "Gravel",
        "conditions": "Daytime / Clear / Dry",
        "stages": [{"name": "Lejno", "track_id": 623, "distance_km": 6.82,
                    "conditions": "Daytime / Clear / Dry"}],
        # Ends soonest, so it sorts first wherever it is visible.
        "start_time": (now - timedelta(days=1)).isoformat(),
        "end_time": (now + timedelta(minutes=5)).isoformat(),
        "active": True, "featured": False,
    })


def _setup(server):
    _club(server, "visprivate", "visown", members=["vismem"], visibility="private")
    _club(server, "vispublic", "pubown", visibility="public")
    _user(server, "visout")
    _event(server, "evt-vispriv", "Hidden Cup", "visprivate")
    _event(server, "evt-vispub", "Public Cup", "vispublic")
    _event(server, "evt-visoff", "Official Cup")
    server.save_results("evt-vispriv", {"event_id": "evt-vispriv", "entries": [{
        "username": "vismem", "car": "", "vehicle_id": 531, "total_time_ms": 200000,
        "stages": [{"time_ms": 200000, "penalties_ms": 0,
                    "submitted_at": datetime.now().isoformat()}],
    }]})


LISTINGS = ("/", "/events?type=monthly", "/leaderboards?tab=events&event=evt-visoff",
            "/profile/vismem")
PAGES = ("/events/evt-vispriv", "/events/evt-vispriv/rally/0")


def test_private_club_events_are_hidden_from_non_members() -> None:
    server = _load()
    _setup(server)
    for client in (server.app.test_client(), _client(server, "visout")):
        for url in LISTINGS:
            resp = client.get(url)
            assert resp.status_code == 200, url
            assert "Hidden Cup" not in resp.text, url
        for url in PAGES:
            assert client.get(url).status_code == 404, url
        # Asking for it by id must not name it or show its standings either.
        text = client.get("/leaderboards?tab=events&event=evt-vispriv").text
        assert "Hidden Cup" not in text and "vismem" not in text
        assert "evt-vispriv" not in client.get("/leaderboards").headers["Location"]
    assert "Hidden Cup" not in _client(server, "visout").get("/dashboard").text


def test_members_still_see_their_private_club_events() -> None:
    server = _load()
    _setup(server)
    client = _client(server, "vismem")
    for url in (*LISTINGS, *PAGES, "/dashboard"):
        resp = client.get(url)
        assert resp.status_code == 200, url
        assert "Hidden Cup" in resp.text, url


def test_public_and_official_events_stay_open() -> None:
    server = _load()
    _setup(server)
    client = server.app.test_client()
    text = client.get("/events?type=monthly").text
    assert "Public Cup" in text and "Official Cup" in text
    for eid in ("evt-vispub", "evt-visoff"):
        assert client.get(f"/events/{eid}").status_code == 200
        assert client.get(f"/events/{eid}/rally/0").status_code == 200


def test_profile_totals_still_count_private_events() -> None:
    server = _load()
    _setup(server)
    text = server.app.test_client().get("/profile/vismem").text
    assert 'data-count="1"' in text


def test_event_pages_say_how_to_enter() -> None:
    server = _load()
    _setup(server)
    client = server.app.test_client()
    for suffix in ("", "/rally/0"):
        official = client.get(f"/events/evt-visoff{suffix}").text
        assert "Start it from the Events page in the game" in official
        club = client.get(f"/events/evt-vispub{suffix}").text
        assert "then start this championship from Clubs in the game" in club
        assert "Time Trial don't count" in official and "Time Trial don't count" in club
