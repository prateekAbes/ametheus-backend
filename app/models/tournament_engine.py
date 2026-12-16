from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field
from app.models.base import generate_uuid, get_utc_now


TournamentFormatType = Literal["elimination", "battle_royale"]
TournamentLifecycleStatus = Literal[
    "draft",
    "registration_open",
    "registration_closed",
    "live",
    "frozen",
    "completed",
    "cancelled",
]

MATCH_STATUS_DRAFT = "Draft"
MATCH_STATUS_SCHEDULED = "Scheduled"
MATCH_STATUS_CHECK_IN = "Check-in"
MATCH_STATUS_READY = "Ready"
MATCH_STATUS_LIVE = "Live"
MATCH_STATUS_COMPLETED = "Completed"
MATCH_STATUS_RESULT_SUBMITTED = "Result Submitted"
MATCH_STATUS_PENDING_APPROVAL = "Pending Approval"
MATCH_STATUS_APPROVED = "Approved"
MATCH_STATUS_DISPUTED = "Disputed"
MATCH_STATUS_CANCELLED = "Cancelled"
MATCH_STATUS_POSTPONED = "Postponed"

ALL_MATCH_STATUSES = {
    MATCH_STATUS_DRAFT,
    MATCH_STATUS_SCHEDULED,
    MATCH_STATUS_CHECK_IN,
    MATCH_STATUS_READY,
    MATCH_STATUS_LIVE,
    MATCH_STATUS_COMPLETED,
    MATCH_STATUS_RESULT_SUBMITTED,
    MATCH_STATUS_PENDING_APPROVAL,
    MATCH_STATUS_APPROVED,
    MATCH_STATUS_DISPUTED,
    MATCH_STATUS_CANCELLED,
    MATCH_STATUS_POSTPONED,
}

CREDENTIALS_VISIBLE_MATCH_STATUSES = {
    MATCH_STATUS_CHECK_IN,
    MATCH_STATUS_READY,
    MATCH_STATUS_LIVE,
}

# Strict state machine transitions via standard status/flow endpoints
ALLOWED_MATCH_TRANSITIONS: Dict[str, set[str]] = {
    MATCH_STATUS_DRAFT: {MATCH_STATUS_SCHEDULED, MATCH_STATUS_CANCELLED},
    MATCH_STATUS_SCHEDULED: {
        MATCH_STATUS_CHECK_IN,
        MATCH_STATUS_READY,
        MATCH_STATUS_CANCELLED,
        MATCH_STATUS_POSTPONED,
    },
    MATCH_STATUS_CHECK_IN: {
        MATCH_STATUS_READY,
        MATCH_STATUS_CANCELLED,
        MATCH_STATUS_POSTPONED,
    },
    MATCH_STATUS_READY: {
        MATCH_STATUS_LIVE,
        MATCH_STATUS_CANCELLED,
        MATCH_STATUS_POSTPONED,
    },
    MATCH_STATUS_LIVE: {
        MATCH_STATUS_COMPLETED,
        MATCH_STATUS_RESULT_SUBMITTED,
        MATCH_STATUS_DISPUTED,
        MATCH_STATUS_CANCELLED,
        MATCH_STATUS_POSTPONED,
    },
    MATCH_STATUS_COMPLETED: {
        MATCH_STATUS_RESULT_SUBMITTED,
        MATCH_STATUS_PENDING_APPROVAL,
        MATCH_STATUS_DISPUTED,
        MATCH_STATUS_CANCELLED,
    },
    MATCH_STATUS_RESULT_SUBMITTED: {
        MATCH_STATUS_PENDING_APPROVAL,
        MATCH_STATUS_DISPUTED,
        MATCH_STATUS_CANCELLED,
    },
    MATCH_STATUS_PENDING_APPROVAL: {
        MATCH_STATUS_APPROVED,
        MATCH_STATUS_DISPUTED,
    },
    MATCH_STATUS_DISPUTED: {
        MATCH_STATUS_COMPLETED,
        MATCH_STATUS_RESULT_SUBMITTED,
        MATCH_STATUS_PENDING_APPROVAL,
        MATCH_STATUS_CANCELLED,
    },
    MATCH_STATUS_POSTPONED: {
        MATCH_STATUS_SCHEDULED,
        MATCH_STATUS_CHECK_IN,
        MATCH_STATUS_READY,
        MATCH_STATUS_CANCELLED,
    },
    MATCH_STATUS_APPROVED: set(),   # Locked; requires audited /override
    MATCH_STATUS_CANCELLED: set(),  # Terminal; requires audited /override
}

DEFAULT_BR_POINTS_TABLE: Dict[str, float] = {
    "1": 10.0,
    "2": 6.0,
    "3": 5.0,
    "4": 4.0,
    "5": 3.0,
    "6": 2.0,
    "7": 1.0,
    "8": 1.0,
}

DEFAULT_BR_TIEBREAKERS: List[str] = [
    "total_points",
    "wins",
    "total_placement_points",
    "total_eliminations",
    "best_placement",
]

VALID_BR_TIEBREAKERS = {
    "total_points",
    "wins",
    "total_placement_points",
    "total_eliminations",
    "best_placement",
}


class EngineStageConfig(BaseModel):
    name: str
    order_index: int = 1
    stage_type: str = "battle_royale"  # elimination | battle_royale
    rounds_count: int = 1
    matches_per_round: int = 1
    qualification_cutoff: Optional[int] = None
    lobby_capacity: Optional[int] = None
    rounds_count: int = 1
    matches_per_round: int = 1
    allocation_strategy: str = "balanced"  # random | balanced | seeded


class TournamentFormatConfig(BaseModel):
    # Elimination settings
    seeding_mode: str = "seeded"  # seeded | random
    best_of: int = 1  # 1 | 3
    third_place_match: bool = False
    # Battle Royale settings
    lobby_capacity: int = 16
    matches_per_round: int = 1
    rounds_count: int = 1
    points_table: Dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_BR_POINTS_TABLE))
    points_per_kill: float = 1.0
    points_per_zone: float = 0.0
    custom_scoring_rules: List[Dict[str, Any]] = Field(default_factory=list)
    quick_bonus_presets: List[float] = Field(default_factory=lambda: [1.0, 2.0, 4.0, 5.0, 10.0])
    winner_rating_delta: int = 10
    mvp_rating_delta: int = 5
    most_kills_rating_delta: int = 5
    tiebreakers: List[str] = Field(default_factory=lambda: list(DEFAULT_BR_TIEBREAKERS))
    allocation_strategy: str = "balanced"  # random | balanced | seeded
    stage_cutoffs: List[int] = Field(default_factory=list)
    stages: List[EngineStageConfig] = Field(default_factory=list)


StreamStatusType = Literal["not_started", "live", "paused"]


class BroadcastConfig(BaseModel):
    youtube_url: Optional[str] = None
    stream_url: Optional[str] = None
    stream_status: StreamStatusType = "not_started"
    is_live: bool = False
    featured_match_id: Optional[str] = None


class ChampionInfo(BaseModel):
    user_id: Optional[str] = None
    team_name: Optional[str] = None
    username: Optional[str] = None
    participant_id: Optional[str] = None
    team_id: Optional[str] = None
    name: Optional[str] = None
    id: Optional[str] = None


class StageDoc(BaseModel):
    stage_id: str = Field(default_factory=generate_uuid)
    tournament_id: str
    name: str
    order_index: int = 1
    stage_type: str = "elimination"  # elimination | battle_royale
    status: str = "scheduled"  # draft | scheduled | live | completed | cancelled
    qualification_cutoff: Optional[int] = None
    lobby_capacity: Optional[int] = None
    rounds_count: int = 1
    matches_per_round: int = 1
    allocation_strategy: str = "balanced"  # random | balanced | seeded
    created_at: datetime = Field(default_factory=get_utc_now)
    updated_at: datetime = Field(default_factory=get_utc_now)

    def to_mongo(self) -> Dict[str, Any]:
        d = self.model_dump()
        d["_id"] = d["stage_id"]
        d["id"] = d["stage_id"]
        return d


class RoundDoc(BaseModel):
    round_id: str = Field(default_factory=generate_uuid)
    tournament_id: str
    stage_id: str
    name: str
    round_number: int = 1
    matches_required: int = 1
    status: str = "scheduled"  # scheduled | live | completed | cancelled
    lobby_capacity: Optional[int] = None
    notes: Optional[str] = None
    participants: List[Dict[str, Any]] = Field(default_factory=list)
    standings: List[Dict[str, Any]] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=get_utc_now)
    updated_at: datetime = Field(default_factory=get_utc_now)

    def to_mongo(self) -> Dict[str, Any]:
        d = self.model_dump()
        d["_id"] = d["round_id"]
        d["id"] = d["round_id"]
        return d


class RoomCredentials(BaseModel):
    room_id: Optional[str] = None
    room_password: Optional[str] = None


class EngineMatchDoc(BaseModel):
    match_id: str = Field(default_factory=generate_uuid)
    tournament_id: str
    stage_id: str
    round_id: str
    match_number: int = 1
    label: str = "M1"
    scheduled_at: Optional[datetime] = None
    status: str = MATCH_STATUS_SCHEDULED
    map_name: Optional[str] = None
    game_mode: Optional[str] = None
    instructions: Optional[str] = None
    room_credentials: Optional[RoomCredentials] = None
    evidence_urls: List[str] = Field(default_factory=list)
    admin_notes: Optional[str] = None
    is_bye: bool = False
    is_third_place: bool = False
    best_of: int = 1
    lobby_capacity: Optional[int] = None
    next_match_id: Optional[str] = None
    next_slot: Optional[Literal["slot_a", "slot_b"]] = None
    third_place_match_id: Optional[str] = None
    third_place_slot: Optional[Literal["slot_a", "slot_b"]] = None
    winner_participant_id: Optional[str] = None
    score_a: Optional[int] = None
    score_b: Optional[int] = None
    live_score: Dict[str, Any] = Field(default_factory=dict)
    pending_result: Optional[Dict[str, Any]] = None
    approval_idempotency_key: Optional[str] = None
    approved_result_version: int = 0
    approved_at: Optional[datetime] = None
    approved_by_admin_id: Optional[str] = None
    created_at: datetime = Field(default_factory=get_utc_now)
    updated_at: datetime = Field(default_factory=get_utc_now)

    def to_mongo(self) -> Dict[str, Any]:
        d = self.model_dump()
        d["_id"] = d["match_id"]
        d["id"] = d["match_id"]
        return d


class MatchParticipantDoc(BaseModel):
    participant_id: str = Field(default_factory=generate_uuid)
    tournament_id: str
    stage_id: str
    round_id: str
    match_id: str
    slot: Any = "slot_a"  # "slot_a" | "slot_b" | int lobby slot 1..N
    user_id: str  # canonical owner/captain user_id
    roster_user_ids: List[str] = Field(default_factory=list)
    team_id: Optional[str] = None
    team_name: str
    username: str
    seed: Optional[int] = None
    checked_in: bool = False
    checked_in_at: Optional[datetime] = None
    alive_count: Optional[int] = None
    is_eliminated: bool = False
    qualification_status: Optional[str] = None  # qualified | eliminated | active | champion
    placement: Optional[int] = None
    eliminations: int = 0
    placement_points: float = 0.0
    kill_points: float = 0.0
    bonus_points: float = 0.0
    total_points: float = 0.0
    result_status: str = "pending"  # pending | submitted | approved | disputed | dq | walkover
    created_at: datetime = Field(default_factory=get_utc_now)
    updated_at: datetime = Field(default_factory=get_utc_now)

    def to_mongo(self) -> Dict[str, Any]:
        d = self.model_dump()
        d["_id"] = d["participant_id"]
        d["id"] = d["participant_id"]
        return d


class TournamentAuditLogDoc(BaseModel):
    audit_id: str = Field(default_factory=generate_uuid)
    tournament_id: str
    stage_id: Optional[str] = None
    round_id: Optional[str] = None
    match_id: Optional[str] = None
    action: str
    actor_admin_id: str
    timestamp: datetime = Field(default_factory=get_utc_now)
    previous_value: Any = None
    new_value: Any = None
    reason: Optional[str] = None

    def to_mongo(self) -> Dict[str, Any]:
        d = self.model_dump()
        d["_id"] = d["audit_id"]
        d["id"] = d["audit_id"]
        return d
