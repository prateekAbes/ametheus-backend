import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Dict, Any, Optional, Tuple
from motor.motor_asyncio import AsyncIOMotorDatabase
from fastapi import HTTPException, status
from app.models.payment import WalletLedger


def _parse_paise(raw_val: Any) -> Optional[int]:
    """Safely parse a stored paise value (int, Decimal, Decimal128, float, or string) into integer paise."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, int):
        return raw_val
    if isinstance(raw_val, float):
        if math.isnan(raw_val) or math.isinf(raw_val):
            return None
        return int(round(raw_val))
    if hasattr(raw_val, "to_decimal"):
        try:
            raw_val = raw_val.to_decimal()
        except Exception:
            return None
    if isinstance(raw_val, Decimal):
        if not raw_val.is_finite():
            return None
        return int(raw_val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().replace(",", "").replace("₹", "")
        if not cleaned:
            return None
        try:
            dec = Decimal(cleaned)
            if not dec.is_finite():
                return None
            return int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except (InvalidOperation, ValueError):
            return None
    return None


def _parse_rupees_to_paise(raw_val: Any) -> Optional[int]:
    """Safely convert a rupee amount (str, float, Decimal, int) to integer paise without float drift."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if hasattr(raw_val, "to_decimal"):
        try:
            raw_val = raw_val.to_decimal()
        except Exception:
            return None
    cleaned = str(raw_val).strip().replace(",", "").replace("₹", "")
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned)
        if not dec.is_finite():
            return None
        return int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None


def _compute_wallet_paise(user: Dict[str, Any]) -> Tuple[int, int]:
    """Compute authoritative integer (available_paise, reserved_paise) from a user document."""
    avail_paise = _parse_paise(user.get("inr_balance_paise"))
    rupee_paise = _parse_rupees_to_paise(user.get("inr_balance"))

    if avail_paise is None:
        avail_paise = rupee_paise if rupee_paise is not None else 0
    elif avail_paise == 0 and rupee_paise is not None and rupee_paise > 0:
        avail_paise = rupee_paise

    reserved_paise = _parse_paise(user.get("inr_reserved_paise"))
    if reserved_paise is None:
        reserved_paise = 0

    return avail_paise, reserved_paise


async def _normalize_user_wallet_fields(
    db: AsyncIOMotorDatabase, user: Dict[str, Any]
) -> Tuple[int, int]:
    """
    Resolve integer wallet paise balances and persist integer types to MongoDB if
    stored fields are missing, null, strings, floats, or legacy out-of-sync values.
    """
    avail_paise, reserved_paise = _compute_wallet_paise(user)
    raw_avail = user.get("inr_balance_paise")
    raw_reserved = user.get("inr_reserved_paise")

    needs_avail_sync = (
        isinstance(raw_avail, bool)
        or not isinstance(raw_avail, int)
        or raw_avail != avail_paise
    )
    needs_reserved_sync = (
        isinstance(raw_reserved, bool)
        or not isinstance(raw_reserved, int)
        or raw_reserved != reserved_paise
    )

    if needs_avail_sync or needs_reserved_sync:
        await db.users.update_one(
            {"_id": user["_id"]},
            {
                "$set": {
                    "inr_balance_paise": avail_paise,
                    "inr_reserved_paise": reserved_paise,
                    "inr_balance": f"{avail_paise / 100:.2f}",
                }
            },
        )

    return avail_paise, reserved_paise


async def get_user_wallet_balances(db: AsyncIOMotorDatabase, user_id: str) -> Dict[str, Any]:
    user = await db.users.find_one({"$or": [{"_id": user_id}, {"id": user_id}]})
    if not user:
        raise HTTPException(status_code=404, detail="User account not found")

    avail_paise, reserved_paise = _compute_wallet_paise(user)

    return {
        "available_paise": avail_paise,
        "available_inr": avail_paise / 100,
        "reserved_paise": reserved_paise,
        "reserved_inr": reserved_paise / 100,
        "total_paise": avail_paise + reserved_paise,
        "total_inr": (avail_paise + reserved_paise) / 100,
    }


async def credit_wallet_funds(
    db: AsyncIOMotorDatabase,
    user_id: str,
    amount_paise: int,
    txn_type: str,
    reference_id: Optional[str],
    description: str,
    admin_id: Optional[str] = None,
    ledger_id: Optional[str] = None,
    extra_ledger_fields: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Credits funds strictly by canonical `user_id` atomically and inserts an immutable ledger entry.
    """
    amount_paise = int(amount_paise)
    if amount_paise <= 0:
        raise HTTPException(status_code=422, detail="Credit amount must be greater than zero")

    user = await db.users.find_one({"$or": [{"_id": user_id}, {"id": user_id}]})
    if not user:
        raise HTTPException(status_code=404, detail="User account not found")

    canonical_uid = str(user.get("id") or user.get("_id"))
    current_avail, _ = await _normalize_user_wallet_fields(db, user)

    updated = await db.users.find_one_and_update(
        {"_id": user["_id"]},
        {"$inc": {"inr_balance_paise": amount_paise}},
        return_document=True,
    )
    new_avail = _parse_paise(updated.get("inr_balance_paise")) if updated else None
    if new_avail is None:
        new_avail = current_avail + amount_paise

    await db.users.update_one({"_id": user["_id"]}, {"$set": {"inr_balance": f"{new_avail / 100:.2f}"}})

    ledger_kwargs: Dict[str, Any] = {
        "user_id": canonical_uid,
        "txn_type": txn_type,
        "amount_paise": amount_paise,
        "balance_before_paise": current_avail,
        "balance_after_paise": new_avail,
        "reference_id": reference_id,
        "description": description,
        "admin_id": admin_id,
    }
    if ledger_id:
        ledger_kwargs["id"] = ledger_id
    if extra_ledger_fields:
        ledger_kwargs.update(extra_ledger_fields)

    ledger = WalletLedger(**ledger_kwargs)
    await db.wallet_ledger.insert_one(ledger.to_mongo())
    return new_avail


async def debit_wallet_funds(
    db: AsyncIOMotorDatabase,
    user_id: str,
    amount_paise: int,
    txn_type: str,
    reference_id: Optional[str],
    description: str,
) -> int:
    """
    Debits funds from user's available balance atomically.
    Raises 400 if insufficient funds.
    """
    amount_paise = int(amount_paise)
    if amount_paise <= 0:
        raise HTTPException(status_code=400, detail="Debit amount must be greater than zero")

    user = await db.users.find_one({"$or": [{"_id": user_id}, {"id": user_id}]})
    if not user:
        raise HTTPException(status_code=404, detail="User account not found")

    current_avail, _ = await _normalize_user_wallet_fields(db, user)

    # Idempotency check: if transaction already processed for this reference, do not debit twice
    if reference_id:
        existing_txn = await db.wallet_ledger.find_one({
            "user_id": user_id,
            "reference_id": reference_id,
            "txn_type": txn_type,
        })
        if existing_txn:
            return current_avail

    # Atomic condition: only decrement if integer inr_balance_paise >= amount_paise
    updated = await db.users.find_one_and_update(
        {"_id": user["_id"], "inr_balance_paise": {"$gte": amount_paise}},
        {"$inc": {"inr_balance_paise": -amount_paise}},
        return_document=True,
    )
    if not updated:
        latest_user = await db.users.find_one({"_id": user["_id"]})
        latest_avail, _ = _compute_wallet_paise(latest_user or user)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Insufficient wallet balance. Required: ₹{amount_paise/100:.2f}, Available: ₹{latest_avail/100:.2f}",
        )

    new_avail = _parse_paise(updated.get("inr_balance_paise")) or 0
    await db.users.update_one({"_id": user["_id"]}, {"$set": {"inr_balance": f"{new_avail / 100:.2f}"}})

    ledger = WalletLedger(
        user_id=user_id,
        txn_type=txn_type,
        amount_paise=-amount_paise,
        balance_before_paise=current_avail,
        balance_after_paise=new_avail,
        reference_id=reference_id,
        description=description,
    )
    await db.wallet_ledger.insert_one(ledger.to_mongo())
    return new_avail


async def reserve_wallet_funds(
    db: AsyncIOMotorDatabase,
    user_id: str,
    amount_paise: int,
) -> Dict[str, Any]:
    """
    Moves funds from available to reserved balance for pending withdrawal atomically.
    """
    amount_paise = int(amount_paise)
    if amount_paise <= 0:
        raise HTTPException(status_code=400, detail="Reservation amount must be greater than zero")

    user = await db.users.find_one({"$or": [{"_id": user_id}, {"id": user_id}]})
    if not user:
        raise HTTPException(status_code=404, detail="User account not found")

    await _normalize_user_wallet_fields(db, user)

    # Atomic condition: only reserve if integer inr_balance_paise >= amount_paise
    updated = await db.users.find_one_and_update(
        {"_id": user["_id"], "inr_balance_paise": {"$gte": amount_paise}},
        {
            "$inc": {
                "inr_balance_paise": -amount_paise,
                "inr_reserved_paise": amount_paise,
            }
        },
        return_document=True,
    )
    if not updated:
        latest_user = await db.users.find_one({"_id": user["_id"]})
        latest_avail, _ = _compute_wallet_paise(latest_user or user)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Insufficient available balance to reserve ₹{amount_paise/100:.2f}. Available: ₹{latest_avail/100:.2f}",
        )

    new_avail = _parse_paise(updated.get("inr_balance_paise")) or 0
    new_reserved = _parse_paise(updated.get("inr_reserved_paise")) or 0
    await db.users.update_one({"_id": user["_id"]}, {"$set": {"inr_balance": f"{new_avail / 100:.2f}"}})

    return {
        "available_paise": new_avail,
        "reserved_paise": new_reserved,
    }


async def release_reserved_funds(
    db: AsyncIOMotorDatabase,
    user_id: str,
    amount_paise: int,
) -> None:
    """
    Returns reserved funds back to available balance upon payout/withdrawal rejection atomically.
    """
    amount_paise = int(amount_paise)
    user = await db.users.find_one({"$or": [{"_id": user_id}, {"id": user_id}]})
    if not user:
        return

    _, current_res = await _normalize_user_wallet_fields(db, user)
    deduct_res = min(current_res, amount_paise)

    updated = await db.users.find_one_and_update(
        {"_id": user["_id"]},
        {
            "$inc": {
                "inr_balance_paise": amount_paise,
                "inr_reserved_paise": -deduct_res,
            }
        },
        return_document=True,
    )
    new_avail = _parse_paise(updated.get("inr_balance_paise")) if updated else 0
    new_avail = new_avail or 0
    await db.users.update_one({"_id": user["_id"]}, {"$set": {"inr_balance": f"{new_avail / 100:.2f}"}})


async def finalize_reserved_deduction(
    db: AsyncIOMotorDatabase,
    user_id: str,
    amount_paise: int,
    reference_id: str,
    admin_id: str,
    description: str,
) -> None:
    """
    Permanently deducts reserved funds when admin completes a withdrawal payment.
    Inserts WALLET_WITHDRAWAL transaction into ledger.
    """
    amount_paise = int(amount_paise)
    user = await db.users.find_one({"$or": [{"_id": user_id}, {"id": user_id}]})
    if not user:
        return

    current_avail, current_reserved = await _normalize_user_wallet_fields(db, user)
    deduct_res = min(current_reserved, amount_paise)

    updated = await db.users.find_one_and_update(
        {"_id": user["_id"]},
        {"$inc": {"inr_reserved_paise": -deduct_res}},
        return_document=True,
    )
    new_reserved = _parse_paise(updated.get("inr_reserved_paise")) if updated else 0
    new_reserved = new_reserved or 0

    ledger = WalletLedger(
        user_id=user_id,
        txn_type="WALLET_WITHDRAWAL",
        amount_paise=-amount_paise,
        balance_before_paise=current_avail + current_reserved,
        balance_after_paise=current_avail + new_reserved,
        reference_id=reference_id,
        description=description,
        admin_id=admin_id,
    )
    await db.wallet_ledger.insert_one(ledger.to_mongo())
