"""Atomic prize payout distribution and latest tournament winners queries.

Enforces:
- Strict lookup by canonical unique `user_id` only (`_id` / `id`, never mutable username/IGN/email).
- Deterministic payout idempotency & double-payout prevention (`payout_key` + `Idempotency-Key` + CAS).
- Tournament prize pool ceiling checks using Decimal-exact paise normalization.
- Atomic wallet balance increment and immutable `"prize_payout"` ledger entries.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from app.models.payment import Payout
from app.services.wallet_service import _parse_rupees_to_paise, credit_wallet_funds

_PAYOUT_LOCKS: dict[str, asyncio.Lock] = {}


def _iso_utc(dt_val: Any) -> str:
    if hasattr(dt_val, "isoformat"):
        if getattr(dt_val, "tzinfo", None) is None:
            return dt_val.replace(tzinfo=timezone.utc).isoformat()
        return dt_val.astimezone(timezone.utc).isoformat()
    return str(dt_val or "")


def _normalize_placement_key(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "").strip().lower())


def _format_payout_response(doc: Dict[str, Any], *, idempotent_replay: bool = False) -> Dict[str, Any]:
    amt_paise = int(doc.get("amount_paise") or 0)
    amount_inr = round(amt_paise / 100, 2)
    raw_status = str(doc.get("status") or "PENDING").upper()
    payout_status = "paid" if raw_status == "PAID" else ("pending" if raw_status == "PENDING" else raw_status.lower())
    tx_id = doc.get("transaction_id") or str(doc.get("id") or doc.get("_id"))
    payout_id = str(doc.get("id") or doc.get("_id"))
    issued_at = _iso_utc(doc.get("issued_at") or doc.get("paid_at") or doc.get("created_at"))
    recipient_uid = str(doc.get("recipient_user_id") or doc.get("user_id") or "")
    recipient_uname = str(doc.get("recipient_username") or doc.get("user_name") or "Gamer")
    t_title = doc.get("tournament_title") or doc.get("game_name") or "Tournament"

    msg = (
        f"Prize payout already processed ({tx_id})."
        if idempotent_replay
        else (
            f"Prize of ₹{amount_inr:.2f} credited to {recipient_uname} ({recipient_uid})."
            if payout_status == "paid"
            else "UPI winning payout created and waiting for disbursement."
        )
    )
    return {
        "status": "success",
        "idempotent_replay": idempotent_replay,
        "message": msg,
        "payout_id": payout_id,
        "transaction_id": tx_id,
        "type": "prize_payout",
        "tournament_id": doc.get("tournament_id"),
        "tournament_title": t_title,
        "game": doc.get("game_name") or "Game",
        "placement": doc.get("placement") or doc.get("rank_or_placement") or "",
        "recipient_user_id": recipient_uid,
        "recipient_username": recipient_uname,
        "team_name": doc.get("team_name"),
        "amount": amount_inr,
        "amount_inr": amount_inr,
        "amount_paise": amt_paise,
        "payout_status": payout_status,
        "issued_by_admin_id": doc.get("issued_by_admin_id") or doc.get("admin_id"),
        "issued_at": issued_at,
    }


async def issue_tournament_prize_payout(
    db: AsyncIOMotorDatabase,
    *,
    recipient_user_id: str,
    amount_inr: Any,
    placement: str,
    admin_id: str,
    tournament_id: Optional[str] = None,
    game_id: Optional[str] = None,
    team_name: Optional[str] = None,
    destination: str = "WALLET",
    upi_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Validates recipient by canonical `user_id`, verifies prize pool allocation & idempotency,
    atomically credits the wallet, and records an immutable `"prize_payout"` ledger entry.
    """
    clean_uid = str(recipient_user_id or "").strip()
    if not clean_uid:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Canonical recipient user_id is required.",
        )

    clean_placement = str(placement or "").strip()
    if not clean_placement:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Placement / rank is required.",
        )

    amount_paise = _parse_rupees_to_paise(amount_inr)
    if amount_paise is None or amount_paise <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Prize payout amount must be greater than zero.",
        )

    clean_dest = str(destination or "WALLET").strip().upper()
    if clean_dest not in {"WALLET", "UPI"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Destination must be WALLET or UPI.",
        )
    if clean_dest == "UPI" and (not upi_id or "@" not in upi_id.strip()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Valid UPI ID is required for UPI payouts.",
        )

    # Strict canonical `user_id` lookup ONLY (never fallback to username, IGN, or email)
    user_doc = await db.users.find_one({"$or": [{"_id": clean_uid}, {"id": clean_uid}]})
    if not user_doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Recipient user_id '{clean_uid}' not found.",
        )
    canonical_uid = str(user_doc.get("id") or user_doc.get("_id"))
    recipient_username = str(
        user_doc.get("username") or user_doc.get("display_name") or canonical_uid
    )

    clean_tid = str(tournament_id or "").strip() or None
    tourn_doc: Optional[Dict[str, Any]] = None
    if clean_tid:
        tourn_doc = await db.tournaments.find_one(
            {"$or": [{"_id": clean_tid}, {"id": clean_tid}, {"slug": clean_tid}]}
        )
        if not tourn_doc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tournament '{clean_tid}' not found.",
            )
        canonical_tid = str(tourn_doc.get("id") or tourn_doc.get("_id"))
    else:
        canonical_tid = None

    resolved_gid = str(
        game_id or (tourn_doc.get("game_id") if tourn_doc else "") or ""
    ).strip() or None
    game_doc = None
    if resolved_gid:
        game_doc = await db.games.find_one(
            {"$or": [{"_id": resolved_gid}, {"id": resolved_gid}, {"slug": resolved_gid}]}
        )

    game_name = (
        (tourn_doc.get("game_name") if tourn_doc else None)
        or (game_doc.get("name") if game_doc else None)
        or "Tournament"
    )
    tournament_title = (
        (tourn_doc.get("title") if tourn_doc else None)
        or (f"{game_name} Prize" if game_name else "Tournament Prize")
    )
    clean_team = str(team_name).strip() if team_name and str(team_name).strip() else None
    clean_idem = (
        re.sub(r"[^a-zA-Z0-9._:-]", "_", idempotency_key.strip())[:128]
        if idempotency_key and str(idempotency_key).strip()
        else None
    )

    norm_place = _normalize_placement_key(clean_placement)
    scope_part = canonical_tid if canonical_tid else f"game:{resolved_gid or 'general'}"
    payout_key = f"{scope_part}::{norm_place}::{canonical_uid}"

    # Serialize per tournament/payout scope to eliminate concurrent check-then-insert races
    lock_name = canonical_tid or payout_key
    lock = _PAYOUT_LOCKS.setdefault(lock_name, asyncio.Lock())

    async with lock:
        # 1. Exact network retry check via Idempotency-Key
        if clean_idem:
            existing_idem = await db.payouts.find_one({"idempotency_key": clean_idem})
            if existing_idem and str(existing_idem.get("status") or "").upper() in {"PAID", "PENDING"}:
                if (
                    str(existing_idem.get("recipient_user_id") or existing_idem.get("user_id") or "") == canonical_uid
                    and int(existing_idem.get("amount_paise") or 0) == amount_paise
                ):
                    return _format_payout_response(existing_idem, idempotent_replay=True)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key was already used for a different payout payload.",
                )

        # 2. Deterministic duplicate placement/winner guard
        existing_payout = await db.payouts.find_one({
            "payout_key": payout_key,
            "status": {"$in": ["PROCESSING", "PAID", "PENDING"]},
            "is_dummy": {"$ne": True},
        })
        if existing_payout:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Duplicate prize payout blocked: user '{canonical_uid}' has already been paid for '{clean_placement}'.",
            )

        # 3. Validate tournament allocated/remaining prize pool when configured on tournament
        if tourn_doc is not None and tourn_doc.get("prize_pool_inr") is not None:
            pool_paise = _parse_rupees_to_paise(tourn_doc.get("prize_pool_inr"))
            if pool_paise is None:
                pool_paise = 0
            prior_cursor = db.payouts.find({
                "tournament_id": canonical_tid,
                "status": {"$in": ["PROCESSING", "PAID", "PENDING"]},
                "is_dummy": {"$ne": True},
            })
            prior_docs = await prior_cursor.to_list(length=500)
            paid_so_far_paise = sum(int(d.get("amount_paise") or 0) for d in prior_docs)
            if paid_so_far_paise + amount_paise > pool_paise:
                remaining_inr = max(0, pool_paise - paid_so_far_paise) / 100
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Payout exceeds remaining tournament prize pool (Remaining: ₹{remaining_inr:.2f}).",
                )

        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        payout_id = str(uuid.uuid4())
        transaction_id = f"txn_{uuid.uuid4().hex[:16]}"

        # 4. Reserve payout row atomically in PROCESSING state before modifying wallet balance
        payout_model = Payout(
            id=payout_id,
            payout_type="GAME_WINNING",
            user_id=canonical_uid,
            user_name=recipient_username,
            recipient_user_id=canonical_uid,
            recipient_username=recipient_username,
            team_name=clean_team,
            amount_paise=amount_paise,
            destination=clean_dest,
            upi_id=upi_id.strip() if clean_dest == "UPI" and upi_id else None,
            tournament_id=canonical_tid,
            tournament_title=tournament_title,
            game_id=resolved_gid,
            game_name=game_name,
            placement=clean_placement,
            rank_or_placement=clean_placement,
            transaction_id=transaction_id,
            payout_key=payout_key,
            idempotency_key=clean_idem,
            status="PROCESSING",
            admin_id=admin_id,
            issued_by_admin_id=admin_id,
            issued_at=now_dt,
            created_at=now_dt,
            updated_at=now_dt,
        )
        await db.payouts.insert_one(payout_model.to_mongo())

        try:
            final_status = "PAID" if clean_dest == "WALLET" else "PENDING"
            if clean_dest == "WALLET":
                desc = f"Prize payout for {clean_placement} in {tournament_title}"
                await credit_wallet_funds(
                    db=db,
                    user_id=canonical_uid,
                    amount_paise=amount_paise,
                    txn_type="PRIZE_PAYOUT",
                    reference_id=transaction_id,
                    description=desc,
                    admin_id=admin_id,
                    ledger_id=transaction_id,
                    extra_ledger_fields={
                        "type": "prize_payout",
                        "direction": "CREDIT",
                        "payout_id": payout_id,
                        "transaction_id": transaction_id,
                        "tournament_id": canonical_tid,
                        "tournament_title": tournament_title,
                        "game": game_name,
                        "placement": clean_placement,
                        "recipient_user_id": canonical_uid,
                        "recipient_username": recipient_username,
                        "team_name": clean_team,
                        "amount": round(amount_paise / 100, 2),
                        "status": "paid",
                        "issued_by_admin_id": admin_id,
                        "issued_at": now_iso,
                    },
                )

            paid_at_val = now_dt if final_status == "PAID" else None
            updated_payout = await db.payouts.find_one_and_update(
                {"_id": payout_id, "status": "PROCESSING"},
                {
                    "$set": {
                        "status": final_status,
                        "paid_at": paid_at_val,
                        "updated_at": datetime.now(timezone.utc),
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if not updated_payout:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Concurrent payout modification detected.",
                )

            if tourn_doc is not None and final_status == "PAID":
                await db.tournaments.update_one(
                    {"_id": tourn_doc["_id"]},
                    {"$inc": {"prize_paid_paise": amount_paise}},
                )

            return _format_payout_response(updated_payout, idempotent_replay=False)
        except Exception:
            # Clean incomplete PROCESSING lock row if wallet/CAS failed before crediting
            await db.payouts.delete_one({"_id": payout_id, "status": "PROCESSING"})
            raise


async def get_latest_tournament_winners(
    db: AsyncIOMotorDatabase,
    *,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """
    Returns recent tournament winners sorted by issued_at / completion time descending.
    Reads authoritative winning records from `db.payouts` and enriches user/tournament snapshots.
    """
    safe_limit = max(1, min(int(limit or 20), 200))
    query = {
        "is_dummy": {"$ne": True},
        "is_archived": {"$ne": True},
        "payout_type": {"$in": ["GAME_WINNING", "PRIZE_PAYOUT", "prize_payout"]},
        "status": {"$nin": ["REJECTED", "PROCESSING"]},
    }
    docs = await db.payouts.find(query).to_list(length=500)

    # Sort safely across mixed datetime / ISO strings by UTC timestamp descending
    def _sort_key(d: Dict[str, Any]) -> str:
        ts = d.get("issued_at") or d.get("paid_at") or d.get("created_at")
        return _iso_utc(ts)

    docs.sort(key=_sort_key, reverse=True)
    docs = docs[:safe_limit]

    # Batch enrich missing usernames/tournament titles safely
    user_ids = list({str(d.get("recipient_user_id") or d.get("user_id") or "") for d in docs if (d.get("recipient_user_id") or d.get("user_id"))})
    tourn_ids = list({str(d.get("tournament_id") or "") for d in docs if d.get("tournament_id")})

    users_map: dict[str, str] = {}
    if user_ids:
        async for u in db.users.find({"$or": [{"_id": {"$in": user_ids}}, {"id": {"$in": user_ids}}]}, {"_id": 1, "id": 1, "username": 1, "display_name": 1}):
            uname = str(u.get("username") or u.get("display_name") or u.get("_id"))
            if u.get("_id"):
                users_map[str(u["_id"])] = uname
            if u.get("id"):
                users_map[str(u["id"])] = uname

    tourns_map: dict[str, dict] = {}
    if tourn_ids:
        async for t in db.tournaments.find({"$or": [{"_id": {"$in": tourn_ids}}, {"id": {"$in": tourn_ids}}]}, {"_id": 1, "id": 1, "title": 1, "game_name": 1}):
            if t.get("_id"):
                tourns_map[str(t["_id"])] = t
            if t.get("id"):
                tourns_map[str(t["id"])] = t

    results: List[Dict[str, Any]] = []
    for d in docs:
        uid = str(d.get("recipient_user_id") or d.get("user_id") or "")
        tid = d.get("tournament_id")
        t_meta = tourns_map.get(str(tid), {}) if tid else {}
        raw_status = str(d.get("status") or "PENDING").upper()
        payout_status = "paid" if raw_status == "PAID" else ("pending" if raw_status == "PENDING" else raw_status.lower())
        amt_paise = int(d.get("amount_paise") or 0)
        results.append({
            "payout_id": str(d.get("id") or d.get("_id")),
            "tournament_id": tid,
            "tournament_title": d.get("tournament_title") or t_meta.get("title") or d.get("game_name") or "Tournament",
            "game": d.get("game_name") or t_meta.get("game_name") or "Game",
            "placement": d.get("placement") or d.get("rank_or_placement") or "",
            "user_id": uid,
            "username": d.get("recipient_username") or users_map.get(uid) or d.get("user_name") or uid,
            "team_name": d.get("team_name"),
            "prize_amount": round(amt_paise / 100, 2),
            "payout_status": payout_status,
            "transaction_id": d.get("transaction_id") or str(d.get("id") or d.get("_id")),
            "issued_at": _sort_key(d),
        })
    return results
