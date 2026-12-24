"""DiRT Rally (2015) leagues: club championships made on dirtforever.net.

RaceNet had leagues, created on its website, that ran seasons of events.  Here
every club is a league and each of its DR1 championships is a season.  Shared
by the website, which stores them, and the game server (``dr1.py``).  Stdlib
only, no EgoNet types.

Where the ids come from (captures in https://github.com/ssor0/egonet-server):

* Stages: the six rally locations have twelve stages each, both in the game's
  files and in our DR2 table, which re-used them.  47 of the ids were served to
  DR1 by RaceNet, each for the location our table says.
* Conditions: only (time of day, weather) pairs RaceNet served for that
  location.  The labels follow the names the game reports for them
  (``dry``, ``heavy_snow``) and the lighting files of each location.
* Classes: ids RaceNet or the game itself sent for DR1.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import dr1_events
from .game_data import Location, get_verified_routes_for_location

# EventMeta.EventType of a league event.
SLOT_LEAGUE = 7
# (MaxCredits, MinCredits) per third, as RaceNet paid for league events.
_TIERS = ((10, 9), (8, 7), (6, 5))

MAX_EVENTS = 12
MAX_STAGES = 12
MAX_EVENT_HOURS = 14 * 24
MAX_NAME = 60

# Event ids are <season number><two digits>: far above the ids of the RaceNet
# events (dr1_events.event_id_for) and within the si32 the game uses.
MIN_SEASON, MAX_SEASON = 1_000_000, 19_999_999
_EVENTS_PER_SEASON = 100

_TIMES = {2: "Day", 3: "Day (alternate light)", 4: "Overcast", 5: "Night",
          6: "Night (alternate light)"}
_WEATHERS = {1: "Dry", 2: "Wet", 4: "Heavy rain", 6: "Heavy snow"}

_LOCATIONS: Tuple[Tuple[str, Location, Tuple[Tuple[int, int], ...]], ...] = (
    ("Argolis, Greece", Location.GREECE, ((2, 1), (3, 1), (5, 1), (6, 1))),
    ("Baumholder, Germany", Location.GERMANY, ((2, 1), (3, 1), (4, 2), (4, 4), (5, 1))),
    ("Jämsä, Finland", Location.FINLAND, ((2, 1), (3, 1), (4, 2), (4, 4))),
    ("Monte Carlo, Monaco", Location.MONTE_CARLO,
     ((2, 1), (3, 1), (4, 2), (4, 6), (5, 1), (5, 6))),
    ("Powys, Wales", Location.WALES, ((2, 2), (5, 2))),
    ("Värmland, Sweden", Location.SWEDEN,
     ((2, 1), (4, 2), (4, 6), (5, 1), (5, 2), (5, 6))),
)

# location -> [[TrackModelId, name, km], ...]
ROUTES: Dict[str, List[List[Any]]] = {
    name: [list(route) for route in get_verified_routes_for_location(int(location))]
    for name, location, _ in _LOCATIONS
}
# location -> [["<TimeOfDayId>-<WeatherId>", label], ...]
CONDITIONS: Dict[str, List[List[str]]] = {
    name: [[f"{tod}-{weather}", f"{_TIMES[tod]} / {_WEATHERS[weather]}"]
           for tod, weather in pairs]
    for name, _, pairs in _LOCATIONS
}
ANY_CAR = 0
VEHICLE_CLASSES: Dict[int, str] = {
    ANY_CAR: "Any car",
    69: "1960s",
    70: "1970s",
    71: "1980s (RWD)",
    73: "Group B (4WD)",
    86: "F2 Kit Car",
    85: "R4",
    76: "2010s",
}


def league_id(club_id: str) -> int:
    """Stable LeagueId of a club.  31 bits, as the captured one was small."""
    digest = hashlib.sha256(f"dr1-league-{club_id}".encode("utf-8")).digest()
    return (int.from_bytes(digest[:4], "big") & 0x7FFFFFFF) or 1


def league_tag(name: str) -> str:
    """Three capital letters for a club, which has no tag of its own: the
    initials of three words, or else the first letters."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    words = re.findall(r"[A-Z0-9]+", ascii_name.upper())
    letters = "".join(w[0] for w in words) if len(words) >= 3 else "".join(words)
    return letters[:3].ljust(3, "X")


# ---------------------------------------------------------------------------
# Seasons
# ---------------------------------------------------------------------------
# A season is what the website stores for one championship:
#   {"id": int, "club_id", "name", "created_by", "created_at", "start": epoch,
#    "events": [{"location", "vehicle_class_id", "service", "hours",
#                "stages": [{"track_id", "conditions"}]}]}
# Its events follow each other without a gap.

def season_errors(events: Sequence[Dict[str, Any]]) -> List[str]:
    """Why these events cannot be published, worded for the club admin."""
    errors = []
    if not 1 <= len(events) <= MAX_EVENTS:
        errors.append(f"A championship needs 1 to {MAX_EVENTS} events.")
    for n, event in enumerate(events, 1):
        location = event["location"]
        if location not in ROUTES:
            errors.append(f"Event {n}: select a location.")
            continue
        if event["vehicle_class_id"] not in VEHICLE_CLASSES:
            errors.append(f"Event {n}: select a car class.")
        if not 1 <= event["hours"] <= MAX_EVENT_HOURS:
            errors.append(f"Event {n}: must run for 1 hour to {MAX_EVENT_HOURS // 24} days.")
        stages = event["stages"]
        if not 1 <= len(stages) <= MAX_STAGES:
            errors.append(f"Event {n}: needs 1 to {MAX_STAGES} stages.")
        routes = {r[0] for r in ROUTES[location]}
        conditions = {c[0] for c in CONDITIONS[location]}
        for i, stage in enumerate(stages, 1):
            if stage["track_id"] not in routes:
                errors.append(f"Event {n}, stage {i}: select a route.")
            if stage["conditions"] not in conditions:
                errors.append(f"Event {n}, stage {i}: select conditions this location has.")
    return errors


def season_seconds(events: Sequence[Dict[str, Any]]) -> int:
    return sum(int(e["hours"]) for e in events) * 3600


def season_end(season: Dict[str, Any]) -> int:
    return int(season["start"]) + season_seconds(season["events"])


def season_of_event(event_id: int) -> Optional[int]:
    """Number of the season an event id belongs to, None for other events."""
    season = event_id // _EVENTS_PER_SEASON
    return season if MIN_SEASON <= season <= MAX_SEASON else None


def season_events(season: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The events of a season in the shape of :func:`dr1_events.build_event`."""
    out, start = [], int(season["start"])
    for i, event in enumerate(season["events"]):
        end = start + int(event["hours"]) * 3600
        event_id = int(season["id"]) * _EVENTS_PER_SEASON + i
        stages = []
        for j, stage in enumerate(event["stages"]):
            tod, weather = map(int, stage["conditions"].split("-"))
            # Service as in RaceNet's weekly events: before every odd stage.
            service = bool(event["service"]) and j % 2 == 0
            stages.append({"track_id": int(stage["track_id"]), "time_of_day_id": tod,
                           "weather_id": weather, "service": service,
                           "options": 7 if service else 0})
        vehicle_class = int(event["vehicle_class_id"])
        out.append({
            "id": event_id, "slot": SLOT_LEAGUE, "start": start, "end": end,
            "name": f"AsyncChallenge_League_{event_id}",
            "game_mode": dr1_events.MODE_RALLY, "options": 0,
            "vehicle_ids": [],
            "vehicle_class_ids": [] if vehicle_class == ANY_CAR else [vehicle_class],
            "tiers": [list(t) for t in _TIERS],
            "stages": stages,
        })
        start = end
    return out


def current_event(season: Dict[str, Any], now: float) -> Optional[Dict[str, Any]]:
    """The event that is running or, before the season, the first one."""
    return next((e for e in season_events(season) if now < e["end"]), None)


# ---------------------------------------------------------------------------
# Points
# ---------------------------------------------------------------------------

def finishers(event: Dict[str, Any],
              entries: List[Dict[str, Any]]) -> List[Tuple[int, Dict[str, Any]]]:
    """``(total_ms, entry)`` of who completed every stage, fastest first."""
    return [(total, e) for total, e in dr1_events.standings(entries, len(event["stages"]))
            if not dr1_events.has_retired(e)]


def standings(boards: Sequence[Tuple[Dict[str, Any], List[Dict[str, Any]]]],
              points: Sequence[int]) -> List[Dict[str, Any]]:
    """Season standings: everybody who drove, most points first.

    ``boards`` is (event, entries) per event and ``points`` what each place
    earns.  A retirement earns nothing in that event.
    """
    total: Dict[str, int] = {}
    for event, entries in boards:
        for entry in entries:
            total.setdefault(entry["username"], 0)
        for earned, (_, entry) in zip(points, finishers(event, entries)):
            total[entry["username"]] += earned
    return [{"username": name, "points": n}
            for name, n in sorted(total.items(), key=lambda row: (-row[1], row[0].lower()))]
