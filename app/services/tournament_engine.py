import asyncio
import math
import random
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
        "open": "registration_open",
        "registration_open": "registration_open",
        "closed": "registration_closed",
        "registration_closed": "registration_closed",
        "live": "live",
        "ongoing": "live",
        "in_progress": "live",
        "frozen": "frozen",
        "completed": "completed",
        "concluded": "completed",
        "cancelled": "cancelled",
        "canceled": "cancelled",
    }
    return mapping.get(val, "draft")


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
        return {
            "seeding_mode": seeding_mode,
            "best_of": best_of,
            "third_place_match": third_place,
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
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="points_per_kill must be a valid number.",
        )
    if points_per_kill < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="points_per_kill cannot be negative.",
        )

    raw_table = cfg.get("points_table")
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

    return {
        "lobby_capacity": lobby_capacity,
        "matches_per_round": matches_per_round,
        "rounds_count": rounds_count,
        "points_table": points_table,
        "points_per_kill": points_per_kill,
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

                participants.append({
                    "team_id": canon_team_id,
                    "user_id": canonical_owner or canon_team_id,
                    "roster_user_ids": roster_ids or [canonical_owner or canon_team_id],
                    "team_name": str(t_doc.get("name") or reg.get("team_name") or f"Team {canon_team_id}"),
                    "username": str(cap_uname),
                    "seed": int(seed),
                })
            else:
                seen_keys.add(f"team:{t_str}")
                cap_id = str(reg.get("captain_id") or player_id or t_str)
                participants.append({
                    "team_id": t_str,
                    "user_id": cap_id,
                    "roster_user_ids": [cap_id],
                    "team_name": str(reg.get("team_name") or f"Team {t_str}"),
                    "username": str(reg.get("username") or reg.get("team_name") or cap_id),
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
                "team_id": None,
                "user_id": canon_uid,
                "roster_user_ids": roster_ids,
                "team_name": str(display),
                "username": str(uname),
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


async def get_public_structure(
    db: AsyncIOMotorDatabase, tournament_id: str
) -> Dict[str, Any]:
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    fmt = normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    t_status = normalize_tournament_status(tourn_doc.get("engine_status") or tourn_doc.get("status"))

    stages = await db.stages.find({"tournament_id": tid}).sort("order_index", 1).to_list(length=50)
    rounds = await db.rounds.find({"tournament_id": tid}).sort("round_number", 1).to_list(length=200)
    matches = await db.matches.find({"tournament_id": tid}).sort("match_number", 1).to_list(length=1000)
    participants = await db.match_participants.find({"tournament_id": tid}).to_list(length=5000)

    parts_by_match: Dict[str, List[Dict[str, Any]]] = {}
    for p in participants:
        mid = str(p.get("match_id"))
        parts_by_match.setdefault(mid, []).append(_clean_doc(p) or {})
    for mid in parts_by_match:
        parts_by_match[mid].sort(key=lambda x: str(x.get("slot")))

    safe_matches = []
    for m in matches:
        sanitized = sanitize_match_for_public(m)
        mid = str(sanitized.get("match_id") or sanitized.get("id"))
        sanitized["participants"] = parts_by_match.get(mid, [])
        safe_matches.append(sanitized)

    game_name = tourn_doc.get("game") or tourn_doc.get("game_name")
    if not game_name and tourn_doc.get("game_id"):
        g_doc = await db.games.find_one({"$or": [{"_id": tourn_doc["game_id"]}, {"id": tourn_doc["game_id"]}, {"slug": tourn_doc["game_id"]}]})
        if g_doc:
            game_name = g_doc.get("name")

    broadcast = _clean_doc(tourn_doc.get("broadcast")) or {
        "stream_url": tourn_doc.get("live_stream_url"),
        "is_live": t_status == "live" and bool(tourn_doc.get("live_stream_url")),
        "overlay_enabled": True,
        "featured_match_id": None,
    }

    featured_match = None
    f_mid = broadcast.get("featured_match_id")
    if f_mid:
        featured_match = next((m for m in safe_matches if (m.get("match_id") or m.get("id")) == f_mid), None)
    if not featured_match:
        featured_match = next((m for m in safe_matches if m.get("status") == MATCH_STATUS_LIVE), None)

    eligible = await load_eligible_participants(db, tourn_doc)
    return {
        "tournament": {
            "tournament_id": tid,
            "id": tid,
            "parent_tournament_id": tourn_doc.get("parent_tournament_id") or tid,
            "live_tournament_scheduled": bool(tourn_doc.get("live_tournament_scheduled", False)),
            "registered_teams_count": len(eligible),
            "slug": tourn_doc.get("slug", tid),
            "name": tourn_doc.get("name") or tourn_doc.get("title"),
            "title": tourn_doc.get("title") or tourn_doc.get("name"),
            "game": game_name or "Esports",
            "game_id": tourn_doc.get("game_id"),
            "format": fmt,
            "status": t_status,
            "registration_capacity": int(tourn_doc.get("registration_capacity") or tourn_doc.get("max_teams") or 16),
            "team_size": int(tourn_doc.get("team_size") or tourn_doc.get("max_team_size") or 1),
            "registration_deadline": _serialize_dt(tourn_doc.get("registration_deadline")),
            "entry_fee": tourn_doc.get("entry_fee") if tourn_doc.get("entry_fee") is not None else tourn_doc.get("entry_fee_inr", 0),
            "prize_pool": tourn_doc.get("prize_pool") if tourn_doc.get("prize_pool") is not None else tourn_doc.get("prize_pool_inr", 0),
            "prize_distribution": tourn_doc.get("prize_distribution") or [],
            "rules": tourn_doc.get("rules") or [],
            "schedule": tourn_doc.get("schedule") or [],
            "format_config": tourn_doc.get("format_config") or {},
            "broadcast": broadcast,
            "champion": _clean_doc(tourn_doc.get("champion")),
            "final_results": _clean_doc(tourn_doc.get("final_results")) or [],
            "featured_match": featured_match,
        },
        "stages": [_clean_doc(s) for s in stages],
        "rounds": [_clean_doc(r) for r in rounds],
        "matches": safe_matches,
    }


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
