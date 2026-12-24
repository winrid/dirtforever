"""DiRT Rally (2015) RaceNet backend.

The game talks to the same host as DiRT Rally 2.0 with the same binary
format, but under its own path (``/RP11/STEAM/1.0/``) and with a different
set of methods.  Two method names exist in both games with different answers
(``RaceNet.CheckAccountLinked`` and ``DataMining.DataEvent``), so requests are
told apart by path (:func:`is_dr1_path`) and never reach the DR2 dispatcher.

Field names, order and types follow the RaceNet captures in
https://github.com/ssor0/egonet-server.  The files there are missing their
final byte, so a bool that ends a response is unknown from the bytes alone:
``IsLinked`` and ``EventValid`` are True here because the captured account had
leagues and its submitted times were counted.
"""
from __future__ import annotations

import dataclasses
import hashlib
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from . import dr1_events, dr1_leagues
from .api_client import DirtForeverClient
from .egonet import Int16, Int64, Timestamp, UInt16, UInt32, UInt64
from .models import _val

DR1_PATH_CODE = "RP11"

# Answers RaceNet gave to every captured request.
_VERSION = 8
_CONTENT_MASK = 5
# ExpiryTime of an event slot with nothing in it.
_NO_EXPIRY = 2288912640

# How long a submission waits for the website before the game gets its answer.
_SUBMIT_WAIT_SECONDS = 5.0

_EVENT_OPEN = 0
_EVENT_EMPTY = 1
_EVENT_UPCOMING = 2     # only captured in leagues
_EVENT_DONE = 3

_SPLITS = tuple(f"Split{i}" for i in range(1, 11))
_LOCAL_PLAYER = "Player"


def is_dr1_path(path: str) -> bool:
    return path.strip("/").split("/", 1)[0].upper() == DR1_PATH_CODE


class Dr1Response(NamedTuple):
    """``body`` None is the empty answer RaceNet gave to write-only calls."""
    body: Optional[Dict[str, Any]] = None
    result: int = 0
    headers: Dict[str, str] = {}


class _Board(NamedTuple):
    """An event with everybody's results."""
    event: Dict[str, Any]
    entries: List[Dict[str, Any]]


@dataclasses.dataclass(eq=False)
class _Submission:
    """A stage result as the game sent it."""
    event_id: int
    stage_id: int
    time_ms: int
    timing: Optional[Tuple[int, int]]
    details: Dict[str, Any]
    error: Optional[str] = None     # set once it is refused for good


def _int(params: Dict[str, Any], key: str, default: int = 0) -> int:
    value = _val(params.get(key, default))
    return int(value) if isinstance(value, (int, float)) else default


def _new_session() -> Dict[str, str]:
    """The header RaceNet put on its answers to the two calls that are made
    without a session: GetCurrentVersion and Login."""
    return {"X-EgoNet-SessionID": secrets.token_hex(16).upper()}


def principal_id(username: str) -> int:
    """Stable account id for a player.

    The field is si64 but every captured value is small, so stay in 31 bits.
    """
    return int.from_bytes(hashlib.sha256(username.encode("utf-8")).digest()[:4], "big") & 0x7FFFFFFF


class Dr1Service:
    def __init__(
        self,
        get_client: Callable[[], Optional[DirtForeverClient]],
        get_username: Callable[[], Optional[str]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        # Callables, because the GUI replaces dispatcher.api_client after
        # the App has been built.
        self._get_client = get_client
        self._get_username = get_username
        self._clock = clock
        self._lock = threading.Lock()
        self._steam_name = ""
        self._steam_id = 0
        self._steam_id_sent = False
        # Results when there is no game token: this session only.
        self._local_entries: Dict[int, List[Dict[str, Any]]] = {}
        # (track, class, weather, lighting) -> this session's best splits
        self._best_timing: Dict[Tuple[int, int, int, int], Dict[str, int]] = {}
        # (track, time) of the run just finished, see _stage_time
        self._last_timing: Optional[Tuple[int, int]] = None
        # Results the website has not answered yet, oldest first.
        self._unsent: List[_Submission] = []
        self._sender: Optional[threading.Thread] = None
        # When the league events seen this session end: only the website knows.
        self._league_ends: Dict[int, int] = {}
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Dr1Response]] = {
            "LoginService.GetCurrentVersion": lambda p: Dr1Response(
                {"Version": UInt32(_VERSION)}, headers=_new_session()),
            "LoginService.Login": self._login,
            "LoginService.Tick": self._tick,
            "RaceNet.CheckAccountLinked": lambda p: Dr1Response({"IsLinked": True}),
            "RaceNet.GetContentMask": lambda p: Dr1Response({"ContentMask": _CONTENT_MASK}),
            "RaceNetGiftService.GetGifts":
                lambda p: Dr1Response({"GiftCount": 0, "Credits": 0, "Miles": 0}),
            "DataMining.DataEvent": lambda p: Dr1Response(headers={"X-EgoNet-RaceNet": "1"}),
            # RaceNet used ghosts for a website feature only; the game never
            # asks for one back.
            "GhostCar.Upload": self._ack,
            "PrototypeDeltaTiming.SubmitTimingData": self._submit_timing,
            "PrototypeDeltaTiming.GetDeltaTime": self._get_delta_time,
            "AsyncChallenge.GetEvents": self._get_events,
            "AsyncChallenge.GetEventData": self._get_event_data,
            "AsyncChallenge.GetLeaderboard": self._get_leaderboard,
            "AsyncChallenge.SubmitResult": self._submit_result,
            "AsyncChallenge.GetResults": self._get_results,
            "Leagues.GetLeagueFixtures": self._get_league_fixtures,
            "Leagues.GetLeagueStandings": self._get_league_standings,
            # Captured once, failing like this for an event that was replaced.
            "Leagues.GetSeasonByEventId": lambda p: Dr1Response(result=1),
            # In the game's list of methods but never captured.  Fails too,
            # as an answer in a made-up format could crash the game.
            "Leagues.GetPreviousLeagueEvents": lambda p: Dr1Response(result=1),
        }

    def handle(self, method: str, params: Dict[str, Any]) -> Dr1Response:
        handler = self._handlers.get(method)
        if handler is None:
            print(f"[DR1] no handler for {method}, answering with an empty success")
            return Dr1Response()
        try:
            return handler(params)
        except Exception as exc:
            print(f"[DR1] {method} failed: {exc!r}")
            return Dr1Response(result=1)

    @staticmethod
    def _ack(params: Dict[str, Any]) -> Dr1Response:
        return Dr1Response()

    # ------------------------------------------------------------------
    # Player
    # ------------------------------------------------------------------

    def _client(self) -> Optional[DirtForeverClient]:
        """The website client, or None to run on local results."""
        client = self._get_client()
        return client if client is not None and client.api_token else None

    def _me(self) -> str:
        """The username results are stored under; '' when it is unknown."""
        if self._client() is None:
            return self._steam_name or _LOCAL_PLAYER
        return self._get_username() or ""

    def _login(self, params: Dict[str, Any]) -> Dr1Response:
        name = params.get("Name")
        self._steam_name = name if isinstance(name, str) else ""
        self._steam_id_sent = False
        return Dr1Response(
            {
                "PrincipalId": Int64(principal_id(self._me())),
                "Name": self._steam_name,
                "XUID": UInt64(0),
                # Only Codemasters can decrypt the ticket.  The real id turns
                # up in the first leaderboard request (_learn_steam_id).
                "SteamId": UInt64(self._steam_id),
                "SubjectId": UInt64(0),
                "OculusId": UInt64(0),
            },
            headers=_new_session(),
        )

    def _learn_steam_id(self, presence: List[Dict[str, Any]]) -> None:
        """Pick the player out of the friends list the game sends.

        The list is the player's Steam friends with the player last.  Only
        the player's own id goes to the website, where it lets their friends
        find them on the friends leaderboard.
        """
        if not self._steam_name:
            return
        for person in reversed(presence):
            if person.get("Name") == self._steam_name:
                self._steam_id = _int(person, "SteamId")
                break
        client = self._client()
        if self._steam_id and client is not None and not self._steam_id_sent:
            self._steam_id_sent = client.set_dr1_steam_id(self._steam_id)

    # ------------------------------------------------------------------
    # Events and results storage
    # ------------------------------------------------------------------

    def _active_boards(self) -> List[_Board]:
        """Running events in slot order; empty when the website is down."""
        client = self._client()
        if client is not None:
            return [_Board(b["event"], b["entries"]) for b in client.get_dr1_events()]
        with self._lock:
            return [_Board(e, list(self._local_entries.get(e["id"], [])))
                    for e in dr1_events.active_events(self._clock())]

    def _board(self, event_id: int) -> Optional[_Board]:
        if event_id <= 0:
            return None
        client = self._client()
        if client is not None:
            found = client.get_dr1_event(event_id)
            return _Board(found["event"], found["entries"]) if found else None
        event = dr1_events.build_event(event_id)
        if event is None or event["start"] > self._clock():
            return None
        with self._lock:
            return _Board(event, list(self._local_entries.get(event_id, [])))

    def _my_entry(self, board: _Board) -> Optional[Dict[str, Any]]:
        me = self._me()
        return next((e for e in board.entries if e["username"] == me), None)

    # ------------------------------------------------------------------
    # AsyncChallenge
    # ------------------------------------------------------------------

    def _get_events(self, params: Dict[str, Any]) -> Dr1Response:
        by_slot = {b.event["slot"]: b for b in self._active_boards()}
        return Dr1Response({
            "CurTime": Timestamp(int(self._clock())),
            "EventDescs": [
                self._event_desc(by_slot[slot]) if slot in by_slot else _empty_event_desc(slot)
                for slot in range(dr1_events.SLOT_COUNT)
            ],
        })

    def _event_desc(self, board: _Board, upcoming: bool = False) -> Dict[str, Any]:
        event = board.event
        mine = self._my_entry(board)
        # In a league a retirement ends the event: RaceNet sent "done" after
        # one in the first of two stages.  Not captured for the other events.
        done = mine is not None and (
            dr1_events.total_after(mine, len(event["stages"])) is not None
            or (event["slot"] == dr1_leagues.SLOT_LEAGUE and dr1_events.has_retired(mine)))
        stages = [
            {
                "StageId": i,
                "TrackModelId": s["track_id"],
                "TimeOfDayId": s["time_of_day_id"],
                "WeatherId": s["weather_id"],
                "HasServiceArea": bool(s["service"]),
                "StageBest": Int64(dr1_events.stage_best(board.entries, i)),
                "TargetTime": _timing({}),
                "Difficulty": Int16(0),
                "HeatLaps": Int16(0),
                "SemiLaps": Int16(0),
                "FinalLaps": Int16(0),
                "GameOptions": UInt16(s["options"]),
            }
            for i, s in enumerate(event["stages"], 1)
        ]
        return {
            "EventMeta": {
                "EventId": event["id"],
                "Name": event["name"],
                "GameModeId": event["game_mode"],
                # Before an event RaceNet sent the time it starts.
                "ExpiryTime": Timestamp(event["start"] if upcoming else event["end"]),
                "EventType": event["slot"],
                "PersonalBest": Int64(0),   # 0 even after a finish
                "SponsorIDs": _ids([0] * 5),
                "EventRestart": False,
                "StageRestart": False,
                "PromoEventAd": "",
                "EventStatus": (_EVENT_UPCOMING if upcoming else
                                _EVENT_DONE if done else _EVENT_OPEN),
                "EventCompType": Int16(0),
                "GameOptions": UInt16(event["options"]),
            },
            "StageData": {
                "CountryDBID": 0,
                "TotalStages": UInt32(len(stages)),
                "AvailableStages": UInt32(len(stages)),
                "Stages": stages,
            },
            "Restrictions": _restrictions(event["vehicle_ids"], event["vehicle_class_ids"]),
            "Rewards": _rewards(event["tiers"], numbered=False),
        }

    def _get_event_data(self, params: Dict[str, Any]) -> Dr1Response:
        active = {b.event["id"]: b for b in self._active_boards()}
        out = []
        for raw in params.get("EventIDs") or []:
            event_id = int(_val(raw))
            board = active.get(event_id) or self._board(event_id)
            if board is None:
                out.append({"EventID": Int64(0), "StageData": []})
                continue
            out.append({
                "EventID": Int64(event_id),
                "StageData": [self._stage_data(board, i)
                              for i in range(1, len(board.event["stages"]) + 1)],
            })
        return Dr1Response({"results": {"OverallData": out}})

    def _stage_data(self, board: _Board, stage_id: int) -> Dict[str, Any]:
        rows = dr1_events.standings(board.entries, stage_id)
        rank, best = self._my_position(rows)
        first, second = dr1_events.tier_barriers(rows)
        return {
            "StageID": Int64(stage_id),
            "Best": Int64(best),
            "DeltaBest": Int64(0),
            "Percentile": dr1_events.percentile(rank, len(rows)) if rank else 0,
            "DeltaPercentile": 0,
            "T1T2BarrierTime": Int64(first),
            "T2T3BarrierTime": Int64(second),
        }

    def _my_position(self, rows: List[Tuple[int, Dict[str, Any]]]) -> Tuple[int, int]:
        """The player's (rank, total) in ``rows``, (0, 0) when not in it."""
        me = self._me()
        return next(((i, total) for i, (total, e) in enumerate(rows, 1)
                     if e["username"] == me), (0, 0))

    def _get_leaderboard(self, params: Dict[str, Any]) -> Dr1Response:
        presence = [p for p in params.get("Presence") or [] if isinstance(p, dict)]
        self._learn_steam_id(presence)
        board = self._board(_int(params, "EventId"))
        rows = dr1_events.standings(board.entries, _int(params, "StageId", 1)) if board else []
        top = _int(params, "TopRank")
        count = max(1, min(_int(params, "NumResults", 50), 100))
        # The first page comes with the friends list; later pages do not.
        friends = self._friend_rows(presence, rows) if top <= 1 else []
        if top <= 0:
            # "Show me": a page around the player, or the top without a time.
            top = max(1, self._my_position(rows)[0] - count // 2)
        page = rows[top - 1:top - 1 + count]
        me = self._me()
        return Dr1Response({
            "FriendsLB": friends,
            "FriendLBCount": len(friends),
            "GlobalLB": [
                _leaderboard_row(
                    self._steam_id if e["username"] == me else int(e.get("steam_id") or 0),
                    e["username"], principal_id(e["username"]), rank,
                    entry=e, total=total, leader=rows[0][0])
                for rank, (total, e) in enumerate(page, top)
            ],
            "GlobalLBCount": len(rows),
        })

    def _friend_rows(self, presence: List[Dict[str, Any]],
                     rows: List[Tuple[int, Dict[str, Any]]]) -> List[Dict[str, Any]]:
        """Everybody in the friends list: those with a time, the player, the
        rest.  RaceNet sent EgonetId -1 for friends without an account."""
        me = self._me()
        by_steam_id = {int(e["steam_id"]): (total, e) for total, e in rows if e.get("steam_id")}
        mine = next(((total, e) for total, e in rows if e["username"] == me), None)
        if self._steam_id and mine is not None:
            by_steam_id[self._steam_id] = mine
        people = [(_int(p, "SteamId"), str(p.get("Name", ""))) for p in presence]
        timed = sorted((p for p in people if p[0] in by_steam_id),
                       key=lambda p: by_steam_id[p[0]][0])
        untimed = sorted((p for p in people if p[0] not in by_steam_id),
                         key=lambda p: p[0] != self._steam_id)
        out = []
        for rank, (steam_id, name) in enumerate(timed + untimed, 1):
            total, entry = by_steam_id.get(steam_id, (0, None))
            owner = entry["username"] if entry else me if steam_id == self._steam_id else None
            out.append(_leaderboard_row(
                steam_id, name, principal_id(owner) if owner else -1, rank, entry=entry, total=total,
                leader=by_steam_id[timed[0][0]][0] if entry else 0))
        return out

    def _submit_result(self, params: Dict[str, Any]) -> Dr1Response:
        submission = _Submission(
            event_id=_int(params, "EventId"),
            stage_id=_int(params, "StageId"),
            time_ms=_int(params, "TimeMS"),
            timing=self._last_timing,
            details={
                "vehicle_id": _int(params, "VehicleId"),
                "nationality_id": _int(params, "NationalityId"),
                "using_wheel": bool(params.get("UsingWheel", False)),
                "using_assists": bool(params.get("UsingAssists", False)),
            })
        self._last_timing = None
        with self._lock:
            self._unsent.append(submission)
        sender = self._start_sending()
        if sender is not None:
            sender.join(_SUBMIT_WAIT_SECONDS)
        # A result that is still waiting for the website counts as valid.
        return Dr1Response({"EventValid": submission.error is None})

    def _tick(self, params: Dict[str, Any]) -> Dr1Response:
        """The game calls this every 30 seconds."""
        self._start_sending()
        return Dr1Response()

    def _start_sending(self) -> Optional[threading.Thread]:
        """Send waiting results in the background; None when there are none.

        The game reports a stage once.  If the website cannot be reached then,
        the result waits here, because without it no later stage would count.
        In the background, so a slow website does not hold up the game.
        """
        with self._lock:
            if self._sender is None and self._unsent:
                sender = threading.Thread(target=self._send_waiting, daemon=True)
                sender.start()      # may raise, so only then remember it
                self._sender = sender
            return self._sender

    def _send_waiting(self) -> None:
        """Store results until none are left or one gets no answer."""
        while True:
            with self._lock:
                if not self._unsent:
                    self._sender = None
                    return
                s = self._unsent[0]
            try:
                answered, error = self._store(s)
            except Exception as exc:
                print(f"[DR1] storing a result failed: {exc!r}")
                answered, error = False, None
            if not answered and self._is_over(s.event_id):
                answered, error = True, "event is not running"
            print(f"[DR1] event {s.event_id} stage {s.stage_id}: "
                  + ("no answer from the website, will retry" if not answered else
                     f"NOT SAVED, {error}" if error else "saved"))
            with self._lock:
                if answered:
                    s.error = error
                    self._unsent.pop(0)
                    continue
                # Let another event go first next time, stages kept in order.
                self._unsent.sort(key=lambda u: u.event_id == s.event_id)
                self._sender = None
                return

    def _is_over(self, event_id: int) -> bool:
        if dr1_leagues.season_of_event(event_id) is not None:
            end = self._league_ends.get(event_id)
            return end is not None and self._clock() > end + dr1_events.SUBMIT_GRACE_SECONDS
        event = dr1_events.build_event(event_id) if event_id > 0 else None
        return event is None or self._clock() > event["end"] + dr1_events.SUBMIT_GRACE_SECONDS

    def _store(self, s: _Submission) -> Tuple[bool, Optional[str]]:
        """(answered, error); not answered means worth another try."""
        client = self._client()
        board = self._board(s.event_id)
        if board is None:
            return client is None, "no such event"
        time_ms = self._stage_time(board, s)
        if client is not None:
            # The website's clock and calendar decide, not this PC's.
            reply = client.submit_dr1_stage(s.event_id, stage_id=s.stage_id, time_ms=time_ms,
                                            **s.details)
            if reply is not None and reply.get("ok") is True:
                return True, None
            if reply is not None and reply.get("ok") is False and reply.get("error"):
                return True, str(reply["error"])
            return False, None
        error = dr1_events.submission_error(
            board.event, s.stage_id, time_ms, s.details["vehicle_id"],
            s.details["nationality_id"], self._clock())
        if error is None:
            with self._lock:
                error = dr1_events.record_stage(
                    self._local_entries.setdefault(s.event_id, []), self._me(),
                    s.stage_id, time_ms, **s.details)
        return True, error

    def _stage_time(self, board: _Board, s: _Submission) -> int:
        """The time of the stage alone, from a submitted ``TimeMS``.

        Only single-stage events were captured, so it is not known whether
        later stages submit their own time or the running total.  The timing
        data the game sends moments earlier is always the stage's own time,
        which settles it.  A retirement sends none, but has a fixed time.
        """
        stage_id, time_ms = s.stage_id, s.time_ms
        mine = self._my_entry(board)
        before = dr1_events.total_after(mine, stage_id - 1) if mine and stage_id > 1 else None
        if not before or stage_id > len(board.event["stages"]) or time_ms in dr1_events.RETIREMENT_MS:
            return time_ms
        if time_ms - before in dr1_events.RETIREMENT_MS:
            return time_ms - before
        if s.timing is None:
            return time_ms
        track, own_ms = s.timing
        if track != board.event["stages"][stage_id - 1]["track_id"]:
            return time_ms
        if abs(time_ms - (before + own_ms)) < abs(time_ms - own_ms):
            return time_ms - before
        return time_ms

    def _get_results(self, params: Dict[str, Any]) -> Dr1Response:
        """Rewards for finished events.  Those not entered are left out."""
        out = []
        for raw in params.get("EventIds") or []:
            event_id = int(_val(raw))
            board = self._board(event_id)
            if board is None or board.event["end"] > self._clock():
                continue
            rows = dr1_events.standings(board.entries, len(board.event["stages"]))
            rank, total = self._my_position(rows)
            if not rank:
                continue
            barriers = dr1_events.tier_barriers(rows)
            tier = dr1_events.tier_for(total, barriers)
            tiers = board.event["tiers"]
            out.append({
                "EventId": event_id,
                "OverallTime": Int64(total),
                "Percent": float(dr1_events.percentile(rank, len(rows))),
                "TargetPercent": 0.0,
                "TierResult": {
                    "ActCredReward": dr1_events.credit_reward(tiers, tier, rank, len(rows)),
                    "TierID": tier,
                },
                "T1T2BarrierTime": Int64(barriers[0]),
                "T2T3BarrierTime": Int64(barriers[1]),
                "EventTargetTime": Int64(0),
                "Rewards": _rewards(tiers, numbered=True),
            })
        return Dr1Response({"Results": {"Results": out}})

    # ------------------------------------------------------------------
    # Leagues: the player's clubs on dirtforever.net
    # ------------------------------------------------------------------

    def _leagues(self) -> List[Dict[str, Any]]:
        """Empty without a game token: clubs only exist on the website."""
        client = self._client()
        return client.get_dr1_leagues() if client is not None else []

    def _get_league_fixtures(self, params: Dict[str, Any]) -> Dr1Response:
        return Dr1Response({"Fixtures": [self._fixture(league) for league in self._leagues()]})

    def _fixture(self, league: Dict[str, Any]) -> Dict[str, Any]:
        creator, found = league["creator"], league["board"]
        if found:
            self._league_ends[int(found["event"]["id"])] = int(found["event"]["end"])
        if creator is None:
            season_creator: Dict[str, Any] = {"EgonetId": Int64(0), "Name": ""}
        else:
            season_creator = self._presence(creator)
        # Every capture has 0 here, with no points scored by anyone.
        rank = next((i for i, row in enumerate(league["standings"], 1)
                     if row["username"] == self._me() and row["points"]), 0)
        return {
            "League": {
                "LeagueId": Int64(league["id"]),
                "Name": league["name"],
                "Tag": league["tag"],
                "MemberCount": league["members"],
            },
            "SeasonCreator": season_creator,
            "HasSeason": creator is not None,
            "HasEvent": bool(found),
            "Event": (self._event_desc(_Board(found["event"], found["entries"]),
                                       upcoming=league["upcoming"])
                      if found else _no_league_event()),
            "PlayerRank": rank,
        }

    def _get_league_standings(self, params: Dict[str, Any]) -> Dr1Response:
        league_id = _int(params, "LeagueId")
        season = "previous_standings" if params.get("PreviousSeason") else "standings"
        rows = next((lg[season] for lg in self._leagues() if lg["id"] == league_id), [])
        top = _int(params, "TopRank")
        count = max(1, min(_int(params, "NumResults", 50), 100))
        if top <= 0:
            # As on the leaderboards: a page around the player.
            mine = next((i for i, r in enumerate(rows, 1) if r["username"] == self._me()), 0)
            top = max(1, mine - count // 2)
        return Dr1Response({
            "Entries": [
                {
                    "Rank": rank,
                    "Presence": self._presence(row),
                    "BonusPoints": 0,
                    "PenaltyPoints": 0,
                    "TotalPoints": row["points"],
                }
                for rank, row in enumerate(rows[top - 1:top - 1 + count], top)
            ],
            "TotalEntries": len(rows),
        })

    def _presence(self, person: Dict[str, Any]) -> Dict[str, Any]:
        name = person["username"]
        steam_id = self._steam_id if name == self._me() else 0
        return {
            "SteamId": UInt64(steam_id or int(person.get("steam_id") or 0)),
            "Name": name,
            "EgonetId": Int64(principal_id(name)),
        }

    # ------------------------------------------------------------------
    # Split times
    # ------------------------------------------------------------------

    @staticmethod
    def _timing_key(params: Dict[str, Any]) -> Tuple[int, int, int, int]:
        return (_int(params, "TrackId"), _int(params, "VehicleClassId"),
                _int(params, "WeatherId"), _int(params, "LightingId"))

    def _submit_timing(self, params: Dict[str, Any]) -> Dr1Response:
        data = params.get("Data")
        if isinstance(data, dict):
            times = {k: _int(data, k) for k in ("OverallTime",) + _SPLITS}
            overall = times["OverallTime"]
            if overall > 0:
                key = self._timing_key(params)
                self._last_timing = (key[0], overall)
                best = self._best_timing.get(key)
                if best is None or overall < best["OverallTime"]:
                    self._best_timing[key] = times
        return Dr1Response()

    def _get_delta_time(self, params: Dict[str, Any]) -> Dr1Response:
        """Splits to compare against: the player's best this session.

        Asked while a stage loads, so older timing data for its track is not
        about the run that follows.
        """
        key = self._timing_key(params)
        if self._last_timing is not None and self._last_timing[0] == key[0]:
            self._last_timing = None
        return Dr1Response({"Data": _timing(self._best_timing.get(key, {}))})


# ---------------------------------------------------------------------------
# Wire shapes
# ---------------------------------------------------------------------------

def _timing(times: Dict[str, int]) -> Dict[str, Any]:
    return {k: Int64(times.get(k, 0)) for k in ("OverallTime",) + _SPLITS}


def _ids(values: List[int]) -> List[Dict[str, Any]]:
    return [{"ID": v} for v in values]


def _restrictions(vehicle_ids: List[int], class_ids: List[int]) -> Dict[str, Any]:
    return {
        "VehicleIDs": _ids(vehicle_ids),
        "VehicleClassIDs": _ids(class_ids),
        "MftrCountryIDs": [],
        "DriveTrainIDs": [],
        "ManufacturerIDs": [],
        "MaxBHP": 0,
    }


def _rewards(tiers: List[List[int]], numbered: bool) -> Dict[str, Any]:
    """TierID is 0 throughout GetEvents and 1 to 3 in GetResults."""
    return {"TierRewards": [
        {"TierID": i if numbered else 0, "MaxCredits": most, "MinCredits": least,
         "RewardVehicleID": 0}
        for i, (most, least) in enumerate(tiers, 1)
    ]}


def _empty_event_desc(slot: int) -> Dict[str, Any]:
    return {
        "EventMeta": {
            "EventId": -1,
            "Name": "",
            "GameModeId": -1,
            "ExpiryTime": Timestamp(_NO_EXPIRY),
            "EventType": slot,
            "PersonalBest": Int64(0),
            "SponsorIDs": _ids([0] * 5),
            "EventRestart": False,
            "StageRestart": False,
            "PromoEventAd": "",
            "TextureString": "",
            "EventStatus": _EVENT_EMPTY,
            "EventCompType": Int16(0),
            "GameOptions": UInt16(0),
        },
        "StageData": {
            "CountryDBID": 0,
            "TotalStages": UInt32(0),
            "AvailableStages": UInt32(0),
            "Stages": [],
        },
        "Restrictions": _restrictions([], []),
        "Rewards": _rewards([[0, 0]] * 3, numbered=False),
    }


def _no_league_event() -> Dict[str, Any]:
    """What a league without a running event carries.  Not the same fields as
    an empty slot in GetEvents."""
    return {
        "EventMeta": {
            "EventId": 0,
            "GameModeId": 0,
            "ExpiryTime": Timestamp(_NO_EXPIRY),
            "EventType": 0,
            "PersonalBest": Int64(0),
            "SponsorIDs": [],
            "EventRestart": False,
            "StageRestart": False,
            "EventStatus": 0,
            "EventCompType": Int16(0),
            "GameOptions": UInt16(0),
        },
        "StageData": {
            "CountryDBID": 0,
            "TotalStages": UInt32(0),
            "AvailableStages": UInt32(0),
            "Stages": [],
        },
        "Restrictions": _restrictions([], []),
        "Rewards": {"TierRewards": []},
    }


def _leaderboard_row(steam_id: int, name: str, egonet_id: int, rank: int,
                     entry: Optional[Dict[str, Any]], total: int, leader: int) -> Dict[str, Any]:
    e = entry or {}
    return {
        "Presence": {
            "SteamId": UInt64(steam_id),
            "Name": name,
            "EgonetId": Int64(egonet_id),
        },
        "PersonalBest": Int64(total),
        "TimeDiff": Int64(total - leader),
        "Rank": rank,
        "VehicleId": int(e.get("vehicle_id") or 0),
        "IsFounder": False,
        "IsVIP": False,
        "Nationality": Int16(int(e.get("nationality_id") or 0)),
    }
