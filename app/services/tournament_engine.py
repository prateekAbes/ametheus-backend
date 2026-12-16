import asyncio
import math
import random
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from bson import ObjectId
from fastapi import HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.ws import ws_manager
from app.models.base import generate_uuid, get_utc_now
from app.models.tournament_engine import (
    ALL_MATCH_STATUSES,
    ALLOWED_MATCH_TRANSITIONS,
    CREDENTIALS_VISIBLE_MATCH_STATUSES,
    DEFAULT_BR_POINTS_TABLE,
    DEFAULT_BR_TIEBREAKERS,
    MATCH_STATUS_APPROVED,
    MATCH_STATUS_CANCELLED,
    MATCH_STATUS_CHECK_IN,
    MATCH_STATUS_COMPLETED,
    MATCH_STATUS_DISPUTED,
    MATCH_STATUS_DRAFT,
    MATCH_STATUS_LIVE,
    MATCH_STATUS_PENDING_APPROVAL,
    MATCH_STATUS_POSTPONED,
    MATCH_STATUS_READY,
    MATCH_STATUS_RESULT_SUBMITTED,
    MATCH_STATUS_SCHEDULED,
    VALID_BR_TIEBREAKERS,
    EngineMatchDoc,
    MatchParticipantDoc,
    RoundDoc,
    StageDoc,
    TournamentAuditLogDoc,
)
from app.models.user import User
from app.services.rating_service import apply_manual_rating_adjustment, get_or_create_player_rating

# Per-tournament asyncio locks for check-then-act & approval CAS isolation
_TOURNAMENT_LOCKS: Dict[str, asyncio.Lock] = {}

ALLOWED_BROADCAST_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "www.youtube-nocookie.com",
    "twitch.tv",
    "www.twitch.tv",
    "player.twitch.tv",
}

TERMINAL_OR_LOCKED_FOR_DOWNSTREAM = {
    MATCH_STATUS_LIVE,
    MATCH_STATUS_COMPLETED,
    MATCH_STATUS_RESULT_SUBMITTED,
    MATCH_STATUS_PENDING_APPROVAL,
    MATCH_STATUS_APPROVED,
    MATCH_STATUS_DISPUTED,
}


def _get_lock(tournament_id: str) -> asyncio.Lock:
    if tournament_id not in _TOURNAMENT_LOCKS:
        _TOURNAMENT_LOCKS[tournament_id] = asyncio.Lock()
    return _TOURNAMENT_LOCKS[tournament_id]


def _serialize_dt(val: Any) -> Any:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).isoformat()
        return val.isoformat()
    return val


def _clean_doc(doc: Any) -> Any:
    if doc is None:
        return None
    if isinstance(doc, list):
        return [
            _clean_doc(item) if isinstance(item, (dict, list)) else _serialize_dt(item)
            for item in doc
        ]
    if not isinstance(doc, dict):
        return _serialize_dt(doc)
    out: Dict[str, Any] = {}
    for k, v in doc.items():
        if k == "_id":
            out.setdefault("id", str(v))
            continue
        if isinstance(v, datetime):
            out[k] = _serialize_dt(v)
        elif isinstance(v, (list, dict)):
            out[k] = _clean_doc(v)
        else:
            out[k] = v
    return out


def sanitize_match_for_public(match_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Strip sensitive room credentials and internal admin notes from public responses."""
    cleaned = _clean_doc(match_doc) or {}
    for secret_key in (
        "room_credentials",
        "room_id",
        "room_password",
        "lobby_code",
        "lobby_password",
        "join_info",
        "admin_notes",
        "approval_idempotency_key",
    ):
        cleaned.pop(secret_key, None)
    return cleaned


def validate_broadcast_url(raw_url: Optional[str]) -> Optional[str]:
    if raw_url is None:
        return None
    trimmed = str(raw_url).strip()
    if not trimmed:
        return None
    try:
        parsed = urlparse(trimmed)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid broadcast stream URL format.",
        )
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Broadcast stream_url must use HTTPS from an allowlisted provider (YouTube or Twitch).",
        )
    host = parsed.hostname.lower()
    if host not in ALLOWED_BROADCAST_HOSTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Broadcast host '{host}' is not allowlisted. Only YouTube and Twitch HTTPS streams are permitted.",
        )
    if not parsed.path or parsed.path == "/":
        if not parsed.query:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Broadcast stream_url must include a valid video or channel path.",
            )
    return trimmed


def normalize_format_string(raw: Optional[str]) -> str:
    val = str(raw or "").strip().lower()
    if any(tok in val for tok in ("battle", "royale", "br")):
        return "battle_royale"
    return "elimination"


def validate_live_competition_format(raw: Optional[str]) -> str:
    """Strictly validate competition format for Live Tournaments ('elimination' | 'battle_royale')."""
    val = str(raw or "").strip().lower()
    if not val:
        return "elimination"
    if val in {"elimination", "knockout"}:
        return "elimination"
    if val in {"battle_royale", "battle-royale", "battle royale", "br"}:
        return "battle_royale"
    raise HTTPException(
        status_code=422,
        detail="Competition format must be strictly 'elimination' or 'battle_royale'.",
    )


def normalize_tournament_status(raw: Optional[str]) -> str:
    val = str(raw or "draft").strip().lower().replace(" ", "_")
    mapping = {
        "coming_soon": "draft",
        "upcoming": "draft",
        "draft": "draft",
        "scheduled": "scheduled",
        "open": "registration_open",
        "registration_open": "registration_open",
        "closed": "registration_closed",
        "registration_closed": "registration_closed",
        "live": "live",
        "ongoing": "live",
        "in_progress": "live",
        "paused": "paused",
        "pause": "paused",
        "on_hold": "paused",
        "frozen": "paused",
        "completed": "completed",
        "concluded": "completed",
        "finished": "completed",
        "cancelled": "cancelled",
        "canceled": "cancelled",
    }
    return mapping.get(val, "draft")


def normalize_live_operational_status(
    raw_engine_status: Optional[str], raw_status: Optional[str] = None
) -> str:
    """Strictly normalize Live Tournament status to Scheduled / Live / Paused / Completed (never Registration Open/Closed)."""
    val = str(raw_engine_status or raw_status or "scheduled").strip().lower().replace(" ", "_")
    if val in {"live", "ongoing", "in_progress"}:
        return "live"
    if val in {"paused", "pause", "on_hold", "frozen"}:
        return "paused"
    if val in {"completed", "concluded", "finished"}:
        return "completed"
    if val in {"cancelled", "canceled"}:
        return "cancelled"
    return "scheduled"


def live_status_display_label(norm_status: str) -> str:
    mapping = {
        "live": "Live",
        "paused": "Paused",
        "completed": "Completed",
        "cancelled": "Cancelled",
    }
    return mapping.get(norm_status, "Scheduled")


def normalize_stream_status(raw: Optional[str]) -> str:
    val = str(raw or "not_started").strip().lower().replace(" ", "_").replace("-", "_")
    if val in {"not_started", "notstarted", "idle", "offline"}:
        return "not_started"
    if val in {"live", "streaming", "active"}:
        return "live"
    if val in {"paused", "pause", "break"}:
        return "paused"
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="stream_status must be one of: not_started, live, paused.",
    )


def normalize_broadcast_doc(
    raw_bcast: Optional[Dict[str, Any]],
    *,
    fallback_stream_url: Optional[str] = None,
    fallback_live: bool = False,
) -> Dict[str, Any]:
    src = _clean_doc(raw_bcast) or {}
    raw_url = src.get("youtube_url") or src.get("stream_url") or fallback_stream_url
    raw_status = src.get("stream_status")
    if raw_status:
        try:
            clean_st = normalize_stream_status(raw_status)
        except HTTPException:
            clean_st = "live" if bool(src.get("is_live", fallback_live)) else "not_started"
    else:
        clean_st = "live" if bool(src.get("is_live", fallback_live and bool(raw_url))) else "not_started"

    return {
        "youtube_url": raw_url,
        "stream_url": raw_url,
        "stream_status": clean_st,
        "is_live": clean_st == "live",
        "featured_match_id": src.get("featured_match_id"),
    }


def require_live_tournament_for_scoring(tourn_doc: Dict[str, Any]) -> None:
    t_status = normalize_live_operational_status(
        tourn_doc.get("engine_status"), tourn_doc.get("status")
    )
    if t_status != "live":
        disp = live_status_display_label(t_status)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Live Desk score updates are locked while tournament status is {disp}. Set tournament status to Live first.",
        )


def to_legacy_tournament_status(normalized: str) -> str:
    mapping = {
        "draft": "DRAFT",
        "registration_open": "REGISTRATION_OPEN",
        "registration_closed": "REGISTRATION_CLOSED",
        "live": "LIVE",
        "frozen": "REGISTRATION_CLOSED",
        "completed": "COMPLETED",
        "cancelled": "CANCELLED",
    }
    return mapping.get(normalized, "DRAFT")


def validate_format_config(
    fmt: str,
    raw_cfg: Optional[Dict[str, Any]],
    *,
    registration_capacity: int = 16,
    team_size: int = 1,
) -> Dict[str, Any]:
    if registration_capacity < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="registration_capacity must be at least 2.",
        )
    if team_size < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="team_size must be at least 1.",
        )

    cfg = dict(raw_cfg or {})
    try:
        winner_rating_delta = int(cfg.get("winner_rating_delta") if cfg.get("winner_rating_delta") is not None else 10)
        mvp_rating_delta = int(cfg.get("mvp_rating_delta") if cfg.get("mvp_rating_delta") is not None else 5)
        most_kills_rating_delta = int(
            cfg.get("most_kills_rating_delta") if cfg.get("most_kills_rating_delta") is not None else 5
        )
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Website rating presets must be integers.",
        )
    if winner_rating_delta < 1 or mvp_rating_delta < 1 or most_kills_rating_delta < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Website rating presets must be positive integers (>= 1).",
        )

    if fmt == "elimination":
        seeding_mode = str(cfg.get("seeding_mode") or "seeded").strip().lower()
        if seeding_mode not in {"seeded", "random"}:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="seeding_mode must be 'seeded' or 'random'.",
            )
        best_of = int(cfg.get("best_of") or 1)
        if best_of not in {1, 3}:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Elimination best_of must be strictly 1 or 3.",
            )
        third_place = bool(cfg.get("third_place_match", False))
        raw_custom = cfg.get("custom_scoring_rules")
        custom_scoring_rules: List[Dict[str, Any]] = []
        if isinstance(raw_custom, list):
            seen_ids: set = set()
            for idx_cr, item in enumerate(raw_custom, start=1):
                if not isinstance(item, dict):
                    continue
                lbl = str(item.get("label") or item.get("name") or "").strip()[:80]
                if not lbl:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Each custom scoring rule requires a non-empty label.",
                    )
                try:
                    pts_val = float(item.get("points") if item.get("points") is not None else 0)
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Custom rule '{lbl}' points must be numeric.",
                    )
                rid_raw = str(item.get("id") or "").strip() or f"rule_{idx_cr}_{lbl.lower().replace(' ', '_')[:24]}"
                while rid_raw in seen_ids:
                    rid_raw = f"{rid_raw}_{idx_cr}"
                seen_ids.add(rid_raw)
                custom_scoring_rules.append({
                    "id": rid_raw,
                    "label": lbl,
                    "points": int(pts_val) if pts_val == int(pts_val) else round(pts_val, 2),
                })

        return {
            "seeding_mode": seeding_mode,
            "best_of": best_of,
            "third_place_match": third_place,
            "winner_rating_delta": winner_rating_delta,
            "mvp_rating_delta": mvp_rating_delta,
            "most_kills_rating_delta": most_kills_rating_delta,
            "custom_scoring_rules": custom_scoring_rules,
        }

    # battle_royale validation
    lobby_capacity = int(cfg.get("lobby_capacity") or 16)
    if lobby_capacity < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="lobby_capacity must be at least 2 for Battle Royale.",
        )
    matches_per_round = int(cfg.get("matches_per_round") or 1)
    if matches_per_round < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="matches_per_round must be at least 1.",
        )
    rounds_count = int(cfg.get("rounds_count") or 1)
    if rounds_count < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="rounds_count must be at least 1.",
        )

    alloc = str(cfg.get("allocation_strategy") or "balanced").strip().lower()
    if alloc not in {"random", "balanced", "seeded"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="allocation_strategy must be 'random', 'balanced', or 'seeded'.",
        )

    try:
        points_per_kill = float(
            cfg.get("points_per_kill") if cfg.get("points_per_kill") is not None else 1.0
        )
        points_per_zone = float(
            cfg.get("points_per_zone") if cfg.get("points_per_zone") is not None else 0.0
        )
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="points_per_kill and points_per_zone must be valid numbers.",
        )
    if points_per_kill < 0 or points_per_zone < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="points_per_kill and points_per_zone cannot be negative.",
        )

    raw_presets = cfg.get("quick_bonus_presets")
    if raw_presets is None:
        quick_bonus_presets: List[float] = [1, 2, 4, 5, 10]
    else:
        if not isinstance(raw_presets, list):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="quick_bonus_presets must be a list of numbers.",
            )
        quick_bonus_presets = []
        for item in raw_presets:
            try:
                v = float(item)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="quick_bonus_presets entries must be valid numbers.",
                )
            if v > 0:
                clean_v = int(v) if v == int(v) else round(v, 2)
                if clean_v not in quick_bonus_presets:
                    quick_bonus_presets.append(clean_v)
        if not quick_bonus_presets:
            quick_bonus_presets = [1, 2, 4, 5, 10]

    raw_table = (
        cfg.get("points_table")
        if cfg.get("points_table") is not None
        else cfg.get("placement_points_table")
    )
    if raw_table is None:
        points_table = dict(DEFAULT_BR_POINTS_TABLE)
    else:
        if not isinstance(raw_table, dict) or len(raw_table) == 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="points_table must be a non-empty placement-to-points dictionary.",
            )
        points_table = {}
        for k, v in raw_table.items():
            try:
                place_num = int(k)
                pts_val = float(v)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Invalid points_table entry '{k}': '{v}'.",
                )
            if place_num < 1 or pts_val < 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="points_table keys must be >= 1 and points must be >= 0.",
                )
            points_table[str(place_num)] = pts_val

    raw_ties = cfg.get("tiebreakers") or list(DEFAULT_BR_TIEBREAKERS)
    if not isinstance(raw_ties, list) or not raw_ties:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="tiebreakers must be a non-empty list.",
        )
    for tb in raw_ties:
        if tb not in VALID_BR_TIEBREAKERS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid tiebreaker '{tb}'. Allowed: {sorted(VALID_BR_TIEBREAKERS)}",
            )

    raw_stages = cfg.get("stages") or []
    validated_stages: List[Dict[str, Any]] = []
    for idx, st in enumerate(raw_stages, start=1):
        if not isinstance(st, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Each stage config must be an object.",
            )
        st_name = str(st.get("name") or f"Stage {idx}").strip()
        if not st_name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Stage name cannot be empty.",
            )
        st_cutoff = st.get("qualification_cutoff")
        if st_cutoff is not None:
            st_cutoff = int(st_cutoff)
            if st_cutoff < 1:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Stage '{st_name}' qualification_cutoff must be >= 1.",
                )
        st_cap = int(st.get("lobby_capacity") or lobby_capacity)
        if st_cap < 2:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Stage '{st_name}' lobby_capacity must be >= 2.",
            )
        st_rounds = int(st.get("rounds_count") or rounds_count)
        st_mpr = int(st.get("matches_per_round") or matches_per_round)
        if st_rounds < 1 or st_mpr < 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Stage '{st_name}' rounds_count and matches_per_round must be >= 1.",
            )
        st_alloc = str(st.get("allocation_strategy") or alloc).strip().lower()
        if st_alloc not in {"random", "balanced", "seeded"}:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid allocation_strategy on stage '{st_name}'.",
            )
        validated_stages.append({
            "name": st_name,
            "order_index": int(st.get("order_index") or idx),
            "stage_type": normalize_format_string(st.get("stage_type") or fmt),
            "rounds_count": st_rounds,
            "matches_per_round": st_mpr,
            "qualification_cutoff": st_cutoff,
            "lobby_capacity": st_cap,
            "allocation_strategy": st_alloc,
        })

    stage_cutoffs = [int(c) for c in (cfg.get("stage_cutoffs") or [])]
    for c in stage_cutoffs:
        if c < 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="stage_cutoffs values must be >= 1.",
            )

    raw_custom = cfg.get("custom_scoring_rules")
    custom_scoring_rules: List[Dict[str, Any]] = []
    if raw_custom is not None:
        if not isinstance(raw_custom, list):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="custom_scoring_rules must be a list of rule objects.",
            )
        seen_ids = set()
        for idx_cr, item in enumerate(raw_custom, start=1):
            if not isinstance(item, dict):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Each entry in custom_scoring_rules must be an object.",
                )
            lbl = str(item.get("label") or item.get("name") or "").strip()[:80]
            if not lbl:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Each custom scoring rule requires a non-empty label.",
                )
            try:
                pts_val = float(item.get("points") if item.get("points") is not None else 0)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Custom rule '{lbl}' points must be a valid number.",
                )
            rid_raw = str(item.get("id") or "").strip() or f"rule_{idx_cr}_{lbl.lower().replace(' ', '_')[:24]}"
            while rid_raw in seen_ids:
                rid_raw = f"{rid_raw}_{idx_cr}"
            seen_ids.add(rid_raw)
            custom_scoring_rules.append({
                "id": rid_raw,
                "label": lbl,
                "points": int(pts_val) if pts_val == int(pts_val) else round(pts_val, 2),
            })

    return {
        "lobby_capacity": lobby_capacity,
        "matches_per_round": matches_per_round,
        "rounds_count": rounds_count,
        "points_table": points_table,
        "placement_points_table": points_table,
        "points_per_kill": points_per_kill,
        "points_per_zone": points_per_zone,
        "custom_scoring_rules": custom_scoring_rules,
        "quick_bonus_presets": quick_bonus_presets,
        "winner_rating_delta": winner_rating_delta,
        "mvp_rating_delta": mvp_rating_delta,
        "most_kills_rating_delta": most_kills_rating_delta,
        "tiebreakers": list(raw_ties),
        "allocation_strategy": alloc,
        "stage_cutoffs": stage_cutoffs,
        "stages": validated_stages,
    }


async def find_tournament_doc(
    db: AsyncIOMotorDatabase, identifier: str
) -> Optional[Dict[str, Any]]:
    if not identifier:
        return None
    or_clauses: List[Dict[str, Any]] = [
        {"_id": identifier},
        {"id": identifier},
        {"tournament_id": identifier},
        {"slug": identifier},
        {"slug": identifier.lower()},
    ]
    if ObjectId.is_valid(str(identifier)):
        try:
            or_clauses.append({"_id": ObjectId(str(identifier))})
        except Exception:
            pass
    return await db.tournaments.find_one({"$or": or_clauses})


async def emit_tournament_event(
    event_name: str,
    tournament_id: str,
    *,
    stage_id: Optional[str] = None,
    round_id: Optional[str] = None,
    match_id: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        await ws_manager.broadcast({
            "type": "TOURNAMENT_ENGINE_EVENT",
            "event": event_name,
            "tournament_id": str(tournament_id),
            "stage_id": stage_id,
            "round_id": round_id,
            "match_id": match_id,
            "payload": _clean_doc(payload or {}),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
    except Exception:
        # WebSocket broadcast failure must never roll back persisted match mutations
        pass


async def write_audit_log(
    db: AsyncIOMotorDatabase,
    *,
    tournament_id: str,
    action: str,
    actor_admin_id: str,
    stage_id: Optional[str] = None,
    round_id: Optional[str] = None,
    match_id: Optional[str] = None,
    previous_value: Any = None,
    new_value: Any = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    doc = TournamentAuditLogDoc(
        tournament_id=str(tournament_id),
        stage_id=stage_id,
        round_id=round_id,
        match_id=match_id,
        action=action,
        actor_admin_id=str(actor_admin_id),
        previous_value=previous_value,
        new_value=new_value,
        reason=reason,
    ).to_mongo()
    await db.tournament_audit_logs.insert_one(doc)
    return _clean_doc(doc) or {}


def _canonical_participant_key(participant_or_dict: Dict[str, Any]) -> str:
    return str(
        participant_or_dict.get("team_id")
        or participant_or_dict.get("user_id")
        or participant_or_dict.get("participant_id")
        or ""
    )


def default_br_lobby_capacity(tourn_doc: Dict[str, Any], *, is_solo: bool) -> int:
    """Return configured BR lobby capacity if explicitly stored, otherwise a sensible discipline default."""
    cfg = tourn_doc.get("format_config") or {}
    explicit_cfg_cap = cfg.get("lobby_capacity")
    if explicit_cfg_cap is not None and int(explicit_cfg_cap) >= 2:
        return int(explicit_cfg_cap)
    explicit_top_cap = tourn_doc.get("lobby_capacity")
    if explicit_top_cap is not None and int(explicit_top_cap) >= 2:
        return int(explicit_top_cap)

    game_str = str(
        tourn_doc.get("game")
        or tourn_doc.get("game_name")
        or tourn_doc.get("game_id")
        or ""
    ).lower()
    if "bgmi" in game_str:
        return 100 if is_solo else 25
    if "free" in game_str and "fire" in game_str:
        return 48 if is_solo else 12
    raw_cap = tourn_doc.get("max_teams") or tourn_doc.get("registration_capacity")
    if raw_cap and int(raw_cap) > 0:
        return int(raw_cap)
    return 48 if is_solo else 25


def normalize_round_status_display(raw: Optional[str]) -> str:
    val = str(raw or "scheduled").strip().lower()
    if val in {"live", "ongoing", "in_progress"}:
        return "Live"
    if val in {"completed", "concluded", "finished"}:
        return "Completed"
    if val in {"cancelled", "canceled"}:
        return "Cancelled"
    return "Scheduled"


def _normalize_roster_members(raw_members: Any, fallback_uid: str, fallback_name: str, fallback_username: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: set = set()
    if isinstance(raw_members, list):
        for m in raw_members:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("user_id") or "").strip()
            if not uid or uid in seen:
                continue
            seen.add(uid)
            uname = str(m.get("username") or m.get("display_name") or uid)
            disp = str(m.get("display_name") or uname)
            out.append({
                "user_id": uid,
                "username": uname,
                "display_name": disp,
                "kills": max(0, int(m.get("kills") or 0)),
            })
    if not out and fallback_uid:
        out.append({
            "user_id": str(fallback_uid),
            "username": str(fallback_username or fallback_name or fallback_uid),
            "display_name": str(fallback_name or fallback_username or fallback_uid),
            "kills": 0,
        })
    return out


def _extract_br_scoring_params(tourn_doc: Dict[str, Any]) -> Tuple[float, float, Dict[str, Any]]:
    """Extract active Battle Royale scoring weights and placement points table from tournament config."""
    cfg = tourn_doc.get("format_config") or {}
    ppk = float(cfg.get("points_per_kill") if cfg.get("points_per_kill") is not None else 1.0)
    ppz = float(cfg.get("points_per_zone") if cfg.get("points_per_zone") is not None else 0.0)
    pt_table = cfg.get("points_table") or cfg.get("placement_points_table") or DEFAULT_BR_POINTS_TABLE
    return ppk, ppz, dict(pt_table)


def _extract_custom_scoring_rules(tourn_doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    cfg = tourn_doc.get("format_config") or {}
    raw = cfg.get("custom_scoring_rules") or []
    out: List[Dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("id") and item.get("label"):
                out.append({
                    "id": str(item["id"]),
                    "label": str(item["label"]),
                    "points": float(item.get("points") or 0),
                })
    return out


def _compute_round_top_fragger(standings: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Detect the highest-kill individual player across a Battle Royale round's standings."""
    best: Optional[Dict[str, Any]] = None
    best_tuple = (-1, -1.0, "")
    for row in standings or []:
        t_pts = float(row.get("total_points") or 0)
        t_name = str(row.get("team_name") or row.get("username") or "")
        p_key = str(row.get("participant_key") or "")
        members = row.get("roster_members") or []
        if not members:
            k = int(row.get("kills") or 0)
            if k > 0:
                cand = (k, t_pts, t_name.lower())
                if cand > best_tuple:
                    best_tuple = cand
                    best = {
                        "user_id": str(row.get("user_id") or ""),
                        "username": str(row.get("username") or t_name),
                        "display_name": str(row.get("team_name") or row.get("username") or ""),
                        "team_name": t_name,
                        "participant_key": p_key,
                        "kills": k,
                    }
            continue
        for m in members:
            k = int(m.get("kills") or 0)
            if k <= 0:
                continue
            cand = (k, t_pts, str(m.get("username") or m.get("user_id") or "").lower())
            if cand > best_tuple:
                best_tuple = cand
                best = {
                    "user_id": str(m.get("user_id") or ""),
                    "username": str(m.get("username") or m.get("display_name") or m.get("user_id") or ""),
                    "display_name": str(m.get("display_name") or m.get("username") or ""),
                    "team_name": t_name,
                    "participant_key": p_key,
                    "kills": k,
                }
    return best


def _compute_sorted_br_standings(
    entries: List[Dict[str, Any]],
    *,
    points_per_kill: float = 1.0,
    points_per_zone: float = 0.0,
    points_table: Optional[Dict[str, Any]] = None,
    custom_rules: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Normalize and deterministically sort Battle Royale round standings."""
    pt_map = {str(k): float(v) for k, v in (points_table or {}).items()}
    rule_pts_map = {str(r["id"]): float(r.get("points") or 0) for r in (custom_rules or []) if isinstance(r, dict) and r.get("id")}
    normalized: List[Dict[str, Any]] = []
    for idx, entry in enumerate(entries, start=1):
        p_key = str(
            entry.get("participant_key")
            or (f"team:{entry['team_id']}" if entry.get("team_id") else f"user:{entry.get('user_id') or idx}")
        )
        raw_uid = str(entry.get("user_id") or "")
        if not raw_uid:
            raw_uid = p_key[5:] if p_key.startswith("user:") else p_key
        u_id = raw_uid
        t_name = str(entry.get("team_name") or entry.get("username") or u_id)
        u_name = str(entry.get("username") or entry.get("team_name") or u_id)
        roster_members = _normalize_roster_members(
            entry.get("roster_members"),
            u_id,
            t_name,
            u_name,
        )

        if entry.get("sync_kills_from_roster") is True and roster_members:
            kills = float(sum(int(m.get("kills") or 0) for m in roster_members))
        else:
            kills = float(entry.get("kills") if entry.get("kills") is not None else entry.get("eliminations") or 0)

        zones_survived = max(0, int(entry.get("zones_survived") or 0))
        zone_pts = round(zones_survived * points_per_zone, 4)
        bonus_pts = float(entry.get("bonus_points") or 0.0)

        raw_cc = entry.get("custom_counts")
        custom_counts: Dict[str, int] = {}
        if isinstance(raw_cc, dict):
            for rk, rv in raw_cc.items():
                custom_counts[str(rk)] = max(0, int(rv or 0))
        if rule_pts_map:
            custom_pts = round(
                sum(custom_counts.get(rk, 0) * rpts for rk, rpts in rule_pts_map.items()),
                4,
            )
        else:
            custom_pts = float(entry.get("custom_points") or 0.0)

        is_alive = bool(entry.get("is_alive", not bool(entry.get("is_eliminated", False))))

        raw_place = entry.get("placement")
        placement: Optional[int] = (
            int(raw_place)
            if raw_place is not None and str(raw_place).strip() != "" and int(raw_place) > 0
            else None
        )

        if entry.get("auto_compute_placement") is True:
            placement_pts = float(pt_map.get(str(placement), 0.0)) if placement is not None else 0.0
        elif entry.get("placement_points") is not None:
            placement_pts = float(entry.get("placement_points"))
        elif entry.get("placementPts") is not None:
            placement_pts = float(entry.get("placementPts"))
        elif placement is not None and pt_map:
            placement_pts = float(pt_map.get(str(placement), 0.0))
        else:
            placement_pts = 0.0

        raw_total = entry.get("total_points") if entry.get("total_points") is not None else entry.get("totalPts")
        if raw_total is not None and entry.get("auto_compute_total") is not True:
            total_pts = float(raw_total)
        else:
            total_pts = round(kills * points_per_kill + zone_pts + placement_pts + bonus_pts + custom_pts, 4)

        raw_rank = entry.get("rank")
        explicit_rank = int(raw_rank) if raw_rank is not None and str(raw_rank).strip() != "" and int(raw_rank) > 0 else None
        normalized.append({
            "participant_key": p_key,
            "user_id": u_id,
            "team_id": entry.get("team_id"),
            "team_name": t_name,
            "username": u_name,
            "roster_user_ids": list(entry.get("roster_user_ids") or [m["user_id"] for m in roster_members]),
            "roster_members": roster_members,
            "is_alive": is_alive,
            "is_eliminated": not is_alive,
            "placement": placement,
            "kills": int(kills) if kills == int(kills) else round(kills, 2),
            "zones_survived": zones_survived,
            "zone_points": int(zone_pts) if zone_pts == int(zone_pts) else round(zone_pts, 2),
            "custom_counts": custom_counts,
            "custom_points": int(custom_pts) if custom_pts == int(custom_pts) else round(custom_pts, 2),
            "placement_points": int(placement_pts) if placement_pts == int(placement_pts) else round(placement_pts, 2),
            "bonus_points": int(bonus_pts) if bonus_pts == int(bonus_pts) else round(bonus_pts, 2),
            "total_points": int(total_pts) if total_pts == int(total_pts) else round(total_pts, 2),
            "qualified": bool(entry.get("qualified", False)),
            "_explicit_rank": explicit_rank,
            "_orig_idx": idx,
        })

    # If any standing has non-zero points/kills/zones/bonus or placement, sort deterministically
    has_scores = any(
        r["total_points"] != 0
        or r["kills"] != 0
        or r["placement_points"] != 0
        or r["zones_survived"] != 0
        or r["custom_points"] != 0
        or r["bonus_points"] != 0
        or r["placement"] is not None
        for r in normalized
    )
    all_have_explicit = len(normalized) > 0 and all(r["_explicit_rank"] is not None for r in normalized)
    if has_scores:
        normalized.sort(
            key=lambda r: (
                -float(r["total_points"]),
                -float(r["kills"]),
                -float(r["placement_points"]),
                r["placement"] if r["placement"] is not None else 999999,
                r["_explicit_rank"] if r["_explicit_rank"] is not None else 999999,
                r["team_name"].lower(),
            )
        )
    elif all_have_explicit:
        normalized.sort(key=lambda r: (r["_explicit_rank"], r["_orig_idx"]))

    out: List[Dict[str, Any]] = []
    for pos, row in enumerate(normalized, start=1):
        exp_r = row.pop("_explicit_rank", None)
        row.pop("_orig_idx", None)
        row["rank"] = pos if has_scores or exp_r is None else exp_r
        out.append(row)
    return out


async def load_eligible_participants(
    db: AsyncIOMotorDatabase, tourn_doc: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Load strictly verified, active participants from MongoDB registrations (zero mock entries)."""
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    tslug = str(tourn_doc.get("slug") or tid)
    id_variants: List[Any] = [tid, tslug]
    parent_tid = str(tourn_doc.get("parent_tournament_id") or "").strip()
    if parent_tid and parent_tid not in id_variants:
        id_variants.append(parent_tid)
        if ObjectId.is_valid(parent_tid):
            id_variants.append(ObjectId(parent_tid))
    if ObjectId.is_valid(tid):
        id_variants.append(ObjectId(tid))

    regs = await db.tournament_registrations.find({
        "$or": [{"tournament_id": {"$in": id_variants}}, {"tournament_id": tid}, {"tournament_id": tslug}],
        "payment_status": {"$in": ["PAID", "FREE"]},
        "status": {"$nin": ["CANCELLED", "WITHDRAWN", "REJECTED", "DELETED"]},
    }).to_list(length=2000)

    participants: List[Dict[str, Any]] = []
    seen_keys = set()

    for idx, reg in enumerate(regs, start=1):
        team_id = reg.get("team_id")
        player_id = reg.get("player_id") or reg.get("user_id")
        seed = reg.get("seed") if reg.get("seed") is not None else idx

        if team_id:
            t_str = str(team_id)
            if f"team:{t_str}" in seen_keys:
                continue
            t_or: List[Any] = [{"_id": team_id}, {"id": team_id}]
            if ObjectId.is_valid(t_str):
                t_or.append({"_id": ObjectId(t_str)})
            t_doc = await db.teams.find_one({"$or": t_or})
            if t_doc:
                canon_team_id = str(t_doc.get("_id", t_doc.get("id")))
                seen_keys.add(f"team:{t_str}")
                seen_keys.add(f"team:{canon_team_id}")
                cap_id = str(t_doc.get("captain_id") or player_id or "")
                roster_ids: List[str] = []
                if cap_id:
                    roster_ids.append(cap_id)
                for m in t_doc.get("members") or []:
                    m_uid = str(m.get("user_id") if isinstance(m, dict) else getattr(m, "user_id", ""))
                    if m_uid and m_uid not in roster_ids:
                        roster_ids.append(m_uid)
                cap_user = None
                if cap_id:
                    u_or: List[Any] = [{"_id": cap_id}, {"id": cap_id}, {"clerk_user_id": cap_id}]
                    cap_user = await db.users.find_one({"$or": u_or})
                cap_uname = (
                    (cap_user.get("username") if cap_user else None)
                    or t_doc.get("captain_username")
                    or t_doc.get("name")
                    or "Captain"
                )
                canonical_owner = str(cap_user.get("_id", cap_user.get("id"))) if cap_user else cap_id
                if canonical_owner and canonical_owner not in roster_ids:
                    roster_ids.insert(0, canonical_owner)
                if cap_user and cap_user.get("clerk_user_id"):
                    ck = str(cap_user["clerk_user_id"])
                    if ck not in roster_ids:
                        roster_ids.append(ck)

                # Resolve full member roster metadata (usernames & display names) for BR kill roll-up & Leaderboard awards
                roster_members: List[Dict[str, Any]] = []
                member_lookup_ids: List[str] = []
                seen_member_uids: set = set()
                raw_member_fallback: Dict[str, str] = {}
                if canonical_owner:
                    member_lookup_ids.append(canonical_owner)
                for m in t_doc.get("members") or []:
                    m_uid = str(m.get("user_id") if isinstance(m, dict) else getattr(m, "user_id", ""))
                    if m_uid:
                        if m_uid not in member_lookup_ids:
                            member_lookup_ids.append(m_uid)
                        if isinstance(m, dict):
                            raw_member_fallback[m_uid] = str(m.get("username") or m.get("display_name") or m.get("ign") or "")

                resolved_users_map: Dict[str, Dict[str, Any]] = {}
                if member_lookup_ids:
                    u_docs = await db.users.find({
                        "$or": [
                            {"_id": {"$in": member_lookup_ids}},
                            {"id": {"$in": member_lookup_ids}},
                            {"clerk_user_id": {"$in": member_lookup_ids}},
                        ]
                    }).to_list(length=50)
                    for ud in u_docs:
                        c_uid = str(ud.get("_id", ud.get("id")))
                        resolved_users_map[c_uid] = ud
                        if ud.get("id"):
                            resolved_users_map[str(ud["id"])] = ud
                        if ud.get("clerk_user_id"):
                            resolved_users_map[str(ud["clerk_user_id"])] = ud

                for m_ref in member_lookup_ids:
                    u_obj = resolved_users_map.get(m_ref)
                    canon_m_uid = str(u_obj.get("_id", u_obj.get("id"))) if u_obj else m_ref
                    if canon_m_uid in seen_member_uids:
                        continue
                    seen_member_uids.add(canon_m_uid)
                    if canon_m_uid not in roster_ids:
                        roster_ids.append(canon_m_uid)
                    m_uname = (
                        (u_obj.get("username") if u_obj else None)
                        or raw_member_fallback.get(m_ref)
                        or cap_uname
                    )
                    m_disp = (
                        (u_obj.get("display_name") if u_obj else None)
                        or m_uname
                    )
                    roster_members.append({
                        "user_id": canon_m_uid,
                        "username": str(m_uname),
                        "display_name": str(m_disp),
                        "kills": 0,
                    })

                participants.append({
                    "participant_key": f"team:{canon_team_id}",
                    "team_id": canon_team_id,
                    "user_id": canonical_owner or canon_team_id,
                    "roster_user_ids": roster_ids or [canonical_owner or canon_team_id],
                    "roster_members": roster_members or [{
                        "user_id": canonical_owner or canon_team_id,
                        "username": str(cap_uname),
                        "display_name": str(cap_uname),
                        "kills": 0,
                    }],
                    "team_name": str(t_doc.get("name") or reg.get("team_name") or f"Team {canon_team_id}"),
                    "username": str(cap_uname),
                    "is_solo": False,
                    "seed": int(seed),
                })
            else:
                seen_keys.add(f"team:{t_str}")
                cap_id = str(reg.get("captain_id") or player_id or t_str)
                uname_fb = str(reg.get("username") or reg.get("team_name") or cap_id)
                participants.append({
                    "participant_key": f"team:{t_str}",
                    "team_id": t_str,
                    "user_id": cap_id,
                    "roster_user_ids": [cap_id],
                    "roster_members": [{
                        "user_id": cap_id,
                        "username": uname_fb,
                        "display_name": str(reg.get("team_name") or uname_fb),
                        "kills": 0,
                    }],
                    "team_name": str(reg.get("team_name") or f"Team {t_str}"),
                    "username": uname_fb,
                    "is_solo": False,
                    "seed": int(seed),
                })
        elif player_id:
            u_str = str(player_id)
            if f"user:{u_str}" in seen_keys:
                continue
            u_or: List[Any] = [{"_id": player_id}, {"id": player_id}, {"clerk_user_id": player_id}]
            if ObjectId.is_valid(u_str):
                u_or.append({"_id": ObjectId(u_str)})
            u_doc = await db.users.find_one({"$or": u_or})
            canon_uid = str(u_doc.get("_id", u_doc.get("id"))) if u_doc else u_str
            seen_keys.add(f"user:{u_str}")
            seen_keys.add(f"user:{canon_uid}")
            roster_ids = [canon_uid]
            if u_doc and u_doc.get("clerk_user_id"):
                ck = str(u_doc["clerk_user_id"])
                if ck not in roster_ids:
                    roster_ids.append(ck)
            uname = (
                (u_doc.get("username") if u_doc else None)
                or reg.get("username")
                or reg.get("team_name")
                or f"Player {canon_uid}"
            )
            display = (
                (u_doc.get("display_name") if u_doc else None)
                or reg.get("team_name")
                or uname
            )
            participants.append({
                "participant_key": f"user:{canon_uid}",
                "team_id": None,
                "user_id": canon_uid,
                "roster_user_ids": roster_ids,
                "roster_members": [{
                    "user_id": canon_uid,
                    "username": str(uname),
                    "display_name": str(display),
                    "kills": 0,
                }],
                "team_name": str(display),
                "username": str(uname),
                "is_solo": True,
                "seed": int(seed),
            })

    participants.sort(key=lambda p: (int(p.get("seed") or 999999), p["team_name"].lower()))
    for idx, p in enumerate(participants, start=1):
        p["seed"] = idx
    return participants


def _standard_bracket_order(size: int) -> List[int]:
    """Return recursive standard seeding bracket index order of length `size` (power of 2)."""
    order = [0, 1]
    while len(order) < size:
        next_sum = len(order) * 2 - 1
        order = [x for idx in order for x in (idx, next_sum - idx)]
    return order


def _elimination_round_name(round_number: int, total_rounds: int, bracket_size: int) -> str:
    remaining = total_rounds - round_number
    if remaining == 0:
        return "Grand Finals"
    if remaining == 1:
        return "Semi-finals"
    if remaining == 2:
        return "Quarter-finals"
    teams_in_round = bracket_size // (2 ** (round_number - 1))
    return f"Round of {teams_in_round}"


def _allocate_br_lobbies(
    participants: List[Dict[str, Any]],
    lobby_capacity: int,
    strategy: str,
    rng_seed: Optional[int] = None,
) -> List[List[Dict[str, Any]]]:
    n = len(participants)
    if n == 0:
        return []
    num_lobbies = max(1, math.ceil(n / max(2, lobby_capacity)))
    pool = [dict(p) for p in participants]
    strat = (strategy or "balanced").lower().strip()

    if strat == "random":
        rng = random.Random(rng_seed)
        rng.shuffle(pool)
        lobbies: List[List[Dict[str, Any]]] = [[] for _ in range(num_lobbies)]
        for idx, p in enumerate(pool):
            lobbies[idx % num_lobbies].append(p)
        return lobbies

    if strat == "seeded":
        # Snake draft by seed across lobbies (0..L-1, L-1..0)
        pool.sort(key=lambda p: int(p.get("seed") or 999999))
        lobbies = [[] for _ in range(num_lobbies)]
        for idx, p in enumerate(pool):
            cycle = idx // num_lobbies
            pos = idx % num_lobbies
            target_lobby = pos if cycle % 2 == 0 else (num_lobbies - 1 - pos)
            lobbies[target_lobby].append(p)
        return lobbies

    # Default "balanced": even round-robin partition across num_lobbies
    lobbies = [[] for _ in range(num_lobbies)]
    for idx, p in enumerate(pool):
        lobbies[idx % num_lobbies].append(p)
    return lobbies


async def _generate_elimination_structure(
    db: AsyncIOMotorDatabase,
    tourn_doc: Dict[str, Any],
    participants: List[Dict[str, Any]],
    format_config: Dict[str, Any],
    *,
    preview: bool,
    admin_id: str,
    rng_seed: Optional[int] = None,
) -> Dict[str, Any]:
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    n = len(participants)
    if n < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least 2 confirmed participants are required to generate an Elimination bracket.",
        )

    seeding_mode = str(format_config.get("seeding_mode") or "seeded").lower()
    best_of = int(format_config.get("best_of") or 1)
    third_place_enabled = bool(format_config.get("third_place_match", False))

    ordered = [dict(p) for p in participants]
    if seeding_mode == "random":
        rng = random.Random(rng_seed)
        rng.shuffle(ordered)
        for idx, p in enumerate(ordered, start=1):
            p["seed"] = idx

    bracket_size = 2 ** math.ceil(math.log2(n))
    total_rounds = int(math.log2(bracket_size))
    slot_indices = _standard_bracket_order(bracket_size)

    stage = StageDoc(
        tournament_id=tid,
        name="Knockout Bracket",
        order_index=1,
        stage_type="elimination",
        status="scheduled",
        allocation_strategy=seeding_mode,
    )

    rounds_out: List[RoundDoc] = []
    matches_out: List[EngineMatchDoc] = []
    participants_out: List[MatchParticipantDoc] = []
    round_matches_grid: Dict[int, List[EngineMatchDoc]] = {}

    global_match_counter = 0
    for r_num in range(1, total_rounds + 1):
        r_name = _elimination_round_name(r_num, total_rounds, bracket_size)
        num_matches = bracket_size // (2 ** r_num)
        r_doc = RoundDoc(
            tournament_id=tid,
            stage_id=stage.stage_id,
            name=r_name,
            round_number=r_num,
            matches_required=num_matches,
            status="scheduled",
        )
        rounds_out.append(r_doc)
        round_matches_grid[r_num] = []
        for m_idx in range(num_matches):
            global_match_counter += 1
            m_doc = EngineMatchDoc(
                tournament_id=tid,
                stage_id=stage.stage_id,
                round_id=r_doc.round_id,
                match_number=global_match_counter,
                label=f"M{global_match_counter}",
                status=MATCH_STATUS_SCHEDULED,
                game_mode=tourn_doc.get("game") or tourn_doc.get("game_name"),
                best_of=best_of,
            )
            round_matches_grid[r_num].append(m_doc)
            matches_out.append(m_doc)

    # Wire next_match_id & next_slot cleanly across rounds
    for r_num in range(1, total_rounds):
        cur_matches = round_matches_grid[r_num]
        nxt_matches = round_matches_grid[r_num + 1]
        for idx, m_doc in enumerate(cur_matches):
            target = nxt_matches[idx // 2]
            m_doc.next_match_id = target.match_id
            m_doc.next_slot = "slot_a" if idx % 2 == 0 else "slot_b"

    # Optional Third-Place Match fed by losers of Semi-finals
    third_place_match: Optional[EngineMatchDoc] = None
    if third_place_enabled and total_rounds >= 2:
        semi_round_num = total_rounds - 1
        semi_matches = round_matches_grid[semi_round_num]
        finals_round = rounds_out[-1]
        global_match_counter += 1
        third_place_match = EngineMatchDoc(
            tournament_id=tid,
            stage_id=stage.stage_id,
            round_id=finals_round.round_id,
            match_number=global_match_counter,
            label="M3P",
            status=MATCH_STATUS_SCHEDULED,
            game_mode=tourn_doc.get("game") or tourn_doc.get("game_name"),
            best_of=best_of,
            is_third_place=True,
        )
        finals_round.matches_required += 1
        matches_out.append(third_place_match)
        for s_idx, s_match in enumerate(semi_matches[:2]):
            s_match.third_place_match_id = third_place_match.match_id
            s_match.third_place_slot = "slot_a" if s_idx == 0 else "slot_b"

    # Populate Round 1 participants & handle BYEs (is_bye=True) cleanly
    r1_matches = round_matches_grid[1]
    match_lookup: Dict[str, EngineMatchDoc] = {m.match_id: m for m in matches_out}

    for m_idx, m_doc in enumerate(r1_matches):
        idx_a = slot_indices[m_idx * 2]
        idx_b = slot_indices[m_idx * 2 + 1]
        p_a = ordered[idx_a] if idx_a < n else None
        p_b = ordered[idx_b] if idx_b < n else None

        # Ensure single contestant in a bye match sits consistently as slot_a if only slot_b populated
        if p_a is None and p_b is not None:
            p_a, p_b = p_b, None

        created_a = None
        if p_a is not None:
            created_a = MatchParticipantDoc(
                tournament_id=tid,
                stage_id=stage.stage_id,
                round_id=m_doc.round_id,
                match_id=m_doc.match_id,
                slot="slot_a",
                user_id=p_a["user_id"],
                roster_user_ids=p_a["roster_user_ids"],
                team_id=p_a["team_id"],
                team_name=p_a["team_name"],
                username=p_a["username"],
                seed=p_a["seed"],
            )
            participants_out.append(created_a)

        created_b = None
        if p_b is not None:
            created_b = MatchParticipantDoc(
                tournament_id=tid,
                stage_id=stage.stage_id,
                round_id=m_doc.round_id,
                match_id=m_doc.match_id,
                slot="slot_b",
                user_id=p_b["user_id"],
                roster_user_ids=p_b["roster_user_ids"],
                team_id=p_b["team_id"],
                team_name=p_b["team_name"],
                username=p_b["username"],
                seed=p_b["seed"],
            )
            participants_out.append(created_b)

        if created_a is not None and created_b is None:
            # Bye match: advance recipient directly into next_match_id without creating fake played stats
            m_doc.is_bye = True
            m_doc.status = MATCH_STATUS_APPROVED
            m_doc.winner_participant_id = created_a.participant_id
            m_doc.approved_result_version = 1
            created_a.result_status = "approved"
            created_a.qualification_status = "qualified"

            if m_doc.next_match_id and m_doc.next_slot:
                nxt = match_lookup[m_doc.next_match_id]
                adv = MatchParticipantDoc(
                    tournament_id=tid,
                    stage_id=nxt.stage_id,
                    round_id=nxt.round_id,
                    match_id=nxt.match_id,
                    slot=m_doc.next_slot,
                    user_id=created_a.user_id,
                    roster_user_ids=list(created_a.roster_user_ids),
                    team_id=created_a.team_id,
                    team_name=created_a.team_name,
                    username=created_a.username,
                    seed=created_a.seed,
                )
                participants_out.append(adv)

    stage_dicts = [stage.to_mongo()]
    round_dicts = [r.to_mongo() for r in rounds_out]
    match_dicts = [m.to_mongo() for m in matches_out]
    part_dicts = [p.to_mongo() for p in participants_out]

    if not preview:
        await _persist_generated_structure(
            db, tid, stage_dicts, round_dicts, match_dicts, part_dicts, admin_id, "elimination"
        )

    return {
        "preview": preview,
        "format": "elimination",
        "tournament_id": tid,
        "participant_count": n,
        "bracket_size": bracket_size,
        "bye_count": bracket_size - n,
        "stages": [_clean_doc(s) for s in stage_dicts],
        "rounds": [_clean_doc(r) for r in round_dicts],
        "matches": [sanitize_match_for_public(m) for m in match_dicts],
        "participants": [_clean_doc(p) for p in part_dicts],
    }


async def _generate_battle_royale_structure(
    db: AsyncIOMotorDatabase,
    tourn_doc: Dict[str, Any],
    participants: List[Dict[str, Any]],
    format_config: Dict[str, Any],
    *,
    preview: bool,
    admin_id: str,
    rng_seed: Optional[int] = None,
) -> Dict[str, Any]:
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    n = len(participants)
    if n < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least 2 confirmed participants are required to generate Battle Royale lobbies.",
        )

    default_cap = int(format_config.get("lobby_capacity") or 16)
    default_mpr = int(format_config.get("matches_per_round") or 1)
    default_rounds = int(format_config.get("rounds_count") or 1)
    default_alloc = str(format_config.get("allocation_strategy") or "balanced")
    raw_stages = list(format_config.get("stages") or [])
    stage_cutoffs = list(format_config.get("stage_cutoffs") or [])

    if not raw_stages:
        if stage_cutoffs:
            for idx, cutoff in enumerate(stage_cutoffs, start=1):
                raw_stages.append({
                    "name": "Qualifiers" if idx == 1 else f"Semi-finals {idx - 1}",
                    "order_index": idx,
                    "stage_type": "battle_royale",
                    "rounds_count": default_rounds,
                    "matches_per_round": default_mpr,
                    "qualification_cutoff": cutoff,
                    "lobby_capacity": default_cap,
                    "allocation_strategy": default_alloc,
                })
            raw_stages.append({
                "name": "Grand Finals",
                "order_index": len(stage_cutoffs) + 1,
                "stage_type": "battle_royale",
                "rounds_count": default_rounds,
                "matches_per_round": default_mpr,
                "qualification_cutoff": None,
                "lobby_capacity": default_cap,
                "allocation_strategy": default_alloc,
            })
        else:
            raw_stages.append({
                "name": "Main Stage",
                "order_index": 1,
                "stage_type": "battle_royale",
                "rounds_count": default_rounds,
                "matches_per_round": default_mpr,
                "qualification_cutoff": None,
                "lobby_capacity": default_cap,
                "allocation_strategy": default_alloc,
            })

    stage_docs: List[StageDoc] = []
    round_docs: List[RoundDoc] = []
    match_docs: List[EngineMatchDoc] = []
    part_docs: List[MatchParticipantDoc] = []

    raw_stages.sort(key=lambda s: int(s.get("order_index") or 1))
    first_stage_lobbies_preview: List[List[Dict[str, Any]]] = []

    for s_idx, st_cfg in enumerate(raw_stages, start=1):
        st_cap = int(st_cfg.get("lobby_capacity") or default_cap)
        st_alloc = str(st_cfg.get("allocation_strategy") or default_alloc)
        st_cutoff = st_cfg.get("qualification_cutoff")
        st_rounds = int(st_cfg.get("rounds_count") or default_rounds)
        st_mpr = int(st_cfg.get("matches_per_round") or default_mpr)

        s_doc = StageDoc(
            tournament_id=tid,
            name=str(st_cfg.get("name") or f"Stage {s_idx}"),
            order_index=s_idx,
            stage_type="battle_royale",
            status="scheduled" if s_idx == 1 else "draft",
            qualification_cutoff=int(st_cutoff) if st_cutoff is not None else None,
            lobby_capacity=st_cap,
            rounds_count=st_rounds,
            matches_per_round=st_mpr,
            allocation_strategy=st_alloc,
        )
        stage_docs.append(s_doc)

        # Stage 1 gets all eligible registered participants immediately.
        # Later stages wait for prior stage qualification cutoff completion.
        if s_idx == 1:
            lobbies = _allocate_br_lobbies(participants, st_cap, st_alloc, rng_seed=rng_seed)
            first_stage_lobbies_preview = lobbies
            lobbies_count = len(lobbies)
            for r_num in range(1, st_rounds + 1):
                total_matches_in_round = lobbies_count * st_mpr
                r_doc = RoundDoc(
                    tournament_id=tid,
                    stage_id=s_doc.stage_id,
                    name=f"{s_doc.name} Round {r_num}" if st_rounds > 1 else s_doc.name,
                    round_number=r_num,
                    matches_required=total_matches_in_round,
                    status="scheduled",
                )
                round_docs.append(r_doc)
                m_counter = 0
                for g_idx, lobby_teams in enumerate(lobbies, start=1):
                    for rep_idx in range(1, st_mpr + 1):
                        m_counter += 1
                        label = (
                            f"Lobby {g_idx}"
                            if st_mpr == 1
                            else f"Lobby {g_idx} - Match {rep_idx}"
                        )
                        m_doc = EngineMatchDoc(
                            tournament_id=tid,
                            stage_id=s_doc.stage_id,
                            round_id=r_doc.round_id,
                            match_number=m_counter,
                            label=label,
                            status=MATCH_STATUS_SCHEDULED,
                            game_mode=tourn_doc.get("game") or tourn_doc.get("game_name"),
                            lobby_capacity=st_cap,
                        )
                        match_docs.append(m_doc)
                        for slot_num, p in enumerate(lobby_teams, start=1):
                            part_docs.append(
                                MatchParticipantDoc(
                                    tournament_id=tid,
                                    stage_id=s_doc.stage_id,
                                    round_id=r_doc.round_id,
                                    match_id=m_doc.match_id,
                                    slot=slot_num,
                                    user_id=p["user_id"],
                                    roster_user_ids=p["roster_user_ids"],
                                    team_id=p["team_id"],
                                    team_name=p["team_name"],
                                    username=p["username"],
                                    seed=p["seed"],
                                    alive_count=1,
                                )
                            )
        else:
            # Planned downstream stage awaiting qualification cutoff from prior stage
            r_doc = RoundDoc(
                tournament_id=tid,
                stage_id=s_doc.stage_id,
                name=f"{s_doc.name} Round 1",
                round_number=1,
                matches_required=0,
                status="draft",
            )
            round_docs.append(r_doc)

    stage_dicts = [s.to_mongo() for s in stage_docs]
    round_dicts = [r.to_mongo() for r in round_docs]
    match_dicts = [m.to_mongo() for m in match_docs]
    part_dicts = [p.to_mongo() for p in part_docs]

    if not preview:
        await _persist_generated_structure(
            db, tid, stage_dicts, round_dicts, match_dicts, part_dicts, admin_id, "battle_royale"
        )

    return {
        "preview": preview,
        "format": "battle_royale",
        "tournament_id": tid,
        "participant_count": n,
        "lobby_count": len(first_stage_lobbies_preview),
        "lobby_capacity": default_cap,
        "stages": [_clean_doc(s) for s in stage_dicts],
        "rounds": [_clean_doc(r) for r in round_dicts],
        "matches": [sanitize_match_for_public(m) for m in match_dicts],
        "participants": [_clean_doc(p) for p in part_dicts],
    }


async def _persist_generated_structure(
    db: AsyncIOMotorDatabase,
    tid: str,
    stage_dicts: List[Dict[str, Any]],
    round_dicts: List[Dict[str, Any]],
    match_dicts: List[Dict[str, Any]],
    part_dicts: List[Dict[str, Any]],
    admin_id: str,
    fmt: str,
) -> None:
    # Check no matches already approved or live before regenerating
    existing_active = await db.matches.count_documents({
        "tournament_id": tid,
        "status": {"$in": [MATCH_STATUS_LIVE, MATCH_STATUS_APPROVED, MATCH_STATUS_PENDING_APPROVAL]},
        "is_bye": {"$ne": True},
    })
    if existing_active > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot regenerate structure while matches are Live, Pending Approval, or Approved.",
        )

    await db.stages.delete_many({"tournament_id": tid})
    await db.rounds.delete_many({"tournament_id": tid})
    await db.matches.delete_many({"tournament_id": tid})
    await db.match_participants.delete_many({"tournament_id": tid})

    if stage_dicts:
        await db.stages.insert_many(stage_dicts)
    if round_dicts:
        await db.rounds.insert_many(round_dicts)
    if match_dicts:
        await db.matches.insert_many(match_dicts)
    if part_dicts:
        await db.match_participants.insert_many(part_dicts)

    await write_audit_log(
        db,
        tournament_id=tid,
        action="GENERATE_STRUCTURE",
        actor_admin_id=admin_id,
        new_value={
            "format": fmt,
            "stages": len(stage_dicts),
            "rounds": len(round_dicts),
            "matches": len(match_dicts),
            "participants": len(part_dicts),
        },
        reason="Tournament structure generated",
    )
    await emit_tournament_event(
        "STANDINGS_RECALCULATED",
        tid,
        payload={"action": "structure_generated", "matches_count": len(match_dicts)},
    )


async def generate_tournament_structure(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    admin_id: str,
    preview: bool = False,
    rng_seed: Optional[int] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")

    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    cfg = validate_format_config(
        fmt,
        tourn_doc.get("format_config"),
        registration_capacity=int(tourn_doc.get("registration_capacity") or tourn_doc.get("max_teams") or 16),
        team_size=int(tourn_doc.get("team_size") or tourn_doc.get("max_team_size") or 1),
    )

    async with _get_lock(tid):
        participants = await load_eligible_participants(db, tourn_doc)
        if fmt == "elimination":
            return await _generate_elimination_structure(
                db, tourn_doc, participants, cfg, preview=preview, admin_id=admin_id, rng_seed=rng_seed
            )
        return await _generate_battle_royale_structure(
            db, tourn_doc, participants, cfg, preview=preview, admin_id=admin_id, rng_seed=rng_seed
        )


def _compute_br_participant_scores(
    placement: Optional[int],
    eliminations: int,
    bonus_points: float,
    result_status: str,
    points_table: Dict[str, float],
    points_per_kill: float,
) -> Tuple[float, float, float]:
    if result_status == "dq" or placement is None:
        placement_pts = 0.0
    else:
        placement_pts = float(points_table.get(str(placement), 0.0))
    kill_pts = float(max(0, int(eliminations))) * float(points_per_kill)
    total_pts = round(placement_pts + kill_pts + float(bonus_points or 0.0), 4)
    return placement_pts, kill_pts, total_pts


def _aggregate_br_standings(
    participant_docs: List[Dict[str, Any]],
    tiebreakers: List[str],
) -> List[Dict[str, Any]]:
    grouped: Dict[str, Dict[str, Any]] = {}
    for p in participant_docs:
        key = _canonical_participant_key(p)
        if not key:
            continue
        if key not in grouped:
            grouped[key] = {
                "participant_id": p.get("participant_id"),
                "team_id": p.get("team_id"),
                "user_id": p.get("user_id"),
                "team_name": p.get("team_name") or p.get("username") or key,
                "username": p.get("username") or p.get("team_name") or key,
                "roster_user_ids": list(p.get("roster_user_ids") or []),
                "seed": p.get("seed"),
                "matches_played": 0,
                "wins": 0,
                "total_eliminations": 0,
                "total_placement_points": 0.0,
                "total_kill_points": 0.0,
                "total_bonus_points": 0.0,
                "total_points": 0.0,
                "best_placement": None,
                "latest_placement": p.get("placement"),
                "alive_count": p.get("alive_count"),
                "is_eliminated": bool(p.get("is_eliminated", False)),
                "qualification_status": p.get("qualification_status"),
                "result_status": p.get("result_status"),
            }
        agg = grouped[key]
        agg["matches_played"] += 1
        place = p.get("placement")
        if place is not None:
            place_int = int(place)
            if place_int == 1 and p.get("result_status") != "dq":
                agg["wins"] += 1
            if agg["best_placement"] is None or place_int < agg["best_placement"]:
                agg["best_placement"] = place_int
            agg["latest_placement"] = place_int
        agg["total_eliminations"] += int(p.get("eliminations") or 0)
        agg["total_placement_points"] = round(
            agg["total_placement_points"] + float(p.get("placement_points") or 0.0), 4
        )
        agg["total_kill_points"] = round(
            agg["total_kill_points"] + float(p.get("kill_points") or 0.0), 4
        )
        agg["total_bonus_points"] = round(
            agg["total_bonus_points"] + float(p.get("bonus_points") or 0.0), 4
        )
        agg["total_points"] = round(
            agg["total_points"] + float(p.get("total_points") or 0.0), 4
        )
        if p.get("qualification_status") in {"qualified", "eliminated", "champion"}:
            agg["qualification_status"] = p["qualification_status"]
        if p.get("is_eliminated"):
            agg["is_eliminated"] = True

    rows = list(grouped.values())

    def _sort_key(row: Dict[str, Any]) -> Tuple[Any, ...]:
        parts: List[Any] = []
        for tb in tiebreakers or DEFAULT_BR_TIEBREAKERS:
            if tb == "total_points":
                parts.append(-float(row["total_points"]))
            elif tb == "wins":
                parts.append(-int(row["wins"]))
            elif tb == "total_placement_points":
                parts.append(-float(row["total_placement_points"]))
            elif tb == "total_eliminations":
                parts.append(-int(row["total_eliminations"]))
            elif tb == "best_placement":
                parts.append(int(row["best_placement"]) if row["best_placement"] is not None else 999999)
        parts.append(row["team_name"].lower())
        parts.append(str(row["user_id"]))
        return tuple(parts)

    rows.sort(key=_sort_key)
    for rank, row in enumerate(rows, start=1):
        row["rank"] = rank
    return rows


async def get_tournament_leaderboards(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    scope: str = "overall",
    match_id: Optional[str] = None,
    round_id: Optional[str] = None,
    stage_id: Optional[str] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")

    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    cfg = tourn_doc.get("format_config") or {}
    tiebreakers = cfg.get("tiebreakers") or list(DEFAULT_BR_TIEBREAKERS)
    clean_scope = str(scope or "overall").strip().lower()
    if clean_scope not in {"match", "round", "overall"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="scope must be one of: match, round, overall.",
        )

    if fmt == "elimination":
        matches = await db.matches.find({"tournament_id": tid}).sort("match_number", 1).to_list(length=500)
        parts = await db.match_participants.find({"tournament_id": tid}).to_list(length=2000)
        # Rank champion first, then active/qualified descending
        bracket_rows = _aggregate_br_standings(parts, ["total_points", "total_eliminations"])
        return {
            "tournament_id": tid,
            "format": "elimination",
            "scope": clean_scope,
            "champion": _clean_doc(tourn_doc.get("champion")),
            "standings": bracket_rows,
            "matches_count": len(matches),
        }

    # Battle Royale scoped leaderboards strictly using APPROVED matches
    match_filter: Dict[str, Any] = {
        "tournament_id": tid,
        "status": MATCH_STATUS_APPROVED,
    }
    if clean_scope == "match":
        if not match_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="match_id is required when scope=match.",
            )
        match_filter["$or"] = [{"_id": match_id}, {"match_id": match_id}]
    elif clean_scope == "round":
        if not round_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="round_id is required when scope=round.",
            )
        match_filter["round_id"] = round_id
    elif stage_id:
        match_filter["stage_id"] = stage_id

    approved_matches = await db.matches.find(match_filter).to_list(length=1000)
    approved_ids = [str(m.get("match_id") or m.get("_id")) for m in approved_matches]
    part_docs: List[Dict[str, Any]] = []
    if approved_ids:
        part_docs = await db.match_participants.find({
            "tournament_id": tid,
            "match_id": {"$in": approved_ids},
        }).to_list(length=5000)

    standings = _aggregate_br_standings(part_docs, tiebreakers)
    if not approved_matches:
        # Support format-driven Battle Royale Rounds stored directly on db.rounds (zero sub-matches)
        ppk_lb, ppz_lb, pt_lb = _extract_br_scoring_params(tourn_doc)
        c_rules_lb = _extract_custom_scoring_rules(tourn_doc)
        round_rows: List[Dict[str, Any]] = []
        if clean_scope == "round":
            r_doc = await db.rounds.find_one({"tournament_id": tid, "round_id": round_id})
            raw_st = (r_doc.get("standings") or []) if r_doc else []
            for idx_s, item in enumerate(
                _compute_sorted_br_standings(
                    raw_st,
                    points_per_kill=ppk_lb,
                    points_per_zone=ppz_lb,
                    points_table=pt_lb,
                    custom_rules=c_rules_lb,
                ),
                start=1,
            ):
                round_rows.append({
                    "rank": int(item.get("rank") or idx_s),
                    "participant_id": item.get("participant_key"),
                    "team_id": item.get("team_id"),
                    "user_id": item.get("user_id"),
                    "team_name": item.get("team_name"),
                    "username": item.get("username"),
                    "roster_user_ids": item.get("roster_user_ids") or [],
                    "matches_played": 1,
                    "wins": 1 if int(item.get("rank") or idx_s) == 1 else 0,
                    "total_eliminations": item.get("kills", 0),
                    "total_placement_points": item.get("placement_points", 0),
                    "total_kill_points": item.get("kills", 0),
                    "total_custom_points": item.get("custom_points", 0),
                    "total_bonus_points": item.get("bonus_points", 0),
                    "total_points": item.get("total_points", 0),
                    "is_eliminated": False,
                    "qualification_status": "qualified" if item.get("qualified") else "active",
                })
        else:
            r_docs = await db.rounds.find({"tournament_id": tid}).sort("round_number", -1).to_list(length=50)
            target_r = next((r for r in r_docs if r.get("standings")), None)
            if target_r:
                for idx_s, item in enumerate(
                    _compute_sorted_br_standings(
                        target_r.get("standings") or [],
                        points_per_kill=ppk_lb,
                        points_per_zone=ppz_lb,
                        points_table=pt_lb,
                        custom_rules=c_rules_lb,
                    ),
                    start=1,
                ):
                    round_rows.append({
                        "rank": int(item.get("rank") or idx_s),
                        "participant_id": item.get("participant_key"),
                        "team_id": item.get("team_id"),
                        "user_id": item.get("user_id"),
                        "team_name": item.get("team_name"),
                        "username": item.get("username"),
                        "roster_user_ids": item.get("roster_user_ids") or [],
                        "matches_played": 1,
                        "wins": 1 if int(item.get("rank") or idx_s) == 1 else 0,
                        "total_eliminations": item.get("kills", 0),
                        "total_placement_points": item.get("placement_points", 0),
                        "total_kill_points": item.get("kills", 0),
                        "total_custom_points": item.get("custom_points", 0),
                        "total_bonus_points": item.get("bonus_points", 0),
                        "total_points": item.get("total_points", 0),
                        "is_eliminated": False,
                        "qualification_status": "qualified" if item.get("qualified") else "active",
                    })
        standings = round_rows

    return {
        "tournament_id": tid,
        "format": "battle_royale",
        "scope": clean_scope,
        "match_id": match_id,
        "round_id": round_id,
        "stage_id": stage_id,
        "approved_matches_count": len(approved_matches),
        "standings": standings,
        "champion": _clean_doc(tourn_doc.get("champion")),
    }


async def transition_match_status(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    new_status: str,
    admin_id: str,
    room_id: Optional[str] = None,
    room_password: Optional[str] = None,
    scheduled_at: Optional[datetime] = None,
    map_name: Optional[str] = None,
    instructions: Optional[str] = None,
    featured_match: Optional[bool] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    if new_status not in ALL_MATCH_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown match status '{new_status}'.",
        )
    if new_status == MATCH_STATUS_APPROVED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot set status directly to Approved; use approve-result endpoint.",
        )

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found in this tournament")

        cur_status = m_doc.get("status", MATCH_STATUS_SCHEDULED)
        if cur_status in {MATCH_STATUS_APPROVED, MATCH_STATUS_CANCELLED}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Match is locked in '{cur_status}'. Use override with an explicit audit reason.",
            )

        if new_status != cur_status:
            allowed = ALLOWED_MATCH_TRANSITIONS.get(cur_status, set())
            if new_status not in allowed:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid lifecycle transition from '{cur_status}' to '{new_status}'.",
                )

        now_dt = get_utc_now()
        updates: Dict[str, Any] = {
            "status": new_status,
            "updated_at": now_dt,
        }
        if room_id is not None or room_password is not None:
            existing_creds = dict(m_doc.get("room_credentials") or {})
            if room_id is not None:
                existing_creds["room_id"] = room_id
                updates["room_id"] = room_id
            if room_password is not None:
                existing_creds["room_password"] = room_password
                updates["room_password"] = room_password
            updates["room_credentials"] = existing_creds
        if scheduled_at is not None:
            updates["scheduled_at"] = scheduled_at
        if map_name is not None:
            updates["map_name"] = map_name
        if instructions is not None:
            updates["instructions"] = instructions

        await db.matches.update_one({"_id": m_doc["_id"]}, {"$set": updates})

        # Keep Round/Stage/Tournament live status synchronized when match goes Live
        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        if new_status == MATCH_STATUS_LIVE:
            await db.rounds.update_one(
                {"round_id": m_doc.get("round_id")},
                {"$set": {"status": "live", "updated_at": now_dt}},
            )
            await db.stages.update_one(
                {"stage_id": m_doc.get("stage_id")},
                {"$set": {"status": "live", "updated_at": now_dt}},
            )
            cur_t_stat = normalize_tournament_status(tourn_doc.get("status"))
            if cur_t_stat in {"draft", "registration_open", "registration_closed"}:
                await db.tournaments.update_one(
                    {"_id": tourn_doc["_id"]},
                    {"$set": {"status": "LIVE", "engine_status": "live", "updated_at": now_dt}},
                )

        if featured_match is True:
            bcast = dict(tourn_doc.get("broadcast") or {})
            bcast["featured_match_id"] = m_id_canon
            await db.tournaments.update_one(
                {"_id": tourn_doc["_id"]},
                {"$set": {"broadcast": bcast, "updated_at": now_dt}},
            )

        await write_audit_log(
            db,
            tournament_id=tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            action="MATCH_STATUS_TRANSITION",
            actor_admin_id=admin_id,
            previous_value={"status": cur_status},
            new_value={"status": new_status, "featured_match": featured_match},
            reason=reason or f"Status transitioned to {new_status}",
        )
        await emit_tournament_event(
            "MATCH_STATUS_CHANGED",
            tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            payload={"status": new_status, "previous_status": cur_status, "label": m_doc.get("label")},
        )

        refreshed = await db.matches.find_one({"_id": m_doc["_id"]})
        return _clean_doc(refreshed) or {}


async def update_match_assignments(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    assignments: List[Dict[str, Any]],
    admin_id: str,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")
        if m_doc.get("status") not in {MATCH_STATUS_DRAFT, MATCH_STATUS_SCHEDULED, MATCH_STATUS_POSTPONED}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Slot assignments can only be edited before Check-in / Live.",
            )

        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        before = await db.match_participants.find({"match_id": m_id_canon}).to_list(length=200)
        before_snap = [{"slot": p.get("slot"), "user_id": p.get("user_id"), "team_name": p.get("team_name")} for p in before]

        await db.match_participants.delete_many({"match_id": m_id_canon})
        new_docs = []
        for idx, item in enumerate(assignments, start=1):
            uid = str(item.get("user_id") or "").strip()
            if not uid:
                raise HTTPException(status_code=422, detail="Each assignment requires canonical user_id.")
            roster = list(item.get("roster_user_ids") or [uid])
            if uid not in roster:
                roster.insert(0, uid)
            p_doc = MatchParticipantDoc(
                tournament_id=tid,
                stage_id=m_doc["stage_id"],
                round_id=m_doc["round_id"],
                match_id=m_id_canon,
                slot=item.get("slot") or idx,
                user_id=uid,
                roster_user_ids=roster,
                team_id=item.get("team_id"),
                team_name=str(item.get("team_name") or item.get("username") or uid),
                username=str(item.get("username") or item.get("team_name") or uid),
                seed=item.get("seed"),
            ).to_mongo()
            new_docs.append(p_doc)
        if new_docs:
            await db.match_participants.insert_many(new_docs)

        await write_audit_log(
            db,
            tournament_id=tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            action="UPDATE_ASSIGNMENTS",
            actor_admin_id=admin_id,
            previous_value=before_snap,
            new_value=[{"slot": d["slot"], "user_id": d["user_id"], "team_name": d["team_name"]} for d in new_docs],
            reason=reason or "Pre-start match assignment adjustment",
        )
        return {
            "match_id": m_id_canon,
            "participants": [_clean_doc(d) for d in new_docs],
        }


async def update_live_telemetry(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    admin_id: str,
    participant_updates: Optional[List[Dict[str, Any]]] = None,
    score_a: Optional[int] = None,
    score_b: Optional[int] = None,
    live_score: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")
        if m_doc.get("status") != MATCH_STATUS_LIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Live telemetry updates are only allowed while match status is Live.",
            )

        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        now_dt = get_utc_now()
        match_set: Dict[str, Any] = {"updated_at": now_dt}
        if score_a is not None:
            match_set["score_a"] = int(score_a)
        if score_b is not None:
            match_set["score_b"] = int(score_b)
        if live_score is not None:
            match_set["live_score"] = live_score
        await db.matches.update_one({"_id": m_doc["_id"]}, {"$set": match_set})

        if participant_updates:
            for item in participant_updates:
                pid = item.get("participant_id")
                uid = item.get("user_id")
                q: Dict[str, Any] = {"match_id": m_id_canon}
                if pid:
                    q["participant_id"] = pid
                elif uid:
                    q["user_id"] = uid
                else:
                    continue
                p_set: Dict[str, Any] = {"updated_at": now_dt}
                if "alive_count" in item and item["alive_count"] is not None:
                    p_set["alive_count"] = max(0, int(item["alive_count"]))
                if "is_eliminated" in item and item["is_eliminated"] is not None:
                    p_set["is_eliminated"] = bool(item["is_eliminated"])
                    if p_set["is_eliminated"]:
                        p_set["alive_count"] = 0
                if "eliminations" in item and item["eliminations"] is not None:
                    p_set["eliminations"] = max(0, int(item["eliminations"]))
                await db.match_participants.update_one(q, {"$set": p_set})

        parts = await db.match_participants.find({"match_id": m_id_canon}).to_list(length=200)
        teams_alive = sum(1 for p in parts if not p.get("is_eliminated", False))
        await emit_tournament_event(
            "LIVE_TELEMETRY_UPDATED",
            tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            payload={
                "score_a": match_set.get("score_a", m_doc.get("score_a")),
                "score_b": match_set.get("score_b", m_doc.get("score_b")),
                "teams_alive": teams_alive,
                "total_teams": len(parts),
            },
        )
        return {
            "match_id": m_id_canon,
            "teams_alive": teams_alive,
            "participants": [_clean_doc(p) for p in parts],
        }


async def submit_match_result(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    admin_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")

        cur_status = m_doc.get("status")
        if cur_status not in {
            MATCH_STATUS_LIVE,
            MATCH_STATUS_COMPLETED,
            MATCH_STATUS_RESULT_SUBMITTED,
            MATCH_STATUS_DISPUTED,
        }:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot submit results when match status is '{cur_status}'.",
            )

        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        parts = await db.match_participants.find({"match_id": m_id_canon}).to_list(length=250)
        if not parts:
            raise HTTPException(status_code=400, detail="Match has no participants assigned.")

        now_dt = get_utc_now()
        evidence = list(payload.get("evidence_urls") or [])
        notes = payload.get("admin_notes")

        if fmt == "elimination":
            winner_pid = payload.get("winner_participant_id")
            winner_uid = payload.get("winner_user_id")
            winner_slot = payload.get("winner_slot")
            matched_winner = None
            for p in parts:
                if winner_pid and p.get("participant_id") == winner_pid:
                    matched_winner = p
                    break
                if winner_uid and p.get("user_id") == winner_uid:
                    matched_winner = p
                    break
                if winner_slot and p.get("slot") == winner_slot:
                    matched_winner = p
                    break
            if not matched_winner:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Submitted winner does not belong to this Elimination match.",
                )

            pending_blob = {
                "format": "elimination",
                "winner_participant_id": matched_winner["participant_id"],
                "winner_user_id": matched_winner["user_id"],
                "winner_team_name": matched_winner["team_name"],
                "winner_username": matched_winner["username"],
                "score_a": int(payload.get("score_a") or 0),
                "score_b": int(payload.get("score_b") or 0),
                "games": payload.get("games") or [],
                "resolution_type": str(payload.get("resolution_type") or "normal").lower(),
                "submitted_by": admin_id,
                "submitted_at": now_dt.isoformat(),
            }
            # Note: Do NOT advance winner or mark loser eliminated yet — wait for approval!
            await db.matches.update_one(
                {"_id": m_doc["_id"]},
                {
                    "$set": {
                        "status": MATCH_STATUS_PENDING_APPROVAL,
                        "pending_result": pending_blob,
                        "evidence_urls": evidence,
                        "admin_notes": notes,
                        "updated_at": now_dt,
                    }
                },
            )
            await db.match_participants.update_many(
                {"match_id": m_id_canon},
                {"$set": {"result_status": "submitted", "updated_at": now_dt}},
            )
        else:
            # Battle Royale lobby results submission -> stays pending approval before leaderboard updates
            entries = payload.get("results") or []
            if not isinstance(entries, list) or not entries:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Battle Royale submit-result requires a non-empty 'results' list.",
                )
            parts_by_pid = {p["participant_id"]: p for p in parts}
            parts_by_uid = {p["user_id"]: p for p in parts}
            normalized_entries = []
            for item in entries:
                target = None
                if item.get("participant_id") in parts_by_pid:
                    target = parts_by_pid[item["participant_id"]]
                elif item.get("user_id") in parts_by_uid:
                    target = parts_by_uid[item["user_id"]]
                if not target:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Result entry references a participant not assigned to this lobby.",
                    )
                place = item.get("placement")
                if place is not None and int(place) < 1:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Placement must be >= 1.",
                    )
                elims = int(item.get("eliminations") or 0)
                if elims < 0:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Eliminations cannot be negative.",
                    )
                normalized_entries.append({
                    "participant_id": target["participant_id"],
                    "user_id": target["user_id"],
                    "team_name": target["team_name"],
                    "placement": int(place) if place is not None else None,
                    "eliminations": elims,
                    "bonus_points": float(item.get("bonus_points") or 0.0),
                    "result_status": str(item.get("result_status") or "submitted").lower(),
                })

            pending_blob = {
                "format": "battle_royale",
                "results": normalized_entries,
                "submitted_by": admin_id,
                "submitted_at": now_dt.isoformat(),
            }
            await db.matches.update_one(
                {"_id": m_doc["_id"]},
                {
                    "$set": {
                        "status": MATCH_STATUS_PENDING_APPROVAL,
                        "pending_result": pending_blob,
                        "evidence_urls": evidence,
                        "admin_notes": notes,
                        "updated_at": now_dt,
                    }
                },
            )
            await db.match_participants.update_many(
                {"match_id": m_id_canon},
                {"$set": {"result_status": "submitted", "updated_at": now_dt}},
            )

        await write_audit_log(
            db,
            tournament_id=tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            action="SUBMIT_MATCH_RESULT",
            actor_admin_id=admin_id,
            previous_value={"status": cur_status},
            new_value={"status": MATCH_STATUS_PENDING_APPROVAL, "pending_result": pending_blob},
            reason="Match results submitted for approval",
        )
        await emit_tournament_event(
            "RESULT_SUBMITTED",
            tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            payload={"status": MATCH_STATUS_PENDING_APPROVAL},
        )
        updated = await db.matches.find_one({"_id": m_doc["_id"]})
        return _clean_doc(updated) or {}


async def _advance_stage_or_complete_br(
    db: AsyncIOMotorDatabase,
    tourn_doc: Dict[str, Any],
    stage_doc: Dict[str, Any],
    admin_id: str,
) -> Dict[str, Any]:
    """Check if all matches in a Battle Royale stage are Approved; apply cutoff or crown champion."""
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    sid = stage_doc["stage_id"]
    unapproved = await db.matches.count_documents({
        "tournament_id": tid,
        "stage_id": sid,
        "status": {"$ne": MATCH_STATUS_APPROVED},
    })
    if unapproved > 0:
        return {"stage_completed": False, "qualified_count": 0, "champion": None}

    now_dt = get_utc_now()
    await db.stages.update_one(
        {"stage_id": sid},
        {"$set": {"status": "completed", "updated_at": now_dt}},
    )
    await db.rounds.update_many(
        {"stage_id": sid},
        {"$set": {"status": "completed", "updated_at": now_dt}},
    )

    cfg = tourn_doc.get("format_config") or {}
    tiebreakers = cfg.get("tiebreakers") or list(DEFAULT_BR_TIEBREAKERS)
    stage_matches = await db.matches.find({"tournament_id": tid, "stage_id": sid}).to_list(length=500)
    s_match_ids = [str(m.get("match_id") or m["_id"]) for m in stage_matches]
    stage_parts = await db.match_participants.find({
        "tournament_id": tid,
        "match_id": {"$in": s_match_ids},
    }).to_list(length=5000)

    standings = _aggregate_br_standings(stage_parts, tiebreakers)
    cutoff = stage_doc.get("qualification_cutoff")

    next_stages = await db.stages.find({
        "tournament_id": tid,
        "order_index": {"$gt": int(stage_doc.get("order_index") or 1)},
    }).sort("order_index", 1).to_list(length=10)

    if cutoff and int(cutoff) > 0 and next_stages:
        k = int(cutoff)
        qualified_rows = standings[:k]
        eliminated_rows = standings[k:]
        q_keys = {_canonical_participant_key(r) for r in qualified_rows}

        for p in stage_parts:
            pkey = _canonical_participant_key(p)
            is_q = pkey in q_keys
            await db.match_participants.update_one(
                {"_id": p["_id"]},
                {
                    "$set": {
                        "qualification_status": "qualified" if is_q else "eliminated",
                        "is_eliminated": not is_q,
                        "updated_at": now_dt,
                    }
                },
            )

        nxt_stage = next_stages[0]
        nxt_sid = nxt_stage["stage_id"]
        nxt_cap = int(nxt_stage.get("lobby_capacity") or cfg.get("lobby_capacity") or 16)
        nxt_alloc = str(nxt_stage.get("allocation_strategy") or cfg.get("allocation_strategy") or "balanced")
        nxt_rounds = max(1, int(nxt_stage.get("rounds_count") or 1))
        nxt_mpr = max(1, int(nxt_stage.get("matches_per_round") or 1))

        # Prepare seeded participant payloads from Stage standings
        q_participants = [
            {
                "user_id": r["user_id"],
                "roster_user_ids": r.get("roster_user_ids") or [r["user_id"]],
                "team_id": r.get("team_id"),
                "team_name": r["team_name"],
                "username": r["username"],
                "seed": idx,
            }
            for idx, r in enumerate(qualified_rows, start=1)
        ]

        lobbies = _allocate_br_lobbies(q_participants, nxt_cap, nxt_alloc)
        # Clear any empty draft placeholders in next stage before populating qualified contenders
        await db.rounds.delete_many({"stage_id": nxt_sid})
        await db.matches.delete_many({"stage_id": nxt_sid})
        await db.match_participants.delete_many({"stage_id": nxt_sid})

        await db.stages.update_one(
            {"stage_id": nxt_sid},
            {"$set": {"status": "scheduled", "updated_at": now_dt}},
        )

        new_rounds = []
        new_matches = []
        new_parts = []
        for r_num in range(1, nxt_rounds + 1):
            r_doc = RoundDoc(
                tournament_id=tid,
                stage_id=nxt_sid,
                name=f"{nxt_stage['name']} Round {r_num}" if nxt_rounds > 1 else nxt_stage["name"],
                round_number=r_num,
                matches_required=len(lobbies) * nxt_mpr,
                status="scheduled",
            ).to_mongo()
            new_rounds.append(r_doc)
            m_counter = 0
            for g_idx, lobby_teams in enumerate(lobbies, start=1):
                for rep_idx in range(1, nxt_mpr + 1):
                    m_counter += 1
                    lbl = (
                        f"{nxt_stage['name']} Lobby {g_idx}"
                        if len(lobbies) > 1 and nxt_mpr == 1
                        else (f"{nxt_stage['name']} Match {rep_idx}" if len(lobbies) == 1 and nxt_mpr > 1 else f"{nxt_stage['name']} L{g_idx}-M{rep_idx}")
                    )
                    m_doc = EngineMatchDoc(
                        tournament_id=tid,
                        stage_id=nxt_sid,
                        round_id=r_doc["round_id"],
                        match_number=m_counter,
                        label=lbl,
                        status=MATCH_STATUS_SCHEDULED,
                        game_mode=tourn_doc.get("game") or tourn_doc.get("game_name"),
                        lobby_capacity=nxt_cap,
                    )
                    new_matches.append(m_doc.to_mongo())
                    for slot_idx, p in enumerate(lobby_teams, start=1):
                        new_parts.append(
                            MatchParticipantDoc(
                                tournament_id=tid,
                                stage_id=nxt_sid,
                                round_id=r_doc["round_id"],
                                match_id=m_doc.match_id,
                                slot=slot_idx,
                                user_id=p["user_id"],
                                roster_user_ids=p["roster_user_ids"],
                                team_id=p["team_id"],
                                team_name=p["team_name"],
                                username=p["username"],
                                seed=p["seed"],
                                alive_count=1,
                            ).to_mongo()
                        )
        if new_rounds:
            await db.rounds.insert_many(new_rounds)
        if new_matches:
            await db.matches.insert_many(new_matches)
        if new_parts:
            await db.match_participants.insert_many(new_parts)

        await write_audit_log(
            db,
            tournament_id=tid,
            stage_id=sid,
            action="STAGE_QUALIFICATION_CUTOFF",
            actor_admin_id=admin_id,
            new_value={
                "cutoff": k,
                "qualified": [r["user_id"] for r in qualified_rows],
                "eliminated_count": len(eliminated_rows),
                "next_stage_id": nxt_sid,
            },
            reason=f"Top {k} teams qualified from {stage_doc['name']} into {nxt_stage['name']}",
        )
        await emit_tournament_event(
            "STAGE_QUALIFICATION_COMPLETED",
            tid,
            stage_id=sid,
            payload={
                "cutoff": k,
                "next_stage_id": nxt_sid,
                "qualified_user_ids": [r["user_id"] for r in qualified_rows],
            },
        )
        return {
            "stage_completed": True,
            "qualified_count": len(qualified_rows),
            "next_stage_id": nxt_sid,
            "champion": None,
        }

    # Final Battle Royale Stage completed -> Declare Official Champion!
    champ_row = standings[0] if standings else None
    champion_payload = None
    if champ_row:
        champion_payload = {
            "user_id": champ_row["user_id"],
            "team_name": champ_row["team_name"],
            "username": champ_row["username"],
            "id": champ_row.get("team_id") or champ_row["user_id"],
            "name": champ_row["team_name"],
        }
        final_results = [
            {
                "rank": r["rank"],
                "participant_id": r["participant_id"],
                "user_id": r["user_id"],
                "team_id": r.get("team_id"),
                "participant_name": r["team_name"],
                "username": r["username"],
                "total_points": r["total_points"],
                "kills": r["total_eliminations"],
                "wins": r["wins"],
            }
            for r in standings
        ]
        await db.tournaments.update_one(
            {"_id": tourn_doc["_id"]},
            {
                "$set": {
                    "status": "COMPLETED",
                    "engine_status": "completed",
                    "champion": champion_payload,
                    "final_results": final_results,
                    "completed_at": now_dt,
                    "updated_at": now_dt,
                }
            },
        )
        await emit_tournament_event(
            "TOURNAMENT_COMPLETED",
            tid,
            stage_id=sid,
            payload={"champion": champion_payload},
        )

    return {
        "stage_completed": True,
        "qualified_count": 0,
        "champion": champion_payload,
    }


async def approve_match_result(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    admin_id: str,
    approval_idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    cfg = tourn_doc.get("format_config") or {}
    clean_key = str(approval_idempotency_key).strip() if approval_idempotency_key else None

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")

        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        cur_status = m_doc.get("status")

        # Idempotent replay guard
        if cur_status == MATCH_STATUS_APPROVED:
            if clean_key and m_doc.get("approval_idempotency_key") == clean_key:
                return {
                    "status": "success",
                    "idempotent_replay": True,
                    "match": sanitize_match_for_public(m_doc),
                    "champion": _clean_doc(tourn_doc.get("champion")),
                }
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Match result has already been approved; use override endpoint with an audit reason.",
            )

        if cur_status != MATCH_STATUS_PENDING_APPROVAL:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Match must be in 'Pending Approval' before approval (current: {cur_status}).",
            )

        pending = m_doc.get("pending_result")
        if not pending:
            raise HTTPException(status_code=400, detail="No pending result data to approve.")

        cur_ver = int(m_doc.get("approved_result_version") or 0)
        now_dt = get_utc_now()

        if fmt == "elimination":
            winner_pid = pending["winner_participant_id"]
            score_a = int(pending.get("score_a") or 0)
            score_b = int(pending.get("score_b") or 0)
            res_type = pending.get("resolution_type") or "normal"

            # Atomic CAS transition Pending Approval -> Approved
            cas_res = await db.matches.update_one(
                {
                    "_id": m_doc["_id"],
                    "status": MATCH_STATUS_PENDING_APPROVAL,
                    "approved_result_version": cur_ver,
                },
                {
                    "$set": {
                        "status": MATCH_STATUS_APPROVED,
                        "winner_participant_id": winner_pid,
                        "score_a": score_a,
                        "score_b": score_b,
                        "approved_at": now_dt,
                        "approved_by_admin_id": admin_id,
                        "approval_idempotency_key": clean_key,
                        "updated_at": now_dt,
                    },
                    "$inc": {"approved_result_version": 1},
                },
            )
            if cas_res.matched_count == 0:
                raise HTTPException(status_code=409, detail="Concurrent approval detected.")

            parts = await db.match_participants.find({"match_id": m_id_canon}).to_list(length=10)
            winner_part = None
            loser_part = None
            for p in parts:
                if p.get("participant_id") == winner_pid:
                    winner_part = p
                    w_stat = "walkover" if res_type == "walkover" else "approved"
                    await db.match_participants.update_one(
                        {"_id": p["_id"]},
                        {
                            "$set": {
                                "placement": 1,
                                "is_eliminated": False,
                                "qualification_status": "qualified",
                                "result_status": w_stat,
                                "updated_at": now_dt,
                            }
                        },
                    )
                else:
                    loser_part = p
                    l_stat = "dq" if res_type == "dq" else ("walkover" if res_type == "walkover" else "approved")
                    await db.match_participants.update_one(
                        {"_id": p["_id"]},
                        {
                            "$set": {
                                "placement": 2,
                                "is_eliminated": True,
                                "qualification_status": "eliminated",
                                "result_status": l_stat,
                                "updated_at": now_dt,
                            }
                        },
                    )

            # Advance winner into downstream match slot
            nxt_match_id = m_doc.get("next_match_id")
            nxt_slot = m_doc.get("next_slot")
            if nxt_match_id and nxt_slot and winner_part:
                nxt_doc = await db.matches.find_one({"$or": [{"_id": nxt_match_id}, {"match_id": nxt_match_id}]})
                if nxt_doc:
                    nxt_canon = str(nxt_doc.get("match_id") or nxt_doc["_id"])
                    await db.match_participants.delete_many({"match_id": nxt_canon, "slot": nxt_slot})
                    adv_doc = MatchParticipantDoc(
                        tournament_id=tid,
                        stage_id=nxt_doc["stage_id"],
                        round_id=nxt_doc["round_id"],
                        match_id=nxt_canon,
                        slot=nxt_slot,
                        user_id=winner_part["user_id"],
                        roster_user_ids=list(winner_part.get("roster_user_ids") or [winner_part["user_id"]]),
                        team_id=winner_part.get("team_id"),
                        team_name=winner_part["team_name"],
                        username=winner_part["username"],
                        seed=winner_part.get("seed"),
                    ).to_mongo()
                    await db.match_participants.insert_one(adv_doc)
                    await emit_tournament_event(
                        "BRACKET_ADVANCED",
                        tid,
                        stage_id=nxt_doc["stage_id"],
                        round_id=nxt_doc["round_id"],
                        match_id=nxt_canon,
                        payload={"slot": nxt_slot, "advanced_user_id": winner_part["user_id"]},
                    )

            # Third-place match placement for semi-final loser
            tp_match_id = m_doc.get("third_place_match_id")
            tp_slot = m_doc.get("third_place_slot")
            if tp_match_id and tp_slot and loser_part:
                tp_doc = await db.matches.find_one({"$or": [{"_id": tp_match_id}, {"match_id": tp_match_id}]})
                if tp_doc:
                    tp_canon = str(tp_doc.get("match_id") or tp_doc["_id"])
                    await db.match_participants.delete_many({"match_id": tp_canon, "slot": tp_slot})
                    await db.match_participants.insert_one(
                        MatchParticipantDoc(
                            tournament_id=tid,
                            stage_id=tp_doc["stage_id"],
                            round_id=tp_doc["round_id"],
                            match_id=tp_canon,
                            slot=tp_slot,
                            user_id=loser_part["user_id"],
                            roster_user_ids=list(loser_part.get("roster_user_ids") or [loser_part["user_id"]]),
                            team_id=loser_part.get("team_id"),
                            team_name=loser_part["team_name"],
                            username=loser_part["username"],
                            seed=loser_part.get("seed"),
                        ).to_mongo()
                    )

            # Check round completion
            round_unapproved = await db.matches.count_documents({
                "round_id": m_doc["round_id"],
                "status": {"$ne": MATCH_STATUS_APPROVED},
            })
            if round_unapproved == 0:
                await db.rounds.update_one(
                    {"round_id": m_doc["round_id"]},
                    {"$set": {"status": "completed", "updated_at": now_dt}},
                )

            champion_payload = None
            # Grand Final detection: no next_match_id and not a third-place side match
            if not nxt_match_id and not m_doc.get("is_third_place") and winner_part:
                await db.match_participants.update_one(
                    {"match_id": m_id_canon, "participant_id": winner_part["participant_id"]},
                    {"$set": {"qualification_status": "champion"}},
                )
                await db.stages.update_one(
                    {"stage_id": m_doc["stage_id"]},
                    {"$set": {"status": "completed", "updated_at": now_dt}},
                )
                champion_payload = {
                    "user_id": winner_part["user_id"],
                    "team_name": winner_part["team_name"],
                    "username": winner_part["username"],
                    "id": winner_part.get("team_id") or winner_part["user_id"],
                    "name": winner_part["team_name"],
                    "participant_id": winner_part["participant_id"],
                }
                final_results = [
                    {
                        "rank": 1,
                        "participant_id": winner_part["participant_id"],
                        "user_id": winner_part["user_id"],
                        "team_id": winner_part.get("team_id"),
                        "participant_name": winner_part["team_name"],
                        "username": winner_part["username"],
                    }
                ]
                if loser_part:
                    final_results.append({
                        "rank": 2,
                        "participant_id": loser_part["participant_id"],
                        "user_id": loser_part["user_id"],
                        "team_id": loser_part.get("team_id"),
                        "participant_name": loser_part["team_name"],
                        "username": loser_part["username"],
                    })
                await db.tournaments.update_one(
                    {"_id": tourn_doc["_id"]},
                    {
                        "$set": {
                            "status": "COMPLETED",
                            "engine_status": "completed",
                            "champion": champion_payload,
                            "final_results": final_results,
                            "completed_at": now_dt,
                            "updated_at": now_dt,
                        }
                    },
                )
                await emit_tournament_event(
                    "TOURNAMENT_COMPLETED",
                    tid,
                    stage_id=m_doc["stage_id"],
                    payload={"champion": champion_payload},
                )

            await write_audit_log(
                db,
                tournament_id=tid,
                stage_id=m_doc.get("stage_id"),
                round_id=m_doc.get("round_id"),
                match_id=m_id_canon,
                action="APPROVE_MATCH_RESULT",
                actor_admin_id=admin_id,
                previous_value={"status": MATCH_STATUS_PENDING_APPROVAL},
                new_value={
                    "status": MATCH_STATUS_APPROVED,
                    "winner_participant_id": winner_pid,
                    "score_a": score_a,
                    "score_b": score_b,
                },
                reason=f"Approved {res_type} result",
            )
            await emit_tournament_event(
                "RESULT_APPROVED",
                tid,
                stage_id=m_doc.get("stage_id"),
                round_id=m_doc.get("round_id"),
                match_id=m_id_canon,
                payload={"winner_participant_id": winner_pid, "champion": champion_payload},
            )
            updated_match = await db.matches.find_one({"_id": m_doc["_id"]})
            return {
                "status": "success",
                "idempotent_replay": False,
                "match": sanitize_match_for_public(updated_match or m_doc),
                "champion": champion_payload,
            }

        # Battle Royale approval
        points_table = cfg.get("points_table") or dict(DEFAULT_BR_POINTS_TABLE)
        points_per_kill = float(cfg.get("points_per_kill") if cfg.get("points_per_kill") is not None else 1.0)

        cas_res = await db.matches.update_one(
            {
                "_id": m_doc["_id"],
                "status": MATCH_STATUS_PENDING_APPROVAL,
                "approved_result_version": cur_ver,
            },
            {
                "$set": {
                    "status": MATCH_STATUS_APPROVED,
                    "approved_at": now_dt,
                    "approved_by_admin_id": admin_id,
                    "approval_idempotency_key": clean_key,
                    "updated_at": now_dt,
                },
                "$inc": {"approved_result_version": 1},
            },
        )
        if cas_res.matched_count == 0:
            raise HTTPException(status_code=409, detail="Concurrent approval detected.")

        for entry in pending.get("results") or []:
            pid = entry["participant_id"]
            place = entry.get("placement")
            elims = int(entry.get("eliminations") or 0)
            bonus = float(entry.get("bonus_points") or 0.0)
            r_stat = "dq" if entry.get("result_status") == "dq" else "approved"
            p_pts, k_pts, t_pts = _compute_br_participant_scores(
                place, elims, bonus, r_stat, points_table, points_per_kill
            )
            await db.match_participants.update_one(
                {"match_id": m_id_canon, "participant_id": pid},
                {
                    "$set": {
                        "placement": place,
                        "eliminations": elims,
                        "placement_points": p_pts,
                        "kill_points": k_pts,
                        "bonus_points": bonus,
                        "total_points": t_pts,
                        "result_status": r_stat,
                        "updated_at": now_dt,
                    }
                },
            )

        # Check round completion
        round_unapproved = await db.matches.count_documents({
            "round_id": m_doc["round_id"],
            "status": {"$ne": MATCH_STATUS_APPROVED},
        })
        if round_unapproved == 0:
            await db.rounds.update_one(
                {"round_id": m_doc["round_id"]},
                {"$set": {"status": "completed", "updated_at": now_dt}},
            )

        stage_doc = await db.stages.find_one({"stage_id": m_doc["stage_id"]})
        stage_prog = {"stage_completed": False, "qualified_count": 0, "champion": None}
        if stage_doc:
            stage_prog = await _advance_stage_or_complete_br(db, tourn_doc, stage_doc, admin_id)

        await write_audit_log(
            db,
            tournament_id=tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            action="APPROVE_MATCH_RESULT",
            actor_admin_id=admin_id,
            previous_value={"status": MATCH_STATUS_PENDING_APPROVAL},
            new_value={"status": MATCH_STATUS_APPROVED, "stage_progression": stage_prog},
            reason="Approved Battle Royale match results",
        )
        await emit_tournament_event(
            "RESULT_APPROVED",
            tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            payload=stage_prog,
        )
        await emit_tournament_event(
            "STANDINGS_RECALCULATED",
            tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            payload=stage_prog,
        )
        updated_match = await db.matches.find_one({"_id": m_doc["_id"]})
        return {
            "status": "success",
            "idempotent_replay": False,
            "match": sanitize_match_for_public(updated_match or m_doc),
            "stage_progression": stage_prog,
            "champion": stage_prog.get("champion"),
        }


async def override_match_result(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    admin_id: str,
    reason: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="An explicit audit 'reason' is mandatory for match overrides.",
        )

    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    cfg = tourn_doc.get("format_config") or {}
    force_recalculate = bool(payload.get("force_recalculate", False))

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")

        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        now_dt = get_utc_now()
        prev_snapshot = {
            "status": m_doc.get("status"),
            "winner_participant_id": m_doc.get("winner_participant_id"),
            "score_a": m_doc.get("score_a"),
            "score_b": m_doc.get("score_b"),
            "approved_result_version": m_doc.get("approved_result_version"),
        }

        if fmt == "elimination":
            nxt_id = m_doc.get("next_match_id")
            if nxt_id:
                nxt_doc = await db.matches.find_one({"$or": [{"_id": nxt_id}, {"match_id": nxt_id}]})
                if nxt_doc and nxt_doc.get("status") in TERMINAL_OR_LOCKED_FOR_DOWNSTREAM and not force_recalculate:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Downstream match '{nxt_doc.get('label')}' is '{nxt_doc.get('status')}'. Pass force_recalculate=True to override safely.",
                    )
            parts = await db.match_participants.find({"match_id": m_id_canon}).to_list(length=10)
            winner_pid = payload.get("winner_participant_id")
            winner_uid = payload.get("winner_user_id")
            target_winner = next(
                (p for p in parts if (winner_pid and p["participant_id"] == winner_pid) or (winner_uid and p["user_id"] == winner_uid)),
                None,
            )
            if not target_winner:
                raise HTTPException(status_code=422, detail="Override winner participant not found in this match.")

            new_sa = int(payload.get("score_a") if payload.get("score_a") is not None else (m_doc.get("score_a") or 0))
            new_sb = int(payload.get("score_b") if payload.get("score_b") is not None else (m_doc.get("score_b") or 0))
            res_type = str(payload.get("resolution_type") or "override").lower()

            await db.matches.update_one(
                {"_id": m_doc["_id"]},
                {
                    "$set": {
                        "status": MATCH_STATUS_APPROVED,
                        "winner_participant_id": target_winner["participant_id"],
                        "score_a": new_sa,
                        "score_b": new_sb,
                        "approved_at": now_dt,
                        "approved_by_admin_id": admin_id,
                        "updated_at": now_dt,
                    },
                    "$inc": {"approved_result_version": 1},
                },
            )
            loser_part = None
            for p in parts:
                is_win = p["participant_id"] == target_winner["participant_id"]
                if not is_win:
                    loser_part = p
                await db.match_participants.update_one(
                    {"_id": p["_id"]},
                    {
                        "$set": {
                            "placement": 1 if is_win else 2,
                            "is_eliminated": not is_win,
                            "qualification_status": "qualified" if is_win else "eliminated",
                            "result_status": "walkover" if (res_type == "walkover") else ("dq" if (res_type == "dq" and not is_win) else "approved"),
                            "updated_at": now_dt,
                        }
                    },
                )

            if nxt_id and m_doc.get("next_slot"):
                nxt_doc = await db.matches.find_one({"$or": [{"_id": nxt_id}, {"match_id": nxt_id}]})
                if nxt_doc:
                    nxt_canon = str(nxt_doc.get("match_id") or nxt_doc["_id"])
                    await db.match_participants.delete_many({"match_id": nxt_canon, "slot": m_doc["next_slot"]})
                    await db.match_participants.insert_one(
                        MatchParticipantDoc(
                            tournament_id=tid,
                            stage_id=nxt_doc["stage_id"],
                            round_id=nxt_doc["round_id"],
                            match_id=nxt_canon,
                            slot=m_doc["next_slot"],
                            user_id=target_winner["user_id"],
                            roster_user_ids=list(target_winner.get("roster_user_ids") or [target_winner["user_id"]]),
                            team_id=target_winner.get("team_id"),
                            team_name=target_winner["team_name"],
                            username=target_winner["username"],
                            seed=target_winner.get("seed"),
                        ).to_mongo()
                    )
                    if force_recalculate and nxt_doc.get("status") != MATCH_STATUS_SCHEDULED:
                        await db.matches.update_one(
                            {"_id": nxt_doc["_id"]},
                            {
                                "$set": {
                                    "status": MATCH_STATUS_SCHEDULED,
                                    "winner_participant_id": None,
                                    "score_a": None,
                                    "score_b": None,
                                    "updated_at": now_dt,
                                }
                            },
                        )

            if not nxt_id and not m_doc.get("is_third_place"):
                champion_payload = {
                    "user_id": target_winner["user_id"],
                    "team_name": target_winner["team_name"],
                    "username": target_winner["username"],
                    "id": target_winner.get("team_id") or target_winner["user_id"],
                    "name": target_winner["team_name"],
                    "participant_id": target_winner["participant_id"],
                }
                await db.tournaments.update_one(
                    {"_id": tourn_doc["_id"]},
                    {"$set": {"champion": champion_payload, "status": "COMPLETED", "engine_status": "completed", "updated_at": now_dt}},
                )

            new_snap = {
                "status": MATCH_STATUS_APPROVED,
                "winner_participant_id": target_winner["participant_id"],
                "score_a": new_sa,
                "score_b": new_sb,
            }
        else:
            # Battle Royale override
            entries = payload.get("results") or []
            if not entries:
                raise HTTPException(status_code=422, detail="Battle Royale override requires 'results'.")
            points_table = cfg.get("points_table") or dict(DEFAULT_BR_POINTS_TABLE)
            points_per_kill = float(cfg.get("points_per_kill") if cfg.get("points_per_kill") is not None else 1.0)
            parts = await db.match_participants.find({"match_id": m_id_canon}).to_list(length=250)
            prev_snapshot["results"] = [
                {
                    "participant_id": p["participant_id"],
                    "placement": p.get("placement"),
                    "eliminations": p.get("eliminations"),
                    "total_points": p.get("total_points"),
                }
                for p in parts
            ]
            by_pid = {p["participant_id"]: p for p in parts}
            by_uid = {p["user_id"]: p for p in parts}
            for item in entries:
                target = by_pid.get(item.get("participant_id")) or by_uid.get(item.get("user_id"))
                if not target:
                    raise HTTPException(status_code=422, detail="Participant not assigned to this lobby.")
                place = item.get("placement")
                elims = int(item.get("eliminations") or 0)
                bonus = float(item.get("bonus_points") or 0.0)
                r_stat = "dq" if item.get("result_status") == "dq" else "approved"
                p_pts, k_pts, t_pts = _compute_br_participant_scores(
                    int(place) if place is not None else None,
                    elims,
                    bonus,
                    r_stat,
                    points_table,
                    points_per_kill,
                )
                await db.match_participants.update_one(
                    {"_id": target["_id"]},
                    {
                        "$set": {
                            "placement": int(place) if place is not None else None,
                            "eliminations": elims,
                            "placement_points": p_pts,
                            "kill_points": k_pts,
                            "bonus_points": bonus,
                            "total_points": t_pts,
                            "result_status": r_stat,
                            "updated_at": now_dt,
                        }
                    },
                )
            await db.matches.update_one(
                {"_id": m_doc["_id"]},
                {"$set": {"status": MATCH_STATUS_APPROVED, "updated_at": now_dt}, "$inc": {"approved_result_version": 1}},
            )
            new_snap = {"status": MATCH_STATUS_APPROVED, "results": entries}

        audit_entry = await write_audit_log(
            db,
            tournament_id=tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            action="OVERRIDE_MATCH_RESULT",
            actor_admin_id=admin_id,
            previous_value=prev_snapshot,
            new_value=new_snap,
            reason=clean_reason,
        )
        await emit_tournament_event(
            "STANDINGS_RECALCULATED",
            tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            payload={"override": True, "audit_id": audit_entry.get("audit_id")},
        )
        updated = await db.matches.find_one({"_id": m_doc["_id"]})
        return {
            "status": "success",
            "match": sanitize_match_for_public(updated or m_doc),
            "audit_log": audit_entry,
        }


async def _resolve_participant_ratings_map(
    db: AsyncIOMotorDatabase,
    tourn_doc: Dict[str, Any],
    user_ids: List[str],
) -> Dict[str, int]:
    """Lookup authoritative platform/game ratings (starting at 500) from db.player_ratings."""
    clean_uids = list({str(uid).strip() for uid in user_ids if uid})
    if not clean_uids:
        return {}
    raw_gid = str(tourn_doc.get("game_id") or "").strip()
    raw_game = str(tourn_doc.get("game") or tourn_doc.get("game_name") or "").strip()
    slug_guess = raw_game.lower().replace(" ", "-") if raw_game else ""
    docs = await db.player_ratings.find({"user_id": {"$in": clean_uids}}).to_list(length=5000)

    by_user_game: Dict[str, int] = {}
    by_user_all: Dict[str, int] = {}
    for d in docs:
        uid = str(d.get("user_id") or "")
        if not uid:
            continue
        r_val = int(d.get("rating", 500))
        d_gid = str(d.get("game_id") or "").lower()
        d_slug = str(d.get("game_slug") or "").lower()
        if d_gid == "all" or d_slug == "all":
            by_user_all[uid] = r_val
        elif (
            (raw_gid and (d_gid == raw_gid.lower() or d_slug == raw_gid.lower()))
            or (slug_guess and (d_slug == slug_guess or d_gid == slug_guess))
        ):
            by_user_game[uid] = r_val

    resolved: Dict[str, int] = {}
    for uid in clean_uids:
        if uid in by_user_game:
            resolved[uid] = by_user_game[uid]
        elif uid in by_user_all:
            resolved[uid] = by_user_all[uid]
        else:
            resolved[uid] = 500
    return resolved


def _avg_rating_for_entry(
    ratings_map: Dict[str, int],
    *,
    roster_members: Optional[List[Dict[str, Any]]] = None,
    roster_user_ids: Optional[List[str]] = None,
    fallback_user_id: str = "",
) -> int:
    uids: List[str] = []
    for m in roster_members or []:
        if m.get("user_id"):
            uids.append(str(m["user_id"]))
    if not uids:
        uids = [str(u) for u in (roster_user_ids or []) if u]
    if not uids and fallback_user_id:
        uids = [str(fallback_user_id)]
    if not uids:
        return 500
    vals = [ratings_map.get(u, 500) for u in uids]
    return int(round(sum(vals) / len(vals)))


async def _load_all_known_tournament_participants(
    db: AsyncIOMotorDatabase,
    tourn_doc: Dict[str, Any],
    eligible: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Combine confirmed parent registrations with participants already stored in tournament rounds/matches."""
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    pool: List[Dict[str, Any]] = list(eligible if eligible is not None else await load_eligible_participants(db, tourn_doc))
    seen_keys = {str(p.get("participant_key") or "") for p in pool if p.get("participant_key")}

    existing_rounds = await db.rounds.find({"tournament_id": tid}).to_list(length=200)
    for r in existing_rounds:
        for src in (list(r.get("participants") or []) + list(r.get("standings") or [])):
            pk = str(src.get("participant_key") or "").strip()
            if not pk or pk in seen_keys:
                continue
            seen_keys.add(pk)
            pool.append({
                "participant_key": pk,
                "user_id": str(src.get("user_id") or pk),
                "team_id": src.get("team_id"),
                "team_name": str(src.get("team_name") or src.get("username") or pk),
                "username": str(src.get("username") or src.get("team_name") or pk),
                "roster_user_ids": list(src.get("roster_user_ids") or [str(src.get("user_id") or pk)]),
                "roster_members": list(src.get("roster_members") or []),
                "is_solo": not bool(src.get("team_id")),
            })

    existing_parts = await db.match_participants.find({"tournament_id": tid}).to_list(length=2000)
    for mp in existing_parts:
        pk = f"team:{mp['team_id']}" if mp.get("team_id") else f"user:{mp.get('user_id')}"
        if pk in seen_keys:
            continue
        seen_keys.add(pk)
        pool.append({
            "participant_key": pk,
            "user_id": str(mp.get("user_id") or pk),
            "team_id": mp.get("team_id"),
            "team_name": str(mp.get("team_name") or mp.get("username") or pk),
            "username": str(mp.get("username") or mp.get("team_name") or pk),
            "roster_user_ids": list(mp.get("roster_user_ids") or [str(mp.get("user_id") or pk)]),
            "is_solo": not bool(mp.get("team_id")),
        })
    return pool


def _extract_round_winners_and_qualifiers(
    rounds: List[Dict[str, Any]],
    matches_by_round: Dict[str, List[Dict[str, Any]]],
    fmt: str,
    eligible_by_key: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Build dynamic ordered list of round winners (Elimination) or qualified contenders (Battle Royale)."""
    collected: List[Dict[str, Any]] = []
    for r in sorted(rounds, key=lambda x: int(x.get("round_number") or 0)):
        canon_rid = str(r.get("round_id") or r.get("id") or "")
        r_name = str(r.get("name") or f"Round {r.get('round_number', 1)}")
        r_num = int(r.get("round_number") or 1)
        if fmt == "battle_royale":
            st_rows = list(r.get("standings") or [])
            qual_rows = [row for row in st_rows if row.get("qualified")]
            if not qual_rows and str(r.get("status") or "").lower() == "completed" and st_rows:
                # If a Battle Royale round was marked Completed without explicit checkboxes, expose #1 ranked winner
                qual_rows = st_rows[:1]
            for row in qual_rows:
                pk = str(row.get("participant_key") or "")
                ep = eligible_by_key.get(pk) or {}
                collected.append({
                    "participant_key": pk,
                    "user_id": str(row.get("user_id") or ep.get("user_id") or ""),
                    "team_id": row.get("team_id") or ep.get("team_id"),
                    "team_name": str(row.get("team_name") or ep.get("team_name") or row.get("username") or pk),
                    "username": str(row.get("username") or ep.get("username") or pk),
                    "roster_user_ids": list(row.get("roster_user_ids") or ep.get("roster_user_ids") or []),
                    "roster_members": list(row.get("roster_members") or ep.get("roster_members") or []),
                    "rank": row.get("rank"),
                    "qualified": bool(row.get("qualified", False)),
                    "source_round_id": canon_rid,
                    "source_round_name": r_name,
                    "source_round_number": r_num,
                    "source_match_id": None,
                    "source_match_label": None,
                })
        else:
            r_matches = sorted(
                matches_by_round.get(canon_rid, []),
                key=lambda m: int(m.get("match_number") or 0),
            )
            for m in r_matches:
                w_pid = m.get("winner_participant_id")
                if not w_pid:
                    continue
                m_parts = m.get("participants") or []
                w_doc = next((p for p in m_parts if str(p.get("participant_id")) == str(w_pid)), None)
                if not w_doc:
                    continue
                pk = (
                    str(w_doc.get("participant_key") or "")
                    or (f"team:{w_doc['team_id']}" if w_doc.get("team_id") else f"user:{w_doc.get('user_id')}")
                )
                ep = eligible_by_key.get(pk) or {}
                collected.append({
                    "participant_key": pk,
                    "user_id": str(w_doc.get("user_id") or ep.get("user_id") or ""),
                    "team_id": w_doc.get("team_id") or ep.get("team_id"),
                    "team_name": str(w_doc.get("team_name") or ep.get("team_name") or w_doc.get("username") or pk),
                    "username": str(w_doc.get("username") or ep.get("username") or pk),
                    "roster_user_ids": list(w_doc.get("roster_user_ids") or ep.get("roster_user_ids") or []),
                    "roster_members": list(w_doc.get("roster_members") or ep.get("roster_members") or []),
                    "rank": 1,
                    "qualified": True,
                    "source_round_id": canon_rid,
                    "source_round_name": r_name,
                    "source_round_number": r_num,
                    "source_match_id": str(m.get("match_id") or m.get("id") or ""),
                    "source_match_label": str(m.get("label") or f"Match {m.get('match_number', 1)}"),
                })
    return collected


async def get_public_structure(
    db: AsyncIOMotorDatabase, tournament_id: str
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    t_status = normalize_live_operational_status(
        tourn_doc.get("engine_status"), tourn_doc.get("status")
    )

    stages = await db.stages.find({"tournament_id": tid}).sort("order_index", 1).to_list(length=50)
    rounds = await db.rounds.find({"tournament_id": tid}).sort("round_number", 1).to_list(length=200)
    matches = await db.matches.find({"tournament_id": tid}).sort("match_number", 1).to_list(length=1000)
    participants = await db.match_participants.find({"tournament_id": tid}).to_list(length=5000)
    rating_awards_docs = await db.tournament_rating_awards.find({"tournament_id": tid}).sort("created_at", 1).to_list(length=2000)

    eligible = await load_eligible_participants(db, tourn_doc)
    eligible_by_key = {p["participant_key"]: p for p in eligible}
    ppk, ppz, pt_table = _extract_br_scoring_params(tourn_doc)
    custom_rules = _extract_custom_scoring_rules(tourn_doc)

    # Collect every user ID referenced so ratings resolve in a single DB query
    all_uids: List[str] = []
    for p in eligible:
        if p.get("user_id"):
            all_uids.append(str(p["user_id"]))
        all_uids.extend(str(u) for u in (p.get("roster_user_ids") or []) if u)
        all_uids.extend(str(m.get("user_id")) for m in (p.get("roster_members") or []) if m.get("user_id"))
    for r in rounds:
        for row in (r.get("standings") or []) + (r.get("participants") or []):
            if row.get("user_id"):
                all_uids.append(str(row["user_id"]))
            all_uids.extend(str(u) for u in (row.get("roster_user_ids") or []) if u)
            all_uids.extend(str(m.get("user_id")) for m in (row.get("roster_members") or []) if m.get("user_id"))
    for p in participants:
        if p.get("user_id"):
            all_uids.append(str(p["user_id"]))
        all_uids.extend(str(u) for u in (p.get("roster_user_ids") or []) if u)

    ratings_map = await _resolve_participant_ratings_map(db, tourn_doc, all_uids)

    awards_by_round: Dict[str, List[Dict[str, Any]]] = {}
    awards_by_match: Dict[str, List[Dict[str, Any]]] = {}
    for aw in rating_awards_docs:
        aw_c = _clean_doc(aw) or {}
        if aw_c.get("round_id"):
            awards_by_round.setdefault(str(aw_c["round_id"]), []).append(aw_c)
        if aw_c.get("match_id"):
            awards_by_match.setdefault(str(aw_c["match_id"]), []).append(aw_c)

    parts_by_match: Dict[str, List[Dict[str, Any]]] = {}
    for p in participants:
        mid = str(p.get("match_id"))
        cleaned_p = _clean_doc(p) or {}
        p_key = f"team:{cleaned_p['team_id']}" if cleaned_p.get("team_id") else f"user:{cleaned_p.get('user_id')}"
        cleaned_p["participant_key"] = p_key
        cleaned_p["is_solo"] = not bool(cleaned_p.get("team_id"))
        if not cleaned_p.get("roster_members"):
            ep = eligible_by_key.get(p_key)
            cleaned_p["roster_members"] = (
                list(ep.get("roster_members") or [])
                if ep
                else _normalize_roster_members(
                    None,
                    str(cleaned_p.get("user_id") or ""),
                    str(cleaned_p.get("team_name") or cleaned_p.get("username") or ""),
                    str(cleaned_p.get("username") or ""),
                )
            )
        cleaned_p["rating"] = _avg_rating_for_entry(
            ratings_map,
            roster_members=cleaned_p.get("roster_members"),
            roster_user_ids=cleaned_p.get("roster_user_ids"),
            fallback_user_id=str(cleaned_p.get("user_id") or ""),
        )
        parts_by_match.setdefault(mid, []).append(cleaned_p)
    for mid in parts_by_match:
        parts_by_match[mid].sort(key=lambda x: str(x.get("slot")))

    safe_matches = []
    matches_by_round: Dict[str, List[Dict[str, Any]]] = {}
    for m in matches:
        sanitized = sanitize_match_for_public(m)
        mid = str(sanitized.get("match_id") or sanitized.get("id"))
        sanitized["participants"] = parts_by_match.get(mid, [])
        sanitized["rating_awards"] = awards_by_match.get(mid, [])
        safe_matches.append(sanitized)
        rid_str = str(sanitized.get("round_id") or "")
        if rid_str:
            matches_by_round.setdefault(rid_str, []).append(sanitized)

    game_name = tourn_doc.get("game") or tourn_doc.get("game_name")
    if not game_name and tourn_doc.get("game_id"):
        g_doc = await db.games.find_one({"$or": [{"_id": tourn_doc["game_id"]}, {"id": tourn_doc["game_id"]}, {"slug": tourn_doc["game_id"]}]})
        if g_doc:
            game_name = g_doc.get("name")

    broadcast = normalize_broadcast_doc(
        tourn_doc.get("broadcast"),
        fallback_stream_url=tourn_doc.get("live_stream_url"),
        fallback_live=t_status == "live",
    )

    featured_match = None
    f_mid = broadcast.get("featured_match_id")
    if f_mid:
        featured_match = next((m for m in safe_matches if (m.get("match_id") or m.get("id")) == f_mid), None)
    if not featured_match:
        featured_match = next((m for m in safe_matches if m.get("status") == MATCH_STATUS_LIVE), None)

    is_solo_doc = bool(
        tourn_doc.get("is_solo")
        or str(tourn_doc.get("participation_mode") or "").upper() == "SOLO"
        or int(tourn_doc.get("team_size") or tourn_doc.get("max_team_size") or 0) == 1
    )
    enriched_rounds: List[Dict[str, Any]] = []
    for r in rounds:
        r_clean = _clean_doc(r) or {}
        canon_rid = str(r_clean.get("round_id") or r_clean.get("id") or "")
        round_aw = awards_by_round.get(canon_rid, [])
        r_clean["rating_awards"] = round_aw
        aw_by_player: Dict[str, List[Dict[str, Any]]] = {}
        for aw in round_aw:
            aw_by_player.setdefault(str(aw.get("player_id") or ""), []).append(aw)

        if fmt == "battle_royale":
            if r_clean.get("standings"):
                sorted_rows = _compute_sorted_br_standings(
                    r_clean.get("standings") or [],
                    points_per_kill=ppk,
                    points_per_zone=ppz,
                    points_table=pt_table,
                    custom_rules=custom_rules,
                )
                for row in sorted_rows:
                    row["rating"] = _avg_rating_for_entry(
                        ratings_map,
                        roster_members=row.get("roster_members"),
                        roster_user_ids=row.get("roster_user_ids"),
                        fallback_user_id=str(row.get("user_id") or ""),
                    )
                    member_uids = {str(m.get("user_id")) for m in (row.get("roster_members") or []) if m.get("user_id")}
                    if row.get("user_id"):
                        member_uids.add(str(row["user_id"]))
                    row_aws = [aw for uid in member_uids for aw in aw_by_player.get(uid, [])]
                    row["rating_delta"] = sum(int(a.get("delta") or 0) for a in row_aws)
                    row["rating_award_tags"] = [
                        f"+{a.get('delta')} {a.get('role_tag') or 'Award'}"
                        for a in row_aws
                    ]
                r_clean["standings"] = sorted_rows
            r_clean["top_fragger"] = _compute_round_top_fragger(r_clean.get("standings") or [])
            r_clean["matches"] = []
            r_clean["is_completed"] = str(r_clean.get("status") or "").lower() == "completed"
        else:
            r_matches = matches_by_round.get(canon_rid, [])
            r_clean["matches"] = r_matches
            r_clean["is_completed"] = (
                str(r_clean.get("status") or "").lower() == "completed"
                or (
                    len(r_matches) > 0
                    and all(str(m.get("status") or "").lower() in {"completed", "approved"} for m in r_matches)
                )
            )
        r_clean["winners"] = _extract_round_winners_and_qualifiers(
            [r_clean], matches_by_round, fmt, eligible_by_key
        )
        enriched_rounds.append(r_clean)

    previous_round_winners = _extract_round_winners_and_qualifiers(
        enriched_rounds, matches_by_round, fmt, eligible_by_key
    )
    for pw in previous_round_winners:
        pw["rating"] = _avg_rating_for_entry(
            ratings_map,
            roster_members=pw.get("roster_members"),
            roster_user_ids=pw.get("roster_user_ids"),
            fallback_user_id=str(pw.get("user_id") or ""),
        )

    return {
        "tournament": {
            "tournament_id": tid,
            "id": tid,
            "parent_tournament_id": tourn_doc.get("parent_tournament_id") or tid,
            "live_tournament_scheduled": bool(tourn_doc.get("live_tournament_scheduled", False)),
            "is_solo": is_solo_doc,
            "default_lobby_capacity": default_br_lobby_capacity(tourn_doc, is_solo=is_solo_doc),
            "lobby_capacity": default_br_lobby_capacity(tourn_doc, is_solo=is_solo_doc),
            "registered_teams_count": len(eligible),
            "slug": tourn_doc.get("slug", tid),
            "name": tourn_doc.get("name") or tourn_doc.get("title"),
            "title": tourn_doc.get("title") or tourn_doc.get("name"),
            "game": game_name or "Esports",
            "game_id": tourn_doc.get("game_id"),
            "format": fmt,
            "status": t_status,
            "display_status": live_status_display_label(t_status),
            "is_live": t_status == "live",
            "registration_capacity": int(tourn_doc.get("registration_capacity") or tourn_doc.get("max_teams") or 16),
            "team_size": int(tourn_doc.get("team_size") or tourn_doc.get("max_team_size") or 1),
            "registration_deadline": _serialize_dt(tourn_doc.get("registration_deadline")),
            "entry_fee": tourn_doc.get("entry_fee") if tourn_doc.get("entry_fee") is not None else tourn_doc.get("entry_fee_inr", 0),
            "prize_pool": tourn_doc.get("prize_pool") if tourn_doc.get("prize_pool") is not None else tourn_doc.get("prize_pool_inr", 0),
            "prize_distribution": tourn_doc.get("prize_distribution") or [],
            "rules": tourn_doc.get("rules") or [],
            "schedule": tourn_doc.get("schedule") or [],
            "format_config": {
                **(tourn_doc.get("format_config") or {}),
                "custom_scoring_rules": custom_rules,
                **(
                    {"lobby_capacity": default_br_lobby_capacity(tourn_doc, is_solo=is_solo_doc)}
                    if fmt == "battle_royale"
                    else {}
                ),
            },
            "broadcast": broadcast,
            "champion": _clean_doc(tourn_doc.get("champion")),
            "final_results": _clean_doc(tourn_doc.get("final_results")) or [],
            "final_winners": _clean_doc(tourn_doc.get("final_winners")) or [],
            "tournament_awards": _clean_doc(tourn_doc.get("tournament_awards")) or [],
            "featured_match": featured_match,
        },
        "stages": [_clean_doc(s) for s in stages],
        "rounds": enriched_rounds,
        "matches": safe_matches,
        "previous_round_winners": previous_round_winners,
    }


async def _ensure_default_stage(
    db: AsyncIOMotorDatabase, tid: str, fmt: str
) -> Dict[str, Any]:
    existing = await db.stages.find_one({"tournament_id": tid}, sort=[("order_index", 1)])
    if existing:
        return existing
    stage = StageDoc(
        tournament_id=tid,
        name="Main Stage" if fmt == "battle_royale" else "Main Bracket",
        order_index=1,
        stage_type=fmt,
        status="scheduled",
    )
    doc = stage.to_mongo()
    await db.stages.insert_one(doc)
    return doc


def _match_participant_by_key(
    eligible: List[Dict[str, Any]], key: str
) -> Optional[Dict[str, Any]]:
    k = str(key or "").strip()
    if not k:
        return None
    for p in eligible:
        if k in {
            str(p.get("participant_key") or ""),
            str(p.get("team_id") or ""),
            str(p.get("user_id") or ""),
            str(p.get("username") or ""),
        }:
            return p
    return None


async def create_format_round(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    admin_id: str,
    name: Optional[str] = None,
    lobby_capacity: Optional[int] = None,
    notes: Optional[str] = None,
    status_str: str = "Scheduled",
    participant_keys: Optional[List[str]] = None,
    assign_all_parent: bool = False,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    is_solo_doc = bool(
        tourn_doc.get("is_solo")
        or str(tourn_doc.get("participation_mode") or "").upper() == "SOLO"
        or int(tourn_doc.get("team_size") or tourn_doc.get("max_team_size") or 0) == 1
    )

    async with _get_lock(tid):
        stage_doc = await _ensure_default_stage(db, tid, fmt)
        existing_rounds = await db.rounds.find({"tournament_id": tid}).sort("round_number", 1).to_list(length=200)
        next_num = (max([int(r.get("round_number") or 0) for r in existing_rounds]) + 1) if existing_rounds else 1
        r_name = (name or "").strip() or f"Round {next_num}"
        r_status = normalize_round_status_display(status_str)

        eligible = await load_eligible_participants(db, tourn_doc)
        assigned: List[Dict[str, Any]] = []
        if assign_all_parent and not participant_keys:
            assigned = list(eligible)
        elif participant_keys:
            for k in participant_keys:
                found = _match_participant_by_key(eligible, k)
                if found and all(a["participant_key"] != found["participant_key"] for a in assigned):
                    assigned.append(found)

        resolved_cap = (
            int(lobby_capacity)
            if lobby_capacity is not None and int(lobby_capacity) > 0
            else (default_br_lobby_capacity(tourn_doc, is_solo=is_solo_doc) if fmt == "battle_royale" else None)
        )
        initial_standings: List[Dict[str, Any]] = []
        if fmt == "battle_royale":
            ppk, ppz, pt_table = _extract_br_scoring_params(tourn_doc)
            custom_rules = _extract_custom_scoring_rules(tourn_doc)
            initial_standings = _compute_sorted_br_standings(
                [
                    {
                        "participant_key": p["participant_key"],
                        "user_id": p["user_id"],
                        "team_id": p.get("team_id"),
                        "team_name": p["team_name"],
                        "username": p["username"],
                        "roster_user_ids": p.get("roster_user_ids") or [],
                        "roster_members": [dict(m, kills=0) for m in (p.get("roster_members") or [])],
                        "is_alive": True,
                        "is_eliminated": False,
                        "placement": None,
                        "kills": 0,
                        "zones_survived": 0,
                        "zone_points": 0,
                        "custom_counts": {},
                        "custom_points": 0,
                        "placement_points": 0,
                        "bonus_points": 0,
                        "total_points": 0,
                        "qualified": False,
                    }
                    for p in assigned
                ],
                points_per_kill=ppk,
                points_per_zone=ppz,
                points_table=pt_table,
                custom_rules=custom_rules,
            )

        now_dt = get_utc_now()
        r_doc = RoundDoc(
            tournament_id=tid,
            stage_id=str(stage_doc["stage_id"]),
            name=r_name,
            round_number=next_num,
            matches_required=0,
            status=r_status,
            lobby_capacity=resolved_cap,
            notes=(notes or "").strip() or None,
            participants=assigned,
            standings=initial_standings,
            created_at=now_dt,
            updated_at=now_dt,
        ).to_mongo()
        await db.rounds.insert_one(r_doc)

        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=r_doc["round_id"],
            action="CREATE_ROUND",
            actor_admin_id=admin_id,
            new_value={"name": r_name, "format": fmt, "status": r_status, "participants_count": len(assigned)},
            reason=f"Created {fmt} round without sub-matches",
        )
        await emit_tournament_event(
            "ROUND_CREATED",
            tid,
            round_id=r_doc["round_id"],
            payload={"name": r_name, "format": fmt, "status": r_status},
        )
        return _clean_doc(r_doc) or {}


async def update_format_round(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    round_id: str,
    *,
    admin_id: str,
    name: Optional[str] = None,
    status_str: Optional[str] = None,
    lobby_capacity: Optional[int] = None,
    notes: Optional[str] = None,
    participant_keys: Optional[List[str]] = None,
    standings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    ppk, ppz, pt_table = _extract_br_scoring_params(tourn_doc)
    custom_rules = _extract_custom_scoring_rules(tourn_doc)

    async with _get_lock(tid):
        r_doc = await db.rounds.find_one({"tournament_id": tid, "$or": [{"_id": round_id}, {"round_id": round_id}]})
        if not r_doc:
            raise HTTPException(status_code=404, detail="Round not found")

        now_dt = get_utc_now()
        updates: Dict[str, Any] = {"updated_at": now_dt}
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise HTTPException(status_code=422, detail="Round name cannot be empty.")
            updates["name"] = clean_name
        if status_str is not None:
            updates["status"] = normalize_round_status_display(status_str)
        if lobby_capacity is not None:
            updates["lobby_capacity"] = max(2, int(lobby_capacity))
        if notes is not None:
            updates["notes"] = notes.strip() or None

        cur_participants = list(r_doc.get("participants") or [])
        cur_standings = list(r_doc.get("standings") or [])

        if participant_keys is not None:
            eligible = await load_eligible_participants(db, tourn_doc)
            existing_pool = {p["participant_key"]: p for p in cur_participants if p.get("participant_key")}
            for ep in eligible:
                existing_pool.setdefault(ep["participant_key"], ep)
            new_participants: List[Dict[str, Any]] = []
            for k in participant_keys:
                matched = _match_participant_by_key(list(existing_pool.values()), k)
                if matched and all(x["participant_key"] != matched["participant_key"] for x in new_participants):
                    new_participants.append(matched)
            updates["participants"] = new_participants
            cur_participants = new_participants

            if fmt == "battle_royale" and standings is None:
                old_by_key = {str(row.get("participant_key")): row for row in cur_standings}
                rebuilt = []
                for p in new_participants:
                    pk = p["participant_key"]
                    if pk in old_by_key:
                        rebuilt.append(old_by_key[pk])
                    else:
                        rebuilt.append({
                            "participant_key": pk,
                            "user_id": p["user_id"],
                            "team_id": p.get("team_id"),
                            "team_name": p["team_name"],
                            "username": p["username"],
                            "roster_user_ids": p.get("roster_user_ids") or [],
                            "roster_members": [dict(m, kills=0) for m in (p.get("roster_members") or [])],
                            "is_alive": True,
                            "is_eliminated": False,
                            "placement": None,
                            "kills": 0,
                            "zones_survived": 0,
                            "zone_points": 0,
                            "custom_counts": {},
                            "custom_points": 0,
                            "placement_points": 0,
                            "bonus_points": 0,
                            "total_points": 0,
                            "qualified": False,
                        })
                updates["standings"] = _compute_sorted_br_standings(
                    rebuilt,
                    points_per_kill=ppk,
                    points_per_zone=ppz,
                    points_table=pt_table,
                    custom_rules=custom_rules,
                )

        if standings is not None:
            if fmt != "battle_royale":
                raise HTTPException(
                    status_code=400,
                    detail="Direct round standings apply to Battle Royale rounds only.",
                )
            require_live_tournament_for_scoring(tourn_doc)
            existing_meta = {
                str(r.get("participant_key")): r
                for r in (cur_participants + cur_standings)
                if r.get("participant_key")
            }
            merged_rows = []
            for row in standings:
                pk = str(row.get("participant_key") or "")
                base = existing_meta.get(pk, {})
                merged_rows.append({**base, **row})
            sorted_st = _compute_sorted_br_standings(
                merged_rows,
                points_per_kill=ppk,
                points_per_zone=ppz,
                points_table=pt_table,
                custom_rules=custom_rules,
            )
            updates["standings"] = sorted_st
            # Sync participants list cleanly from standings entries
            if participant_keys is None:
                updates["participants"] = [
                    {
                        "participant_key": row["participant_key"],
                        "user_id": row["user_id"],
                        "team_id": row.get("team_id"),
                        "team_name": row["team_name"],
                        "username": row["username"],
                        "roster_user_ids": row.get("roster_user_ids") or [],
                        "roster_members": row.get("roster_members") or [],
                    }
                    for row in sorted_st
                ]

        await db.rounds.update_one({"_id": r_doc["_id"]}, {"$set": updates})

        updated = await db.rounds.find_one({"_id": r_doc["_id"]})
        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=str(r_doc["round_id"]),
            action="UPDATE_ROUND",
            actor_admin_id=admin_id,
            new_value=_clean_doc(updates),
            reason="Updated round configuration / standings",
        )
        await emit_tournament_event(
            "STANDINGS_RECALCULATED" if standings is not None else "ROUND_UPDATED",
            tid,
            round_id=str(r_doc["round_id"]),
            payload={"status": (updated or {}).get("status"), "format": fmt},
        )
        out = _clean_doc(updated) or {}
        if fmt == "battle_royale":
            out["top_fragger"] = _compute_round_top_fragger(out.get("standings") or [])
        return out


async def delete_format_round(
    db: AsyncIOMotorDatabase, tournament_id: str, round_id: str, *, admin_id: str
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    async with _get_lock(tid):
        r_doc = await db.rounds.find_one({"tournament_id": tid, "$or": [{"_id": round_id}, {"round_id": round_id}]})
        if not r_doc:
            raise HTTPException(status_code=404, detail="Round not found")
        canon_rid = str(r_doc.get("round_id") or r_doc["_id"])
        round_matches = await db.matches.find({"tournament_id": tid, "round_id": canon_rid}).to_list(length=500)
        m_ids = [str(m.get("match_id") or m["_id"]) for m in round_matches]
        if m_ids:
            await db.match_participants.delete_many({"tournament_id": tid, "match_id": {"$in": m_ids}})
            await db.matches.delete_many({"tournament_id": tid, "round_id": canon_rid})
        await db.rounds.delete_one({"_id": r_doc["_id"]})
        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=canon_rid,
            action="DELETE_ROUND",
            actor_admin_id=admin_id,
            previous_value={"name": r_doc.get("name")},
            reason="Deleted round",
        )
        await emit_tournament_event("ROUND_DELETED", tid, round_id=canon_rid, payload={})
        return {"status": "deleted", "tournament_id": tid, "round_id": canon_rid}


async def advance_round_competitors(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    source_round_id: str,
    *,
    admin_id: str,
    top_n: Optional[int] = None,
    qualified_only: bool = True,
    target_round_id: Optional[str] = None,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    is_solo_doc = bool(
        tourn_doc.get("is_solo")
        or str(tourn_doc.get("participation_mode") or "").upper() == "SOLO"
        or int(tourn_doc.get("team_size") or tourn_doc.get("max_team_size") or 0) == 1
    )

    async with _get_lock(tid):
        src_round = await db.rounds.find_one({"tournament_id": tid, "$or": [{"_id": source_round_id}, {"round_id": source_round_id}]})
        if not src_round:
            raise HTTPException(status_code=404, detail="Source round not found")
        src_rid = str(src_round["round_id"])
        now_dt = get_utc_now()

        if fmt == "battle_royale":
            ppk, ppz, pt_table = _extract_br_scoring_params(tourn_doc)
            custom_rules = _extract_custom_scoring_rules(tourn_doc)
            sorted_rows = _compute_sorted_br_standings(
                src_round.get("standings") or [],
                points_per_kill=ppk,
                points_per_zone=ppz,
                points_table=pt_table,
                custom_rules=custom_rules,
            )
            if not sorted_rows:
                raise HTTPException(status_code=400, detail="Source Battle Royale round has no standings entries to advance.")
            if top_n is not None and int(top_n) > 0:
                chosen = sorted_rows[: int(top_n)]
                chosen_keys = {r["participant_key"] for r in chosen}
                for row in sorted_rows:
                    row["qualified"] = row["participant_key"] in chosen_keys
                await db.rounds.update_one(
                    {"_id": src_round["_id"]},
                    {"$set": {"standings": sorted_rows, "updated_at": now_dt}},
                )
            elif qualified_only:
                chosen = [r for r in sorted_rows if r.get("qualified")]
            else:
                chosen = sorted_rows

            if not chosen:
                raise HTTPException(status_code=400, detail="No qualified participants selected or available to advance.")

            next_participants = [
                {
                    "participant_key": r["participant_key"],
                    "user_id": r["user_id"],
                    "team_id": r.get("team_id"),
                    "team_name": r["team_name"],
                    "username": r["username"],
                    "roster_user_ids": r.get("roster_user_ids") or [],
                    "roster_members": [dict(m, kills=0) for m in (r.get("roster_members") or [])],
                }
                for r in chosen
            ]
            next_standings = _compute_sorted_br_standings(
                [
                    {
                        **p,
                        "is_alive": True,
                        "is_eliminated": False,
                        "placement": None,
                        "kills": 0,
                        "zones_survived": 0,
                        "zone_points": 0,
                        "custom_counts": {},
                        "custom_points": 0,
                        "placement_points": 0,
                        "bonus_points": 0,
                        "total_points": 0,
                        "qualified": False,
                    }
                    for p in next_participants
                ],
                points_per_kill=ppk,
                points_per_zone=ppz,
                points_table=pt_table,
                custom_rules=custom_rules,
            )

            if target_round_id:
                tgt = await db.rounds.find_one({"tournament_id": tid, "$or": [{"_id": target_round_id}, {"round_id": target_round_id}]})
                if not tgt:
                    raise HTTPException(status_code=404, detail="Target round not found")
                await db.rounds.update_one(
                    {"_id": tgt["_id"]},
                    {"$set": {"participants": next_participants, "standings": next_standings, "updated_at": now_dt}},
                )
                target_out = await db.rounds.find_one({"_id": tgt["_id"]})
            else:
                stage_doc = await _ensure_default_stage(db, tid, fmt)
                all_rounds = await db.rounds.find({"tournament_id": tid}).sort("round_number", 1).to_list(length=200)
                next_num = (max([int(r.get("round_number") or 0) for r in all_rounds]) + 1) if all_rounds else 2
                target_doc = RoundDoc(
                    tournament_id=tid,
                    stage_id=str(stage_doc["stage_id"]),
                    name=f"Round {next_num}",
                    round_number=next_num,
                    matches_required=0,
                    status="Scheduled",
                    lobby_capacity=src_round.get("lobby_capacity") or default_br_lobby_capacity(tourn_doc, is_solo=is_solo_doc),
                    participants=next_participants,
                    standings=next_standings,
                    created_at=now_dt,
                    updated_at=now_dt,
                ).to_mongo()
                await db.rounds.insert_one(target_doc)
                target_out = target_doc

            await write_audit_log(
                db,
                tournament_id=tid,
                round_id=str(target_out["round_id"]),
                action="ADVANCE_ROUND",
                actor_admin_id=admin_id,
                new_value={"source_round_id": src_rid, "advanced_count": len(next_participants)},
                reason="Advanced Battle Royale participants to next round (no sub-matches)",
            )
            await emit_tournament_event(
                "ROUND_ADVANCED",
                tid,
                round_id=str(target_out["round_id"]),
                payload={"source_round_id": src_rid, "advanced_count": len(next_participants)},
            )
            return {
                "status": "advanced",
                "format": "battle_royale",
                "advanced_count": len(next_participants),
                "target_round": _clean_doc(target_out),
            }

        # Elimination advancement from winners in source round
        src_matches = await db.matches.find({"tournament_id": tid, "round_id": src_rid}).sort("match_number", 1).to_list(length=500)
        if not src_matches:
            raise HTTPException(status_code=400, detail="Source Elimination round has no matches.")

        src_parts = await db.match_participants.find({"tournament_id": tid, "round_id": src_rid}).to_list(length=2000)
        parts_by_mid: Dict[str, List[Dict[str, Any]]] = {}
        for p in src_parts:
            parts_by_mid.setdefault(str(p.get("match_id")), []).append(p)

        winners: List[Dict[str, Any]] = []
        for m in src_matches:
            mid = str(m.get("match_id") or m["_id"])
            w_pid = m.get("winner_participant_id")
            m_parts = parts_by_mid.get(mid, [])
            w_doc = next((p for p in m_parts if p.get("participant_id") == w_pid), None) if w_pid else None
            if w_doc:
                p_key = f"team:{w_doc['team_id']}" if w_doc.get("team_id") else f"user:{w_doc['user_id']}"
                winners.append({
                    "participant_key": p_key,
                    "user_id": w_doc["user_id"],
                    "team_id": w_doc.get("team_id"),
                    "team_name": w_doc["team_name"],
                    "username": w_doc["username"],
                    "roster_user_ids": list(w_doc.get("roster_user_ids") or [w_doc["user_id"]]),
                })

        if not winners:
            raise HTTPException(status_code=400, detail="No match winners recorded in source round yet.")

        if target_round_id:
            tgt = await db.rounds.find_one({"tournament_id": tid, "$or": [{"_id": target_round_id}, {"round_id": target_round_id}]})
            if not tgt:
                raise HTTPException(status_code=404, detail="Target round not found")
            # Clear existing matches inside target round before pairing advanced winners
            old_ms = await db.matches.find({"tournament_id": tid, "round_id": str(tgt["round_id"])}).to_list(length=500)
            old_mids = [str(m.get("match_id") or m["_id"]) for m in old_ms]
            if old_mids:
                await db.match_participants.delete_many({"tournament_id": tid, "match_id": {"$in": old_mids}})
                await db.matches.delete_many({"tournament_id": tid, "round_id": str(tgt["round_id"])})
            target_doc = tgt
        else:
            stage_doc = await _ensure_default_stage(db, tid, fmt)
            all_rounds = await db.rounds.find({"tournament_id": tid}).sort("round_number", 1).to_list(length=200)
            next_num = (max([int(r.get("round_number") or 0) for r in all_rounds]) + 1) if all_rounds else 2
            next_name = "Final" if len(winners) <= 2 else f"Round {next_num}"
            target_doc = RoundDoc(
                tournament_id=tid,
                stage_id=str(stage_doc["stage_id"]),
                name=next_name,
                round_number=next_num,
                matches_required=math.ceil(len(winners) / 2),
                status="Scheduled",
                created_at=now_dt,
                updated_at=now_dt,
            ).to_mongo()
            await db.rounds.insert_one(target_doc)

        created_matches = await _insert_paired_elimination_matches(
            db,
            tid=tid,
            stage_id=str(target_doc["stage_id"]),
            round_id=str(target_doc["round_id"]),
            competitors=winners,
            now_dt=now_dt,
        )
        await db.rounds.update_one(
            {"_id": target_doc["_id"]},
            {"$set": {"matches_required": len(created_matches), "updated_at": now_dt}},
        )
        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=str(target_doc["round_id"]),
            action="ADVANCE_ROUND",
            actor_admin_id=admin_id,
            new_value={"source_round_id": src_rid, "winners_count": len(winners), "matches_created": len(created_matches)},
            reason="Advanced Elimination match winners to next round",
        )
        await emit_tournament_event(
            "ROUND_ADVANCED",
            tid,
            round_id=str(target_doc["round_id"]),
            payload={"source_round_id": src_rid, "winners_count": len(winners)},
        )
        return {
            "status": "advanced",
            "format": "elimination",
            "advanced_count": len(winners),
            "target_round": _clean_doc(target_doc),
            "matches": [sanitize_match_for_public(m) for m in created_matches],
        }


async def _insert_paired_elimination_matches(
    db: AsyncIOMotorDatabase,
    *,
    tid: str,
    stage_id: str,
    round_id: str,
    competitors: List[Dict[str, Any]],
    now_dt: datetime,
    start_match_number: int = 1,
) -> List[Dict[str, Any]]:
    created_matches: List[Dict[str, Any]] = []
    match_num = start_match_number
    for idx in range(0, len(competitors), 2):
        c_a = competitors[idx]
        c_b = competitors[idx + 1] if (idx + 1) < len(competitors) else None
        is_bye = c_b is None
        m_doc = EngineMatchDoc(
            tournament_id=tid,
            stage_id=stage_id,
            round_id=round_id,
            match_number=match_num,
            label=f"Match {match_num}",
            status="Approved" if is_bye else MATCH_STATUS_SCHEDULED,
            is_bye=is_bye,
            created_at=now_dt,
            updated_at=now_dt,
        )
        part_a = MatchParticipantDoc(
            tournament_id=tid,
            stage_id=stage_id,
            round_id=round_id,
            match_id=m_doc.match_id,
            slot="slot_a",
            user_id=c_a["user_id"],
            roster_user_ids=list(c_a.get("roster_user_ids") or [c_a["user_id"]]),
            team_id=c_a.get("team_id"),
            team_name=c_a["team_name"],
            username=c_a["username"],
        )
        parts_to_insert = [part_a.to_mongo()]
        if c_b is not None:
            part_b = MatchParticipantDoc(
                tournament_id=tid,
                stage_id=stage_id,
                round_id=round_id,
                match_id=m_doc.match_id,
                slot="slot_b",
                user_id=c_b["user_id"],
                roster_user_ids=list(c_b.get("roster_user_ids") or [c_b["user_id"]]),
                team_id=c_b.get("team_id"),
                team_name=c_b["team_name"],
                username=c_b["username"],
            )
            parts_to_insert.append(part_b.to_mongo())
        else:
            m_doc.winner_participant_id = part_a.participant_id

        m_dict = m_doc.to_mongo()
        await db.matches.insert_one(m_dict)
        await db.match_participants.insert_many(parts_to_insert)
        m_dict["participants"] = parts_to_insert
        created_matches.append(m_dict)
        match_num += 1
    return created_matches


async def create_elimination_match_in_round(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    round_id: str,
    *,
    admin_id: str,
    competitor_a_id: Optional[str] = None,
    competitor_b_id: Optional[str] = None,
    is_bye: bool = False,
    label: Optional[str] = None,
    status_str: str = "Scheduled",
    auto_pair: bool = False,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    if fmt != "elimination":
        raise HTTPException(
            status_code=400,
            detail="Battle Royale tournaments consist of Rounds only and cannot contain sub-matches.",
        )

    async with _get_lock(tid):
        r_doc = await db.rounds.find_one({"tournament_id": tid, "$or": [{"_id": round_id}, {"round_id": round_id}]})
        if not r_doc:
            raise HTTPException(status_code=404, detail="Round not found")
        canon_rid = str(r_doc["round_id"])
        stage_id = str(r_doc.get("stage_id") or (await _ensure_default_stage(db, tid, fmt))["stage_id"])
        eligible = await _load_all_known_tournament_participants(db, tourn_doc)
        now_dt = get_utc_now()

        existing_in_round = await db.matches.find({"tournament_id": tid, "round_id": canon_rid}).sort("match_number", 1).to_list(length=500)
        next_match_num = (max([int(m.get("match_number") or 0) for m in existing_in_round]) + 1) if existing_in_round else 1

        if auto_pair:
            if not eligible:
                raise HTTPException(status_code=400, detail="No registered participants available to pair.")
            created = await _insert_paired_elimination_matches(
                db,
                tid=tid,
                stage_id=stage_id,
                round_id=canon_rid,
                competitors=eligible,
                now_dt=now_dt,
                start_match_number=next_match_num,
            )
            await db.rounds.update_one(
                {"_id": r_doc["_id"]},
                {"$set": {"matches_required": len(existing_in_round) + len(created), "updated_at": now_dt}},
            )
            await write_audit_log(
                db,
                tournament_id=tid,
                round_id=canon_rid,
                action="AUTO_PAIR_ELIMINATION_MATCHES",
                actor_admin_id=admin_id,
                new_value={"matches_created": len(created)},
                reason="Auto-paired Elimination matches in round",
            )
            await emit_tournament_event("MATCH_CREATED", tid, round_id=canon_rid, payload={"count": len(created)})
            return {"status": "created", "matches": [sanitize_match_for_public(m) for m in created]}

        c_a = _match_participant_by_key(eligible, competitor_a_id) if competitor_a_id else None
        c_b = _match_participant_by_key(eligible, competitor_b_id) if (competitor_b_id and not is_bye) else None
        if c_a and c_b and c_a["participant_key"] == c_b["participant_key"]:
            raise HTTPException(status_code=422, detail="Competitor A and Competitor B cannot be the same participant.")

        clean_status = normalize_round_status_display(status_str)
        if is_bye and c_a:
            clean_status = "Approved"
        m_label = (label or "").strip() or f"Match {next_match_num}"
        m_doc = EngineMatchDoc(
            tournament_id=tid,
            stage_id=stage_id,
            round_id=canon_rid,
            match_number=next_match_num,
            label=m_label,
            status=clean_status,
            is_bye=bool(is_bye),
            created_at=now_dt,
            updated_at=now_dt,
        )
        parts_to_insert: List[Dict[str, Any]] = []
        if c_a is not None:
            pa = MatchParticipantDoc(
                tournament_id=tid,
                stage_id=stage_id,
                round_id=canon_rid,
                match_id=m_doc.match_id,
                slot="slot_a",
                user_id=c_a["user_id"],
                roster_user_ids=list(c_a.get("roster_user_ids") or [c_a["user_id"]]),
                team_id=c_a.get("team_id"),
                team_name=c_a["team_name"],
                username=c_a["username"],
            )
            parts_to_insert.append(pa.to_mongo())
            if is_bye:
                m_doc.winner_participant_id = pa.participant_id
        if c_b is not None:
            pb = MatchParticipantDoc(
                tournament_id=tid,
                stage_id=stage_id,
                round_id=canon_rid,
                match_id=m_doc.match_id,
                slot="slot_b",
                user_id=c_b["user_id"],
                roster_user_ids=list(c_b.get("roster_user_ids") or [c_b["user_id"]]),
                team_id=c_b.get("team_id"),
                team_name=c_b["team_name"],
                username=c_b["username"],
            )
            parts_to_insert.append(pb.to_mongo())

        m_dict = m_doc.to_mongo()
        await db.matches.insert_one(m_dict)
        if parts_to_insert:
            await db.match_participants.insert_many(parts_to_insert)
        await db.rounds.update_one(
            {"_id": r_doc["_id"]},
            {"$set": {"matches_required": len(existing_in_round) + 1, "updated_at": now_dt}},
        )

        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=canon_rid,
            match_id=m_doc.match_id,
            action="CREATE_ELIMINATION_MATCH",
            actor_admin_id=admin_id,
            new_value={"label": m_label, "status": clean_status, "slots": len(parts_to_insert)},
            reason="Created head-to-head Elimination match",
        )
        await emit_tournament_event("MATCH_CREATED", tid, round_id=canon_rid, match_id=m_doc.match_id, payload={"label": m_label})
        out = sanitize_match_for_public(m_dict)
        out["participants"] = [_clean_doc(p) for p in parts_to_insert]
        return out


async def update_elimination_match_details(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    admin_id: str,
    status_str: Optional[str] = None,
    score_a: Optional[int] = None,
    score_b: Optional[int] = None,
    winner_id: Optional[str] = None,
    competitor_a_id: Optional[str] = None,
    competitor_b_id: Optional[str] = None,
    is_bye: Optional[bool] = None,
    label: Optional[str] = None,
    room_id: Optional[str] = None,
    room_password: Optional[str] = None,
    stream_url: Optional[str] = None,
    clear_competitor_a: bool = False,
    clear_competitor_b: bool = False,
    crown_champion: bool = False,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    if fmt != "elimination":
        raise HTTPException(
            status_code=400,
            detail="Battle Royale tournaments do not support individual head-to-head matches.",
        )

    if score_a is not None or score_b is not None or winner_id is not None:
        require_live_tournament_for_scoring(tourn_doc)

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")
        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        round_id = str(m_doc.get("round_id"))
        stage_id = str(m_doc.get("stage_id"))
        now_dt = get_utc_now()

        updates: Dict[str, Any] = {"updated_at": now_dt}
        if label is not None and label.strip():
            updates["label"] = label.strip()
        if score_a is not None:
            updates["score_a"] = int(score_a)
        if score_b is not None:
            updates["score_b"] = int(score_b)
        if is_bye is not None:
            updates["is_bye"] = bool(is_bye)
        if room_id is not None or room_password is not None:
            existing_creds = dict(m_doc.get("room_credentials") or {})
            updates["room_credentials"] = {
                "room_id": room_id if room_id is not None else existing_creds.get("room_id"),
                "room_password": room_password if room_password is not None else existing_creds.get("room_password"),
            }
        if stream_url is not None:
            validated_url = validate_broadcast_url(stream_url) if stream_url.strip() else None
            bcast = normalize_broadcast_doc(tourn_doc.get("broadcast"))
            bcast["youtube_url"] = validated_url
            bcast["stream_url"] = validated_url
            bcast["featured_match_id"] = m_id_canon
            await db.tournaments.update_one(
                {"_id": tourn_doc["_id"]},
                {"$set": {"broadcast": bcast, "live_stream_url": validated_url, "updated_at": now_dt}},
            )

        eligible = await _load_all_known_tournament_participants(db, tourn_doc)
        if clear_competitor_a:
            await db.match_participants.delete_many({"tournament_id": tid, "match_id": m_id_canon, "slot": "slot_a"})
        elif competitor_a_id is not None:
            c_a = _match_participant_by_key(eligible, competitor_a_id)
            if not c_a:
                raise HTTPException(status_code=404, detail="Competitor A not found in tournament participants.")
            await db.match_participants.delete_many({"tournament_id": tid, "match_id": m_id_canon, "slot": "slot_a"})
            await db.match_participants.insert_one(
                MatchParticipantDoc(
                    tournament_id=tid,
                    stage_id=stage_id,
                    round_id=round_id,
                    match_id=m_id_canon,
                    slot="slot_a",
                    user_id=c_a["user_id"],
                    roster_user_ids=list(c_a.get("roster_user_ids") or [c_a["user_id"]]),
                    team_id=c_a.get("team_id"),
                    team_name=c_a["team_name"],
                    username=c_a["username"],
                ).to_mongo()
            )

        if clear_competitor_b:
            await db.match_participants.delete_many({"tournament_id": tid, "match_id": m_id_canon, "slot": "slot_b"})
        elif competitor_b_id is not None:
            c_b = _match_participant_by_key(eligible, competitor_b_id)
            if not c_b:
                raise HTTPException(status_code=404, detail="Competitor B not found in tournament participants.")
            await db.match_participants.delete_many({"tournament_id": tid, "match_id": m_id_canon, "slot": "slot_b"})
            await db.match_participants.insert_one(
                MatchParticipantDoc(
                    tournament_id=tid,
                    stage_id=stage_id,
                    round_id=round_id,
                    match_id=m_id_canon,
                    slot="slot_b",
                    user_id=c_b["user_id"],
                    roster_user_ids=list(c_b.get("roster_user_ids") or [c_b["user_id"]]),
                    team_id=c_b.get("team_id"),
                    team_name=c_b["team_name"],
                    username=c_b["username"],
                ).to_mongo()
            )

        parts = await db.match_participants.find({"tournament_id": tid, "match_id": m_id_canon}).to_list(length=10)
        parts.sort(key=lambda p: str(p.get("slot")))
        if len(parts) > 2:
            raise HTTPException(status_code=422, detail="Elimination match supports strictly 2 competitor slots.")

        resolved_winner_doc = None
        if winner_id is not None:
            clean_wid = winner_id.strip()
            if clean_wid == "":
                updates["winner_participant_id"] = None
            else:
                for p in parts:
                    p_key = f"team:{p['team_id']}" if p.get("team_id") else f"user:{p['user_id']}"
                    if clean_wid in {str(p["participant_id"]), str(p.get("team_id") or ""), str(p["user_id"]), p_key, str(p["slot"])}:
                        resolved_winner_doc = p
                        break
                if not resolved_winner_doc:
                    raise HTTPException(status_code=422, detail="Winner must be one of the two assigned match competitors.")
                updates["winner_participant_id"] = resolved_winner_doc["participant_id"]
                for p in parts:
                    res_st = "approved" if p["participant_id"] == resolved_winner_doc["participant_id"] else "eliminated"
                    q_st = "qualified" if res_st == "approved" else "eliminated"
                    await db.match_participants.update_one(
                        {"_id": p["_id"]},
                        {"$set": {"result_status": res_st, "qualification_status": q_st, "is_eliminated": res_st == "eliminated", "updated_at": now_dt}},
                    )

        if status_str is not None:
            norm_st = normalize_round_status_display(status_str)
            updates["status"] = norm_st

        await db.matches.update_one({"_id": m_doc["_id"]}, {"$set": updates})
        if crown_champion and resolved_winner_doc:
            champion_doc = {
                "participant_key": (
                    f"team:{resolved_winner_doc['team_id']}"
                    if resolved_winner_doc.get("team_id")
                    else f"user:{resolved_winner_doc.get('user_id')}"
                ),
                "participant_id": resolved_winner_doc.get("participant_id"),
                "user_id": resolved_winner_doc.get("user_id"),
                "team_id": resolved_winner_doc.get("team_id"),
                "team_name": resolved_winner_doc.get("team_name"),
                "username": resolved_winner_doc.get("username"),
                "roster_user_ids": list(resolved_winner_doc.get("roster_user_ids") or []),
                "match_id": m_id_canon,
                "round_id": round_id,
                "crowned_at": now_dt,
            }
            await db.tournaments.update_one(
                {"_id": tourn_doc["_id"]},
                {"$set": {"champion": champion_doc, "updated_at": now_dt}},
            )
            await emit_tournament_event(
                "CHAMPION_CROWNED",
                tid,
                round_id=round_id,
                match_id=m_id_canon,
                payload={"champion": _clean_doc(champion_doc)},
            )
        updated_m = await db.matches.find_one({"_id": m_doc["_id"]}) or m_doc
        updated_parts = await db.match_participants.find({"tournament_id": tid, "match_id": m_id_canon}).to_list(length=10)
        updated_parts.sort(key=lambda p: str(p.get("slot")))

        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=round_id,
            match_id=m_id_canon,
            action="UPDATE_ELIMINATION_MATCH",
            actor_admin_id=admin_id,
            new_value=_clean_doc(updates),
            reason="Updated head-to-head match details",
        )
        await emit_tournament_event(
            "MATCH_UPDATED",
            tid,
            round_id=round_id,
            match_id=m_id_canon,
            payload={"status": updated_m.get("status"), "score_a": updated_m.get("score_a"), "score_b": updated_m.get("score_b")},
        )
        out = sanitize_match_for_public(updated_m)
        out["participants"] = [_clean_doc(p) for p in updated_parts]
        out["room_credentials"] = updated_m.get("room_credentials")
        return out


async def delete_elimination_match(
    db: AsyncIOMotorDatabase, tournament_id: str, match_id: str, *, admin_id: str
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")
        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        await db.match_participants.delete_many({"tournament_id": tid, "match_id": m_id_canon})
        await db.matches.delete_one({"_id": m_doc["_id"]})
        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=str(m_doc.get("round_id")),
            match_id=m_id_canon,
            action="DELETE_ELIMINATION_MATCH",
            actor_admin_id=admin_id,
            previous_value={"label": m_doc.get("label")},
            reason="Deleted match",
        )
        await emit_tournament_event("MATCH_DELETED", tid, round_id=str(m_doc.get("round_id")), match_id=m_id_canon, payload={})
        return {"status": "deleted", "tournament_id": tid, "match_id": m_id_canon}


async def get_participant_matches(
    db: AsyncIOMotorDatabase, tournament_id: str, user_ids: List[str]
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    clean_uids = [str(u) for u in user_ids if u]
    assigned_parts = await db.match_participants.find({
        "tournament_id": tid,
        "$or": [
            {"user_id": {"$in": clean_uids}},
            {"roster_user_ids": {"$in": clean_uids}},
        ],
    }).to_list(length=500)

    if not assigned_parts:
        return {"tournament_id": tid, "matches": []}

    match_ids = list({str(p["match_id"]) for p in assigned_parts})
    match_docs = await db.matches.find({
        "tournament_id": tid,
        "$or": [{"_id": {"$in": match_ids}}, {"match_id": {"$in": match_ids}}],
    }).sort("match_number", 1).to_list(length=500)
    part_by_match = {str(p["match_id"]): _clean_doc(p) for p in assigned_parts}

    results = []
    for m in match_docs:
        mid = str(m.get("match_id") or m["_id"])
        m_clean = sanitize_match_for_public(m)
        m_status = m.get("status")
        creds = None
        creds_visible = False
        if m_status in CREDENTIALS_VISIBLE_MATCH_STATUSES:
            raw_creds = m.get("room_credentials") or {}
            if raw_creds.get("room_id") or m.get("room_id"):
                creds_visible = True
                creds = {
                    "room_id": raw_creds.get("room_id") or m.get("room_id"),
                    "room_password": raw_creds.get("room_password") or m.get("room_password"),
                }
        m_clean["my_participant"] = part_by_match.get(mid)
        m_clean["credentials_visible"] = creds_visible
        m_clean["room_credentials"] = creds
        results.append(m_clean)

    return {"tournament_id": tid, "matches": results}


async def participant_check_in(
    db: AsyncIOMotorDatabase, tournament_id: str, match_id: str, user_ids: List[str]
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    clean_uids = [str(u) for u in user_ids if u]

    async with _get_lock(tid):
        m_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": match_id}, {"match_id": match_id}],
        })
        if not m_doc:
            raise HTTPException(status_code=404, detail="Match not found")

        m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
        participant = await db.match_participants.find_one({
            "tournament_id": tid,
            "match_id": m_id_canon,
            "$or": [
                {"user_id": {"$in": clean_uids}},
                {"roster_user_ids": {"$in": clean_uids}},
            ],
        })
        if not participant:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not assigned to this match.",
            )

        if m_doc.get("status") != MATCH_STATUS_CHECK_IN:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Match check-in is only allowed during 'Check-in' window (current: '{m_doc.get('status')}').",
            )

        now_dt = get_utc_now()
        await db.match_participants.update_one(
            {"_id": participant["_id"]},
            {"$set": {"checked_in": True, "checked_in_at": now_dt, "updated_at": now_dt}},
        )
        updated = await db.match_participants.find_one({"_id": participant["_id"]})
        await emit_tournament_event(
            "MATCH_STATUS_CHANGED",
            tid,
            stage_id=m_doc.get("stage_id"),
            round_id=m_doc.get("round_id"),
            match_id=m_id_canon,
            payload={"action": "participant_checked_in", "participant_id": participant["participant_id"]},
        )
        return {"status": "checked_in", "participant": _clean_doc(updated)}


async def transition_live_tournament_status(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    admin_id: str,
    status_str: str,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    raw_clean = str(status_str or "").strip().lower().replace(" ", "_")
    if raw_clean in {"scheduled", "registration_closed"}:
        target_eng = "scheduled"
        target_legacy = "REGISTRATION_CLOSED"
        display_status = "Scheduled"
    elif raw_clean in {"live", "ongoing", "in_progress"}:
        target_eng = "live"
        target_legacy = "LIVE"
        display_status = "Live"
    elif raw_clean in {"paused", "pause", "on_hold"}:
        target_eng = "paused"
        target_legacy = "PAUSED"
        display_status = "Paused"
    elif raw_clean in {"completed", "concluded", "finished"}:
        target_eng = "completed"
        target_legacy = "COMPLETED"
        display_status = "Completed"
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Live tournament status must be one of: Scheduled, Live, Paused, Completed.",
        )

    now_dt = get_utc_now()
    prev_stat = normalize_live_operational_status(
        tourn_doc.get("engine_status"), tourn_doc.get("status")
    )
    await db.tournaments.update_one(
        {"_id": tourn_doc["_id"]},
        {"$set": {"engine_status": target_eng, "status": target_legacy, "updated_at": now_dt}},
    )

    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    if target_eng == "live":
        rounds = await db.rounds.find({"tournament_id": tid}).sort("round_number", 1).to_list(length=200)
        active_round = next(
            (r for r in rounds if str(r.get("status") or "").strip().lower() == "live"),
            None,
        )
        if active_round is None and rounds:
            candidate_round = next(
                (r for r in rounds if str(r.get("status") or "").strip().lower() not in {"completed", "cancelled"}),
                None,
            )
            if candidate_round is not None:
                await db.rounds.update_one(
                    {"_id": candidate_round["_id"]},
                    {"$set": {"status": "Live", "updated_at": now_dt}},
                )
                canon_rid = str(candidate_round.get("round_id") or candidate_round["_id"])
                active_round = {**candidate_round, "status": "Live"}
                await emit_tournament_event(
                    "ROUND_UPDATED",
                    tid,
                    round_id=canon_rid,
                    payload={"round_id": canon_rid, "status": "Live"},
                )

        if fmt == "elimination":
            all_matches = await db.matches.find({"tournament_id": tid}).sort("match_number", 1).to_list(length=1000)
            has_live_match = any(
                not m.get("is_bye") and str(m.get("status") or "").strip().lower() == "live"
                for m in all_matches
            )
            if not has_live_match and all_matches:
                active_rid = str(active_round.get("round_id") or active_round.get("_id") or "") if active_round else ""
                candidate_match = next(
                    (
                        m
                        for m in all_matches
                        if not m.get("is_bye")
                        and (not active_rid or str(m.get("round_id") or "") == active_rid)
                        and str(m.get("status") or "").strip().lower() not in {"completed", "approved", "cancelled"}
                    ),
                    None,
                )
                if candidate_match is None:
                    candidate_match = next(
                        (
                            m
                            for m in all_matches
                            if not m.get("is_bye")
                            and str(m.get("status") or "").strip().lower() not in {"completed", "approved", "cancelled"}
                        ),
                        None,
                    )
                if candidate_match is not None:
                    await db.matches.update_one(
                        {"_id": candidate_match["_id"]},
                        {
                            "$set": {
                                "status": MATCH_STATUS_LIVE,
                                "started_at": candidate_match.get("started_at") or now_dt,
                                "updated_at": now_dt,
                            }
                        },
                    )
                    canon_mid = str(candidate_match.get("match_id") or candidate_match["_id"])
                    canon_m_rid = str(candidate_match.get("round_id") or "")
                    await emit_tournament_event(
                        "MATCH_UPDATED",
                        tid,
                        round_id=canon_m_rid or None,
                        match_id=canon_mid,
                        payload={"match_id": canon_mid, "status": MATCH_STATUS_LIVE},
                    )

    await write_audit_log(
        db,
        tournament_id=tid,
        action="UPDATE_LIVE_TOURNAMENT_STATUS",
        actor_admin_id=admin_id,
        previous_value={"status": prev_stat},
        new_value={"status": target_eng, "display_status": display_status},
        reason=f"Transitioned live tournament status to {display_status}",
    )
    await emit_tournament_event(
        "TOURNAMENT_STATUS_UPDATED",
        tid,
        payload={"status": target_eng, "display_status": display_status, "is_live": target_eng == "live"},
    )
    updated = await db.tournaments.find_one({"_id": tourn_doc["_id"]}) or tourn_doc
    cleaned = _clean_doc(updated) or {}
    cleaned["tournament_id"] = tid
    cleaned["status"] = target_eng
    cleaned["display_status"] = display_status
    cleaned["is_live"] = target_eng == "live"
    return cleaned


async def update_br_live_desk_scores(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    round_id: str,
    *,
    admin_id: str,
    standings: List[Dict[str, Any]],
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    if fmt != "battle_royale":
        raise HTTPException(
            status_code=400,
            detail="Battle Royale round scores apply to Battle Royale tournaments only.",
        )
    require_live_tournament_for_scoring(tourn_doc)
    return await update_format_round(
        db,
        tournament_id,
        round_id,
        admin_id=admin_id,
        standings=standings,
    )


async def update_elimination_live_desk_scores(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    match_id: str,
    *,
    admin_id: str,
    score_a: int,
    score_b: int,
    winner_id: Optional[str] = None,
    status_str: Optional[str] = None,
    crown_champion: bool = False,
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    if fmt != "elimination":
        raise HTTPException(
            status_code=400,
            detail="Elimination match scores apply to Elimination tournaments only.",
        )
    require_live_tournament_for_scoring(tourn_doc)
    return await update_elimination_match_details(
        db,
        tournament_id,
        match_id,
        admin_id=admin_id,
        score_a=score_a,
        score_b=score_b,
        winner_id=winner_id,
        status_str=status_str,
        crown_champion=crown_champion,
    )


async def update_tournament_scoring_rules(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    admin_id: str,
    rules_patch: Dict[str, Any],
) -> Dict[str, Any]:
    """Update pre-configured match scoring rules and website leaderboard rating presets."""
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    default_cap = int(tourn_doc.get("registration_capacity") or tourn_doc.get("max_teams") or 16)

    async with _get_lock(tid):
        fresh_doc = await db.tournaments.find_one({"_id": tourn_doc["_id"]}) or tourn_doc
        merged = dict(fresh_doc.get("format_config") or {})
        clean_patch = {k: v for k, v in (rules_patch or {}).items() if v is not None}
        if "placement_points_table" in clean_patch and "points_table" not in clean_patch:
            clean_patch["points_table"] = clean_patch["placement_points_table"]
        elif "points_table" in clean_patch and "placement_points_table" not in clean_patch:
            clean_patch["placement_points_table"] = clean_patch["points_table"]
        merged.update(clean_patch)

        validated = validate_format_config(
            fmt,
            merged,
            registration_capacity=default_cap,
            team_size=int(fresh_doc.get("team_size") or fresh_doc.get("max_team_size") or 1),
        )
        now_dt = get_utc_now()
        t_updates: Dict[str, Any] = {"format_config": validated, "updated_at": now_dt}
        if fmt == "battle_royale" and validated.get("lobby_capacity") is not None:
            t_updates["lobby_capacity"] = int(validated["lobby_capacity"])
        await db.tournaments.update_one(
            {"_id": tourn_doc["_id"]},
            {"$set": t_updates},
        )

        # Recalculate non-completed Battle Royale rounds using updated scoring weights
        if fmt == "battle_royale":
            ppk = float(validated["points_per_kill"])
            ppz = float(validated["points_per_zone"])
            pt_table = dict(validated["points_table"])
            custom_rules_val = list(validated.get("custom_scoring_rules") or [])
            rounds = await db.rounds.find({"tournament_id": tid}).to_list(length=200)
            for r in rounds:
                if str(r.get("status") or "") in {"Completed", "Cancelled"}:
                    continue
                cur_st = list(r.get("standings") or [])
                if not cur_st:
                    continue
                recalc_input = [
                    {
                        **row,
                        "auto_compute_placement": row.get("placement") is not None,
                        "auto_compute_total": True,
                    }
                    for row in cur_st
                ]
                recalc_st = _compute_sorted_br_standings(
                    recalc_input,
                    points_per_kill=ppk,
                    points_per_zone=ppz,
                    points_table=pt_table,
                    custom_rules=custom_rules_val,
                )
                await db.rounds.update_one(
                    {"_id": r["_id"]},
                    {"$set": {"standings": recalc_st, "updated_at": now_dt}},
                )

        await write_audit_log(
            db,
            tournament_id=tid,
            action="UPDATE_SCORING_RULES",
            actor_admin_id=admin_id,
            previous_value=fresh_doc.get("format_config") or {},
            new_value=validated,
            reason="Updated tournament scoring & website leaderboard rating rules",
        )
        await emit_tournament_event("RULES_UPDATED", tid, payload={"format_config": validated})
        return {"status": "updated", "tournament_id": tid, "format": fmt, "format_config": validated}


def _seed_standings_from_participants(participants: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "participant_key": p["participant_key"],
            "user_id": p["user_id"],
            "team_id": p.get("team_id"),
            "team_name": p["team_name"],
            "username": p["username"],
            "roster_user_ids": p.get("roster_user_ids") or [],
            "roster_members": [dict(m, kills=0) for m in (p.get("roster_members") or [])],
            "is_alive": True,
            "is_eliminated": False,
            "placement": None,
            "kills": 0,
            "zones_survived": 0,
            "zone_points": 0,
            "placement_points": 0,
            "bonus_points": 0,
            "total_points": 0,
            "qualified": False,
        }
        for p in participants
    ]


async def apply_br_round_bulk_action(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    round_id: str,
    *,
    admin_id: str,
    action: str,
    participant_keys: Optional[List[str]] = None,
    delta: Optional[float] = None,
    player_user_id: Optional[str] = None,
    placement: Optional[int] = None,
    rule_id: Optional[str] = None,
) -> Dict[str, Any]:
    """High-speed solo-admin bulk & player-level scoring action for Battle Royale rounds."""
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    if fmt != "battle_royale":
        raise HTTPException(status_code=400, detail="Bulk BR actions apply to Battle Royale tournaments only.")
    require_live_tournament_for_scoring(tourn_doc)

    clean_action = str(action or "").strip().lower()
    valid_actions = {
        "increment_zone",
        "increment_kill",
        "increment_custom_rule",
        "add_bonus",
        "set_eliminated",
        "set_alive",
        "set_placement",
        "player_kill",
    }
    if clean_action not in valid_actions:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported bulk action '{action}'.",
        )

    ppk, ppz, pt_table = _extract_br_scoring_params(tourn_doc)
    custom_rules = _extract_custom_scoring_rules(tourn_doc)

    async with _get_lock(tid):
        r_doc = await db.rounds.find_one({"tournament_id": tid, "$or": [{"_id": round_id}, {"round_id": round_id}]})
        if not r_doc:
            raise HTTPException(status_code=404, detail="Round not found")
        canon_rid = str(r_doc.get("round_id") or r_doc["_id"])

        raw_rows = list(r_doc.get("standings") or [])
        if not raw_rows and r_doc.get("participants"):
            raw_rows = _seed_standings_from_participants(list(r_doc.get("participants") or []))
        if not raw_rows:
            raise HTTPException(status_code=400, detail="Round has no assigned participants or standings rows.")

        rows = _compute_sorted_br_standings(
            raw_rows,
            points_per_kill=ppk,
            points_per_zone=ppz,
            points_table=pt_table,
            custom_rules=custom_rules,
        )
        rows_by_key = {str(row["participant_key"]): row for row in rows}

        target_keys: List[str] = []
        if participant_keys is not None:
            for k in participant_keys:
                sk = str(k or "").strip()
                if sk in rows_by_key and sk not in target_keys:
                    target_keys.append(sk)
            if not target_keys:
                raise HTTPException(status_code=422, detail="Select at least one valid team or player.")
        elif clean_action in {"player_kill", "set_placement"}:
            raise HTTPException(status_code=422, detail="participant_keys is required for this action.")
        else:
            target_keys = [str(row["participant_key"]) for row in rows]

        if clean_action == "increment_zone":
            step = int(delta if delta is not None else 1)
            for k in target_keys:
                row = rows_by_key[k]
                row["zones_survived"] = max(0, int(row.get("zones_survived") or 0) + step)
                row["auto_compute_total"] = True

        elif clean_action == "increment_kill":
            step = int(delta if delta is not None else 1)
            for k in target_keys:
                row = rows_by_key[k]
                row["kills"] = max(0, int(row.get("kills") or 0) + step)
                members = list(row.get("roster_members") or [])
                if len(members) == 1:
                    members[0] = {**members[0], "kills": max(0, int(members[0].get("kills") or 0) + step)}
                    row["roster_members"] = members
                row["auto_compute_total"] = True

        elif clean_action == "increment_custom_rule":
            clean_rid = str(rule_id or "").strip()
            valid_rule_ids = {str(r["id"]) for r in custom_rules}
            if not clean_rid or clean_rid not in valid_rule_ids:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="rule_id must match a configured custom scoring rule on this tournament.",
                )
            step = int(delta if delta is not None else 1)
            for k in target_keys:
                row = rows_by_key[k]
                cc = dict(row.get("custom_counts") or {})
                cc[clean_rid] = max(0, int(cc.get(clean_rid) or 0) + step)
                row["custom_counts"] = cc
                row["auto_compute_total"] = True

        elif clean_action == "add_bonus":
            if delta is None:
                raise HTTPException(status_code=422, detail="delta is required for add_bonus.")
            bonus_step = float(delta)
            for k in target_keys:
                row = rows_by_key[k]
                row["bonus_points"] = round(float(row.get("bonus_points") or 0.0) + bonus_step, 4)
                row["auto_compute_total"] = True

        elif clean_action == "set_eliminated":
            total_n = len(rows)
            for k in target_keys:
                row = rows_by_key[k]
                was_eliminated = not bool(row.get("is_alive", True))
                row["is_alive"] = False
                row["is_eliminated"] = True
                if not was_eliminated or row.get("placement") is None:
                    used = {
                        int(other["placement"])
                        for other in rows
                        if not other.get("is_alive", True) and other.get("placement") is not None
                    }
                    available = [p for p in range(1, total_n + 1) if p not in used]
                    if available:
                        row["placement"] = max(available)
                        row["auto_compute_placement"] = True
                row["auto_compute_total"] = True

            # Automatically assign #1 placement if exactly 1 surviving team remains
            alive_rows = [r for r in rows if r.get("is_alive", True)]
            if len(alive_rows) == 1:
                alive_rows[0]["placement"] = 1
                alive_rows[0]["auto_compute_placement"] = True
                alive_rows[0]["auto_compute_total"] = True

        elif clean_action == "set_alive":
            for k in target_keys:
                row = rows_by_key[k]
                row["is_alive"] = True
                row["is_eliminated"] = False
                row["placement"] = None
                row["auto_compute_placement"] = True
                row["auto_compute_total"] = True

            alive_rows = [r for r in rows if r.get("is_alive", True)]
            if len(alive_rows) > 1:
                for ar in alive_rows:
                    if ar.get("placement") == 1:
                        ar["placement"] = None
                        ar["auto_compute_placement"] = True
                        ar["auto_compute_total"] = True

        elif clean_action == "set_placement":
            if placement is not None and int(placement) < 1:
                raise HTTPException(status_code=422, detail="placement must be >= 1.")
            for k in target_keys:
                row = rows_by_key[k]
                row["placement"] = int(placement) if placement is not None else None
                row["auto_compute_placement"] = True
                row["auto_compute_total"] = True

        elif clean_action == "player_kill":
            if len(target_keys) != 1:
                raise HTTPException(status_code=422, detail="player_kill targets exactly one team/participant row.")
            clean_puid = str(player_user_id or "").strip()
            if not clean_puid:
                raise HTTPException(status_code=422, detail="player_user_id is required for player_kill.")
            step = int(delta if delta is not None else 1)
            row = rows_by_key[target_keys[0]]
            members = list(row.get("roster_members") or [])
            prev_member_sum = sum(int(m.get("kills") or 0) for m in members)
            prev_team_kills = float(row.get("kills") or 0)
            unattributed = max(0.0, prev_team_kills - prev_member_sum)

            matched_idx = next((i for i, m in enumerate(members) if str(m.get("user_id")) == clean_puid), None)
            if matched_idx is None:
                u_doc = await db.users.find_one({"$or": [{"_id": clean_puid}, {"id": clean_puid}, {"clerk_id": clean_puid}]})
                members.append({
                    "user_id": clean_puid,
                    "username": str((u_doc or {}).get("username") or (u_doc or {}).get("display_name") or clean_puid),
                    "display_name": str((u_doc or {}).get("display_name") or (u_doc or {}).get("username") or clean_puid),
                    "kills": max(0, step),
                })
            else:
                cur_m = members[matched_idx]
                members[matched_idx] = {**cur_m, "kills": max(0, int(cur_m.get("kills") or 0) + step)}

            new_member_sum = sum(int(m.get("kills") or 0) for m in members)
            row["roster_members"] = members
            row["kills"] = new_member_sum + unattributed if step >= 0 or unattributed == 0 else max(new_member_sum, prev_team_kills + step)
            row["auto_compute_total"] = True

        updated_standings = _compute_sorted_br_standings(
            rows,
            points_per_kill=ppk,
            points_per_zone=ppz,
            points_table=pt_table,
            custom_rules=custom_rules,
        )
        now_dt = get_utc_now()
        await db.rounds.update_one(
            {"_id": r_doc["_id"]},
            {"$set": {"standings": updated_standings, "updated_at": now_dt}},
        )
        updated_r = await db.rounds.find_one({"_id": r_doc["_id"]}) or r_doc
        top_fragger = _compute_round_top_fragger(updated_standings)

        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=canon_rid,
            action="BR_LIVE_BULK_ACTION",
            actor_admin_id=admin_id,
            new_value={
                "action": clean_action,
                "target_count": len(target_keys),
                "delta": delta,
                "player_user_id": player_user_id,
                "placement": placement,
            },
            reason=f"Executed BR Live Desk action '{clean_action}'",
        )
        await emit_tournament_event(
            "STANDINGS_RECALCULATED",
            tid,
            round_id=canon_rid,
            payload={"action": clean_action, "top_fragger": top_fragger},
        )
        out = _clean_doc(updated_r) or {}
        out["top_fragger"] = top_fragger
        return out


async def list_tournament_rating_awards(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    round_id: Optional[str] = None,
    match_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List already-dispatched website leaderboard rating awards for UI state & duplicate checks."""
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    query: Dict[str, Any] = {"tournament_id": tid}
    if round_id:
        query["round_id"] = str(round_id)
    if match_id:
        query["match_id"] = str(match_id)
    docs = await db.tournament_rating_awards.find(query).sort("created_at", 1).to_list(length=500)
    return {
        "tournament_id": tid,
        "awards": [_clean_doc(d) for d in docs],
    }


async def award_website_leaderboard_ratings(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    admin_user: User,
    awards: List[Dict[str, Any]],
    round_id: Optional[str] = None,
    match_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Award permanent global website leaderboard ratings from a completed match or BR round."""
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    game_slug = str(tourn_doc.get("game_id") or tourn_doc.get("game") or "ametheus").strip().lower().replace(" ", "-")

    if not round_id and not match_id:
        raise HTTPException(status_code=422, detail="Either round_id or match_id is required to award ratings.")
    if not awards:
        raise HTTPException(status_code=422, detail="Select at least one player to receive a rating award.")

    norm_awards: List[Dict[str, Any]] = []
    seen_req_players: set = set()
    for item in awards:
        raw_pid = str(item.get("player_id") or "").strip()
        delta_val = int(item.get("delta") or 0)
        if not raw_pid:
            raise HTTPException(status_code=422, detail="Each rating award requires a non-empty player_id.")
        if delta_val <= 0 or delta_val > 5000:
            raise HTTPException(status_code=422, detail="Rating delta must be between 1 and 5000.")
        if raw_pid in seen_req_players:
            raise HTTPException(status_code=422, detail=f"Duplicate player_id '{raw_pid}' in award batch.")
        seen_req_players.add(raw_pid)
        norm_awards.append({
            "raw_player_id": raw_pid,
            "delta": delta_val,
            "role_tag": str(item.get("role_tag") or "Award").strip()[:64],
            "reason": str(item.get("reason") or "").strip()[:240],
        })

    async with _get_lock(tid):
        resolved_round_id = str(round_id) if round_id else None
        resolved_match_id = str(match_id) if match_id else None

        if resolved_match_id:
            m_doc = await db.matches.find_one({
                "tournament_id": tid,
                "$or": [{"_id": resolved_match_id}, {"match_id": resolved_match_id}],
            })
            if not m_doc:
                raise HTTPException(status_code=404, detail="Match not found")
            if str(m_doc.get("status") or "") != MATCH_STATUS_COMPLETED:
                raise HTTPException(
                    status_code=400,
                    detail="Website leaderboard ratings can only be awarded after the match status is Completed.",
                )
            resolved_match_id = str(m_doc.get("match_id") or m_doc["_id"])
            resolved_round_id = resolved_round_id or str(m_doc.get("round_id") or "")
        elif resolved_round_id:
            r_doc = await db.rounds.find_one({
                "tournament_id": tid,
                "$or": [{"_id": resolved_round_id}, {"round_id": resolved_round_id}],
            })
            if not r_doc:
                raise HTTPException(status_code=404, detail="Round not found")
            if str(r_doc.get("status") or "") != "Completed":
                raise HTTPException(
                    status_code=400,
                    detail="Website leaderboard ratings can only be awarded after the round status is Completed.",
                )
            resolved_round_id = str(r_doc.get("round_id") or r_doc["_id"])

        # Resolve canonical user documents & enforce duplicate award guard before mutating balances
        resolved_targets: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for entry in norm_awards:
            pid = entry["raw_player_id"]
            u_doc = await db.users.find_one({"$or": [{"_id": pid}, {"id": pid}, {"clerk_id": pid}]})
            if not u_doc:
                raise HTTPException(status_code=404, detail=f"Player '{pid}' not found.")
            canon_uid = str(u_doc.get("_id") or u_doc.get("id") or pid)

            dup_query: Dict[str, Any] = {
                "tournament_id": tid,
                "player_id": canon_uid,
            }
            if resolved_match_id:
                dup_query["match_id"] = resolved_match_id
            else:
                dup_query["round_id"] = resolved_round_id
                dup_query["match_id"] = None

            existing_award = await db.tournament_rating_awards.find_one(dup_query)
            if existing_award:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Website leaderboard rating already awarded to "
                        f"'{u_doc.get('username') or canon_uid}' for this "
                        f"{'match' if resolved_match_id else 'round'}."
                    ),
                )
            resolved_targets.append((entry, u_doc))

        now_dt = get_utc_now()
        created_awards: List[Dict[str, Any]] = []
        for entry, u_doc in resolved_targets:
            canon_uid = str(u_doc.get("_id") or u_doc.get("id") or entry["raw_player_id"])
            submission_id = (
                f"live-award:{tid}:{resolved_round_id or 'none'}:{resolved_match_id or 'none'}:{canon_uid}"
            )
            explanation = (
                entry["reason"]
                or f"Live Tournament ({tid}) {entry['role_tag']} website leaderboard rating award (+{entry['delta']})"
            )
            rating_res = await apply_manual_rating_adjustment(
                db,
                admin_user=admin_user,
                player_id=canon_uid,
                game_id=game_slug,
                adjustment=entry["delta"],
                reason=entry["role_tag"],
                explanation=explanation,
                tournament_id=tid,
                round_id=resolved_round_id,
                match_id=resolved_match_id,
                submission_id=submission_id,
            )

            # Sync global 'all' leaderboard bucket so main Website Leaderboard updates immediately
            if game_slug != "all":
                all_bucket = await get_or_create_player_rating(db, canon_uid, "all", "all")
                prev_all = int(all_bucket.get("rating", 500))
                new_all = max(0, prev_all + entry["delta"])
                highest_all = max(int(all_bucket.get("highest_rating", 500)), new_all)
                await db.player_ratings.update_one(
                    {"_id": all_bucket["_id"]},
                    {
                        "$set": {
                            "rating": new_all,
                            "highest_rating": highest_all,
                            "updated_at": now_dt,
                        },
                    },
                )

            award_doc = {
                "award_id": generate_uuid(),
                "tournament_id": tid,
                "round_id": resolved_round_id,
                "match_id": resolved_match_id,
                "format": fmt,
                "game_id": game_slug,
                "player_id": canon_uid,
                "raw_player_id": entry["raw_player_id"],
                "username": u_doc.get("username") or u_doc.get("display_name") or canon_uid,
                "delta": entry["delta"],
                "role_tag": entry["role_tag"],
                "reason": explanation,
                "previous_rating": rating_res.get("previous_rating"),
                "new_rating": rating_res.get("new_rating"),
                "awarded_by": str(admin_user.id),
                "created_at": now_dt,
            }
            await db.tournament_rating_awards.insert_one(award_doc)
            created_awards.append(_clean_doc(award_doc) or {})

        await write_audit_log(
            db,
            tournament_id=tid,
            round_id=resolved_round_id,
            match_id=resolved_match_id,
            action="AWARD_WEBSITE_RATINGS",
            actor_admin_id=str(admin_user.id),
            new_value={"awards": [{"player_id": a["player_id"], "delta": a["delta"], "role_tag": a["role_tag"]} for a in created_awards]},
            reason=f"Awarded website leaderboard ratings to {len(created_awards)} player(s)",
        )
        await emit_tournament_event(
            "RATINGS_AWARDED",
            tid,
            round_id=resolved_round_id,
            match_id=resolved_match_id,
            payload={"awards": created_awards},
        )
        return {
            "status": "awarded",
            "tournament_id": tid,
            "round_id": resolved_round_id,
            "match_id": resolved_match_id,
            "awards": created_awards,
        }


async def finalize_live_tournament_awards(
    db: AsyncIOMotorDatabase,
    tournament_id: str,
    *,
    admin_user: User,
    final_winners: Optional[List[Dict[str, Any]]] = None,
    awards: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Finalize winner(s) and manual tournament-wide title/leaderboard rating awards on a Completed tournament."""
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    t_status = normalize_live_operational_status(
        tourn_doc.get("engine_status"), tourn_doc.get("status")
    )
    if t_status != "completed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tournament-wide finalization, awards, and prize payout require tournament status to be Completed.",
        )

    raw_winners = list(final_winners or [])
    raw_awards = list(awards or [])
    if not raw_winners and not raw_awards:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide at least one final winner or tournament-wide award.",
        )

    game_slug = str(tourn_doc.get("game_id") or tourn_doc.get("game") or "ametheus").strip().lower().replace(" ", "-")
    eligible = await load_eligible_participants(db, tourn_doc)
    eligible_by_key = {p["participant_key"]: p for p in eligible}

    norm_awards: List[Dict[str, Any]] = []
    seen_award_keys: set = set()
    for aw in raw_awards:
        pid = str(aw.get("player_id") or "").strip()
        title = str(aw.get("title") or "").strip()[:80]
        delta_val = int(aw.get("rating_delta") or 0)
        reason_txt = str(aw.get("reason") or "").strip()[:240]
        if not pid:
            raise HTTPException(status_code=422, detail="Each award requires a player_id.")
        if not title:
            raise HTTPException(status_code=422, detail="Each award requires a title.")
        if delta_val < 0 or delta_val > 5000:
            raise HTTPException(status_code=422, detail="rating_delta must be between 0 and 5000.")
        dedup_k = (pid, title.lower())
        if dedup_k in seen_award_keys:
            raise HTTPException(status_code=422, detail=f"Duplicate award '{title}' for player '{pid}'.")
        seen_award_keys.add(dedup_k)
        norm_awards.append({
            "raw_player_id": pid,
            "title": title,
            "rating_delta": delta_val,
            "reason": reason_txt,
        })

    async with _get_lock(tid):
        fresh_doc = await db.tournaments.find_one({"_id": tourn_doc["_id"]}) or tourn_doc
        existing_awards = list(fresh_doc.get("tournament_awards") or [])
        existing_pairs = {
            (str(a.get("player_id") or ""), str(a.get("title") or "").strip().lower())
            for a in existing_awards
            if isinstance(a, dict)
        }

        resolved_awards_inputs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for entry in norm_awards:
            pid = entry["raw_player_id"]
            u_doc = await db.users.find_one({"$or": [{"_id": pid}, {"id": pid}, {"clerk_id": pid}]})
            if not u_doc:
                raise HTTPException(status_code=404, detail=f"Player '{pid}' not found.")
            canon_uid = str(u_doc.get("_id") or u_doc.get("id") or pid)
            if (canon_uid, entry["title"].lower()) in existing_pairs:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Player '{u_doc.get('username') or canon_uid}' already holds '{entry['title']}' for this tournament.",
                )
            resolved_awards_inputs.append((entry, u_doc))

        now_dt = get_utc_now()
        created_awards: List[Dict[str, Any]] = []
        for entry, u_doc in resolved_awards_inputs:
            canon_uid = str(u_doc.get("_id") or u_doc.get("id") or entry["raw_player_id"])
            title_slug = re.sub(r"[^a-z0-9]+", "-", entry["title"].lower()).strip("-") or "award"
            explanation = (
                entry["reason"]
                or f"Live Tournament ({tid}) final award: {entry['title']}"
            )
            prev_rating: Optional[int] = None
            new_rating: Optional[int] = None
            if entry["rating_delta"] > 0:
                submission_id = f"tournament-final:{tid}:{canon_uid}:{title_slug}"
                rating_res = await apply_manual_rating_adjustment(
                    db,
                    admin_user=admin_user,
                    player_id=canon_uid,
                    game_id=game_slug,
                    adjustment=entry["rating_delta"],
                    reason=entry["title"],
                    explanation=explanation,
                    tournament_id=tid,
                    submission_id=submission_id,
                )
                prev_rating = rating_res.get("previous_rating")
                new_rating = rating_res.get("new_rating")
                if game_slug != "all":
                    all_bucket = await get_or_create_player_rating(db, canon_uid, "all", "all")
                    prev_all = int(all_bucket.get("rating", 500))
                    new_all = max(0, prev_all + entry["rating_delta"])
                    highest_all = max(int(all_bucket.get("highest_rating", 500)), new_all)
                    await db.player_ratings.update_one(
                        {"_id": all_bucket["_id"]},
                        {"$set": {"rating": new_all, "highest_rating": highest_all, "updated_at": now_dt}},
                    )
                await db.tournament_rating_awards.insert_one({
                    "award_id": generate_uuid(),
                    "scope": "tournament",
                    "tournament_id": tid,
                    "round_id": None,
                    "match_id": None,
                    "game_id": game_slug,
                    "player_id": canon_uid,
                    "username": u_doc.get("username") or u_doc.get("display_name") or canon_uid,
                    "delta": entry["rating_delta"],
                    "role_tag": entry["title"],
                    "reason": explanation,
                    "previous_rating": prev_rating,
                    "new_rating": new_rating,
                    "awarded_by": str(admin_user.id),
                    "created_at": now_dt,
                })

            award_item = {
                "award_id": generate_uuid(),
                "tournament_id": tid,
                "player_id": canon_uid,
                "username": u_doc.get("username") or u_doc.get("display_name") or canon_uid,
                "display_name": u_doc.get("display_name") or u_doc.get("username") or canon_uid,
                "title": entry["title"],
                "rating_delta": entry["rating_delta"],
                "reason": explanation,
                "previous_rating": prev_rating,
                "new_rating": new_rating,
                "awarded_by": str(admin_user.id),
                "created_at": now_dt,
            }
            created_awards.append(award_item)

        resolved_winners: List[Dict[str, Any]] = list(fresh_doc.get("final_winners") or [])
        champion_doc = fresh_doc.get("champion")
        if raw_winners:
            resolved_winners = []
            for idx_w, w in enumerate(raw_winners, start=1):
                pk = str(w.get("participant_key") or "").strip()
                base_p = eligible_by_key.get(pk) or {}
                uid = str(w.get("user_id") or base_p.get("user_id") or "").strip()
                if uid:
                    u_doc = await db.users.find_one({"$or": [{"_id": uid}, {"id": uid}, {"clerk_id": uid}]})
                    if u_doc:
                        uid = str(u_doc.get("_id") or u_doc.get("id") or uid)
                placement_label = str(w.get("placement") or f"#{idx_w}").strip()
                item = {
                    "placement": placement_label,
                    "participant_key": pk or (f"user:{uid}" if uid else f"rank:{idx_w}"),
                    "user_id": uid,
                    "team_id": w.get("team_id") or base_p.get("team_id"),
                    "team_name": str(w.get("team_name") or base_p.get("team_name") or base_p.get("username") or uid or f"Winner {idx_w}"),
                    "username": str(w.get("username") or base_p.get("username") or base_p.get("team_name") or uid),
                    "roster_user_ids": list(w.get("roster_user_ids") or base_p.get("roster_user_ids") or ([uid] if uid else [])),
                    "roster_members": list(w.get("roster_members") or base_p.get("roster_members") or []),
                }
                resolved_winners.append(item)
            if resolved_winners:
                top_w = resolved_winners[0]
                champion_doc = {
                    "participant_key": top_w["participant_key"],
                    "user_id": top_w["user_id"],
                    "team_id": top_w.get("team_id"),
                    "team_name": top_w["team_name"],
                    "username": top_w["username"],
                    "roster_user_ids": top_w.get("roster_user_ids") or [],
                }

        all_awards = [*existing_awards, *created_awards]
        await db.tournaments.update_one(
            {"_id": fresh_doc["_id"]},
            {
                "$set": {
                    "final_winners": resolved_winners,
                    "champion": champion_doc,
                    "tournament_awards": all_awards,
                    "updated_at": now_dt,
                }
            },
        )
        await write_audit_log(
            db,
            tournament_id=tid,
            action="FINALIZE_TOURNAMENT_AWARDS",
            actor_admin_id=str(admin_user.id),
            new_value={
                "final_winners_count": len(resolved_winners),
                "new_awards": [
                    {"player_id": a["player_id"], "title": a["title"], "rating_delta": a["rating_delta"]}
                    for a in created_awards
                ],
            },
            reason="Recorded final tournament winner(s) and tournament-wide awards",
        )
        cleaned_awards = [_clean_doc(a) for a in all_awards]
        await emit_tournament_event(
            "TOURNAMENT_FINALIZED",
            tid,
            payload={
                "final_winners": _clean_doc(resolved_winners),
                "champion": _clean_doc(champion_doc),
                "tournament_awards": cleaned_awards,
            },
        )
        return {
            "status": "finalized",
            "tournament_id": tid,
            "final_winners": _clean_doc(resolved_winners) or [],
            "champion": _clean_doc(champion_doc),
            "awards_added": [_clean_doc(a) for a in created_awards],
            "tournament_awards": cleaned_awards,
        }
