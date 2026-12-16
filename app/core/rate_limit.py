"""Calibrated sliding-window HTTP rate limiter keyed by verified user_id or client IP."""

from __future__ import annotations

import math
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from fastapi import Request

from app.core.security import decode_token

RATE_LIMIT_WINDOW_SECONDS = 60.0

# Generous authenticated read threshold (exceeds 180/min with burst headroom for normal dashboard use)
RATE_LIMIT_AUTH_READ_MAX = 240
RATE_LIMIT_PUBLIC_READ_MAX = 180

# Standard mutations
RATE_LIMIT_AUTH_WRITE_MAX = 90
RATE_LIMIT_PUBLIC_WRITE_MAX = 45

# Tight sensitive mutation limits per minute
RATE_LIMIT_SENSITIVE_AUTH_SYNC_MAX = 12
RATE_LIMIT_SENSITIVE_WALLET_WITHDRAW_MAX = 10
RATE_LIMIT_SENSITIVE_PAYOUTS_MAX = 15
RATE_LIMIT_SENSITIVE_SUPPORT_CREATE_MAX = 10
RATE_LIMIT_SENSITIVE_ATTACHMENT_UPLOAD_MAX = 15

READ_METHODS = frozenset({"GET", "HEAD"})
SENSITIVE_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class RateLimitPolicy:
    category: str
    limit: int
    window_seconds: float = RATE_LIMIT_WINDOW_SECONDS


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    reset_after_seconds: int


def extract_client_ip(request: Request) -> str:
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        first_hop = forwarded_for.split(",")[0].strip()
        if first_hop:
            return first_hop
    return request.client.host if request.client else "unknown"


def resolve_rate_limit_identity(request: Request) -> Tuple[str, bool]:
    """
    Key authenticated requests by verified JWT `sub` (`user_id`), falling back to
    client IP for unauthenticated requests or invalid/forged tokens.
    """
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            payload = decode_token(token)
            if payload and payload.get("sub"):
                user_id = str(payload["sub"]).strip()
                if user_id:
                    return f"user:{user_id}", True
    return f"ip:{extract_client_ip(request)}", False


def classify_rate_limit(
    method: str,
    path: str,
    *,
    api_prefix: str = "/api/v1",
    is_authenticated: bool,
) -> RateLimitPolicy:
    upper_method = (method or "GET").upper()
    prefix = api_prefix.rstrip("/")
    norm_path = path.rstrip("/") or "/"

    if upper_method in READ_METHODS:
        if is_authenticated:
            return RateLimitPolicy(category="auth_read", limit=RATE_LIMIT_AUTH_READ_MAX)
        return RateLimitPolicy(category="public_read", limit=RATE_LIMIT_PUBLIC_READ_MAX)

    if upper_method in SENSITIVE_WRITE_METHODS:
        if norm_path == f"{prefix}/auth/sync":
            return RateLimitPolicy(
                category="sensitive_auth_sync",
                limit=RATE_LIMIT_SENSITIVE_AUTH_SYNC_MAX,
            )
        if norm_path == f"{prefix}/wallet/withdraw":
            return RateLimitPolicy(
                category="sensitive_wallet_withdraw",
                limit=RATE_LIMIT_SENSITIVE_WALLET_WITHDRAW_MAX,
            )
        if (
            norm_path.startswith(f"{prefix}/admin/payouts")
            or norm_path == f"{prefix}/admin/tournaments/payouts"
            or norm_path == "/api/admin/tournaments/payouts"
        ):
            return RateLimitPolicy(
                category="sensitive_admin_payouts",
                limit=RATE_LIMIT_SENSITIVE_PAYOUTS_MAX,
            )
        if norm_path == f"{prefix}/support/tickets":
            return RateLimitPolicy(
                category="sensitive_support_create",
                limit=RATE_LIMIT_SENSITIVE_SUPPORT_CREATE_MAX,
            )
        if norm_path in (
            f"{prefix}/support/attachments",
            f"{prefix}/support/verification-attachments",
        ):
            return RateLimitPolicy(
                category="sensitive_attachment_upload",
                limit=RATE_LIMIT_SENSITIVE_ATTACHMENT_UPLOAD_MAX,
            )

    if is_authenticated:
        return RateLimitPolicy(category="auth_write", limit=RATE_LIMIT_AUTH_WRITE_MAX)
    return RateLimitPolicy(category="public_write", limit=RATE_LIMIT_PUBLIC_WRITE_MAX)


class SlidingWindowRateLimiter:
    def __init__(self) -> None:
        self._buckets: Dict[str, List[float]] = defaultdict(list)

    def reset(self) -> None:
        self._buckets.clear()

    def check(
        self,
        bucket_key: str,
        *,
        limit: int,
        window_seconds: float = RATE_LIMIT_WINDOW_SECONDS,
        now: Optional[float] = None,
    ) -> RateLimitDecision:
        ts = time.time() if now is None else float(now)
        timestamps = [t for t in self._buckets.get(bucket_key, []) if ts - t < window_seconds]

        if len(timestamps) >= limit:
            oldest = timestamps[0] if timestamps else ts
            retry_after = max(1, math.ceil(window_seconds - (ts - oldest)))
            self._buckets[bucket_key] = timestamps
            return RateLimitDecision(
                allowed=False,
                limit=limit,
                remaining=0,
                retry_after_seconds=retry_after,
                reset_after_seconds=retry_after,
            )

        timestamps.append(ts)
        self._buckets[bucket_key] = timestamps
        oldest_after = timestamps[0]
        reset_after = max(1, math.ceil(window_seconds - (ts - oldest_after)))
        return RateLimitDecision(
            allowed=True,
            limit=limit,
            remaining=max(0, limit - len(timestamps)),
            retry_after_seconds=0,
            reset_after_seconds=reset_after,
        )


rate_limiter = SlidingWindowRateLimiter()
