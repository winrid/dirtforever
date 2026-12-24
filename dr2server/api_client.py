"""HTTP client for communicating with the dirtforever.net web API.

The game server calls this module to sync club/event data and submit
stage completions.  All requests use the stdlib ``urllib.request`` so
there are no third-party dependencies.

String-to-integer ID mapping
-----------------------------
The web API uses human-readable string identifiers:
  - Locations: "Argentina", "New Zealand", "Wales", …
  - Car classes: "Group A", "R5", "NR4/R4", …

The game server needs integer IDs (LocationId, VehicleClassId).  This
module builds lookup tables from the game_data enums at import time and
applies them when converting API data to EgoNet-compatible structures.

Tracks are chosen by picking the first Track that belongs to the mapped
Location.  This is intentionally simple; the full track selection can
be refined once real event data flows through the system.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from . import tls
from .game_data import (
    Location, Track, VERIFIED_TRACK_IDS,
    vehicle_class_id_for_label,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Build lookup tables from game_data enums
# ---------------------------------------------------------------------------

# location display_name (case-insensitive) -> Location int ID
_LOCATION_BY_NAME: Dict[str, int] = {}
for _loc in Location:
    _LOCATION_BY_NAME[_loc.display_name.lower()] = int(_loc)
# Extra aliases used in the web seed data.  The display_name loop above
# already handles canonical names like "Monte Carlo", "Höljes", "Twin Peaks",
# etc.  This dict adds common ASCII fallbacks and country-name aliases for
# the locations where they're distinct from the display name.
_EXTRA_LOCATION_ALIASES: Dict[str, int] = {
    # Rally locations — country-name aliases
    "usa":            int(Location.NEW_ENGLAND),  # original USA rally
    "new england":    int(Location.NEW_ENGLAND),
    "ribadelles":     int(Location.SPAIN),
    # Rallycross — country-name aliases (pre-existing)
    "norway":         int(Location.HELL),
    "portugal":       int(Location.MONTALEGRE),
    "england":        int(Location.LYDDEN_HILL),
    "france":         int(Location.LOHEAC),
    "barcelona":      int(Location.BARCELONA),
    # Monte Carlo (Monaco) — confirmed LocationId=4 via in-game probe
    "monaco":         int(Location.MONTE_CARLO),
    # Höljes RX — Sweden RX track
    "holjes":         int(Location.HOLJES),
    # Twin Peaks — Washington state, USA (freeplay location)
    "washington":     int(Location.TWIN_PEAKS),
    # Trois-Rivières RX — Canada
    "trois-rivieres": int(Location.TROIS_RIVIERES),
    "trois rivieres": int(Location.TROIS_RIVIERES),
    "canada":         int(Location.TROIS_RIVIERES),
    # Mettet RX — Belgium
    "belgium":        int(Location.METTET),
    # Estering RX — Germany (distinct from the Germany rally stage)
    # NOTE: "germany" is ambiguous; prefer "Estering" explicitly.
    # Bikernieki RX — Latvia (aka Riga)
    "riga":           int(Location.BIKERNIEKI),
    "latvia":         int(Location.BIKERNIEKI),
    # Killarney RX — South Africa
    "south africa":   int(Location.KILLARNEY),
    # Yas Marina RX — UAE / Abu Dhabi
    "uae":            int(Location.YAS_MARINA),
    "abu dhabi":      int(Location.YAS_MARINA),
    "united arab emirates": int(Location.YAS_MARINA),
}
_LOCATION_BY_NAME.update(_EXTRA_LOCATION_ALIASES)


def _location_id_for(name: str) -> Optional[int]:
    """Return the integer LocationId for a display-name string, or None."""
    return _LOCATION_BY_NAME.get(name.strip().lower())


def _vclass_id_for(label: str) -> Optional[int]:
    """Return the integer VehicleClassId for a car-class label, or None.

    Delegates to the canonical resolver in game_data so the web UI and the
    game server stay in lock-step (single source of truth).
    """
    return vehicle_class_id_for_label(label)


# location ID -> list[int] of VERIFIED Track IDs for that location.
# Unverified tracks are excluded — if the game receives an unverified
# TrackModelId it loads the wrong stage (different location from what was
# picked).  See game_data.VERIFIED_TRACK_IDS for the allow-list.
#
# Set DR2_DISCOVERY_MODE=1 in the environment to bypass the verified-track
# filter.  This is required for the enum-mapping testing round: the game
# renders an unverified TrackModelId's real stage name in the event detail
# screen, so we serve the unverified IDs deliberately and OCR the result.
import os as _os
_DISCOVERY_MODE = _os.environ.get("DR2_DISCOVERY_MODE") == "1"

_TRACKS_BY_LOCATION: Dict[int, List[int]] = {}
for _track in Track:
    if not _DISCOVERY_MODE and int(_track) not in VERIFIED_TRACK_IDS:
        continue
    _loc_id = int(_track.location)
    _TRACKS_BY_LOCATION.setdefault(_loc_id, []).append(int(_track))


def _default_tracks_for_location(location_id: int) -> List[int]:
    """Return Track IDs for a location.  Empty list if none known.

    In discovery mode all claimed tracks are returned (for UI observation);
    otherwise only entries in game_data.VERIFIED_TRACK_IDS.
    """
    return _TRACKS_BY_LOCATION.get(location_id, [])


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class DirtForeverClient:
    """Thin HTTP client for the dirtforever.net game API."""

    def __init__(self, base_url: str = "https://dirtforever.net", api_token: Optional[str] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------

    def _auth_headers(self) -> Dict[str, str]:
        h = {"Accept": "application/json"}
        if self.api_token:
            h["Authorization"] = f"Bearer {self.api_token}"
        return h

    def _get(self, path: str) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}{path}"
        try:
            req = urllib.request.Request(url, headers=self._auth_headers())
            with urllib.request.urlopen(req, timeout=10, context=tls.client_context()) as resp:
                raw = resp.read()
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            log.error("GET %s -> HTTP %s", url, exc.code)
        except urllib.error.URLError as exc:
            log.error("GET %s -> network error: %s", url, exc.reason)
        except Exception as exc:
            log.error("GET %s -> unexpected error: %s", url, exc)
        return None

    def _post(self, path: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}{path}"
        body = json.dumps(payload).encode("utf-8")
        try:
            headers = self._auth_headers()
            headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=10, context=tls.client_context()) as resp:
                raw = resp.read()
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            log.error("POST %s -> HTTP %s", url, exc.code)
        except urllib.error.URLError as exc:
            log.error("POST %s -> network error: %s", url, exc.reason)
        except Exception as exc:
            log.error("POST %s -> unexpected error: %s", url, exc)
        return None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def test_token(self) -> Optional[str]:
        """Test if the current token is valid. Returns username or None."""
        data = self._get("/api/game/token-test")
        if data and data.get("ok"):
            return data.get("username")
        return None

    def get_clubs(self) -> Dict[str, Any]:
        """Fetch clubs and active events from the web API.

        Returns a dict with keys ``"clubs"`` and ``"events"`` (both lists).
        On error, returns empty lists so the caller can fall back gracefully.
        """
        result = self._get("/api/game/clubs")
        if not result or not result.get("ok"):
            log.warning("get_clubs: empty or error response, returning empty")
            return {"clubs": [], "events": []}
        return {
            "clubs": result.get("clubs", []),
            "events": result.get("events", []),
        }

    def get_challenges(self) -> List[Dict[str, Any]]:
        """Fetch active official (non-club) events from the web API.

        These back RaceNetChallenges.GetChallenges — the game's Events page
        (daily/weekly/monthly). Returns a list of normalized championship
        dicts; empty list on error so the caller can serve an empty page.
        """
        result = self._get("/api/game/challenges")
        if not result or not result.get("ok"):
            log.warning("get_challenges: empty or error response, returning empty")
            return []
        return list(result.get("events", []))

    def submit_stage_begin(
        self,
        event_id: str,
        stage_index: int,
        vehicle_id: Optional[int] = None,
        livery_id: int = 0,
        tuning_setup_b64: str = "",
        tyre_compound: int = 2,
        tyres_remaining: int = 3,
        nationality_id: int = 0,
        event_index: int = 0,
    ) -> bool:
        """Store pre-stage setup data on the web server before a stage starts.

        Returns True on success, False on any error.
        """
        payload: Dict[str, Any] = {
            "event_id": event_id,
            "stage_index": stage_index,
            "event_index": event_index,
            "livery_id": livery_id,
            "tuning_setup_b64": tuning_setup_b64,
            "tyre_compound": tyre_compound,
            "tyres_remaining": tyres_remaining,
            "nationality_id": nationality_id,
        }
        if vehicle_id is not None:
            payload["vehicle_id"] = vehicle_id
        result = self._post("/api/game/stage-begin", payload)
        if result and result.get("ok"):
            return True
        log.warning(
            "submit_stage_begin: failed for event=%s stage=%d",
            event_id, stage_index,
        )
        return False

    def submit_stage(
        self,
        event_id: str,
        username: str,
        stage_index: int,
        time_ms: int,
        event_index: int = 0,
        vehicle_id: Optional[int] = None,
        penalties_ms: Optional[int] = None,
        meters_driven: Optional[int] = None,
        distance_driven: Optional[int] = None,
        vehicle_mud: Optional[Dict[str, Any]] = None,
        comp_damage: Optional[Dict[str, Any]] = None,
        using_wheel: Optional[bool] = None,
        using_assists: Optional[bool] = None,
        race_status: Optional[int] = None,
        nationality_id: Optional[int] = None,
        livery_id: Optional[int] = None,
        has_repaired: Optional[bool] = None,
        repair_penalty_ms: Optional[int] = None,
        tuning_setup_b64: Optional[str] = None,
        tyre_compound: Optional[int] = None,
        tyres_remaining: Optional[int] = None,
        **extra: Any,
    ) -> bool:
        """Submit a completed stage to the web API.

        Only ``event_id``, ``username``, ``stage_index``, and ``time_ms`` are
        always sent. Every other field defaults to ``None`` and is omitted
        from the payload when not provided — the web side preserves whatever
        is already stored for that key (from a prior stage-begin or a previous
        submission), so partial submissions during the leaderboard-view
        window don't clobber real data.

        Returns True on success, False on any error.
        """
        payload: Dict[str, Any] = {
            "event_id": event_id,
            "username": username,
            "stage_index": stage_index,
            "event_index": event_index,
            "time_ms": time_ms,
        }
        for key, value in (
            ("vehicle_id",       vehicle_id),
            ("penalties_ms",     penalties_ms),
            ("meters_driven",    meters_driven),
            ("distance_driven",  distance_driven),
            ("vehicle_mud",      vehicle_mud),
            ("comp_damage",      comp_damage),
            ("using_wheel",      using_wheel),
            ("using_assists",    using_assists),
            ("race_status",      race_status),
            ("nationality_id",   nationality_id),
            ("livery_id",        livery_id),
            ("has_repaired",     has_repaired),
            ("repair_penalty_ms",repair_penalty_ms),
            ("tuning_setup_b64", tuning_setup_b64),
            ("tyre_compound",    tyre_compound),
            ("tyres_remaining",  tyres_remaining),
        ):
            if value is not None:
                payload[key] = value
        payload.update(extra)

        result = self._post("/api/game/stage-complete", payload)
        if result and result.get("ok"):
            return True
        log.warning(
            "submit_stage: failed for event=%s user=%s stage=%d",
            event_id, username, stage_index,
        )
        return False

    def get_my_progress(self) -> Optional[Dict[str, Any]]:
        """Fetch the authenticated user's full progress across all events.

        Returns the response dict (with key ``"events"``) or None on error.
        """
        result = self._get("/api/game/my-progress")
        if not result or not result.get("ok"):
            log.warning("get_my_progress: empty or error response")
            return None
        return result

    def get_leaderboard(self, event_id: str) -> List[Dict[str, Any]]:
        """Return leaderboard entries for an event.

        Each entry has at minimum: rank, username, total_time_ms.
        Returns an empty list on error.
        """
        result = self._get(f"/api/game/leaderboard/{event_id}")
        if not result or not result.get("ok"):
            log.warning("get_leaderboard: empty or error response for event=%s", event_id)
            return []
        return result.get("entries", [])

    def get_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        """Return event details dict, or None on error / not found."""
        result = self._get(f"/api/game/events/{event_id}")
        if not result or not result.get("ok"):
            log.warning("get_event: not found or error for event=%s", event_id)
            return None
        return result.get("event")

    def get_profile(self) -> Optional[Dict[str, Any]]:
        """Fetch the authenticated user's game profile from the web API.

        Returns the profile dict (with keys username, display_name, country,
        soft_currency, hard_currency, garage_slots, garage) or None on error.
        """
        result = self._get("/api/game/profile")
        if not result or not result.get("ok"):
            log.warning("get_profile: empty or error response")
            return None
        return result

    def set_garage(
        self,
        vehicle_inst_id: int,
        tuning_id: Optional[int] = None,
        livery_id: Optional[int] = None,
    ) -> bool:
        """Persist a garage engine-tuning and/or livery selection.

        Only the fields provided are updated server-side.  Returns True on a
        successful acknowledgement, False on any error.
        """
        payload: Dict[str, Any] = {"vehicle_inst_id": int(vehicle_inst_id)}
        if tuning_id is not None:
            payload["tuning_id"] = int(tuning_id)
        if livery_id is not None:
            payload["livery_id"] = int(livery_id)
        result = self._post("/api/game/garage", payload)
        return bool(result and result.get("ok"))

    def get_career(self) -> Optional[Dict[str, Any]]:
        """Fetch the user's My Team career state.

        Returns ``{"rally": {...}, "rallycross": {...}}`` (either key may be
        missing for a player who has not opened that discipline yet), or
        None on any transport/auth error so the caller can tell "no state"
        from "backend unreachable".
        """
        result = self._get("/api/game/career")
        if not result or not result.get("ok"):
            log.warning("get_career: empty or error response")
            return None
        career = result.get("career")
        return career if isinstance(career, dict) else {}

    def set_career(self, discipline: str, state: Dict[str, Any]) -> bool:
        """Replace one discipline's career state.  True on acknowledgement."""
        result = self._post("/api/game/career", {"discipline": discipline, "state": state})
        return bool(result and result.get("ok"))

    # ------------------------------------------------------------------
    # DiRT Rally (2015), see dr1.py
    # ------------------------------------------------------------------

    def get_dr1_events(self) -> List[Dict[str, Any]]:
        """Running DR1 events as ``{"event", "entries"}``; empty on error."""
        result = self._get("/api/game/dr1/events")
        if not result or not result.get("ok"):
            log.warning("get_dr1_events: empty or error response")
            return []
        return list(result.get("boards", []))

    def get_dr1_event(self, event_id: int) -> Optional[Dict[str, Any]]:
        """One DR1 event, running or finished, as ``{"event", "entries"}``."""
        result = self._get(f"/api/game/dr1/events/{event_id}")
        return result.get("board") if result and result.get("ok") else None

    def submit_dr1_stage(self, event_id: int, **result: Any) -> Optional[Dict[str, Any]]:
        """Submit a DR1 stage time.

        ``{"ok": True}`` when it is on record, ``{"ok": False, "error"}`` when
        it was refused for good, None when it is worth sending again.
        """
        return self._post("/api/game/dr1/stage-complete", {"event_id": event_id, **result})

    def get_dr1_leagues(self) -> List[Dict[str, Any]]:
        """The player's clubs as DR1 leagues; empty on error."""
        result = self._get("/api/game/dr1/leagues")
        if not result or not result.get("ok"):
            log.warning("get_dr1_leagues: empty or error response")
            return []
        return list(result.get("leagues", []))

    def set_dr1_steam_id(self, steam_id: int) -> bool:
        """Link the player's Steam ID so friends find them on leaderboards."""
        reply = self._post("/api/game/dr1/steam-id", {"steam_id": str(steam_id)})
        return bool(reply and reply.get("ok"))

    def submit_time_trial(
        self,
        vehicle_class_id: int,
        track_model_id: int,
        conditions_id: int,
        category: int,
        vehicle_id: int,
        livery_id: int,
        stage_time_ms: int,
        nationality_id: int,
        using_wheel: bool,
        using_assists: bool,
        ghost_data_b64: str,
    ) -> bool:
        """Submit a time trial result to the web API.

        Returns True on success, False on any error.
        """
        payload: Dict[str, Any] = {
            "vehicle_class_id": vehicle_class_id,
            "track_model_id": track_model_id,
            "conditions_id": conditions_id,
            "category": category,
            "vehicle_id": vehicle_id,
            "livery_id": livery_id,
            "stage_time_ms": stage_time_ms,
            "nationality_id": nationality_id,
            "using_wheel": using_wheel,
            "using_assists": using_assists,
            "ghost_data_b64": ghost_data_b64,
        }
        result = self._post("/api/game/time-trial-submit", payload)
        if result and result.get("ok"):
            return True
        log.warning(
            "submit_time_trial: failed vclass=%d track=%d conditions=%d cat=%d",
            vehicle_class_id, track_model_id, conditions_id, category,
        )
        return False

    def get_time_trial_leaderboard(
        self,
        vclass: int,
        track: int,
        conditions: int,
        category: int,
    ) -> List[Dict[str, Any]]:
        """Return time trial leaderboard entries for the given 4-tuple.

        Returns an empty list on error.
        """
        path = (
            f"/api/game/time-trial-leaderboard"
            f"?vclass={vclass}&track={track}&conditions={conditions}&category={category}"
        )
        result = self._get(path)
        if not result or not result.get("ok"):
            log.warning(
                "get_time_trial_leaderboard: empty or error response for "
                "vclass=%d track=%d conditions=%d cat=%d",
                vclass, track, conditions, category,
            )
            return []
        return result.get("entries", [])

    def get_time_trial_leaderboard_id(
        self,
        vclass: int,
        track: int,
        conditions: int,
        category: int,
    ) -> Optional[int]:
        """Return a stable integer LeaderboardId for the given 4-tuple.

        Returns None on error.
        """
        path = (
            f"/api/game/time-trial-leaderboard-id"
            f"?vclass={vclass}&track={track}&conditions={conditions}&category={category}"
        )
        result = self._get(path)
        if not result or not result.get("ok"):
            log.warning(
                "get_time_trial_leaderboard_id: empty or error response for "
                "vclass=%d track=%d conditions=%d cat=%d",
                vclass, track, conditions, category,
            )
            return None
        lb_id = result.get("leaderboard_id")
        return int(lb_id) if lb_id is not None else None

    def auth(self, steam_name: str, account_id: Optional[int] = None) -> Dict[str, Any]:
        """Validate / link a Steam account.

        Returns the API response dict (always contains ``"ok"`` key).
        On network error returns ``{"ok": False}``.
        """
        payload: Dict[str, Any] = {"steam_name": steam_name}
        if account_id is not None:
            payload["account_id"] = account_id
        result = self._post("/api/game/auth", payload)
        if result is None:
            return {"ok": False}
        return result

    # ------------------------------------------------------------------
    # Conversion helpers (web format -> EgoNet model parameters)
    # ------------------------------------------------------------------

    def resolve_location_id(self, location_name: str) -> Optional[int]:
        """Map a web-API location string to an integer LocationId."""
        return _location_id_for(location_name)

    def resolve_vclass_id(self, car_class_label: str) -> Optional[int]:
        """Map a web-API car class string to an integer VehicleClassId."""
        return _vclass_id_for(car_class_label)

    def tracks_for_location(self, location_id: int) -> List[int]:
        """Return all Track IDs (TrackModelId) for a given LocationId."""
        return _default_tracks_for_location(location_id)
