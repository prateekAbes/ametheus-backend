from typing import Optional
from datetime import datetime
from pydantic import BaseModel, Field
from app.models.base import generate_uuid, get_utc_now

class User(BaseModel):
    id: str = Field(default_factory=generate_uuid)
    clerk_user_id: Optional[str] = None
    email: str
    username: str
    username_lower: Optional[str] = None
    display_name: Optional[str] = None
    avatar_url: Optional[str] = None
    avatar_source: Optional[str] = None  # "DEFAULT", "CREST", "GOOGLE", "UPLOADED"
    google_avatar_url: Optional[str] = None
    equipped_crest_id: Optional[str] = None
    role: str = "PLAYER"
    riot_id: Optional[str] = None
    steam_id: Optional[str] = None
    inr_balance_paise: int = 0
    inr_reserved_paise: int = 0
    inr_balance: str = "0"  # keep for backwards compatibility
    is_dummy: bool = False
    has_chosen_username: bool = True
    needs_username: bool = False
    preferences: Optional[dict] = None
    privacy_settings: Optional[dict] = None
    known_ips: Optional[list] = None
    last_login_ip: Optional[str] = None
    last_login_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=get_utc_now)
    updated_at: datetime = Field(default_factory=get_utc_now)

    def to_mongo(self) -> dict:
        d = self.model_dump()
        d["_id"] = d.pop("id")
        d["username_lower"] = (self.username or "").strip().lower()
        if d.get("clerk_user_id") is None:
            d.pop("clerk_user_id", None)
        return d

    @classmethod
    def from_mongo(cls, doc: Optional[dict]):
        if not doc:
            return None
        d = dict(doc)
        if "_id" in d and "id" not in d:
            d["id"] = str(d.pop("_id"))
        elif "_id" in d:
            d["id"] = str(d.get("id") or d["_id"])
        d["email"] = str(d.get("email") or "")
        d["username"] = str(d.get("username") or d.get("display_name") or "user")
        d["role"] = str(d.get("role") or "PLAYER")
        if d.get("is_dummy") is None:
            d["is_dummy"] = False
        if d.get("has_chosen_username") is None:
            d["has_chosen_username"] = True
        if d.get("needs_username") is None:
            d["needs_username"] = False
        if d.get("created_at") is None:
            d["created_at"] = get_utc_now()
        if d.get("updated_at") is None:
            d["updated_at"] = get_utc_now()
        try:
            d["inr_reserved_paise"] = int(d.get("inr_reserved_paise") or 0)
        except Exception:
            d["inr_reserved_paise"] = 0
        # Sync inr_balance string from inr_balance_paise (authoritative integer paise)
        if "inr_balance_paise" in d and d["inr_balance_paise"] is not None:
            try:
                paise = int(d.get("inr_balance_paise") or 0)
                d["inr_balance_paise"] = paise
                d["inr_balance"] = f"{paise / 100:.2f}"
            except Exception:
                d["inr_balance_paise"] = 0
                d["inr_balance"] = "0.00"
        elif "inr_balance" in d and d["inr_balance"] is not None:
            try:
                import math
                val = float(d.get("inr_balance") or 0)
                if math.isnan(val) or math.isinf(val):
                    val = 0.0
                d["inr_balance_paise"] = int(round(val * 100))
                d["inr_balance"] = f"{val:.2f}"
            except Exception:
                d["inr_balance_paise"] = 0
                d["inr_balance"] = "0.00"
        else:
            d["inr_balance_paise"] = 0
            d["inr_balance"] = "0.00"
        return cls(**d)
