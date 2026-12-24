"""DiRT Rally (2015) club championships, from the website form to the game.

The signatures were read off the captured ``Leagues.*`` calls in
https://github.com/ssor0/egonet-server, like those in test_dr1.py.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from dr2server import dr1_events, dr1_leagues
from dr2server.egonet import Int16, Int64
from dr2server.httpd import App

from .test_dr1 import (EVENT_DESC, ME, MY_STEAM_ID, RIVAL_STEAM_ID, Game, _assert_signature,
                       _chunked, _read, _serve, online)

__all__ = ["online"]    # a fixture

CLUB = "club-0001"
PRESENCE = {"SteamId": "ui64", "Name": "dstr", "EgonetId": "si64"}
# A league without a running event: two fields fewer, and empty lists.
NO_EVENT = {
    "EventMeta": {k: [] if k == "SponsorIDs" else v for k, v in EVENT_DESC["EventMeta"].items()
                  if k not in ("Name", "PromoEventAd")},
    "StageData": {**EVENT_DESC["StageData"], "Stages": []},
    "Restrictions": {**EVENT_DESC["Restrictions"], "VehicleIDs": [], "VehicleClassIDs": []},
    "Rewards": {"TierRewards": []},
}
STANDINGS = {"Entries": [{"Rank": "si32", "Presence": PRESENCE, "BonusPoints": "si32",
                          "PenaltyPoints": "si32", "TotalPoints": "si32"}],
             "TotalEntries": "si32"}


def _fixtures(game: Game) -> List[Dict[str, Any]]:
    reply = game.raw("Leagues.GetLeagueFixtures", _chunked({"GameId": Int16(10)}))
    head, _, body = reply.partition(b"\r\n\r\n")
    assert b"X-EgoNet-Result: 0" in head
    _, sig, value, end = _read(body, 0)
    assert end == len(body) and list(sig) == ["Fixtures"]
    for s, v in zip(sig["Fixtures"], value["Fixtures"]):
        _assert_signature(s, {
            "League": {"LeagueId": "si64", "Name": "dstr", "Tag": "dstr", "MemberCount": "si32"},
            "SeasonCreator": PRESENCE if v["HasSeason"] else {"EgonetId": "si64", "Name": "dstr"},
            "HasSeason": "bool", "HasEvent": "bool",
            "Event": EVENT_DESC if v["HasEvent"] else NO_EVENT, "PlayerRank": "si32"}, "Fixtures")
    return value["Fixtures"]


def _standings(game: Game, league: int, previous: bool = False, top: int = 0,
               count: int = 50) -> List[Tuple[int, str, int]]:
    reply = game.call("Leagues.GetLeagueStandings", {
        "GameId": Int16(10), "TopRank": top, "LeagueId": Int64(league), "NumResults": count,
        "PreviousSeason": previous}, STANDINGS)
    return [(e["Rank"], e["Presence"]["Name"], e["TotalPoints"]) for e in reply["Entries"]]


def _event(stages: int = 2, hours: int = 24, vehicle_class: int = 0) -> Dict[str, Any]:
    location = "Jämsä, Finland"
    return {"location": location, "vehicle_class_id": vehicle_class, "service": True,
            "hours": hours,
            "stages": [{"track_id": r[0], "conditions": "4-4"}
                       for r in dr1_leagues.ROUTES[location][:stages]]}


def _seed(web_app: Any, season_id: int, start_in: float, events: List[Dict[str, Any]],
          club: str = CLUB) -> Dict[str, Any]:
    season = {"id": season_id, "club_id": club, "name": f"Season {season_id}",
              "created_by": "sgt", "created_at": "2026-01-01T00:00:00",
              "start": int(time.time() + start_in), "events": events}
    web_app._write("dr1_championships", str(season_id), season)
    return season


def _join(web_app: Any, *members: str, club: str = CLUB, name: str = "Gravel Club",
          **more: Any) -> None:
    web_app.seed_club(club, members=members, name=name)
    path = web_app.data_dir / "clubs" / f"{club}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **more}))
    for user in members:
        path = web_app.data_dir / "users" / f"{user}.json"
        record = json.loads(path.read_text())
        path.write_text(json.dumps({**record, "clubs": record["clubs"] + [club]}))


def _site(web_app: Any, user: Optional[str]) -> Any:
    client = web_app._module.app.test_client()
    if user:
        with client.session_transaction() as session:
            session["username"] = user
    return client


def _form(events: List[Dict[str, Any]], action: str = "create", **more: Any) -> Dict[str, Any]:
    form = {"name": "Winter Cup", "action": action, "start_at_epoch": str(int(time.time())), **more}
    for i, e in enumerate(events):
        form.update({f"events[{i}][location]": e["location"], f"events[{i}][hours]": e["hours"],
                     f"events[{i}][vehicle_class]": e["vehicle_class_id"],
                     f"events[{i}][service]": "1" if e["service"] else "0"})
        for j, s in enumerate(e["stages"]):
            form[f"events[{i}][stages][{j}][route]"] = s["track_id"] or ""
            form[f"events[{i}][stages][{j}][conditions]"] = s["conditions"]
    return form


def _stored(web_app: Any) -> List[Dict[str, Any]]:
    return [json.loads(p.read_text())
            for p in (web_app.data_dir / "dr1_championships").glob("*")]


NEW = f"/clubs/{CLUB}/dr1-championship/new"


# ---------------------------------------------------------------------------
# From the website to the game and back
# ---------------------------------------------------------------------------

def test_a_championship_made_on_the_website_is_played_in_the_game(
        online: Tuple[Game, Game], web_app: Any) -> None:
    me, rival = online
    _join(web_app, "sgt", "rival")
    site = _site(web_app, "sgt")
    assert site.get(NEW).status_code == 200
    events = [_event(vehicle_class=76), _event(stages=1, vehicle_class=76)]
    made = site.post(NEW, data=_form(events))
    assert made.status_code == 302 and "/dr1-championships/" in made.location

    [league] = _fixtures(me)
    assert league["League"]["Name"] == "Gravel Club" and league["League"]["MemberCount"] == 2
    assert league["League"]["Tag"] == "GRA"
    assert league["SeasonCreator"]["Name"] == "sgt"
    assert league["SeasonCreator"]["EgonetId"] == me.principal
    assert (league["HasSeason"], league["HasEvent"], league["PlayerRank"]) == (True, True, 0)
    event, meta = league["Event"], league["Event"]["EventMeta"]
    event_id = meta["EventId"]
    assert 100_000_000 <= event_id < 2 ** 31
    assert meta["Name"] == f"AsyncChallenge_League_{event_id}"
    assert (meta["EventType"], meta["EventStatus"], meta["GameModeId"]) == (7, 0, 27)
    assert abs(meta["ExpiryTime"] - time.time() - 86400) < 60
    assert [(s["TrackModelId"], s["TimeOfDayId"], s["WeatherId"], s["HasServiceArea"])
            for s in event["StageData"]["Stages"]] == [
        (events[0]["stages"][0]["track_id"], 4, 4, True),
        (events[0]["stages"][1]["track_id"], 4, 4, False)]
    assert event["Restrictions"]["VehicleClassIDs"] == [{"ID": 76}]

    # Both drive; the website adds up the points.
    rival.leaderboard(event_id)         # links the rival's Steam ID
    for game, times in ((me, (300000, 310000)), (rival, (290000, 300000))):
        for stage, ms in enumerate(times, 1):
            assert game.submit(event, stage, ms)
    [league] = _fixtures(me)
    assert league["Event"]["EventMeta"]["EventStatus"] == 3 and league["PlayerRank"] == 2
    assert _standings(me, league["League"]["LeagueId"]) == [(1, "rival", 25), (2, "sgt", 18)]
    assert _standings(me, league["League"]["LeagueId"], top=2) == [(2, "sgt", 18)]
    assert _standings(me, league["League"]["LeagueId"], previous=True) == []
    assert _standings(me, 12345) == []
    board = me.leaderboard(event_id, 2)
    assert [(r["Presence"]["Name"], r["Presence"]["SteamId"], r["PersonalBest"])
            for r in board["GlobalLB"]] == [
        ("rival", RIVAL_STEAM_ID, 590000), ("sgt", MY_STEAM_ID, 610000)]
    assert [s["Best"] for s in me.event_data(event_id)[0]["StageData"]] == [300000, 610000]

    page = _site(web_app, None).get(made.location).text
    assert "Winter Cup" in page and "09:50" in page and ">25<" in page.replace(" ", "")
    assert made.location.rsplit("/", 1)[1] in _site(web_app, None).get(f"/clubs/{CLUB}").text


def test_the_three_states_of_a_league(online: Tuple[Game, Game], web_app: Any) -> None:
    game, _ = online
    _join(web_app, "sgt", club="empty", name="Empty")
    _join(web_app, "sgt", club="ended", name="Ended")
    _join(web_app, "sgt", club="soon", name="Soon")
    _join(web_app, "sgt", club="live", name="Live")
    web_app.seed_club("not-mine", members=["rival"])
    one = [_event(hours=1)]
    _seed(web_app, 1000001, -9000, one, "ended")
    soon = _seed(web_app, 1000002, 5000, one, "soon")
    _seed(web_app, 1000003, -9000, one * 4, "live")
    _seed(web_app, 1000004, -9000, one * 4, "not-mine")
    leagues = _fixtures(game)
    assert [(lg["League"]["Name"], lg["HasSeason"], lg["HasEvent"]) for lg in leagues] == [
        ("Live", True, True), ("Soon", True, True), ("Empty", False, False), ("Ended", True, False)]
    assert leagues[0]["Event"]["EventMeta"]["EventId"] == 100000302, "the third of four events"
    # Before the start the captured ExpiryTime was the start, with status 2.
    meta = leagues[1]["Event"]["EventMeta"]
    assert (meta["EventStatus"], meta["ExpiryTime"]) == (2, soon["start"])
    reply = _site(web_app, None).post(
        "/api/game/dr1/stage-complete", headers={"Authorization": "Bearer df_sgt"},
        json={"event_id": meta["EventId"], "stage_id": 1, "time_ms": 1000, "vehicle_id": 1})
    assert reply.json == {"ok": False, "error": "event is not running"}


def test_a_retirement_ends_the_event_without_points(
        online: Tuple[Game, Game], web_app: Any) -> None:
    game, _ = online
    _join(web_app, "sgt")
    _seed(web_app, 1000001, -60, [_event()])
    [league] = _fixtures(game)
    assert game.submit(league["Event"], 1, 900000)
    [league] = _fixtures(game)
    assert league["Event"]["EventMeta"]["EventStatus"] == 3
    assert league["Event"]["StageData"]["Stages"][0]["StageBest"] == 900000
    assert _standings(game, league["League"]["LeagueId"]) == [(1, "sgt", 0)]
    assert "Retired" in _site(web_app, "sgt").get("/dr1-championships/1000001").text


def test_previous_season(online: Tuple[Game, Game], web_app: Any) -> None:
    game, _ = online
    _join(web_app, "sgt")
    _seed(web_app, 1000001, -9000, [_event(stages=1, hours=2)])
    _seed(web_app, 1000002, -60, [_event(stages=1)])
    web_app._write("dr1_results", "100000100", {"event_id": 100000100, "entries": [
        {"username": "sgt", "vehicle_id": 1, "stages": {"1": 1000}}]})
    [league] = _fixtures(game)
    league_id = league["League"]["LeagueId"]
    assert _standings(game, league_id) == []
    assert _standings(game, league_id, previous=True) == [(1, "sgt", 25)]


def test_leagues_need_the_website(tmp_path: Path) -> None:
    for more in ({}, {"api_url": "http://127.0.0.1:9", "api_token": "df_x"}):
        app = App(data_root=tmp_path / "data", capture_root=tmp_path / "captures", **more)
        for port in _serve(app):
            game = Game(port, ME, MY_STEAM_ID)
            assert _fixtures(game) == []
            assert _standings(game, 1) == []
            game.call("Leagues.GetPreviousLeagueEvents", {"GameId": Int16(10)}, result="1")


# ---------------------------------------------------------------------------
# Who may do what
# ---------------------------------------------------------------------------

def test_only_members_get_at_the_events_of_a_club(online: Tuple[Game, Game], web_app: Any) -> None:
    _join(web_app, "sgt", visibility="private")
    _seed(web_app, 1000001, -60, [_event()])
    client = _site(web_app, None)
    result = {"event_id": 100000100, "stage_id": 1, "time_ms": 1000, "vehicle_id": 1}
    for user, code in (("rival", 404), ("sgt", 200)):
        auth = {"Authorization": f"Bearer df_{user}"}
        assert client.post("/api/game/dr1/stage-complete", headers=auth,
                           json=result).status_code == code
        assert client.get("/api/game/dr1/events/100000100", headers=auth).status_code == code
        assert _site(web_app, user).get("/dr1-championships/1000001").status_code == code
    assert client.get("/dr1-championships/1000001").status_code == 404
    assert client.get("/api/game/dr1/leagues").status_code == 401
    auth = {"Authorization": "Bearer df_sgt"}
    for missing in (100000101, 100000200, 100000199):
        assert client.get(f"/api/game/dr1/events/{missing}", headers=auth).status_code == 404


def test_only_admins_create_and_delete(online: Tuple[Game, Game], web_app: Any) -> None:
    _join(web_app, "sgt", "rival")
    _seed(web_app, 1000001, -60, [_event()])
    web_app._write("dr1_results", "100000100", {"event_id": 100000100, "entries": []})
    delete = "/dr1-championships/1000001/delete"
    member = _site(web_app, "rival")
    assert member.get(NEW).status_code == 403
    assert member.post(NEW, data=_form([_event()])).status_code == 403
    assert member.post(delete).status_code == 403
    assert _site(web_app, None).post(delete).status_code == 302, "to the login page"
    assert "Delete Championship" not in member.get("/dr1-championships/1000001").text
    assert len(_stored(web_app)) == 1
    assert _site(web_app, "sgt").post(delete).status_code == 302
    assert not _stored(web_app)
    assert not (web_app.data_dir / "dr1_results" / "100000100.json").exists()


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("change, message", [
    ({"name": " "}, "name is required"),
    ({"name": "x" * 61}, "under 60"),
    ({"start_at_epoch": "soon"}, "Invalid start"),
    ({"start_at_epoch": "1e300"}, "Invalid start"),
    ({"start_at_epoch": str(int(time.time()) + 400 * 86400)}, "at most 180 days"),
    ({"events[0][location]": "Atlantis"}, "select a location"),
    ({"events[0][vehicle_class]": "72"}, "car class"),
    ({"events[0][hours]": "0"}, "must run for"),
    ({"events[0][stages][0][route]": ""}, "stage 1: select a route"),
    ({"events[0][stages][1][route]": "437"}, "stage 2: select a route"),    # in Wales
    ({"events[0][stages][0][conditions]": "5-1"}, "select conditions"),     # no night in Finland
])
def test_bad_forms_are_explained_and_not_stored(
        online: Tuple[Game, Game], web_app: Any, change: Dict[str, str], message: str) -> None:
    _join(web_app, "sgt")
    reply = _site(web_app, "sgt").post(NEW, data={**_form([_event()]), **change})
    assert reply.status_code == 200 and message in reply.text
    assert not _stored(web_app)


def test_editor_buttons_keep_what_was_entered(online: Tuple[Game, Game], web_app: Any) -> None:
    _join(web_app, "sgt")
    site = _site(web_app, "sgt")

    def stages(action: str, events: List[Dict[str, Any]]) -> List[int]:
        reply = site.post(NEW, data=_form(events, action, name="Kept"))
        assert reply.status_code == 200 and 'value="Kept"' in reply.text
        return [part.count("champ-stage-row") for part in reply.text.split('id="event-')[1:]]

    two = [_event(stages=2), _event(stages=3)]
    assert stages("add_event", two) == [2, 3, 3]
    assert stages("delete_event:0", two) == [3]
    assert stages("add_stage:1", two) == [2, 4]
    assert stages("delete_stage:1:0", two) == [2, 2]
    for harmless in ("delete_event:7", "delete_event:x", "delete_stage:0:-1", "delete_stage", ""):
        assert stages(harmless, two) == [2, 3], harmless
    assert stages("add_event", [_event(1)] * 12) == [1] * 12
    assert stages("add_event", []) == [4]
    assert not _stored(web_app)


def test_one_championship_per_club_at_a_time(online: Tuple[Game, Game], web_app: Any) -> None:
    _join(web_app, "sgt")
    season = _seed(web_app, 1000001, -60, [_event(hours=2)])
    end = dr1_leagues.season_end(season)
    site = _site(web_app, "sgt")
    clash = site.post(NEW, data=_form([_event()], start_at_epoch=str(end - 1)))
    assert "one championship per club" in clash.text and len(_stored(web_app)) == 1
    # The time the page suggests works.
    page = site.get(NEW).text
    suggested = int(page.split('data-start-epoch="')[1].split('"')[0])
    assert end <= suggested < end + 60 and suggested % 60 == 0
    assert site.post(NEW, data=_form([_event()], start_at_epoch=str(suggested))).status_code == 302
    assert len(_stored(web_app)) == 2


def test_a_page_left_open_starts_the_championship_now(
        online: Tuple[Game, Game], web_app: Any) -> None:
    _join(web_app, "sgt")
    form = _form([_event()], start_at_epoch=str(int(time.time()) - 3600))
    assert _site(web_app, "sgt").post(NEW, data=form).status_code == 302
    assert abs(_stored(web_app)[0]["start"] - time.time()) < 30


# ---------------------------------------------------------------------------
# DiRT Rally 2.0 does not notice
# ---------------------------------------------------------------------------

def test_dr2_never_sees_a_dr1_championship(online: Tuple[Game, Game], web_app: Any) -> None:
    me, _ = online
    _join(web_app, "sgt")
    web_app.seed_event("evt-000271a6", club_id=CLUB)
    client = _site(web_app, "sgt")
    auth = {"Authorization": "Bearer df_sgt"}

    def dr2_view() -> List[Any]:
        return ([client.get(url, headers=auth).json
                 for url in ("/api/game/clubs", "/api/game/challenges")]
                + ["Winter Cup" in client.get("/events?type=" + t).text
                   for t in ("daily", "weekly", "monthly", "club")]
                + [sorted(p.name for p in (web_app.data_dir / d).glob("*"))
                   for d in ("events", "results")])

    before = dr2_view()
    assert [e["id"] for e in before[0]["events"]] == ["evt-000271a6"]
    # The running DR2 championship is no obstacle, and neither is this one
    # for the next DR2 championship.
    made = client.post(NEW, data=_form([_event()]))
    assert "created!" in client.get(made.location).text     # shown once, on the next page
    [league] = _fixtures(me)
    assert me.submit(league["Event"], 1, 300000)
    assert dr2_view() == before
    now = web_app._module.datetime.now()
    clash = web_app._module.club_event_conflict(CLUB, now, now)
    assert clash is None or clash["id"] == "evt-000271a6"


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def test_the_catalogue() -> None:
    assert {name: len(routes) for name, routes in dr1_leagues.ROUTES.items()} == {
        name: 12 for name in dr1_leagues.CONDITIONS}
    tracks = {r[0]: name for name, routes in dr1_leagues.ROUTES.items() for r in routes}
    assert len(tracks) == 72
    # Everything RaceNet had in its events can be picked, at its location.
    for track, tod, weather in dr1_events._DAILY_STAGES:
        assert f"{tod}-{weather}" in {c[0] for c in dr1_leagues.CONDITIONS[tracks[track]]}


def test_event_ids_are_apart_from_the_calendar() -> None:
    assert dr1_leagues.season_of_event(dr1_leagues.MIN_SEASON * 100) == dr1_leagues.MIN_SEASON
    assert dr1_leagues.MAX_SEASON * 100 + 99 < 2 ** 31
    for event in dr1_events.active_events(time.time()):
        assert dr1_leagues.season_of_event(event["id"]) is None
    for season in (dr1_leagues.MIN_SEASON, dr1_leagues.MAX_SEASON):
        assert not any(dr1_events.build_event(season * 100 + i) for i in range(12))


@pytest.mark.parametrize("name, tag", [
    ("Rally Club of Finland", "RCO"), ("Gravel Club", "GRA"), ("Ü", "UXX"), ("ラリー", "XXX")])
def test_tags_are_three_letters(name: str, tag: str) -> None:
    assert dr1_leagues.league_tag(name) == tag


def test_points_go_to_finishers_only() -> None:
    [event, *_] = dr1_leagues.season_events(
        {"id": 1000001, "start": 0, "events": [_event(stages=2)]})
    entries = [{"username": name, "stages": stages} for name, stages in (
        ("slow", {"1": 500, "2": 500}), ("fast", {"1": 400, "2": 400}),
        ("retired", {"1": 100, "2": 900000}), ("halfway", {"1": 100}))]
    assert dr1_leagues.standings([(event, entries)] * 2, (25, 18, 15)) == [
        {"username": "fast", "points": 50}, {"username": "slow", "points": 36},
        {"username": "halfway", "points": 0}, {"username": "retired", "points": 0}]
