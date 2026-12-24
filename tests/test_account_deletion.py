"""Deleting an account erases the user everywhere and leaves clubs usable."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_club_roles import _client, _club, _load, _user


@pytest.fixture
def server(tmp_path, monkeypatch):
    mod = _load()
    for name in ("USERS", "CLUBS", "EVENTS", "RESULTS", "TIME_TRIALS", "CHAMP_DRAFTS"):
        directory = tmp_path / name.lower()
        directory.mkdir()
        monkeypatch.setattr(mod, f"{name}_DIR", str(directory))
    return mod


def _delete(client, password="pw"):
    return client.post("/account/delete", data={"password": password})


def _event(server, event_id, club_id, *usernames):
    server.save_event({"id": event_id, "name": event_id, "type": "club", "club_id": club_id,
                       "stages": [{"name": "S1"}]})
    server.save_results(event_id, {
        "event_id": event_id,
        "entries": [{"username": u, "stages": [], "total_time_ms": 1} for u in usernames],
        "in_progress": {u: {"0": {}} for u in usernames},
    })


def test_no_trace_of_the_user_is_left(server, tmp_path) -> None:
    _user(server, "leaver")
    _club(server, "theirs", "boss", members=["leaver", "pal"], admins=["leaver"],
          pending_requests=[{"username": "leaver"}],
          invites=[{"username": "newbie", "invited_by": "leaver"}],
          invite_links=[{"token": "t", "created_by": "leaver"}],
          cooldowns={"leaver": "2026-01-01T00:00:00"})
    _club(server, "handover", "leaver", members=["heir", "pal"], admins=["heir"])
    _club(server, "solo", "leaver")
    _event(server, "evt-club", "theirs", "leaver", "pal")
    _event(server, "evt-solo", "solo", "leaver")
    _event(server, "evt-unused", "solo")
    server._save_tt("1_2_3_4", [{"username": "leaver", "stage_time_ms": 1},
                                {"username": "pal", "stage_time_ms": 2}])
    server.save_draft({"id": "d1", "club_id": "theirs", "owner": "leaver"})
    server.save_draft({"id": "d2", "club_id": "solo", "owner": "leaver"})
    server.add_notification("boss", {"type": "x", "from_username": "leaver"})
    server.add_notification("boss", {"type": "x", "from_username": "pal"})

    assert _delete(_client(server, "leaver")).status_code == 302

    left = {p.name: p.read_text() for p in Path(tmp_path).rglob("*.json")}
    assert [n for n, text in left.items() if "leaver" in text or "leaver" in n] == []

    # Results stay put, under the same stand-in name everywhere.
    stand_in, pal = [e["username"] for e in server.get_results("evt-club")["entries"]]
    assert server.is_deleted_user(stand_in) and pal == "pal"
    assert json.loads(left["1_2_3_4.json"]) == [{"username": stand_in, "stage_time_ms": 1},
                                                {"username": "pal", "stage_time_ms": 2}]
    assert [e["username"] for e in server.get_results("evt-solo")["entries"]] == [stand_in]

    assert server.get_club("theirs")["members"] == ["boss", "pal"]
    assert server.get_club("theirs")["invites"] == [{"username": "newbie", "invited_by": ""}]
    assert [n["from_username"] for n in server.get_user("boss")["notifications"]] == ["pal"]
    assert server.get_draft("d1") is not None

    handover = server.get_club("handover")
    assert (handover["created_by"], handover["admins"], handover["members"]) == (
        "heir", [], ["heir", "pal"])
    assert server.get_club("solo") is None
    assert server.get_event("evt-solo") is not None
    assert server.get_event("evt-unused") is None
    assert server.get_draft("d2") is None


def test_boards_keep_their_order_and_show_deleted_user(server) -> None:
    _club(server, "crew", "first", members=["second", "third"], admins=["third"])
    stage = {"penalties_ms": 0, "submitted_at": "2026-01-01T00:00:00"}
    server.save_event({"id": "evt-b", "name": "Board", "type": "club", "club_id": "crew",
                       "location": "Finland", "car_class": "Group A", "conditions": "Day",
                       "stages": [{"name": "S1", "distance_km": 10.0, "conditions": "Day"}],
                       "start_time": "2026-01-01T00:00:00", "end_time": "2027-01-01T00:00:00"})
    server.save_results("evt-b", {"event_id": "evt-b", "entries": [
        {"username": u, "total_time_ms": ms, "stages": [{**stage, "time_ms": ms}]}
        for u, ms in (("first", 100_000), ("second", 101_000), ("third", 102_000))]})
    server._save_tt("72_570_1_1", [
        {"username": u, "stage_time_ms": ms, "vehicle_id": 1}
        for u, ms in (("first", 1), ("second", 2), ("third", 3))])
    server.save_user({**server.get_user("third"), "game_token": "df_third"})
    client = server.app.test_client()
    auth = {"Authorization": "Bearer df_third"}
    before = client.get("/api/game/leaderboard/evt-b", headers=auth).json["entries"]

    server.delete_account("first")
    server.delete_account("second")

    # Distinct names, because the game derives a driver's id from the name.
    names = ["Deleted User", "Deleted User 2", "third"]
    after = client.get("/api/game/leaderboard/evt-b", headers=auth).json["entries"]
    assert after == [{**row, "username": n} for row, n in zip(before, names)]
    tt = client.get("/api/game/time-trial-leaderboard?vclass=72&track=570&conditions=1",
                    headers=auth)
    assert [e["username"] for e in tt.json["entries"]] == names

    for url in ("/", "/events/evt-b", "/events/evt-b/rally/0", "/leaderboards?event=evt-b",
                "/leaderboards?tab=tt&track=570&vclass=72&cond=1"):
        page = client.get(url).get_data(as_text=True)
        assert page.count("Deleted User") == 2, url
        assert server.DELETED_USER_PREFIX not in page, url
        assert '<a href="/profile/third"' in page, url


def test_stand_in_names_cannot_be_registered(server) -> None:
    server.app.test_client().post("/register", data={
        "username": "Deleted-User-1", "email": "a@example.com",
        "password": "secret1", "confirm": "secret1"})
    assert server.get_all_users() == []


def test_wrong_password_deletes_nothing(server) -> None:
    _user(server, "careful")
    _delete(_client(server, "careful"), "nope")
    assert server.get_user("careful") is not None


def test_club_with_members_needs_an_admin_first(server) -> None:
    _club(server, "stranded", "owner1", members=["mate"])
    client = _client(server, "owner1")
    page = client.get("/account/delete").get_data(as_text=True)
    assert "Promote a member to admin" in page and 'type="password"' not in page
    _delete(client)
    assert server.get_user("owner1") is not None
    assert server.get_club("stranded")["created_by"] == "owner1"


def test_confirm_page_says_what_happens_to_each_club(server) -> None:
    _club(server, "handover", "owner2", members=["heir2"], admins=["heir2"])
    _club(server, "solo", "owner2")
    page = _client(server, "owner2").get("/account/delete").get_data(as_text=True)
    assert "handed over to its admin heir2" in page
    assert "no other members" in page


def test_old_session_cannot_open_a_reregistered_name(server) -> None:
    _user(server, "reused")
    old = _client(server, "reused")
    assert old.get("/account").status_code == 200
    server.delete_account("reused")
    server.create_user("reused", "someone@else.example", "other", email_verified=True)

    assert old.get("/account").status_code == 302
    # The new owner, and the old browser after signing in again, both work.
    assert old.post("/login", data={"username": "reused", "password": "other"}).status_code == 302
    assert old.get("/account").status_code == 200


def test_signed_out_visitors_are_sent_to_login(server) -> None:
    client = server.app.test_client()
    assert "/login" in client.get("/account/delete").headers["Location"]
    assert "/login" in _delete(client).headers["Location"]
