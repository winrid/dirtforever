"""DiRT Rally (2015) support, over real HTTP.

Requests are framed the way the game frames them: chunked, one chunk per
value.  The expected type signatures were read off the RaceNet captures in
https://github.com/ssor0/egonet-server; the game crashes on a wrong wire
type, so they are compared exactly, field order included.
"""
from __future__ import annotations

import http.client
import socket
import ssl
import struct
import threading
import time
import warnings
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from dr2server import dr1_events
from dr2server.capture_export import REMOVED, sanitize_capture
from dr2server.dr1 import Dr1Service, is_dr1_path
from dr2server.egonet import Int16, Int64, UInt64, encode_stream
from dr2server.httpd import App, ProxyAll, create_server, create_ssl_context

PATH = "/RP11/STEAM/1.0/"
ME, RIVAL = "Test Driver", "Rival Driver"
MY_STEAM_ID, RIVAL_STEAM_ID = 76561197960265729, 76561197960265730

# Wire type signatures.  A list is written as [signature of its items].
TIMING = {"OverallTime": "si64", **{f"Split{i}": "si64" for i in range(1, 11)}}
IDS = [{"ID": "si32"}]
REWARDS = {"TierRewards": [{"TierID": "si32", "MaxCredits": "si32", "MinCredits": "si32",
                            "RewardVehicleID": "si32"}]}
EVENT_DESC = {
    "EventMeta": {
        "EventId": "si32", "Name": "dstr", "GameModeId": "si32", "ExpiryTime": "tutc",
        "EventType": "si32", "PersonalBest": "si64", "SponsorIDs": IDS,
        "EventRestart": "bool", "StageRestart": "bool", "PromoEventAd": "dstr",
        "EventStatus": "si32", "EventCompType": "si16", "GameOptions": "ui16"},
    "StageData": {
        "CountryDBID": "si32", "TotalStages": "ui32", "AvailableStages": "ui32",
        "Stages": [{
            "StageId": "si32", "TrackModelId": "si32", "TimeOfDayId": "si32",
            "WeatherId": "si32", "HasServiceArea": "bool", "StageBest": "si64",
            "TargetTime": TIMING, "Difficulty": "si16", "HeatLaps": "si16",
            "SemiLaps": "si16", "FinalLaps": "si16", "GameOptions": "ui16"}]},
    "Restrictions": {
        "VehicleIDs": IDS, "VehicleClassIDs": IDS, "MftrCountryIDs": [],
        "DriveTrainIDs": [], "ManufacturerIDs": [], "MaxBHP": "si32"},
    "Rewards": REWARDS,
}
_META = EVENT_DESC["EventMeta"]
EMPTY_EVENT_DESC = {
    **EVENT_DESC,
    "EventMeta": {k: v for key in _META for k, v in
                  ([("TextureString", "dstr")] if key == "EventStatus" else []) + [(key, _META[key])]},
    "StageData": {**EVENT_DESC["StageData"], "Stages": []},
    "Restrictions": {**EVENT_DESC["Restrictions"], "VehicleIDs": [], "VehicleClassIDs": []},
}
LEADERBOARD_ROW = {
    "Presence": {"SteamId": "ui64", "Name": "dstr", "EgonetId": "si64"},
    "PersonalBest": "si64", "TimeDiff": "si64", "Rank": "si32", "VehicleId": "si32",
    "IsFounder": "bool", "IsVIP": "bool", "Nationality": "si16"}
LEADERBOARD = {"FriendsLB": [LEADERBOARD_ROW], "FriendLBCount": "si32",
               "GlobalLB": [LEADERBOARD_ROW], "GlobalLBCount": "si32"}
EVENT_DATA = {"results": {"OverallData": [{"EventID": "si64", "StageData": [{
    "StageID": "si64", "Best": "si64", "DeltaBest": "si64", "Percentile": "si32",
    "DeltaPercentile": "si32", "T1T2BarrierTime": "si64", "T2T3BarrierTime": "si64"}]}]}}
RESULTS = {"Results": {"Results": [{
    "EventId": "si32", "OverallTime": "si64", "Percent": "fp32", "TargetPercent": "fp32",
    "TierResult": {"ActCredReward": "si32", "TierID": "si32"},
    "T1T2BarrierTime": "si64", "T2T3BarrierTime": "si64", "EventTargetTime": "si64",
    "Rewards": REWARDS}]}}


# ---------------------------------------------------------------------------
# A strict, independent reader for the wire format
# ---------------------------------------------------------------------------

_FIXED = {"si16": "<h", "ui16": "<H", "si32": "<i", "ui32": "<I", "si64": "<q",
          "ui64": "<Q", "fp32": "<f", "tutc": "<I", "bool": "<?"}


def _read(data: bytes, at: int) -> Tuple[str, Any, Any, int]:
    """(type, signature, value, next offset)"""
    kind = data[at:at + 4].decode("ascii")
    at += 4
    if kind in _FIXED:
        return kind, kind, struct.unpack_from(_FIXED[kind], data, at)[0], at + struct.calcsize(_FIXED[kind])
    count = struct.unpack_from("<I", data, at)[0]
    at += 4
    if kind == "dstr":
        return kind, kind, data[at:at + count].decode("utf-8"), at + count
    if kind == "vdic":
        sig, val = {}, {}
        for _ in range(count):
            n = data[at]
            key = data[at + 1:at + 1 + n].decode("ascii")
            _, sig[key], val[key], at = _read(data, at + 1 + n)
        return kind, sig, val, at
    assert kind == "vvtr", kind
    sigs, vals = [], []
    for _ in range(count):
        _, s, v, at = _read(data, at)
        sigs.append(s)
        vals.append(v)
    return kind, sigs, vals, at


def _assert_signature(actual: Any, expected: Any, where: str = "") -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict) and list(actual) == list(expected), where
        for key in expected:
            _assert_signature(actual[key], expected[key], f"{where}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list), where
        if not expected:
            assert actual == [], where
        for item in actual:
            _assert_signature(item, expected[0], f"{where}[]")
    else:
        assert actual == expected, where


def _chunked(params: Dict[str, Any]) -> bytes:
    """Encode a request like the game: type tags, sizes and values each in
    a chunk of their own.  Splitting anywhere is equivalent, so use 4 bytes."""
    raw = encode_stream(params) if params else b""
    out = b"".join(b"%X\r\n%s\r\n" % (len(raw[i:i + 4]), raw[i:i + 4])
                   for i in range(0, len(raw), 4))
    return out + b"0\r\n\r\n"


class Game:
    """The DiRT Rally side of one connection-per-call session."""

    def __init__(self, port: int, name: str, steam_id: int, context: Optional[ssl.SSLContext] = None) -> None:
        self.port, self.name, self.steam_id, self.context = port, name, steam_id, context
        self.session = ""
        self.principal = 0

    def raw(self, method: str, body: bytes, extra: str = "Transfer-Encoding: chunked") -> bytes:
        head = (f"POST {PATH} HTTP/1.1\r\nContent-Type: application/egonet-stream\r\n{extra}\r\n"
                f"Host: prod.egonet.codemasters.com\r\nX-EgoNet-Function: {method}\r\n"
                f"X-EgoNet-SessionID: {self.session}\r\n\r\n")
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(head.encode("ascii") + body)
            reply = bytearray()
            while piece := sock.recv(65536):
                reply += piece
        return bytes(reply)

    def call(self, method: str, params: Optional[Dict[str, Any]] = None,
             signature: Any = None, result: str = "0") -> Any:
        reply = self.raw(method, _chunked(params or {}))
        head, _, body = reply.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = dict(line.split(": ", 1) for line in lines[1:])
        assert " 200 " in lines[0]
        assert headers["X-EgoNet-Result"] == result
        assert int(headers["Content-Length"]) == len(body)
        self.session = headers.get("X-EgoNet-SessionID", self.session)
        self.headers = headers
        if signature is None:
            assert body == b"" and "Content-Type" not in headers
            return None
        assert headers["Content-Type"] == "text/html"
        _, sig, value, end = _read(body, 0)
        assert end == len(body)
        _assert_signature(sig, signature, method)
        return value

    def login(self) -> Dict[str, Any]:
        reply = self.call("LoginService.Login", {"Name": self.name, "SteamTicket": b"\0" * 143}, {
            "PrincipalId": "si64", "Name": "dstr", "XUID": "ui64", "SteamId": "ui64",
            "SubjectId": "ui64", "OculusId": "ui64"})
        self.principal = reply["PrincipalId"]
        return reply

    def events(self) -> List[Dict[str, Any]]:
        reply = self.raw("AsyncChallenge.GetEvents", _chunked({"GameId": Int16(10)}))
        _, sig, value, _ = _read(reply.partition(b"\r\n\r\n")[2], 0)
        assert list(sig) == ["CurTime", "EventDescs"] and sig["CurTime"] == "tutc"
        for s, v in zip(sig["EventDescs"], value["EventDescs"]):
            empty = v["EventMeta"]["EventId"] == -1
            _assert_signature(s, EMPTY_EVENT_DESC if empty else EVENT_DESC, "EventDescs")
        return value["EventDescs"]

    def submit(self, event: Dict[str, Any], stage_id: int, ms: int) -> bool:
        vehicles = event["Restrictions"]["VehicleIDs"]
        return self.call("AsyncChallenge.SubmitResult", {
            "TimeMS": Int64(ms), "GameId": Int16(10), "StageId": stage_id,
            "EventId": event["EventMeta"]["EventId"],
            "VehicleId": vehicles[0]["ID"] if vehicles else 396, "UsingWheel": False,
            "NationalityId": 2, "UsingAssists": True}, {"EventValid": "bool"})["EventValid"]

    def leaderboard(self, event_id: int, stage_id: int = 1, top: int = 0, count: int = 50,
                    friends: Tuple[Tuple[int, str], ...] = ()) -> Dict[str, Any]:
        presence = [{"SteamId": UInt64(i), "Name": n}
                    for i, n in friends + ((self.steam_id, self.name),)]
        return self.call("AsyncChallenge.GetLeaderboard", {
            "GameId": Int16(10), "StageId": stage_id, "EventId": event_id, "TopRank": top,
            "Presence": presence, "NumResults": count}, LEADERBOARD)

    def event_data(self, *ids: int) -> List[Dict[str, Any]]:
        return self.call("AsyncChallenge.GetEventData", {
            "GameId": Int16(10), "EventIDs": list(ids)}, EVENT_DATA)["results"]["OverallData"]

    def results(self, *ids: int) -> List[Dict[str, Any]]:
        return self.call("AsyncChallenge.GetResults", {
            "GameId": Int16(10), "EventIds": list(ids)}, RESULTS)["Results"]["Results"]


def _serve(app: App) -> Iterator[int]:
    server = create_server("127.0.0.1", 0, app)
    # The default 0.5 s poll would be spent waiting in every shutdown.
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def local(tmp_path: Path) -> Iterator[Tuple[App, Game]]:
    """A server without a dirtforever.net token."""
    app = App(data_root=tmp_path / "data", capture_root=tmp_path / "captures")
    for port in _serve(app):
        yield app, Game(port, ME, MY_STEAM_ID)


@pytest.fixture
def online(tmp_path: Path, web_app: Any) -> Iterator[Tuple[Game, Game]]:
    """Two players, each with their own server, on one website."""
    web_app.reset()
    games, servers = [], []
    for user, name, steam_id in (("sgt", ME, MY_STEAM_ID), ("rival", RIVAL, RIVAL_STEAM_ID)):
        web_app.seed_user(user, game_token=f"df_{user}")
        app = App(data_root=tmp_path / user, capture_root=tmp_path / f"{user}-captures",
                  api_url=web_app.url, api_token=f"df_{user}")
        server = _serve(app)
        servers.append(server)
        games.append(Game(next(server), name, steam_id))
        games[-1].login()
    try:
        yield games[0], games[1]
    finally:
        for server in servers:
            server.close()


# ---------------------------------------------------------------------------
# Simple calls and transport
# ---------------------------------------------------------------------------

def test_startup_calls_match_the_captured_types(local: Tuple[App, Game]) -> None:
    _, game = local
    gid = {"GameId": Int16(10)}
    assert game.call("LoginService.GetCurrentVersion", gid, {"Version": "ui32"}) == {"Version": 8}
    assert len(game.headers["X-EgoNet-SessionID"]) == 32
    login = game.login()
    assert login["Name"] == ME and login["PrincipalId"] > 0
    assert len(game.session) == 32
    game.call("LoginService.Tick")
    # Both games have these two methods, with different answers.
    assert game.call("RaceNet.CheckAccountLinked", None, {"IsLinked": "bool"}) == {"IsLinked": True}
    game.call("DataMining.DataEvent", {"Statistics": {"Data": {"EventName": "APP_ProfileLoad"}}})
    assert game.headers["X-EgoNet-RaceNet"] == "1"
    assert "X-EgoNet-Catalogue-Version" not in game.headers
    game.call("RaceNet.GetContentMask", gid, {"ContentMask": "si32"})
    game.call("RaceNetGiftService.GetGifts", gid,
              {"GiftCount": "si32", "Credits": "si32", "Miles": "si32"})
    assert game.call("Leagues.GetLeagueFixtures", gid, {"Fixtures": []}) == {"Fixtures": []}
    game.call("Leagues.GetLeagueStandings", gid, {"Entries": [], "TotalEntries": "si32"})
    game.call("Leagues.GetSeasonByEventId", gid, result="1")
    game.call("GhostCar.Upload", {"SlotId": Int64(1), "GhostData": b"GHST" * 25000})
    game.call("Something.New", gid)


def test_timing_data_comes_back_as_the_session_best(local: Tuple[App, Game]) -> None:
    _, game = local
    key = {"TrackId": 516, "VehicleClassId": 76, "WeatherId": 1, "LightingId": 2}
    assert set(game.call("PrototypeDeltaTiming.GetDeltaTime", key, {"Data": TIMING})["Data"].values()) == {0}
    for overall in (280000, 277088, 290000):
        data = {k: Int64(0) for k in TIMING} | {"OverallTime": Int64(overall)}
        game.call("PrototypeDeltaTiming.SubmitTimingData", {"Data": data, **key})
    best = game.call("PrototypeDeltaTiming.GetDeltaTime", key, {"Data": TIMING})["Data"]
    assert best["OverallTime"] == 277088


@pytest.mark.parametrize("body", [
    b"zz\r\nvdic\r\n0\r\n\r\n", b"-4\r\nvdic\r\n0\r\n\r\n", b"4\r\nvdicXX\r\n0\r\n\r\n",
    b"7FFFFFFF\r\nvdic\r\n"])
def test_a_broken_chunked_body_is_refused(local: Tuple[App, Game], body: bytes) -> None:
    _, game = local
    assert b" 400 " in game.raw("LoginService.Tick", body).split(b"\r\n", 1)[0]


def test_a_plain_body_works_too(local: Tuple[App, Game]) -> None:
    _, game = local
    body = encode_stream({"GameId": Int16(10)})
    reply = game.raw("LoginService.GetCurrentVersion", body, f"Content-Length: {len(body)}")
    assert reply.endswith(encode_stream({"Version": 0})[:-8] + b"ui32\x08\0\0\0")


def test_a_racenet_capture_session_does_not_forward_dr1(tmp_path: Path) -> None:
    app = App(data_root=tmp_path / "data", capture_root=tmp_path / "captures",
              upstream_ip="127.0.0.1", proxy_methods=ProxyAll())
    for port in _serve(app):
        assert Game(port, ME, MY_STEAM_ID).login()["Name"] == ME


# ---------------------------------------------------------------------------
# DR2 stays as it was
# ---------------------------------------------------------------------------

def test_dr2_paths_never_reach_the_dr1_handlers(local: Tuple[App, Game]) -> None:
    app, game = local
    assert is_dr1_path("/RP11/STEAM/1.0/") and is_dr1_path("/rp11/")
    for path in ("/RP17/1.18.0/STEAM/", "/", "/RP110/STEAM/1.0/", "/x/RP11/"):
        assert not is_dr1_path(path)
    seen: List[str] = []
    app.dr1.handle = lambda method, params: seen.append(method)  # type: ignore[assignment]
    for method in ("RaceNet.CheckAccountLinked", "DataMining.DataEvent", "Login.Login"):
        conn = http.client.HTTPConnection("127.0.0.1", game.port, timeout=10)
        conn.request("POST", "/RP17/1.18.0/STEAM/", encode_stream({"A": 1}), {
            "Content-Type": "application/egonet-stream", "X-EgoNet-Function": method})
        reply = conn.getresponse()
        assert reply.getheader("X-EgoNet-Result") == "0"
        assert reply.getheader("X-EgoNet-Catalogue-Version") == "1.18.0"
        assert reply.read()
        conn.close()
    assert seen == []


def _make_cert(tmp_path: Path) -> Tuple[str, str]:
    import shutil
    import subprocess
    if not shutil.which("openssl"):
        pytest.skip("needs the openssl command")
    cert, key = str(tmp_path / "cert.pem"), str(tmp_path / "key.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=localhost", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    return cert, key


def _negotiate(server_ctx: ssl.SSLContext, client_ctx: ssl.SSLContext) -> Tuple[str, str]:
    a, b = socket.socketpair()
    a.settimeout(10)
    b.settimeout(10)

    def serve() -> None:
        try:
            with server_ctx.wrap_socket(a, server_side=True) as s:
                s.recv(1)
        except OSError:
            a.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    with client_ctx.wrap_socket(b) as c:
        version, cipher = c.version(), c.cipher()
        c.sendall(b"x")
    thread.join(10)
    assert version and cipher
    return version, cipher[0]


def test_tls_accepts_old_clients_and_is_unchanged_for_modern_ones(tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    ours = create_ssl_context(cert, key)
    before = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    before.load_cert_chain(cert, key)

    def client(version: Optional[ssl.TLSVersion] = None, ciphers: str = "") -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        if ciphers:
            ctx.set_ciphers(ciphers)
        if version is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                ctx.minimum_version = ctx.maximum_version = version
        return ctx

    for modern in (client(), client(ssl.TLSVersion.TLSv1_2),
                   client(ssl.TLSVersion.TLSv1_2, "ECDHE-RSA-AES128-SHA256:ECDHE-RSA-AES256-GCM-SHA384")):
        assert _negotiate(ours, modern) == _negotiate(before, modern)
    old = client(ssl.TLSVersion.TLSv1, "AES128-SHA:@SECLEVEL=0")
    assert _negotiate(ours, old) == ("TLSv1", "AES128-SHA")


# ---------------------------------------------------------------------------
# Events, offline
# ---------------------------------------------------------------------------

def test_a_daily_from_start_to_reward_without_an_account(local: Tuple[App, Game]) -> None:
    app, game = local
    game.login()
    events = game.events()
    assert [e["EventMeta"]["EventType"] for e in events] == [0, 1, 2, 3, 4, 5]
    assert [e["EventMeta"]["EventStatus"] for e in events] == [0, 0, 0, 1, 0, 0]
    assert [e["StageData"]["TotalStages"] for e in events] == [1, 6, 24, 0, 1, 6]
    daily = events[0]
    event_id = daily["EventMeta"]["EventId"]

    empty = game.leaderboard(event_id)
    assert empty["GlobalLBCount"] == 0
    assert [(r["Rank"], r["PersonalBest"]) for r in empty["FriendsLB"]] == [(1, 0)]
    assert [d["EventID"] for d in game.event_data(event_id, -1)] == [event_id, 0]

    assert game.submit(daily, 1, 277088)
    assert game.submit(daily, 1, 200000), "a repeat is acknowledged"
    row = game.leaderboard(event_id)["GlobalLB"][0]
    assert row["PersonalBest"] == 277088, "but the first time stands"
    assert row["Presence"] == {"SteamId": MY_STEAM_ID, "Name": ME, "EgonetId": game.principal}
    stage = game.event_data(event_id)[0]["StageData"][0]
    assert (stage["Best"], stage["T1T2BarrierTime"], stage["T2T3BarrierTime"]) == (277088, 277088, 287088)
    after = game.events()[0]
    assert after["EventMeta"]["EventStatus"] == 3
    assert after["StageData"]["Stages"][0]["StageBest"] == 277088

    assert game.results(event_id) == [], "no reward while it is running"
    app.dr1._clock = lambda: time.time() + 2 * 86400
    [reward] = game.results(event_id, event_id + 4)
    assert reward["OverallTime"] == 277088
    assert reward["TierResult"] == {"ActCredReward": 15000, "TierID": 0}


def test_bad_submissions_are_not_stored(local: Tuple[App, Game]) -> None:
    app, game = local
    daily = game.events()[0]
    event_id = daily["EventMeta"]["EventId"]
    assert not game.submit(daily, 2, 100000)
    assert not game.submit(daily, 1, 0)
    wrong_car = {**daily, "Restrictions": {"VehicleIDs": [{"ID": 1}]}}
    assert not game.submit(wrong_car, 1, 100000)
    assert not game.submit({**daily, "EventMeta": {"EventId": 393209}}, 1, 100000)
    app.dr1._clock = lambda: time.time() + 2 * 86400
    assert not game.submit(daily, 1, 100000)
    assert game.leaderboard(event_id)["GlobalLBCount"] == 0


@pytest.mark.parametrize("cumulative", [False, True])
def test_later_stages_count_the_same_however_the_game_reports_them(
        local: Tuple[App, Game], cumulative: bool) -> None:
    _, game = local
    weekly = game.events()[1]
    event_id = weekly["EventMeta"]["EventId"]
    total = 0
    for stage, own in zip(weekly["StageData"]["Stages"][:3], (400000, 150000, 160000)):
        total += own
        data = {k: Int64(0) for k in TIMING} | {"OverallTime": Int64(own)}
        game.call("PrototypeDeltaTiming.SubmitTimingData", {
            "Data": data, "TrackId": stage["TrackModelId"], "VehicleClassId": 71,
            "WeatherId": 1, "LightingId": 2})
        assert game.submit(weekly, stage["StageId"], total if cumulative else own)
    bests = [s["Best"] for s in game.event_data(event_id)[0]["StageData"]]
    assert bests == [400000, 550000, 710000, 0, 0, 0]
    stages = game.events()[1]["StageData"]["Stages"]
    assert [s["StageBest"] for s in stages] == [400000, 150000, 160000, 0, 0, 0]
    assert game.events()[1]["EventMeta"]["EventStatus"] == 0, "three stages to go"


def _finish(game: Game, stage: Dict[str, Any], own_ms: int) -> None:
    """The split data the game sends at the end of a stage."""
    data = {k: Int64(0) for k in TIMING} | {"OverallTime": Int64(own_ms)}
    game.call("PrototypeDeltaTiming.SubmitTimingData", {
        "Data": data, "TrackId": stage["TrackModelId"], "VehicleClassId": 71,
        "WeatherId": 1, "LightingId": 2})


def _load_stage(game: Game, stage: Dict[str, Any]) -> None:
    game.call("PrototypeDeltaTiming.GetDeltaTime", {
        "TrackId": stage["TrackModelId"], "VehicleClassId": 71, "WeatherId": 1, "LightingId": 2},
        {"Data": TIMING})


@pytest.mark.parametrize("submitted", [900000, 400000 + 900000])
def test_a_retirement_ignores_an_earlier_run_of_the_same_track(
        local: Tuple[App, Game], submitted: int) -> None:
    """A retirement sends no split data, whichever way totals are reported."""
    _, game = local
    weekly = game.events()[1]
    first, second = weekly["StageData"]["Stages"][:2]
    assert game.submit(weekly, 1, 400000)
    _load_stage(game, second)
    _finish(game, second, 200000)       # practice, not submitted
    _load_stage(game, second)
    assert game.submit(weekly, 2, submitted)
    assert game.events()[1]["StageData"]["Stages"][1]["StageBest"] == 900000


def test_old_split_data_does_not_change_a_finished_stage(local: Tuple[App, Game]) -> None:
    _, game = local
    weekly = game.events()[1]
    second = weekly["StageData"]["Stages"][1]
    assert game.submit(weekly, 1, 400000)
    _finish(game, second, 200000)
    _load_stage(game, second)
    assert game.submit(weekly, 2, 610000)
    assert game.events()[1]["StageData"]["Stages"][1]["StageBest"] == 610000


def test_a_stage_without_the_one_before_is_refused(local: Tuple[App, Game]) -> None:
    app, game = local
    weekly = game.events()[1]
    assert not game.submit(weekly, 2, 100000)
    assert app.dr1._local_entries.get(weekly["EventMeta"]["EventId"], []) == []


def test_leaderboard_pages(local: Tuple[App, Game]) -> None:
    app, game = local
    game.login()
    daily = game.events()[0]
    event_id = daily["EventMeta"]["EventId"]
    others = app.dr1._local_entries.setdefault(event_id, [])
    for i in range(126):
        dr1_events.record_stage(others, f"p{i}", 1, 100000 + i * 1000, 1)
    assert [r["Rank"] for r in game.leaderboard(event_id)["GlobalLB"]] == list(range(1, 51))
    game.submit(daily, 1, 210500)
    # RaceNet: rank 112 of 127 got rows 87 to 127.
    around = game.leaderboard(event_id)
    assert [r["Rank"] for r in around["GlobalLB"]] == list(range(87, 128))
    mine = next(r for r in around["GlobalLB"] if r["Presence"]["Name"] == ME)
    assert (mine["Rank"], mine["TimeDiff"]) == (112, 110500)
    assert game.event_data(event_id)[0]["StageData"][0]["Percentile"] == 88
    page = game.leaderboard(event_id, top=30)
    assert [r["Rank"] for r in page["GlobalLB"]] == list(range(30, 80))
    assert page["FriendsLB"] == []


# ---------------------------------------------------------------------------
# Events, through the website
# ---------------------------------------------------------------------------

def test_two_players_share_leaderboards_through_the_website(
        online: Tuple[Game, Game], web_app: Any) -> None:
    me, rival = online
    daily = me.events()[0]
    event_id = daily["EventMeta"]["EventId"]
    assert rival.events()[0]["EventMeta"]["EventId"] == event_id
    rival.leaderboard(event_id)             # links the rival's Steam ID
    assert rival.submit(daily, 1, 250000)
    assert me.submit(daily, 1, 260000)

    stranger = (76561197960265731, "Not On DirtForever")
    board = me.leaderboard(event_id, friends=(stranger, (RIVAL_STEAM_ID, RIVAL)))
    assert [(r["Presence"]["Name"], r["Rank"], r["PersonalBest"], r["TimeDiff"])
            for r in board["FriendsLB"]] == [
        (RIVAL, 1, 250000, 0), (ME, 2, 260000, 10000), (stranger[1], 3, 0, 0)]
    assert board["FriendsLB"][2]["Presence"]["EgonetId"] == -1
    assert [(r["Presence"]["Name"], r["PersonalBest"], r["Nationality"])
            for r in board["GlobalLB"]] == [("rival", 250000, 2), ("sgt", 260000, 2)]
    assert board["GlobalLB"][1]["Presence"]["EgonetId"] == me.principal
    assert me.events()[0]["EventMeta"]["EventStatus"] == 3

    stored = (web_app.data_dir / "dr1_results" / f"{event_id}.json").read_text()
    assert "7656" not in stored and stranger[1] not in stored
    assert not list((web_app.data_dir / "results").glob("*")), "DR2 results untouched"
    assert not list((web_app.data_dir / "dr1_results").glob("*.tmp"))


def test_an_unreachable_website_empties_the_events_page(tmp_path: Path) -> None:
    app = App(data_root=tmp_path / "data", capture_root=tmp_path / "captures",
              api_url="http://127.0.0.1:9", api_token="df_x")
    for port in _serve(app):
        game = Game(port, ME, MY_STEAM_ID)
        game.login()
        events = game.events()
        assert [e["EventMeta"]["EventId"] for e in events] == [-1] * 6
        assert game.leaderboard(7399730)["GlobalLBCount"] == 0


def test_results_wait_for_the_website_to_come_back(online: Tuple[Game, Game], web_app: Any,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    game, _ = online
    weekly = game.events()[1]
    event_id = weekly["EventMeta"]["EventId"]
    web = web_app._module
    down = [True]

    def outage() -> Any:
        return ("down", 503) if down[0] else None

    monkeypatch.setitem(web.app.before_request_funcs, None,
                        [outage, *web.app.before_request_funcs.get(None, [])])
    assert game.submit(weekly, 1, 400000)
    assert game.submit(weekly, 2, 150000)
    game.call("LoginService.Tick")
    down[0] = False
    assert game.event_data(event_id)[0]["StageData"][0]["Best"] == 0, "nothing sent yet"
    game.call("LoginService.Tick")
    deadline = time.time() + 10         # the tick only starts the sending
    while not game.event_data(event_id)[0]["StageData"][1]["Best"] and time.time() < deadline:
        time.sleep(0.02)
    assert [s["Best"] for s in game.event_data(event_id)[0]["StageData"]][:3] == [400000, 550000, 0]
    assert game.submit(weekly, 3, 160000)
    assert not game.submit(weekly, 5, 1000), "refused for good, so not kept"
    assert game.submit(weekly, 4, 170000)
    assert [s["Best"] for s in game.event_data(event_id)[0]["StageData"]] == [
        400000, 550000, 710000, 880000, 0, 0]


def test_a_cut_off_results_file_only_empties_its_own_board(
        online: Tuple[Game, Game], web_app: Any) -> None:
    game, _ = online
    events = game.events()
    assert game.submit(events[0], 1, 250000)
    assert game.submit(events[4], 1, 260000)
    ids = [e["EventMeta"]["EventId"] for e in events]
    (web_app.data_dir / "dr1_results" / f"{ids[0]}.json").write_text('{"event_id": 7, "entr')
    after = game.events()
    assert [e["EventMeta"]["EventId"] for e in after] == ids
    assert [e["EventMeta"]["EventStatus"] for e in after] == [0, 0, 0, 1, 3, 0]
    # The next result starts the file over and keeps the broken one.
    assert game.submit(events[0], 1, 270000)
    assert game.events()[0]["EventMeta"]["EventStatus"] == 3
    [broken] = (web_app.data_dir / "dr1_results").glob("*.broken-*")
    assert broken.read_text() == '{"event_id": 7, "entr'


def test_a_silent_website_does_not_hold_up_the_game(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It accepts connections and never answers, so each call would take 10 s."""
    monkeypatch.setattr("dr2server.dr1._SUBMIT_WAIT_SECONDS", 0.2)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        app = App(data_root=tmp_path / "data", capture_root=tmp_path / "captures",
                  api_url=f"http://127.0.0.1:{silent.getsockname()[1]}", api_token="df_x")
        app.dispatcher._my_username = "sgt"
        events = [e for e in dr1_events.active_events(time.time()) if e["slot"] in (1, 2)]
        for port in _serve(app):
            game = Game(port, ME, MY_STEAM_ID)
            started = time.monotonic()
            for event in events:
                assert game.submit({"EventMeta": {"EventId": event["id"]},
                                    "Restrictions": {"VehicleIDs": []}}, 1, 400000)
            game.call("LoginService.Tick")
            assert time.monotonic() - started < 3
            assert [s.event_id for s in app.dr1._unsent] == [e["id"] for e in events]


class _FakeWebsite:
    """Stands in for DirtForeverClient with scripted replies."""
    api_token = "df_x"

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.sent: List[Tuple[int, int]] = []

    def get_dr1_event(self, event_id: int) -> Dict[str, Any]:
        event = dr1_events.build_event(event_id)
        assert event is not None
        return {"event": event, "entries": []}

    def submit_dr1_stage(self, event_id: int, **result: Any) -> Any:
        self.sent.append((event_id, result["stage_id"]))
        return self.replies.pop(0)


def _send_all(service: Dr1Service) -> None:
    sender = service._start_sending()
    if sender is not None:
        sender.join(10)


def _submit(service: Dr1Service, event_id: int, stage_id: int = 1) -> bool:
    reply = service.handle("AsyncChallenge.SubmitResult", {
        "EventId": event_id, "StageId": stage_id, "TimeMS": 400000, "VehicleId": 396})
    assert reply.result == 0 and reply.body is not None
    return reply.body["EventValid"]


def test_only_a_clear_answer_settles_a_result() -> None:
    weekly = dr1_events.active_events(time.time())[1]["id"]
    website = _FakeWebsite(None, {}, ["not ours"], {"ok": False}, {"ok": True})
    service = Dr1Service(get_client=lambda: website, get_username=lambda: "sgt")  # type: ignore[arg-type,return-value]
    assert _submit(service, weekly)
    for waiting in (1, 1, 1, 0):
        assert len(service._unsent) == 1
        _send_all(service)
        assert len(service._unsent) == waiting


def test_sending_recovers_when_a_thread_cannot_start(monkeypatch: pytest.MonkeyPatch) -> None:
    weekly = dr1_events.active_events(time.time())[1]["id"]
    website = _FakeWebsite({"ok": True}, {"ok": True})
    service = Dr1Service(get_client=lambda: website, get_username=lambda: "sgt")  # type: ignore[arg-type,return-value]

    def fail(thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail)
        assert service.handle("AsyncChallenge.SubmitResult", {
            "EventId": weekly, "StageId": 1, "TimeMS": 400000}).result == 1
    assert _submit(service, weekly, 2)
    assert website.sent == [(weekly, 1), (weekly, 2)]


def test_one_stuck_event_does_not_block_another() -> None:
    _, weekly, monthly = [e["id"] for e in dr1_events.active_events(time.time())[:3]]
    website = _FakeWebsite(None, None, None, {"ok": True}, None)
    service = Dr1Service(get_client=lambda: website, get_username=lambda: "sgt")  # type: ignore[arg-type,return-value]
    _submit(service, weekly)
    _submit(service, weekly, 2)
    _submit(service, monthly)
    _send_all(service)
    assert website.sent == [(weekly, 1)] * 3 + [(monthly, 1), (weekly, 1)]
    assert [(s.event_id, s.stage_id) for s in service._unsent] == [(weekly, 1), (weekly, 2)]


def test_the_website_decides_when_an_event_is_over() -> None:
    """A PC clock that is ahead must not refuse a result, but a result that
    never gets an answer is dropped once the event is over."""
    daily = dr1_events.active_events(time.time())[0]["id"]
    website = _FakeWebsite({"ok": True}, None)
    service = Dr1Service(get_client=lambda: website, get_username=lambda: "sgt",  # type: ignore[arg-type,return-value]
                         clock=lambda: time.time() + 3 * 86400)
    assert _submit(service, daily)
    assert not _submit(service, daily)
    assert service._unsent == []


def test_website_rejects_bad_calls(online: Tuple[Game, Game], web_app: Any) -> None:
    client = web_app._module.app.test_client()
    auth = {"Authorization": "Bearer df_sgt"}
    assert client.get("/api/game/dr1/events").status_code == 401
    assert client.get("/api/game/dr1/events/393209", headers=auth).status_code == 404
    [daily] = [e for e in dr1_events.active_events(time.time()) if e["slot"] == 0]
    good = {"event_id": daily["id"], "stage_id": 1, "time_ms": 1000,
            "vehicle_id": daily["vehicle_ids"][0]}
    url = "/api/game/dr1/stage-complete"
    for bad in ({"time_ms": -1}, {"stage_id": 9}, {"vehicle_id": 5},
                {"nationality_id": 99999}, {"vehicle_id": 2 ** 40}):
        reply = client.post(url, headers=auth, json={**good, **bad})
        # Not an HTTP error: that would make the game server try again.
        assert reply.status_code == 200 and reply.json["ok"] is False and reply.json["error"], bad
    for malformed in ([], None, {**good, "time_ms": "x"}, {**good, "time_ms": float("inf")}):
        assert client.post(url, headers=auth, json=malformed).status_code == 400, malformed
    assert not list((web_app.data_dir / "dr1_results").glob("*.json"))
    assert client.post(url, headers=auth, json=good).json == {"ok": True}
    assert client.post("/api/game/dr1/steam-id", headers=auth, json=[1]).status_code == 400
    for bad_id in ("", "123", "76561197960265729; x"):
        assert client.post("/api/game/dr1/steam-id", headers=auth,
                           json={"steam_id": bad_id}).status_code == 400


def test_simultaneous_first_finishers_are_all_stored(online: Tuple[Game, Game], web_app: Any) -> None:
    [weekly] = [e for e in dr1_events.active_events(time.time()) if e["slot"] == 1]
    users = [f"racer{i}" for i in range(12)]
    for user in users:
        web_app.seed_user(user, game_token=f"df_{user}")
    codes = []

    def finish(user: str) -> None:
        reply = web_app._module.app.test_client().post(
            "/api/game/dr1/stage-complete", headers={"Authorization": f"Bearer df_{user}"},
            json={"event_id": weekly["id"], "stage_id": 1, "time_ms": 1000, "vehicle_id": 1})
        codes.append(reply.status_code)

    threads = [threading.Thread(target=finish, args=(u,)) for u in users]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [200] * len(users)
    board = web_app._module._dr1_board(weekly)
    assert sorted(e["username"] for e in board["entries"]) == sorted(users)


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def test_the_calendar_matches_racenet() -> None:
    """Expiry times in the captured GetEvents of 2025-09-28 07:32 UTC."""
    events = dr1_events.active_events(1759044743)
    assert {e["slot"]: e["end"] for e in events} == {
        0: 1759053600, 1: 1759140000, 2: 1759312800, 4: 1759053600, 5: 1759140000}


def test_every_event_can_be_rebuilt_and_covers_its_period() -> None:
    start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
    for day in range(800):
        now = (start + timedelta(days=day)).timestamp()
        events = dr1_events.active_events(now)
        assert [e["slot"] for e in events] == [0, 1, 2, 4, 5]
        for e in events:
            assert e["start"] <= now < e["end"]
            assert dr1_events.build_event(e["id"]) == e
            assert 0 < e["id"] < 2 ** 31
        first, second = events[0], events[3]
        assert first["vehicle_ids"] != second["vehicle_ids"]
        assert first["stages"][0]["track_id"] != second["stages"][0]["track_id"]


def test_ids_that_are_not_ours() -> None:
    tuesday = date(2026, 1, 6).toordinal()
    for event_id in (-1, 0, 393209, 2 ** 31 - 1, 2 ** 62, tuesday * 10 + 1, tuesday * 10 + 2,
                     tuesday * 10 + 3, tuesday * 10 + 7):
        event = dr1_events.build_event(event_id)
        # Small ids do decode, to years long before the game.
        assert event is None or event["end"] < 0, event_id


@pytest.mark.parametrize("rank,count,percent", [
    (147, 210, 70), (156, 171, 91), (112, 127, 88), (1, 1, 16)])
def test_percentiles_match_captured_event_data(rank: int, count: int, percent: int) -> None:
    assert dr1_events.percentile(rank, count) == percent


@pytest.mark.parametrize("count,first,second", [
    (136, 45, 90), (210, 70, 140), (103, 34, 68), (177, 59, 118), (4, 1, 2), (2, 1, 1), (1, 1, 1)])
def test_tiers_are_thirds_rounded_down(count: int, first: int, second: int) -> None:
    """The first ranks of 136, 103 and 177 and rank 140 of 210 are captured."""
    rows = [(rank * 20000, {}) for rank in range(1, count + 1)]
    barriers = dr1_events.tier_barriers(rows)
    assert barriers == (first * 20000, second * 20000 if second > first else first * 20000 + 10000)
    tiers = [dr1_events.tier_for(total, barriers) for total, _ in rows]
    assert tiers == [0] * first + [1] * (second - first) + [2] * (count - second)


@pytest.mark.parametrize("rank,count,credits", [(147, 210, 1881), (156, 171, 1251)])
def test_rewards_are_near_the_captured_ones(rank: int, count: int, credits: int) -> None:
    """Near only: the ranks are from submitting, the credits from the final
    board some hours later, which was not captured."""
    tiers = [[15000, 7500], [5000, 3000], [1960, 1000]]
    assert dr1_events.credit_reward(tiers, 2, rank, count) == pytest.approx(credits, abs=20)


def test_exports_drop_telemetry_ids_of_dr1_only() -> None:
    def capture(path: str) -> Dict[str, Any]:
        return {"path": path, "headers": {"X-EgoNet-Function": "DataMining.DataEvent"},
                "body_text": "raw", "body_base64": "raw", "decoded_body": {"Statistics": {"Data": {
                    "EventName": "RACE_End", "DeviceId": "d", "UserId": "u", "TrackingId": "t"}}}}
    clean = sanitize_capture(capture(PATH))
    assert clean["decoded_body"]["Statistics"]["Data"] == {
        "EventName": "RACE_End", "DeviceId": REMOVED, "UserId": REMOVED, "TrackingId": REMOVED}
    assert clean["body_text"] == clean["body_base64"] == REMOVED
    dr2 = capture("/RP17/1.18.0/STEAM/")
    assert sanitize_capture(dr2) == dr2


def test_ghosts_are_not_kept_in_captures(local: Tuple[App, Game]) -> None:
    app, game = local
    game.call("GhostCar.Upload", {"SlotId": Int64(1), "GhostData": b"GHST" * 25000})
    [path] = app.capture_root.glob("*.json")
    assert path.stat().st_size < 2000


def test_exports_drop_steam_ids_and_friends() -> None:
    for method in ("LoginService.Login", "AsyncChallenge.GetLeaderboard"):
        clean = sanitize_capture({
            "headers": {"X-EgoNet-Function": method, "X-EgoNet-SessionID": "A" * 32},
            "body_text": "x", "body_base64": "x", "decoded_body": {"Name": ME},
            "response": {"headers": {}, "body": {"Name": ME}}})
        assert clean["decoded_body"] == clean["body_base64"] == clean["response"]["body"] == REMOVED


def test_a_failing_handler_answers_with_an_error_code() -> None:
    def boom() -> None:
        raise RuntimeError("no client")
    service = Dr1Service(get_client=boom, get_username=lambda: None)  # type: ignore[arg-type,return-value]
    reply = service.handle("AsyncChallenge.GetEvents", {})
    assert (reply.body, reply.result) == (None, 1)
