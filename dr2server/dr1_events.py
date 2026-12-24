"""DiRT Rally (2015) RaceNet Events: what is on, and how results rank.

Shared by the game server (``dr1.py``, which also uses it on its own when no
dirtforever.net token is configured) and by the website, which is the source
of truth for signed-in players.  Stdlib only, no EgoNet types.

Every id below was served by the real RaceNet between 2025-09-28 and
2025-11-07, taken from the captures in
https://github.com/ssor0/egonet-server (racenet_logs_final/dirt_rally and
racenet_logs_final/dirt_rally_leagues).  Weekly and monthly events are served
as whole captured line-ups because ``Name`` is a key in the game's own
language files that spells out the class and the location; a combination we
made up could show as a raw key.  Daily names are generic, so dailies mix
captured cars with captured (track, time of day, weather) triples.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

# The Events screen has six fixed slots, in this order on the wire.  The
# number is both the position and EventMeta.EventType.
SLOT_DAILY = 0
SLOT_WEEKLY = 1
SLOT_MONTHLY = 2
SLOT_SPECIAL = 3        # RaceNet itself served this one empty in every capture
SLOT_DAILY_2 = 4
SLOT_WEEKLY_2 = 5
SLOT_COUNT = 6
_SERVED_SLOTS = (SLOT_DAILY, SLOT_WEEKLY, SLOT_MONTHLY, SLOT_DAILY_2, SLOT_WEEKLY_2)

RESET_HOUR_UTC = 10     # every captured ExpiryTime is 10:00 UTC

MODE_RALLY = 27
MODE_HILLCLIMB = 31

# Longest time RaceNet listed is 1800000 (a retirement on a long stage).
MAX_STAGE_MS = 60 * 60 * 1000
# Times submitted for a retirement, whatever the clock said.
RETIREMENT_MS = (900000, 1800000)
# A run started just before the reset may be submitted after it.
SUBMIT_GRACE_SECONDS = 2 * 60 * 60

# (TrackModelId, TimeOfDayId, WeatherId)
_Stage = Tuple[int, int, int]
# (MaxCredits, MinCredits) for the top, middle and bottom third
_Tiers = Tuple[Tuple[int, int], Tuple[int, int], Tuple[int, int]]

_TIERS_DAILY: _Tiers = ((15000, 7500), (5000, 3000), (1960, 1000))
_TIERS_DAILY_2: _Tiers = ((20000, 12500), (9000, 6500), (4000, 2000))
_TIERS_WEEKLY: _Tiers = ((50000, 36000), (30000, 18450), (15000, 11800))
_TIERS_WEEKLY_2: _Tiers = ((75000, 47700), (42000, 25500), (20000, 13600))
_TIERS_WEEKLY_2_LONG: _Tiers = ((95000, 67700), (62000, 45500), (20000, 13600))
_TIERS_MONTHLY: _Tiers = ((400000, 272000), (135000, 102000), (65000, 33000))

# (Name, VehicleClassId, tiers, stages)
_LineUp = Tuple[str, int, _Tiers, Tuple[_Stage, ...]]

_WEEKLY: Tuple[_LineUp, ...] = (
    ("lng_dirt_weekly_1980s_rwd_col_de_turini", 71, _TIERS_WEEKLY, (
        (454, 4, 6), (457, 4, 6), (459, 4, 6), (456, 5, 1), (458, 5, 6), (455, 5, 6))),
    ("lng_dirt_weekly_1970s_col_de_turini", 70, _TIERS_WEEKLY, (
        (435, 2, 1), (451, 4, 2), (453, 3, 1), (450, 5, 1), (452, 5, 1), (449, 5, 6))),
    ("lng_dirt_weekly_1980s_rwd_panzerplatte", 71, _TIERS_WEEKLY, (
        (480, 4, 2), (496, 4, 4), (498, 2, 1), (495, 2, 1), (497, 2, 1), (494, 2, 1))),
)

_WEEKLY_2: Tuple[_LineUp, ...] = (
    ("lng_dirt_monthly_wrc_2010s", 76, _TIERS_WEEKLY_2_LONG, (
        (460, 2, 1), (466, 5, 1), (438, 5, 2), (444, 5, 2), (518, 5, 1), (524, 5, 2))),
    ("lng_dirt_weekly_kitcar_ghymno", 86, _TIERS_WEEKLY_2, (
        (467, 6, 1), (469, 6, 1), (466, 3, 1), (465, 5, 1), (468, 5, 1), (470, 5, 1))),
    ("lng_dirt_monthly_kitcar", 86, _TIERS_WEEKLY_2_LONG, (
        (465, 6, 1), (471, 3, 1), (437, 2, 2), (443, 5, 2), (517, 5, 1), (523, 5, 1))),
)

_MONTHLY: Tuple[_LineUp, ...] = (
    ("lng_dirt_monthly_r_4", 85, _TIERS_MONTHLY, (
        (495, 4, 2), (497, 4, 4), (494, 3, 1), (480, 3, 1), (496, 3, 1), (498, 2, 1),
        (513, 2, 1), (515, 2, 1), (512, 2, 1), (511, 2, 1), (514, 3, 1), (516, 3, 1),
        (456, 4, 6), (458, 4, 6), (455, 3, 1), (454, 3, 1), (457, 3, 1), (459, 5, 1),
        (465, 3, 1), (468, 3, 1), (470, 3, 1), (467, 3, 1), (469, 3, 1), (466, 5, 1))),
    ("lng_dirt_monthly_grp_b_4wd", 73, _TIERS_MONTHLY, (
        (517, 2, 1), (520, 4, 2), (522, 4, 6), (519, 4, 6), (521, 5, 1), (518, 5, 6),
        (495, 3, 1), (497, 3, 1), (494, 3, 1), (480, 3, 1), (496, 3, 1), (498, 5, 1),
        (456, 4, 6), (458, 4, 6), (455, 4, 6), (454, 4, 6), (457, 5, 1), (459, 5, 1),
        (513, 2, 1), (515, 3, 1), (512, 3, 1), (511, 3, 1), (514, 3, 1), (516, 3, 1))),
)

# Cars RaceNet put in a one-car daily.
_DAILY_VEHICLES: Tuple[int, ...] = (384, 399, 478, 479, 484, 509, 516)
# Stages RaceNet used in a daily, on top of everything in the line-ups above.
_DAILY_ONLY_STAGES: Tuple[_Stage, ...] = (
    (442, 5, 2), (450, 4, 6), (507, 4, 4), (516, 4, 2), (521, 4, 2), (524, 4, 2))
_DAILY_STAGES: Tuple[_Stage, ...] = tuple(sorted(
    set(_DAILY_ONLY_STAGES).union(*(
        line_up[3] for line_up in _WEEKLY + _WEEKLY_2 + _MONTHLY))))
# The Pikes Peak daily: the only hillclimb event captured.
_HILLCLIMB_STAGE: _Stage = (529, 4, 4)
_HILLCLIMB_VEHICLE = 476
_HILLCLIMB_CLASS = 83
_HILLCLIMB_EVERY = 10   # about one daily in ten


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

def _slot_start(slot: int, day: date) -> date:
    """First day of the period of ``slot`` that contains RaceNet day ``day``."""
    if slot in (SLOT_WEEKLY, SLOT_WEEKLY_2):
        return day - timedelta(days=day.weekday())
    if slot == SLOT_MONTHLY:
        return day.replace(day=1)
    return day


def _slot_end(slot: int, start: date) -> date:
    if slot in (SLOT_WEEKLY, SLOT_WEEKLY_2):
        return start + timedelta(days=7)
    if slot == SLOT_MONTHLY:
        return (start + timedelta(days=32)).replace(day=1)
    return start + timedelta(days=1)


def _reset_epoch(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, RESET_HOUR_UTC,
                        tzinfo=timezone.utc).timestamp())


def _racenet_day(now: float) -> date:
    return (datetime.fromtimestamp(now, timezone.utc)
            - timedelta(hours=RESET_HOUR_UTC)).date()


def event_id_for(slot: int, start: date) -> int:
    """EventId of the event that opens in ``slot`` on ``start``.

    The id alone is enough to rebuild the event, which is how results for a
    finished one are answered.  Ordinals put the ids in the millions, far
    above the ~394000 RaceNet had reached, so they cannot collide with an id
    an old save remembers.
    """
    return start.toordinal() * 10 + slot


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def _pick(event_id: int, what: str, count: int) -> int:
    digest = hashlib.md5(f"dr1-{event_id}-{what}".encode("ascii")).digest()
    return int.from_bytes(digest[:8], "big") % count


def _stage_dicts(stages: Tuple[_Stage, ...], single_options: int) -> List[Dict[str, Any]]:
    """Stages with the service pattern RaceNet used: before every odd stage.

    ``options`` is the per-stage GameOptions bitmask: 7 with service and 0
    without in multi-stage events, and a value per slot for single stages.
    """
    out = []
    for i, (track, tod, weather) in enumerate(stages):
        service = i % 2 == 0
        options = single_options if len(stages) == 1 else (7 if service else 0)
        out.append({"track_id": track, "time_of_day_id": tod, "weather_id": weather,
                    "service": service, "options": options})
    return out


def build_event(event_id: int) -> Optional[Dict[str, Any]]:
    """The event behind ``event_id``, or None when it is not one of ours."""
    if event_id <= 0:
        return None
    slot = event_id % 10
    if slot not in _SERVED_SLOTS:
        return None
    try:
        start = date.fromordinal(event_id // 10)
        end = _slot_end(slot, start)
        start_ts, end_ts = _reset_epoch(start), _reset_epoch(end)
    except (ValueError, OverflowError):
        return None
    if _slot_start(slot, start) != start:
        return None

    event: Dict[str, Any] = {
        "id": event_id, "slot": slot, "start": start_ts, "end": end_ts,
        "game_mode": MODE_RALLY, "options": 12,
        "vehicle_ids": [], "vehicle_class_ids": [],
    }
    if slot in (SLOT_DAILY, SLOT_DAILY_2):
        # Both dailies of a day draw from the first one's hash, with an
        # offset, so they never share a car or a stage.
        base = event_id_for(SLOT_DAILY, start)
        shift = 0 if slot == SLOT_DAILY else 1
        vehicle = _DAILY_VEHICLES[
            (_pick(base, "vehicle", len(_DAILY_VEHICLES)) + shift) % len(_DAILY_VEHICLES)]
        n = len(_DAILY_STAGES)
        index = _pick(base, "stage", n)
        stage = _DAILY_STAGES[index]
        if slot == SLOT_DAILY_2:
            # Neighbours share a track, so step until the track differs.
            other = next(s for k in range(n)
                         for s in (_DAILY_STAGES[(index + n // 2 + k) % n],)
                         if s[0] != stage[0])
            event.update(name="lng_dirt_daily_owners_club", vehicle_ids=[vehicle],
                         tiers=_TIERS_DAILY_2, stages=_stage_dicts((other,), 3))
        elif _pick(base, "hillclimb", _HILLCLIMB_EVERY) == 0:
            event.update(name="lng_dirt_daily_live", game_mode=MODE_HILLCLIMB, options=8,
                         vehicle_ids=[_HILLCLIMB_VEHICLE],
                         vehicle_class_ids=[_HILLCLIMB_CLASS],
                         tiers=_TIERS_DAILY, stages=_stage_dicts((_HILLCLIMB_STAGE,), 1))
        else:
            event.update(name="lng_dirt_daily_live", options=8, vehicle_ids=[vehicle],
                         tiers=_TIERS_DAILY, stages=_stage_dicts((stage,), 1))
    else:
        if slot == SLOT_MONTHLY:
            line_ups, period = _MONTHLY, start.year * 12 + start.month
        else:
            line_ups = _WEEKLY if slot == SLOT_WEEKLY else _WEEKLY_2
            period = start.toordinal() // 7
        name, vehicle_class, tiers, stages = line_ups[period % len(line_ups)]
        event.update(name=name, vehicle_class_ids=[vehicle_class], tiers=tiers,
                     stages=_stage_dicts(stages, 0))
    event["tiers"] = [list(t) for t in event["tiers"]]
    return event


def active_events(now: float) -> List[Dict[str, Any]]:
    """The events running at Unix time ``now``, in slot order."""
    day = _racenet_day(now)
    events = [build_event(event_id_for(slot, _slot_start(slot, day)))
              for slot in _SERVED_SLOTS]
    return [e for e in events if e is not None]


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
# An entry is one player in one event:
#   {"username", "vehicle_id", "nationality_id", "using_wheel",
#    "using_assists", "stages": {"1": time_ms, ...}}

def submission_error(event: Dict[str, Any], stage_id: int, time_ms: int,
                     vehicle_id: int, nationality_id: int, now: float) -> Optional[str]:
    """Why a stage time cannot be accepted, or None when it can."""
    if not event["start"] <= now <= event["end"] + SUBMIT_GRACE_SECONDS:
        return "event is not running"
    if not 1 <= stage_id <= len(event["stages"]):
        return "no such stage"
    if not 0 < time_ms <= MAX_STAGE_MS:
        return "time out of range"
    if not 0 <= vehicle_id <= 0x7FFFFFFF or not 0 <= nationality_id <= 0x7FFF:
        return "id out of range"    # si32 and si16 on the wire
    if event["vehicle_ids"] and vehicle_id not in event["vehicle_ids"]:
        return "vehicle not allowed in this event"
    return None


def record_stage(entries: List[Dict[str, Any]], username: str, stage_id: int,
                 time_ms: int, vehicle_id: int, nationality_id: int = 0,
                 using_wheel: bool = False, using_assists: bool = False) -> Optional[str]:
    """Store a stage time in ``entries``.  Returns why not, or None.

    Events are one attempt per stage, so the first time stands and a repeated
    submission is harmless.  A stage without the ones before it is refused:
    it could never count, as standings are totals.
    """
    entry = next((e for e in entries if e["username"] == username), None)
    if entry is None:
        entry = {"username": username, "stages": {}}
    if total_after(entry, stage_id - 1) is None:
        return "an earlier stage is missing"
    if str(stage_id) in entry["stages"]:
        return None
    if not entry["stages"]:
        entries.append(entry)
    entry["stages"][str(stage_id)] = time_ms
    entry.update(vehicle_id=vehicle_id, nationality_id=nationality_id,
                 using_wheel=using_wheel, using_assists=using_assists)
    return None


def total_after(entry: Dict[str, Any], stage_id: int) -> Optional[int]:
    """Total time over stages 1..``stage_id``, or None when one is missing."""
    times = [entry["stages"].get(str(i)) for i in range(1, stage_id + 1)]
    return None if None in times else sum(times)


def has_retired(entry: Dict[str, Any]) -> bool:
    return any(ms in RETIREMENT_MS for ms in entry["stages"].values())


def standings(entries: List[Dict[str, Any]], stage_id: int) -> List[Tuple[int, Dict[str, Any]]]:
    """``(total_ms, entry)`` after ``stage_id`` stages, fastest first.

    Cumulative, because the T1T2/T2T3 barriers RaceNet sent for stage N of a
    multi-stage event are totals over stages 1..N.
    """
    rows = [(total, e) for e in entries
            for total in (total_after(e, stage_id),) if total is not None]
    rows.sort(key=lambda r: r[0])
    return rows


def stage_best(entries: List[Dict[str, Any]], stage_id: int) -> int:
    """Fastest single run of one stage, 0 when nobody has done it."""
    return min((e["stages"][str(stage_id)] for e in entries
                if str(stage_id) in e["stages"]), default=0)


def tier_barriers(rows: List[Tuple[int, Dict[str, Any]]]) -> Tuple[int, int]:
    """Slowest times that still make the top and the middle third.

    Thirds are rounded down: RaceNet used ranks 45 and 90 of 136, and 34 of
    103.  With nobody on the board both are 0, and with a single time the
    second barrier is that time plus ten seconds, as RaceNet answered.
    """
    n = len(rows)
    if n == 0:
        return 0, 0
    first = rows[max(1, n // 3) - 1][0]
    second = rows[max(1, 2 * n // 3) - 1][0]
    return first, second if second > first else first + 10000


def tier_for(total_ms: int, barriers: Tuple[int, int]) -> int:
    """0, 1 or 2 for the top, middle and bottom third."""
    return 0 if total_ms <= barriers[0] else 1 if total_ms <= barriers[1] else 2


def percentile(rank: int, count: int) -> int:
    """"Top N%" of ``rank`` among ``count``.

    RaceNet sent 88 for 112 of 127, and 16 to a player alone on the board.
    """
    if count == 1:
        return 16
    return 1 if rank <= 1 else 100 * rank // count


def credit_reward(tiers: List[List[int]], tier: int, rank: int, count: int) -> int:
    """Credits for a finish: linear from MaxCredits to MinCredits in its tier."""
    most, least = tiers[tier]
    position = 3 * (rank - 1) / count - tier
    return round(most - (most - least) * min(1.0, max(0.0, position)))
