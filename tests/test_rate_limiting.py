import pytest
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

from app.core.database import get_db
from app.core.rate_limit import (
    RATE_LIMIT_AUTH_READ_MAX,
    RATE_LIMIT_PUBLIC_READ_MAX,
    RATE_LIMIT_SENSITIVE_ATTACHMENT_UPLOAD_MAX,
    RATE_LIMIT_SENSITIVE_AUTH_SYNC_MAX,
    RATE_LIMIT_SENSITIVE_PAYOUTS_MAX,
    RATE_LIMIT_SENSITIVE_SUPPORT_CREATE_MAX,
    RATE_LIMIT_SENSITIVE_WALLET_WITHDRAW_MAX,
    classify_rate_limit,
    rate_limiter,
)
from app.core.security import create_access_token
from app.main import app


@pytest.fixture
def rate_limit_db():
    client = AsyncMongoMockClient()
    return client["rate_limit_test_db"]


def _override_db(db):
    async def _get_mock_db():
        return db

    app.dependency_overrides[get_db] = _get_mock_db


@pytest.mark.asyncio
async def test_authenticated_reads_keyed_by_verified_user_id_and_not_shared_nat_ip(rate_limit_db):
    _override_db(rate_limit_db)
    token_a = create_access_token({"sub": "user_nat_alpha"})
    token_b = create_access_token({"sub": "user_nat_beta"})

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Exhaust User A's authenticated read bucket behind a shared NAT IP
            for idx in range(RATE_LIMIT_AUTH_READ_MAX):
                res = await ac.get(
                    "/api/v1/games",
                    headers={
                        "Authorization": f"Bearer {token_a}",
                        "X-Forwarded-For": "203.0.113.99",
                        "Origin": "https://www.ametheus.games",
                    },
                )
                assert res.status_code != 429, f"Unexpected 429 at request {idx + 1}"

            # User A's next read triggers 429 with Retry-After and CORS headers
            blocked = await ac.get(
                "/api/v1/games",
                headers={
                    "Authorization": f"Bearer {token_a}",
                    "X-Forwarded-For": "203.0.113.99",
                    "Origin": "https://www.ametheus.games",
                },
            )
            assert blocked.status_code == 429
            assert int(blocked.headers["retry-after"]) >= 1
            assert blocked.headers["access-control-allow-origin"] == "https://www.ametheus.games"
            assert blocked.headers["access-control-allow-credentials"] == "true"

            # User B on the EXACT SAME NAT IP is completely unaffected (verified user_id bucket)
            ok_b = await ac.get(
                "/api/v1/games",
                headers={
                    "Authorization": f"Bearer {token_b}",
                    "X-Forwarded-For": "203.0.113.99",
                    "Origin": "https://www.ametheus.games",
                },
            )
            assert ok_b.status_code == 200
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_forged_bearer_token_falls_back_to_client_ip_bucket(rate_limit_db):
    _override_db(rate_limit_db)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Attacker sending varying forged JWTs from same IP shares the unauthenticated IP bucket
            for idx in range(RATE_LIMIT_PUBLIC_READ_MAX):
                res = await ac.get(
                    "/api/v1/games",
                    headers={
                        "Authorization": f"Bearer forged.jwt.token_{idx}",
                        "X-Forwarded-For": "198.51.100.77",
                    },
                )
                assert res.status_code != 429

            blocked = await ac.get(
                "/api/v1/games",
                headers={
                    "Authorization": "Bearer forged.jwt.token_new",
                    "X-Forwarded-For": "198.51.100.77",
                },
            )
            assert blocked.status_code == 429
            assert int(blocked.headers["retry-after"]) >= 1
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,expected_limit",
    [
        ("/api/v1/auth/sync", RATE_LIMIT_SENSITIVE_AUTH_SYNC_MAX),
        ("/api/v1/wallet/withdraw", RATE_LIMIT_SENSITIVE_WALLET_WITHDRAW_MAX),
        ("/api/v1/wallet/withdraw/", RATE_LIMIT_SENSITIVE_WALLET_WITHDRAW_MAX),
        ("/api/v1/admin/tournaments/payouts", RATE_LIMIT_SENSITIVE_PAYOUTS_MAX),
        ("/api/admin/tournaments/payouts", RATE_LIMIT_SENSITIVE_PAYOUTS_MAX),
        ("/api/v1/admin/payouts/create-winning", RATE_LIMIT_SENSITIVE_PAYOUTS_MAX),
        ("/api/v1/support/tickets", RATE_LIMIT_SENSITIVE_SUPPORT_CREATE_MAX),
        ("/api/v1/support/attachments", RATE_LIMIT_SENSITIVE_ATTACHMENT_UPLOAD_MAX),
    ],
)
async def test_sensitive_mutation_routes_keep_strict_limits_isolated_from_reads(
    rate_limit_db, path, expected_limit
):
    rate_limiter.reset()
    _override_db(rate_limit_db)
    user_token = create_access_token({"sub": "user_sensitive_tester"})

    policy = classify_rate_limit("POST", path, api_prefix="/api/v1", is_authenticated=True)
    assert policy.limit == expected_limit

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            headers = {
                "Authorization": f"Bearer {user_token}",
                "Origin": "https://www.ametheus.games",
            }
            for _ in range(expected_limit):
                res = await ac.post(path, headers=headers)
                assert res.status_code != 429

            blocked = await ac.post(path, headers=headers)
            assert blocked.status_code == 429
            assert int(blocked.headers["retry-after"]) >= 1
            assert blocked.headers["access-control-allow-origin"] == "https://www.ametheus.games"

            # Exhausting a sensitive mutation bucket must not block general authenticated GET reads
            read_ok = await ac.get("/api/v1/games", headers=headers)
            assert read_ok.status_code == 200
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_preflight_options_and_health_remain_exempt(rate_limit_db):
    _override_db(rate_limit_db)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            for _ in range(RATE_LIMIT_PUBLIC_READ_MAX + 10):
                health = await ac.get("/health")
                assert health.status_code == 200
            opt = await ac.options(
                "/api/v1/games",
                headers={
                    "Origin": "https://www.ametheus.games",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert opt.status_code in (200, 204)
            assert opt.headers["access-control-allow-origin"] == "https://www.ametheus.games"
    finally:
        app.dependency_overrides.clear()
