import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

from app.api.deps import get_current_user, get_db, require_super_admin
from app.models.base import generate_uuid, get_utc_now
from app.models.tournament_engine import (
    MATCH_STATUS_LIVE,
    MATCH_STATUS_SCHEDULED,
)
from app.models.user import User
from app.services.tournament_engine import (
    _clean_doc,
    advance_round_competitors,
    apply_br_round_bulk_action,
    approve_match_result,
    award_website_leaderboard_ratings,
    create_elimination_match_in_round,
    create_format_round,
    default_br_lobby_capacity,
    delete_elimination_match,
    delete_format_round,
    emit_tournament_event,
    finalize_live_tournament_awards,
    find_tournament_doc,
    generate_tournament_structure,
    get_participant_matches,
    get_public_structure,
    get_tournament_leaderboards,
    list_tournament_rating_awards,
    live_status_display_label,
    load_eligible_participants,
    normalize_broadcast_doc,
    normalize_format_string,
    normalize_live_operational_status,
    normalize_stream_status,
    normalize_tournament_status,
    override_match_result,
    participant_check_in,
    sanitize_match_for_public,
    submit_match_result,
    to_legacy_tournament_status,
    transition_live_tournament_status,
    transition_match_status,
    update_br_live_desk_scores,
    update_elimination_live_desk_scores,
    update_elimination_match_details,
    update_format_round,
    update_live_telemetry,
    update_match_assignments,
    update_tournament_scoring_rules,
    validate_broadcast_url,
    validate_format_config,
    validate_live_competition_format,
    write_audit_log,
)

public_router = APIRouter(prefix="/tournaments")
admin_router = APIRouter(prefix="/admin")


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class CreateTournamentEnginePayload(BaseModel):
    tournament_id: Optional[str] = None
    parent_tournament_id: Optional[str] = None
    format: str = "elimination"  # strictly elimination | battle_royale
    format_config: Dict[str, Any] = Field(default_factory=dict)
    broadcast: Optional[Dict[str, Any]] = None
    description: Optional[str] = None
    # Inherited from parent Registration Closed tournament (kept optional for backward schema safety)
    name: Optional[str] = None
    title: Optional[str] = None
    slug: Optional[str] = None
    game: Optional[str] = None
    game_id: Optional[str] = None
    registration_capacity: Optional[int] = None
    max_teams: Optional[int] = None
    team_size: Optional[int] = None
    registration_deadline: Optional[datetime] = None
    starts_at: Optional[str] = None
    entry_fee: Optional[float] = None
    entry_fee_inr: Optional[float] = None
    prize_pool: Optional[float] = None
    prize_pool_inr: Optional[float] = None
    prize_distribution: List[Dict[str, Any]] = Field(default_factory=list)
    rules: List[Any] = Field(default_factory=list)
    schedule: List[Any] = Field(default_factory=list)
    status: Optional[str] = None
    banner_url: Optional[str] = None
    lobby_capacity: Optional[int] = None


class UpdateTournamentEnginePayload(BaseModel):
    name: Optional[str] = None
    title: Optional[str] = None
    game: Optional[str] = None
    game_id: Optional[str] = None
    format: Optional[str] = None
    registration_capacity: Optional[int] = None
    max_teams: Optional[int] = None
    team_size: Optional[int] = None
    registration_deadline: Optional[datetime] = None
    starts_at: Optional[str] = None
    entry_fee: Optional[float] = None
    entry_fee_inr: Optional[float] = None
    prize_pool: Optional[float] = None
    prize_pool_inr: Optional[float] = None
    prize_distribution: Optional[List[Dict[str, Any]]] = None
    rules: Optional[List[Any]] = None
    schedule: Optional[List[Any]] = None
    status: Optional[str] = None
    format_config: Optional[Dict[str, Any]] = None
    description: Optional[str] = None
    banner_url: Optional[str] = None
    lobby_capacity: Optional[int] = None


class GenerateStructurePayload(BaseModel):
    preview: bool = False
    random_seed: Optional[int] = None


class AssignmentsUpdatePayload(BaseModel):
    assignments: List[Dict[str, Any]]
    reason: Optional[str] = None


class RoomCredentialsInput(BaseModel):
    room_id: Optional[str] = None
    room_password: Optional[str] = None


class MatchStatusTransitionPayload(BaseModel):
    status: str
    room_credentials: Optional[RoomCredentialsInput] = None
    room_id: Optional[str] = None
    room_password: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    map_name: Optional[str] = None
    instructions: Optional[str] = None
    featured_match: Optional[bool] = None
    reason: Optional[str] = None


class LiveTelemetryPayload(BaseModel):
    participant_updates: Optional[List[Dict[str, Any]]] = None
    score_a: Optional[int] = None
    score_b: Optional[int] = None
    live_score: Optional[Dict[str, Any]] = None


class ApproveResultPayload(BaseModel):
    approval_idempotency_key: Optional[str] = None


class OverrideResultPayload(BaseModel):
    reason: str
    winner_participant_id: Optional[str] = None
    winner_user_id: Optional[str] = None
    score_a: Optional[int] = None
    score_b: Optional[int] = None
    resolution_type: Optional[str] = None
    results: Optional[List[Dict[str, Any]]] = None
    force_recalculate: bool = False


class BroadcastUpdatePayload(BaseModel):
    youtube_url: Optional[str] = None
    stream_url: Optional[str] = None
    stream_status: Optional[str] = None
    is_live: Optional[bool] = None
    featured_match_id: Optional[str] = None


class LiveTournamentStatusPayload(BaseModel):
    status: str


class LiveDeskRoundScoresPayload(BaseModel):
    standings: List[Dict[str, Any]]


class LiveDeskMatchScoresPayload(BaseModel):
    score_a: int
    score_b: int
    winner_id: Optional[str] = None
    status: Optional[str] = None
    crown_champion: bool = False


class UpdateScoringRulesPayload(BaseModel):
    points_per_kill: Optional[float] = None
    points_per_zone: Optional[float] = None
    points_table: Optional[Dict[str, float]] = None
    placement_points_table: Optional[Dict[str, float]] = None
    custom_scoring_rules: Optional[List[Dict[str, Any]]] = None
    lobby_capacity: Optional[int] = None
    quick_bonus_presets: Optional[List[float]] = None
    winner_rating_delta: Optional[int] = None
    mvp_rating_delta: Optional[int] = None
    most_kills_rating_delta: Optional[int] = None


class BulkBrRoundActionPayload(BaseModel):
    action: str
    participant_keys: Optional[List[str]] = None
    delta: Optional[float] = None
    player_user_id: Optional[str] = None
    placement: Optional[int] = None
    rule_id: Optional[str] = None


class RatingAwardItemPayload(BaseModel):
    player_id: str
    delta: int
    role_tag: str = "Award"
    reason: Optional[str] = None


class AwardWebsiteRatingsPayload(BaseModel):
    round_id: Optional[str] = None
    match_id: Optional[str] = None
    awards: List[RatingAwardItemPayload]


class FinalWinnerEntryPayload(BaseModel):
    placement: Optional[str] = None
    participant_key: Optional[str] = None
    user_id: Optional[str] = None
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    username: Optional[str] = None


class TournamentFinalAwardItemPayload(BaseModel):
    player_id: str
    title: str
    rating_delta: int = 0
    reason: Optional[str] = None


class FinalizeTournamentAwardsPayload(BaseModel):
    final_winners: List[FinalWinnerEntryPayload] = Field(default_factory=list)
    awards: List[TournamentFinalAwardItemPayload] = Field(default_factory=list)


class CreateRoundPayload(BaseModel):
    name: Optional[str] = None
    lobby_capacity: Optional[int] = None
    notes: Optional[str] = None
    status: str = "Scheduled"
    participant_keys: Optional[List[str]] = None
    assign_all_parent: bool = False


class UpdateRoundPayload(BaseModel):
    name: Optional[str] = None
    status: Optional[str] = None
    lobby_capacity: Optional[int] = None
    notes: Optional[str] = None
    participant_keys: Optional[List[str]] = None
    standings: Optional[List[Dict[str, Any]]] = None


class AdvanceRoundPayload(BaseModel):
    top_n: Optional[int] = None
    qualified_only: bool = True
    target_round_id: Optional[str] = None


class CreateEliminationMatchPayload(BaseModel):
    competitor_a_id: Optional[str] = None
    competitor_b_id: Optional[str] = None
    is_bye: bool = False
    label: Optional[str] = None
    status: str = "Scheduled"
    auto_pair: bool = False


class UpdateEliminationMatchPayload(BaseModel):
    status: Optional[str] = None
    score_a: Optional[int] = None
    score_b: Optional[int] = None
    winner_id: Optional[str] = None
    competitor_a_id: Optional[str] = None
    competitor_b_id: Optional[str] = None
    is_bye: Optional[bool] = None
    label: Optional[str] = None
    room_id: Optional[str] = None
    room_password: Optional[str] = None
    stream_url: Optional[str] = None
    clear_competitor_a: bool = False
    clear_competitor_b: bool = False
    crown_champion: bool = False


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _slugify(raw: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return clean or f"tournament-{generate_uuid()[:8]}"


async def _resolve_user_lookup_ids(
    db: AsyncIOMotorDatabase, current_user: User, tournament_id: str
) -> List[str]:
    uids = [str(current_user.id)]
    if getattr(current_user, "clerk_user_id", None):
        uids.append(str(current_user.clerk_user_id))
    # Also resolve teams the authenticated player belongs to
    teams = await db.teams.find({
        "$or": [
            {"captain_id": {"$in": uids}},
            {"members.user_id": {"$in": uids}},
        ]
    }).to_list(length=50)
    team_ids = [str(t.get("_id", t.get("id"))) for t in teams]
    if team_ids:
        parts = await db.match_participants.find({
            "tournament_id": tournament_id,
            "team_id": {"$in": team_ids},
        }).to_list(length=100)
        for p in parts:
            if p.get("user_id") and str(p["user_id"]) not in uids:
                uids.append(str(p["user_id"]))
    return uids


# ---------------------------------------------------------------------------
# PUBLIC ENDPOINTS
# ---------------------------------------------------------------------------


async def _build_games_name_map(db: AsyncIOMotorDatabase) -> Dict[str, str]:
    games_docs = await db.games.find({}).to_list(length=200)
    games_map: Dict[str, str] = {}
    for g in games_docs:
        gid = str(g.get("_id", g.get("id")))
        if g.get("name"):
            games_map[gid] = g["name"]
            if g.get("slug"):
                games_map[str(g["slug"])] = g["name"]
    return games_map


async def _count_confirmed_registrations_by_tournament(
    db: AsyncIOMotorDatabase, tourn_docs: List[Dict[str, Any]]
) -> Dict[str, int]:
    """Count distinct confirmed registrations from MongoDB per tournament document."""
    if not tourn_docs:
        return {}
    key_to_tid: Dict[str, str] = {}
    all_keys: List[Any] = []
    for t in tourn_docs:
        tid = str(t.get("_id", t.get("id")))
        tslug = str(t.get("slug") or "").strip()
        parent_tid = str(t.get("parent_tournament_id") or "").strip()
        for k in (tid, tslug, parent_tid):
            if k:
                key_to_tid[k] = tid
                if k not in all_keys:
                    all_keys.append(k)
                    if ObjectId.is_valid(k):
                        all_keys.append(ObjectId(k))

    regs = await db.tournament_registrations.find({
        "tournament_id": {"$in": all_keys},
        "payment_status": {"$in": ["PAID", "FREE"]},
        "status": {"$nin": ["CANCELLED", "WITHDRAWN", "REJECTED", "DELETED"]},
    }).to_list(length=5000)

    seen_per_tid: Dict[str, set] = {}
    for reg in regs:
        raw_ref = str(reg.get("tournament_id") or "")
        canon_tid = key_to_tid.get(raw_ref)
        if not canon_tid:
            continue
        team_id = reg.get("team_id")
        player_id = reg.get("player_id") or reg.get("user_id")
        reg_key = f"team:{team_id}" if team_id else f"user:{player_id or reg.get('_id')}"
        seen_per_tid.setdefault(canon_tid, set()).add(reg_key)

    return {tid: len(keys) for tid, keys in seen_per_tid.items()}


async def _serialize_live_tournament_item(
    db: AsyncIOMotorDatabase,
    t: Dict[str, Any],
    games_map: Dict[str, str],
    reg_count: int,
) -> Dict[str, Any]:
    tid = str(t.get("_id", t.get("id")))
    fmt = normalize_format_string(t.get("format") or t.get("match_structure"))
    t_status = normalize_live_operational_status(t.get("engine_status"), t.get("status"))
    game_name = t.get("game") or t.get("game_name") or games_map.get(str(t.get("game_id") or "")) or "Esports"

    # Determine currently_challenging live match or next active matchup from real MongoDB state
    bcast = normalize_broadcast_doc(
        t.get("broadcast"),
        fallback_stream_url=t.get("live_stream_url"),
        fallback_live=t_status == "live",
    )
    featured_match_doc = None
    if bcast.get("featured_match_id"):
        featured_match_doc = await db.matches.find_one({
            "tournament_id": tid,
            "$or": [{"_id": bcast["featured_match_id"]}, {"match_id": bcast["featured_match_id"]}],
        })
    if not featured_match_doc:
        featured_match_doc = await db.matches.find_one(
            {"tournament_id": tid, "status": MATCH_STATUS_LIVE},
            sort=[("match_number", 1)],
        )
    if not featured_match_doc:
        featured_match_doc = await db.matches.find_one(
            {"tournament_id": tid, "status": {"$in": ["Ready", "Check-in", MATCH_STATUS_SCHEDULED]}},
            sort=[("match_number", 1)],
        )

    currently_challenging = None
    if featured_match_doc:
        f_mid = str(featured_match_doc.get("match_id") or featured_match_doc["_id"])
        f_parts = await db.match_participants.find({"match_id": f_mid}).to_list(length=64)
        f_parts.sort(key=lambda p: str(p.get("slot")))
        if fmt == "elimination":
            p_a = f_parts[0] if len(f_parts) > 0 else None
            p_b = f_parts[1] if len(f_parts) > 1 else None
            currently_challenging = {
                "match_id": f_mid,
                "label": featured_match_doc.get("label") or f"M{featured_match_doc.get('match_number', 1)}",
                "status": featured_match_doc.get("status"),
                "summary": (
                    f"{p_a.get('team_name', 'TBD') if p_a else 'TBD'} vs "
                    f"{p_b.get('team_name', 'TBD') if p_b else 'TBD'}"
                ),
                "score_a": featured_match_doc.get("score_a"),
                "score_b": featured_match_doc.get("score_b"),
                "slot_a": p_a.get("team_name") if p_a else None,
                "slot_b": p_b.get("team_name") if p_b else None,
            }
        else:
            teams_alive = sum(1 for p in f_parts if not p.get("is_eliminated", False))
            currently_challenging = {
                "match_id": f_mid,
                "label": featured_match_doc.get("label") or f"Lobby {featured_match_doc.get('match_number', 1)}",
                "status": featured_match_doc.get("status"),
                "summary": f"{featured_match_doc.get('label', 'Lobby')} · {teams_alive}/{len(f_parts)} Teams Alive",
                "teams_alive": teams_alive,
                "total_teams": len(f_parts),
            }

    if not featured_match_doc and fmt == "battle_royale":
        br_round = await db.rounds.find_one({"tournament_id": tid, "status": "Live"}, sort=[("round_number", 1)])
        if not br_round:
            br_round = await db.rounds.find_one({"tournament_id": tid}, sort=[("round_number", 1)])
        if br_round:
            r_parts = br_round.get("standings") or br_round.get("participants") or []
            r_name = br_round.get("name") or f"Round {br_round.get('round_number', 1)}"
            r_status = br_round.get("status") or "Scheduled"
            unit_label = "Players" if (t.get("is_solo") or str(t.get("participation_mode") or "").upper() == "SOLO") else "Contenders"
            currently_challenging = {
                "round_id": str(br_round.get("round_id") or br_round.get("_id")),
                "label": r_name,
                "status": r_status,
                "summary": f"{r_name} · {len(r_parts)} {unit_label}",
                "total_teams": len(r_parts),
            }

    cap = int(t.get("registration_capacity") or t.get("max_teams") or 16)
    t_size = int(t.get("team_size") or t.get("max_team_size") or (1 if t.get("is_solo") else 1))
    part_mode = t.get("participation_mode") or ("SOLO" if t_size == 1 or t.get("is_solo") else "TEAM")
    is_solo_flag = bool(t.get("is_solo") or t_size == 1 or str(part_mode).upper() == "SOLO")

    return {
        "tournament_id": tid,
        "id": tid,
        "parent_tournament_id": t.get("parent_tournament_id") or tid,
        "live_tournament_scheduled": bool(t.get("live_tournament_scheduled", False)),
        "slug": t.get("slug", tid),
        "name": t.get("name") or t.get("title"),
        "title": t.get("title") or t.get("name"),
        "game": game_name,
        "game_id": t.get("game_id"),
        "format": fmt,
        "status": t_status,
        "display_status": live_status_display_label(t_status),
        "is_live": t_status == "live",
        "registration_capacity": cap,
        "max_teams": cap,
        "team_size": t_size,
        "is_solo": is_solo_flag,
        "participation_mode": part_mode,
        "registered_teams": reg_count,
        "confirmed_teams": reg_count,
        "registered_teams_count": reg_count,
        "registered_players_count": reg_count if is_solo_flag else 0,
        "registered_participants_count": reg_count,
        "default_lobby_capacity": default_br_lobby_capacity(t, is_solo=is_solo_flag),
        "lobby_capacity": default_br_lobby_capacity(t, is_solo=is_solo_flag),
        "starts_at": t.get("starts_at"),
        "banner_url": t.get("banner_url") or "",
        "hero_banner_url": t.get("hero_banner_url"),
        "broadcast": bcast,
        "format_config": _clean_doc(t.get("format_config")) or {},
        "champion": _clean_doc(t.get("champion")),
        "final_results": _clean_doc(t.get("final_results")) or [],
        "final_winners": _clean_doc(t.get("final_winners")) or [],
        "tournament_awards": _clean_doc(t.get("tournament_awards")) or [],
        "currently_challenging": currently_challenging,
    }


@public_router.get("/live")
async def list_live_tournaments(
    include_drafts: bool = Query(False),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    query: Dict[str, Any] = {
        "is_dummy": {"$ne": True},
        "live_tournament_scheduled": True,
    }
    if not include_drafts:
        query["status"] = {
            "$nin": [
                "DRAFT", "draft",
                "DELETED", "deleted",
                "HIDDEN", "hidden",
                "CANCELLED", "cancelled",
                "COMING_SOON", "coming_soon",
                "UPCOMING", "upcoming",
                "REGISTRATION_OPEN", "registration_open",
                "OPEN", "open",
            ]
        }

    tournaments = await db.tournaments.find(query).sort("created_at", -1).to_list(length=200)
    tournaments = [
        t for t in tournaments
        if normalize_tournament_status(t.get("status")) not in {"draft", "registration_open", "cancelled"}
    ]
    games_map = await _build_games_name_map(db)
    reg_counts = await _count_confirmed_registrations_by_tournament(db, tournaments)

    items = [
        await _serialize_live_tournament_item(
            db, t, games_map, reg_counts.get(str(t.get("_id", t.get("id"))), 0)
        )
        for t in tournaments
    ]
    return {"tournaments": items}


@public_router.get("/{tournament_id}/structure")
async def get_public_tournament_structure(
    tournament_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await get_public_structure(db, tournament_id)


@public_router.get("/{tournament_id}/leaderboards")
async def get_public_tournament_leaderboards(
    tournament_id: str,
    scope: str = Query("overall"),
    match_id: Optional[str] = Query(None),
    round_id: Optional[str] = Query(None),
    stage_id: Optional[str] = Query(None),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await get_tournament_leaderboards(
        db,
        tournament_id,
        scope=scope,
        match_id=match_id,
        round_id=round_id,
        stage_id=stage_id,
    )


@public_router.get("/{tournament_id}/matches/{match_id}")
async def get_public_match_detail(
    tournament_id: str,
    match_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    m_doc = await db.matches.find_one({
        "tournament_id": tid,
        "$or": [{"_id": match_id}, {"match_id": match_id}],
    })
    if not m_doc:
        raise HTTPException(status_code=404, detail="Match not found")

    m_id_canon = str(m_doc.get("match_id") or m_doc["_id"])
    parts = await db.match_participants.find({"match_id": m_id_canon}).to_list(length=250)
    parts.sort(key=lambda p: str(p.get("slot")))

    safe_match = sanitize_match_for_public(m_doc)
    safe_match["participants"] = [_clean_doc(p) for p in parts]
    return safe_match


# ---------------------------------------------------------------------------
# AUTHENTICATED PARTICIPANT ENDPOINTS
# ---------------------------------------------------------------------------


@public_router.get("/{tournament_id}/my-matches")
async def get_my_tournament_matches(
    tournament_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    user_ids = await _resolve_user_lookup_ids(db, current_user, tid)
    return await get_participant_matches(db, tid, user_ids)


@public_router.post("/{tournament_id}/matches/{match_id}/check-in")
async def check_in_to_match(
    tournament_id: str,
    match_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    user_ids = await _resolve_user_lookup_ids(db, current_user, tid)
    return await participant_check_in(db, tid, match_id, user_ids)


# ---------------------------------------------------------------------------
# ADMIN COMPETITION MANAGEMENT ENDPOINTS
# ---------------------------------------------------------------------------


@admin_router.get("/live-tournaments/eligible")
async def list_eligible_parent_tournaments(
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """List regular tournaments in Registration Closed status ready to be extended into Live Tournaments."""
    docs = await db.tournaments.find({
        "is_dummy": {"$ne": True},
        "live_tournament_scheduled": {"$ne": True},
        "status": {"$in": ["REGISTRATION_CLOSED", "registration_closed", "CLOSED", "closed"]},
    }).sort("created_at", -1).to_list(length=200)

    eligible_docs = [
        t for t in docs
        if normalize_tournament_status(t.get("status")) == "registration_closed"
        and not t.get("live_tournament_scheduled")
    ]
    games_map = await _build_games_name_map(db)
    reg_counts = await _count_confirmed_registrations_by_tournament(db, eligible_docs)

    out = []
    for t in eligible_docs:
        tid = str(t.get("_id", t.get("id")))
        gid = str(t.get("game_id") or "")
        game_name = t.get("game") or t.get("game_name") or games_map.get(gid) or "Esports"
        cap = int(t.get("max_teams") or t.get("registration_capacity") or 16)
        t_size = int(t.get("max_team_size") or t.get("min_team_size") or t.get("team_size") or (1 if t.get("is_solo") else 1))
        part_mode = t.get("participation_mode") or ("SOLO" if t.get("is_solo") or t_size == 1 else "TEAM")
        is_solo_flag = bool(t.get("is_solo") or t_size == 1 or str(part_mode).upper() == "SOLO")
        eligible_parts = await load_eligible_participants(db, t)
        reg_count = max(reg_counts.get(tid, 0), len(eligible_parts))
        players_count = sum(1 for p in eligible_parts if p.get("is_solo"))
        teams_count = sum(1 for p in eligible_parts if not p.get("is_solo"))
        out.append({
            "tournament_id": tid,
            "id": tid,
            "slug": t.get("slug", tid),
            "name": t.get("title") or t.get("name") or "Tournament",
            "title": t.get("title") or t.get("name") or "Tournament",
            "game": game_name,
            "game_name": game_name,
            "game_id": gid,
            "status": "registration_closed",
            "parent_status": "REGISTRATION_CLOSED",
            "registration_capacity": cap,
            "max_teams": cap,
            "team_size": t_size,
            "is_solo": is_solo_flag,
            "participation_mode": part_mode,
            "registered_teams_count": reg_count,
            "registered_teams": reg_count,
            "registered_players_count": players_count,
            "registered_team_rosters_count": teams_count,
            "registered_participants_count": len(eligible_parts),
            "default_lobby_capacity": default_br_lobby_capacity(t, is_solo=is_solo_flag),
            "participants": eligible_parts,
            "starts_at": t.get("starts_at"),
            "prize_pool": t.get("prize_pool") if t.get("prize_pool") is not None else t.get("prize_pool_inr", 0),
        })
    return {"tournaments": out}


@admin_router.get("/live-tournaments")
async def list_scheduled_admin_live_tournaments(
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """List scheduled Live Tournaments for admin operations console."""
    docs = await db.tournaments.find({
        "is_dummy": {"$ne": True},
        "live_tournament_scheduled": True,
    }).sort("live_tournament_created_at", -1).to_list(length=200)
    games_map = await _build_games_name_map(db)
    reg_counts = await _count_confirmed_registrations_by_tournament(db, docs)
    items = [
        await _serialize_live_tournament_item(
            db, t, games_map, reg_counts.get(str(t.get("_id", t.get("id"))), 0)
        )
        for t in docs
    ]
    return {"tournaments": items}


async def _extend_parent_to_live_tournament(
    payload: CreateTournamentEnginePayload,
    admin_user: User,
    db: AsyncIOMotorDatabase,
) -> Dict[str, Any]:
    parent_tid = (payload.parent_tournament_id or payload.tournament_id or "").strip()
    if not parent_tid:
        raise HTTPException(
            status_code=422,
            detail="A Registration Closed parent tournament_id is required to create a Live Tournament.",
        )

    parent_doc = await find_tournament_doc(db, parent_tid)
    if not parent_doc:
        raise HTTPException(status_code=404, detail="Parent tournament not found.")

    if parent_doc.get("live_tournament_scheduled"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A Live Tournament has already been scheduled for this parent tournament.",
        )

    parent_status = normalize_tournament_status(parent_doc.get("status"))
    if parent_status != "registration_closed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only regular tournaments with status 'Registration Closed' can become Live Tournaments.",
        )

    fmt = validate_live_competition_format(payload.format)
    tid = str(parent_doc.get("_id", parent_doc.get("id")))
    raw_name = (parent_doc.get("title") or parent_doc.get("name") or "").strip()
    if not raw_name:
        raise HTTPException(status_code=422, detail="Parent tournament lacks a valid name.")

    games_map = await _build_games_name_map(db)
    gid = str(parent_doc.get("game_id") or "").strip()
    game_name = (
        parent_doc.get("game")
        or parent_doc.get("game_name")
        or games_map.get(gid)
        or "Esports"
    )

    cap = max(2, int(parent_doc.get("max_teams") or parent_doc.get("registration_capacity") or 16))
    team_size = max(
        1,
        int(
            parent_doc.get("max_team_size")
            or parent_doc.get("min_team_size")
            or parent_doc.get("team_size")
            or (1 if parent_doc.get("is_solo") else 1)
        ),
    )
    is_solo_doc = bool(
        parent_doc.get("is_solo")
        or team_size == 1
        or str(parent_doc.get("participation_mode") or "").upper() == "SOLO"
    )
    cfg_payload = dict(payload.format_config or {})
    if payload.lobby_capacity is not None:
        cfg_payload["lobby_capacity"] = payload.lobby_capacity
    elif fmt == "battle_royale" and cfg_payload.get("lobby_capacity") is None:
        cfg_payload["lobby_capacity"] = default_br_lobby_capacity(parent_doc, is_solo=is_solo_doc)
    validated_cfg = validate_format_config(
        fmt, cfg_payload, registration_capacity=cap, team_size=team_size
    )

    existing_bcast = normalize_broadcast_doc(
        parent_doc.get("broadcast"),
        fallback_stream_url=parent_doc.get("live_stream_url"),
    )
    req_bcast = dict(payload.broadcast or {})
    raw_url = req_bcast.get("youtube_url", req_bcast.get("stream_url", existing_bcast.get("stream_url")))
    if raw_url is not None:
        raw_url = validate_broadcast_url(raw_url)
    raw_st = req_bcast.get("stream_status")
    clean_st = (
        normalize_stream_status(raw_st)
        if raw_st is not None
        else ("live" if bool(req_bcast.get("is_live", existing_bcast.get("is_live", False))) else existing_bcast.get("stream_status", "not_started"))
    )
    merged_bcast = {
        "youtube_url": raw_url,
        "stream_url": raw_url,
        "stream_status": clean_st,
        "is_live": clean_st == "live",
        "featured_match_id": req_bcast.get("featured_match_id", existing_bcast.get("featured_match_id")),
    }

    eligible_participants = await load_eligible_participants(db, parent_doc)
    now_dt = get_utc_now()
    updates: Dict[str, Any] = {
        "tournament_id": tid,
        "parent_tournament_id": tid,
        "live_tournament_scheduled": True,
        "live_tournament_created_at": now_dt,
        "name": raw_name,
        "title": raw_name,
        "game": game_name,
        "game_name": game_name,
        "format": fmt,
        "match_structure": "BATTLE_ROYALE" if fmt == "battle_royale" else "KNOCKOUT",
        "tournament_type": "Battle Royale" if fmt == "battle_royale" else "Elimination",
        "registration_capacity": cap,
        "max_teams": cap,
        "team_size": team_size,
        "is_solo": is_solo_doc,
        "participation_mode": "SOLO" if is_solo_doc else (parent_doc.get("participation_mode") or "TEAM"),
        "engine_status": "scheduled",
        "format_config": validated_cfg,
        "broadcast": merged_bcast,
        "registered_teams_count": len(eligible_participants),
        "updated_at": now_dt,
    }
    if fmt == "battle_royale" and validated_cfg.get("lobby_capacity") is not None:
        updates["lobby_capacity"] = int(validated_cfg["lobby_capacity"])
    if payload.description is not None:
        updates["description"] = payload.description

    await db.tournaments.update_one({"_id": parent_doc["_id"]}, {"$set": updates})
    await write_audit_log(
        db,
        tournament_id=tid,
        action="SCHEDULE_LIVE_TOURNAMENT",
        actor_admin_id=admin_user.id,
        previous_value={"status": parent_doc.get("status"), "live_tournament_scheduled": False},
        new_value={
            "parent_tournament_id": tid,
            "format": fmt,
            "format_config": validated_cfg,
            "registered_teams_count": len(eligible_participants),
            "live_tournament_scheduled": True,
        },
        reason="Extended Registration Closed tournament into Live Tournament",
    )
    await emit_tournament_event(
        "LIVE_TOURNAMENT_SCHEDULED",
        tid,
        payload={
            "parent_tournament_id": tid,
            "name": raw_name,
            "game": game_name,
            "format": fmt,
            "registered_teams_count": len(eligible_participants),
        },
    )

    updated_doc = await db.tournaments.find_one({"_id": parent_doc["_id"]}) or parent_doc
    cleaned = _clean_doc(updated_doc) or {}
    cleaned["tournament_id"] = tid
    cleaned["parent_tournament_id"] = tid
    cleaned["live_tournament_scheduled"] = True
    cleaned["registered_teams_count"] = len(eligible_participants)
    cleaned["registered_participants_count"] = len(eligible_participants)
    cleaned["registered_players_count"] = sum(1 for p in eligible_participants if p.get("is_solo"))
    cleaned["participants"] = eligible_participants
    cleaned["default_lobby_capacity"] = default_br_lobby_capacity(updated_doc, is_solo=is_solo_doc)
    cleaned["lobby_capacity"] = default_br_lobby_capacity(updated_doc, is_solo=is_solo_doc)
    cleaned["status"] = "scheduled"
    cleaned["display_status"] = "Scheduled"
    cleaned["is_live"] = False
    return cleaned


@admin_router.post("/tournaments", status_code=status.HTTP_201_CREATED)
async def create_unified_tournament(
    payload: CreateTournamentEnginePayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await _extend_parent_to_live_tournament(payload, admin_user, db)


@admin_router.post("/live-tournaments", status_code=status.HTTP_201_CREATED)
async def create_live_tournament_extension(
    payload: CreateTournamentEnginePayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await _extend_parent_to_live_tournament(payload, admin_user, db)


@admin_router.patch("/tournaments/{tournament_id}")
async def update_unified_tournament(
    tournament_id: str,
    payload: UpdateTournamentEnginePayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    fmt = (
        validate_live_competition_format(payload.format)
        if payload.format is not None
        else normalize_format_string(tourn_doc.get("format") or tourn_doc.get("match_structure"))
    )
    cap = int(
        payload.registration_capacity
        or payload.max_teams
        or tourn_doc.get("registration_capacity")
        or tourn_doc.get("max_teams")
        or 16
    )
    team_size = int(
        payload.team_size
        or tourn_doc.get("team_size")
        or tourn_doc.get("max_team_size")
        or 1
    )
    cfg_input = dict(payload.format_config if payload.format_config is not None else (tourn_doc.get("format_config") or {}))
    if payload.lobby_capacity is not None:
        cfg_input["lobby_capacity"] = payload.lobby_capacity
    validated_cfg = validate_format_config(
        fmt, cfg_input, registration_capacity=cap, team_size=team_size
    )

    now_dt = get_utc_now()
    updates: Dict[str, Any] = {
        "format": fmt,
        "match_structure": "BATTLE_ROYALE" if fmt == "battle_royale" else "KNOCKOUT",
        "format_config": validated_cfg,
        "registration_capacity": cap,
        "max_teams": cap,
        "team_size": team_size,
        "updated_at": now_dt,
    }
    if fmt == "battle_royale" and validated_cfg.get("lobby_capacity") is not None:
        updates["lobby_capacity"] = int(validated_cfg["lobby_capacity"])
    if payload.name is not None or payload.title is not None:
        new_name = (payload.name or payload.title or "").strip()
        if not new_name:
            raise HTTPException(status_code=422, detail="Tournament name cannot be empty.")
        updates["name"] = new_name
        updates["title"] = new_name
    if payload.game is not None or payload.game_id is not None:
        raw_g = (payload.game_id or payload.game or "").strip()
        if raw_g:
            updates["game"] = payload.game or raw_g
            updates["game_name"] = payload.game or raw_g
            updates["game_id"] = payload.game_id or raw_g
    if payload.registration_deadline is not None:
        updates["registration_deadline"] = payload.registration_deadline
    if payload.starts_at is not None:
        updates["starts_at"] = payload.starts_at
    if payload.entry_fee is not None or payload.entry_fee_inr is not None:
        fee = float(payload.entry_fee if payload.entry_fee is not None else (payload.entry_fee_inr or 0))
        updates["entry_fee"] = fee
        updates["entry_fee_inr"] = int(round(fee))
    if payload.prize_pool is not None or payload.prize_pool_inr is not None:
        pool = float(payload.prize_pool if payload.prize_pool is not None else (payload.prize_pool_inr or 0))
        updates["prize_pool"] = pool
        updates["prize_pool_inr"] = int(round(pool))
    if payload.prize_distribution is not None:
        updates["prize_distribution"] = payload.prize_distribution
    if payload.rules is not None:
        updates["rules"] = payload.rules
    if payload.schedule is not None:
        updates["schedule"] = payload.schedule
    if payload.description is not None:
        updates["description"] = payload.description
    if payload.banner_url is not None:
        updates["banner_url"] = payload.banner_url
    if payload.status is not None:
        eng_st = normalize_tournament_status(payload.status)
        updates["engine_status"] = eng_st
        updates["status"] = to_legacy_tournament_status(eng_st)

    await db.tournaments.update_one({"_id": tourn_doc["_id"]}, {"$set": updates})
    await write_audit_log(
        db,
        tournament_id=tid,
        action="UPDATE_TOURNAMENT",
        actor_admin_id=admin_user.id,
        previous_value={"status": tourn_doc.get("engine_status") or tourn_doc.get("status")},
        new_value=_clean_doc(updates),
        reason="Updated tournament settings",
    )
    updated = await db.tournaments.find_one({"_id": tourn_doc["_id"]})
    cleaned = _clean_doc(updated) or {}
    eng_stat = normalize_live_operational_status(updated.get("engine_status"), updated.get("status"))
    cleaned["status"] = eng_stat if updated.get("live_tournament_scheduled") else normalize_tournament_status(updated.get("engine_status") or updated.get("status"))
    cleaned["is_live"] = eng_stat == "live"
    is_solo_upd = bool(updated.get("is_solo") or team_size == 1 or str(updated.get("participation_mode") or "").upper() == "SOLO")
    cleaned["default_lobby_capacity"] = default_br_lobby_capacity(updated, is_solo=is_solo_upd)
    cleaned["lobby_capacity"] = default_br_lobby_capacity(updated, is_solo=is_solo_upd)
    return cleaned


@admin_router.post("/tournaments/{tournament_id}/generate-structure")
async def generate_structure_endpoint(
    tournament_id: str,
    payload: GenerateStructurePayload = Body(default_factory=GenerateStructurePayload),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await generate_tournament_structure(
        db,
        tournament_id,
        admin_id=admin_user.id,
        preview=payload.preview,
        rng_seed=payload.random_seed,
    )


@admin_router.get("/tournaments/{tournament_id}/matches")
async def admin_list_tournament_matches(
    tournament_id: str,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    matches = await db.matches.find({"tournament_id": tid}).sort("match_number", 1).to_list(length=1000)
    parts = await db.match_participants.find({"tournament_id": tid}).to_list(length=5000)
    parts_map: Dict[str, List[Dict[str, Any]]] = {}
    for p in parts:
        parts_map.setdefault(str(p.get("match_id")), []).append(_clean_doc(p) or {})
    out = []
    for m in matches:
        c = _clean_doc(m) or {}
        mid = str(c.get("match_id") or c.get("id"))
        c["participants"] = sorted(parts_map.get(mid, []), key=lambda x: str(x.get("slot")))
        out.append(c)
    return {"tournament_id": tid, "matches": out}


@admin_router.patch("/tournaments/{tournament_id}/matches/{match_id}/assignments")
async def patch_match_assignments(
    tournament_id: str,
    match_id: str,
    payload: AssignmentsUpdatePayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await update_match_assignments(
        db,
        tournament_id,
        match_id,
        assignments=payload.assignments,
        admin_id=admin_user.id,
        reason=payload.reason,
    )


@admin_router.patch("/tournaments/{tournament_id}/matches/{match_id}/status")
async def patch_match_status(
    tournament_id: str,
    match_id: str,
    payload: MatchStatusTransitionPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    room_id = (
        payload.room_credentials.room_id
        if payload.room_credentials and payload.room_credentials.room_id is not None
        else payload.room_id
    )
    room_pw = (
        payload.room_credentials.room_password
        if payload.room_credentials and payload.room_credentials.room_password is not None
        else payload.room_password
    )
    return await transition_match_status(
        db,
        tournament_id,
        match_id,
        new_status=payload.status,
        admin_id=admin_user.id,
        room_id=room_id,
        room_password=room_pw,
        scheduled_at=payload.scheduled_at,
        map_name=payload.map_name,
        instructions=payload.instructions,
        featured_match=payload.featured_match,
        reason=payload.reason,
    )


@admin_router.patch("/tournaments/{tournament_id}/matches/{match_id}/live-telemetry")
async def patch_match_live_telemetry(
    tournament_id: str,
    match_id: str,
    payload: LiveTelemetryPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await update_live_telemetry(
        db,
        tournament_id,
        match_id,
        admin_id=admin_user.id,
        participant_updates=payload.participant_updates,
        score_a=payload.score_a,
        score_b=payload.score_b,
        live_score=payload.live_score,
    )


@admin_router.post("/tournaments/{tournament_id}/matches/{match_id}/submit-result")
async def post_submit_match_result(
    tournament_id: str,
    match_id: str,
    payload: Dict[str, Any] = Body(...),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await submit_match_result(
        db,
        tournament_id,
        match_id,
        admin_id=admin_user.id,
        payload=payload,
    )


@admin_router.post("/tournaments/{tournament_id}/matches/{match_id}/approve-result")
async def post_approve_match_result(
    tournament_id: str,
    match_id: str,
    payload: ApproveResultPayload = Body(default_factory=ApproveResultPayload),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    resolved_key = payload.approval_idempotency_key or idempotency_key
    return await approve_match_result(
        db,
        tournament_id,
        match_id,
        admin_id=admin_user.id,
        approval_idempotency_key=resolved_key,
    )


@admin_router.post("/tournaments/{tournament_id}/matches/{match_id}/override")
async def post_override_match_result(
    tournament_id: str,
    match_id: str,
    payload: OverrideResultPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await override_match_result(
        db,
        tournament_id,
        match_id,
        admin_id=admin_user.id,
        reason=payload.reason,
        payload=payload.model_dump(),
    )


@admin_router.patch("/tournaments/{tournament_id}/broadcast")
@admin_router.patch("/live-tournaments/{tournament_id}/broadcast")
async def patch_tournament_broadcast(
    tournament_id: str,
    payload: BroadcastUpdatePayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))

    prev_bcast = normalize_broadcast_doc(
        tourn_doc.get("broadcast"),
        fallback_stream_url=tourn_doc.get("live_stream_url"),
    )
    new_bcast = dict(prev_bcast)

    if "youtube_url" in payload.model_fields_set or "stream_url" in payload.model_fields_set:
        raw_link = payload.youtube_url if "youtube_url" in payload.model_fields_set else payload.stream_url
        cleaned_url = validate_broadcast_url(raw_link)
        new_bcast["youtube_url"] = cleaned_url
        new_bcast["stream_url"] = cleaned_url
    if payload.stream_status is not None:
        clean_st = normalize_stream_status(payload.stream_status)
        new_bcast["stream_status"] = clean_st
        new_bcast["is_live"] = clean_st == "live"
    elif payload.is_live is not None:
        new_bcast["is_live"] = bool(payload.is_live)
        if payload.is_live:
            new_bcast["stream_status"] = "live"
        elif new_bcast.get("stream_status") == "live":
            new_bcast["stream_status"] = "paused"
    if "featured_match_id" in payload.model_fields_set:
        if payload.featured_match_id:
            m_check = await db.matches.find_one({
                "tournament_id": tid,
                "$or": [{"_id": payload.featured_match_id}, {"match_id": payload.featured_match_id}],
            })
            if not m_check:
                raise HTTPException(status_code=404, detail="Featured match_id not found in tournament")
        new_bcast["featured_match_id"] = payload.featured_match_id

    now_dt = get_utc_now()
    await db.tournaments.update_one(
        {"_id": tourn_doc["_id"]},
        {
            "$set": {
                "broadcast": new_bcast,
                "live_stream_url": new_bcast.get("stream_url"),
                "updated_at": now_dt,
            }
        },
    )
    await write_audit_log(
        db,
        tournament_id=tid,
        action="UPDATE_BROADCAST",
        actor_admin_id=admin_user.id,
        previous_value=prev_bcast,
        new_value=new_bcast,
        reason="Updated tournament broadcast settings",
    )
    await emit_tournament_event(
        "BROADCAST_UPDATED",
        tid,
        match_id=new_bcast.get("featured_match_id"),
        payload=new_bcast,
    )
    return {"status": "success", "tournament_id": tid, "broadcast": new_bcast}


@admin_router.patch("/live-tournaments/{tournament_id}/status")
async def admin_transition_live_tournament_status(
    tournament_id: str,
    payload: LiveTournamentStatusPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await transition_live_tournament_status(
        db,
        tournament_id,
        admin_id=admin_user.id,
        status_str=payload.status,
    )


@admin_router.patch("/live-tournaments/{tournament_id}/rounds/{round_id}/scores")
async def admin_update_br_live_desk_scores(
    tournament_id: str,
    round_id: str,
    payload: LiveDeskRoundScoresPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await update_br_live_desk_scores(
        db,
        tournament_id,
        round_id,
        admin_id=admin_user.id,
        standings=payload.standings,
    )


@admin_router.patch("/live-tournaments/{tournament_id}/matches/{match_id}/scores")
async def admin_update_elimination_live_desk_scores(
    tournament_id: str,
    match_id: str,
    payload: LiveDeskMatchScoresPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await update_elimination_live_desk_scores(
        db,
        tournament_id,
        match_id,
        admin_id=admin_user.id,
        score_a=payload.score_a,
        score_b=payload.score_b,
        winner_id=payload.winner_id,
        status_str=payload.status,
        crown_champion=payload.crown_champion,
    )


@admin_router.get("/tournaments/{tournament_id}/audit-logs")
async def get_tournament_engine_audit_logs(
    tournament_id: str,
    limit: int = Query(100, ge=1, le=500),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    logs = await db.tournament_audit_logs.find({"tournament_id": tid}).sort("timestamp", -1).to_list(length=limit)
    return {"tournament_id": tid, "audit_logs": [_clean_doc(l) for l in logs]}


@admin_router.get("/live-tournaments/{tournament_id}/participants")
async def admin_list_inherited_participants(
    tournament_id: str,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Return inherited registered participants (Teams for Duo/Squad, Players for Solo)."""
    tourn_doc = await find_tournament_doc(db, tournament_id)
    if not tourn_doc:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tid = str(tourn_doc.get("_id", tourn_doc.get("id")))
    participants = await load_eligible_participants(db, tourn_doc)
    t_size = int(tourn_doc.get("team_size") or tourn_doc.get("max_team_size") or 1)
    is_solo_flag = bool(
        tourn_doc.get("is_solo")
        or t_size == 1
        or str(tourn_doc.get("participation_mode") or "").upper() == "SOLO"
    )
    struct = await get_public_structure(db, tid)
    return {
        "tournament_id": tid,
        "is_solo": is_solo_flag,
        "participation_mode": "SOLO" if is_solo_flag else (tourn_doc.get("participation_mode") or "TEAM"),
        "default_lobby_capacity": default_br_lobby_capacity(tourn_doc, is_solo=is_solo_flag),
        "total_participants": len(participants),
        "participants": participants,
        "previous_round_winners": struct.get("previous_round_winners") or [],
    }


@admin_router.post("/live-tournaments/{tournament_id}/rounds", status_code=status.HTTP_201_CREATED)
async def admin_create_format_round(
    tournament_id: str,
    payload: CreateRoundPayload = Body(default_factory=CreateRoundPayload),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await create_format_round(
        db,
        tournament_id,
        admin_id=admin_user.id,
        name=payload.name,
        lobby_capacity=payload.lobby_capacity,
        notes=payload.notes,
        status_str=payload.status,
        participant_keys=payload.participant_keys,
        assign_all_parent=payload.assign_all_parent,
    )


@admin_router.patch("/live-tournaments/{tournament_id}/rounds/{round_id}")
async def admin_update_format_round(
    tournament_id: str,
    round_id: str,
    payload: UpdateRoundPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await update_format_round(
        db,
        tournament_id,
        round_id,
        admin_id=admin_user.id,
        name=payload.name,
        status_str=payload.status,
        lobby_capacity=payload.lobby_capacity,
        notes=payload.notes,
        participant_keys=payload.participant_keys,
        standings=payload.standings,
    )


@admin_router.delete("/live-tournaments/{tournament_id}/rounds/{round_id}")
async def admin_delete_format_round(
    tournament_id: str,
    round_id: str,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await delete_format_round(db, tournament_id, round_id, admin_id=admin_user.id)


@admin_router.post("/live-tournaments/{tournament_id}/rounds/{round_id}/advance")
async def admin_advance_round_competitors(
    tournament_id: str,
    round_id: str,
    payload: AdvanceRoundPayload = Body(default_factory=AdvanceRoundPayload),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await advance_round_competitors(
        db,
        tournament_id,
        round_id,
        admin_id=admin_user.id,
        top_n=payload.top_n,
        qualified_only=payload.qualified_only,
        target_round_id=payload.target_round_id,
    )


@admin_router.post("/live-tournaments/{tournament_id}/rounds/{round_id}/matches", status_code=status.HTTP_201_CREATED)
async def admin_create_elimination_match(
    tournament_id: str,
    round_id: str,
    payload: CreateEliminationMatchPayload = Body(default_factory=CreateEliminationMatchPayload),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await create_elimination_match_in_round(
        db,
        tournament_id,
        round_id,
        admin_id=admin_user.id,
        competitor_a_id=payload.competitor_a_id,
        competitor_b_id=payload.competitor_b_id,
        is_bye=payload.is_bye,
        label=payload.label,
        status_str=payload.status,
        auto_pair=payload.auto_pair,
    )


@admin_router.patch("/live-tournaments/{tournament_id}/matches/{match_id}")
async def admin_update_elimination_match(
    tournament_id: str,
    match_id: str,
    payload: UpdateEliminationMatchPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await update_elimination_match_details(
        db,
        tournament_id,
        match_id,
        admin_id=admin_user.id,
        status_str=payload.status,
        score_a=payload.score_a,
        score_b=payload.score_b,
        winner_id=payload.winner_id,
        competitor_a_id=payload.competitor_a_id,
        competitor_b_id=payload.competitor_b_id,
        is_bye=payload.is_bye,
        label=payload.label,
        room_id=payload.room_id,
        room_password=payload.room_password,
        stream_url=payload.stream_url,
        clear_competitor_a=payload.clear_competitor_a,
        clear_competitor_b=payload.clear_competitor_b,
        crown_champion=payload.crown_champion,
    )


@admin_router.delete("/live-tournaments/{tournament_id}/matches/{match_id}")
async def admin_delete_elimination_match(
    tournament_id: str,
    match_id: str,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await delete_elimination_match(db, tournament_id, match_id, admin_id=admin_user.id)


@admin_router.patch("/live-tournaments/{tournament_id}/rules")
async def admin_update_scoring_rules(
    tournament_id: str,
    payload: UpdateScoringRulesPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await update_tournament_scoring_rules(
        db,
        tournament_id,
        admin_id=admin_user.id,
        rules_patch=payload.model_dump(exclude_none=True),
    )


@admin_router.post("/live-tournaments/{tournament_id}/rounds/{round_id}/bulk-action")
async def admin_br_round_bulk_action(
    tournament_id: str,
    round_id: str,
    payload: BulkBrRoundActionPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await apply_br_round_bulk_action(
        db,
        tournament_id,
        round_id,
        admin_id=admin_user.id,
        action=payload.action,
        participant_keys=payload.participant_keys,
        delta=payload.delta,
        player_user_id=payload.player_user_id,
        placement=payload.placement,
        rule_id=payload.rule_id,
    )


@admin_router.get("/live-tournaments/{tournament_id}/rating-awards")
async def admin_list_rating_awards(
    tournament_id: str,
    round_id: Optional[str] = Query(default=None),
    match_id: Optional[str] = Query(default=None),
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await list_tournament_rating_awards(
        db,
        tournament_id,
        round_id=round_id,
        match_id=match_id,
    )


@admin_router.post("/live-tournaments/{tournament_id}/rating-awards")
async def admin_award_website_ratings(
    tournament_id: str,
    payload: AwardWebsiteRatingsPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await award_website_leaderboard_ratings(
        db,
        tournament_id,
        admin_user=admin_user,
        round_id=payload.round_id,
        match_id=payload.match_id,
        awards=[a.model_dump() for a in payload.awards],
    )


@admin_router.post("/live-tournaments/{tournament_id}/finalize-awards")
async def admin_finalize_tournament_awards(
    tournament_id: str,
    payload: FinalizeTournamentAwardsPayload,
    admin_user: User = Depends(require_super_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    return await finalize_live_tournament_awards(
        db,
        tournament_id,
        admin_user=admin_user,
        final_winners=[w.model_dump(exclude_none=True) for w in payload.final_winners],
        awards=[a.model_dump() for a in payload.awards],
    )
