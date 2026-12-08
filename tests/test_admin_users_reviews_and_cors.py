import pytest
import pytest_asyncio
from datetime import datetime, timezone
from fastapi import APIRouter
from httpx import AsyncClient, ASGITransport
from mongomock_motor import AsyncMongoMockClient

from app.main import app, is_allowed_cors_origin
from app.core.database import get_db
from app.core.security import create_access_token
from app.api.deps import get_current_user
from app.models.user import User


@pytest_asyncio.fixture
async def mock_db():
    client = AsyncMongoMockClient()
    return client["ametheus_admin_cors_test"]


@pytest_asyncio.fixture
async def client(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_admin_users_handles_limit_null_fields_and_auth(client, mock_db):
    admin = User(
        id="adm_users_1",
        email="admin_users@ametheus.gg",
        username="admin_users",
        role="SUPER_ADMIN",
    )
    player = User(
        id="plr_users_1",
        email="player_users@ametheus.gg",
        username="player_users",
        role="PLAYER",
    )
    await mock_db.users.insert_one(admin.to_mongo())
    await mock_db.users.insert_one(player.to_mongo())
    # Legacy/corrupted user documents with null balance, null email, null created_at
    await mock_db.users.insert_one({
        "_id": "legacy_u1",
        "username": "legacy_one",
        "email": None,
        "role": None,
        "inr_balance_paise": None,
        "inr_balance": None,
        "created_at": None,
    })
    await mock_db.users.insert_one({
        "_id": "legacy_u2",
        "username": None,
        "display_name": "DisplayFallback",
        "email": "u2@example.com",
        "inr_balance_paise": 2550,
        "created_at": datetime.now(timezone.utc),
    })

    # Unauthenticated -> 401 with CORS headers
    res_unauth = await client.get(
        "/api/v1/admin/users?limit=100",
        headers={"Origin": "https://www.ametheus.games"},
    )
    assert res_unauth.status_code == 401
    assert res_unauth.headers.get("access-control-allow-origin") == "https://www.ametheus.games"
    assert res_unauth.headers.get("access-control-allow-credentials") == "true"

    # Non-admin PLAYER -> 403 with CORS headers
    app.dependency_overrides[get_current_user] = lambda: player
    res_forb = await client.get(
        "/api/v1/admin/users?limit=100",
        headers={"Origin": "https://www.ametheus.games"},
    )
    assert res_forb.status_code == 403
    assert res_forb.headers.get("access-control-allow-origin") == "https://www.ametheus.games"

    # Authorized SUPER_ADMIN -> 200 with safe serialization and CORS headers
    app.dependency_overrides[get_current_user] = lambda: admin
    res = await client.get(
        "/api/v1/admin/users?limit=100",
        headers={"Origin": "https://www.ametheus.games"},
    )
    assert res.status_code == 200, res.text
    assert res.headers.get("access-control-allow-origin") == "https://www.ametheus.games"
    assert res.headers.get("access-control-allow-credentials") == "true"

    users = res.json()
    assert len(users) == 4
    by_id = {u["id"]: u for u in users}
    assert by_id["legacy_u1"]["inr_balance"] == "0"
    assert by_id["legacy_u1"]["email"] == ""
    assert by_id["legacy_u1"]["role"] == "PLAYER"
    assert by_id["legacy_u2"]["username"] == "DisplayFallback"
    assert by_id["legacy_u2"]["inr_balance"] == "25.5"

    # Limit parameter respected
    res_lim = await client.get("/api/v1/admin/users?limit=2")
    assert res_lim.status_code == 200
    assert len(res_lim.json()) == 2

    # Regex special chars in search do not cause 500
    res_search = await client.get("/api/v1/admin/users?search=legacy_[(")
    assert res_search.status_code == 200
    assert res_search.json() == []


@pytest.mark.asyncio
async def test_admin_reviews_handles_real_data_nullable_fields_and_auth(client, mock_db):
    admin = User(
        id="adm_rev_1",
        email="admin_rev@ametheus.gg",
        username="admin_rev",
        role="SUPER_ADMIN",
    )
    player = User(
        id="plr_rev_1",
        email="player_rev@ametheus.gg",
        username="player_rev",
        role="PLAYER",
    )
    await mock_db.users.insert_one({
        "_id": "u_author_1",
        "id": "u_author_1",
        "username": "ProGamer99",
        "avatar_url": "https://cdn.example/avatar.png",
        "email": "pro@example.com",
        "role": "PLAYER",
        "inr_balance_paise": None,
        "inr_reserved_paise": None,
    })

    await mock_db.reviews.insert_many([
        {
            "_id": "rev_1",
            "user_id": "u_author_1",
            "user_name": "OldName",
            "rating": 5,
            "review_text": "Clean brackets and payouts.",
            "category": "TOURNAMENTS",
            "status": "APPROVED",
            "created_at": datetime.now(timezone.utc),
        },
        {
            "_id": "rev_2",
            "user_id": "guest_player",
            "user_name": None,
            "rating": None,
            "review_text": "Solid platform experience.",
            "category": None,
            "status": None,
            "is_verified": None,
            "created_at": None,
        },
    ])

    # Unauthenticated -> 401
    res_unauth = await client.get(
        "/api/v1/admin/reviews",
        headers={"Origin": "https://www.ametheus.games"},
    )
    assert res_unauth.status_code == 401
    assert res_unauth.headers.get("access-control-allow-origin") == "https://www.ametheus.games"

    # Non-admin -> 403
    app.dependency_overrides[get_current_user] = lambda: player
    res_forb = await client.get("/api/v1/admin/reviews")
    assert res_forb.status_code == 403

    # Authorized -> 200
    app.dependency_overrides[get_current_user] = lambda: admin
    res = await client.get(
        "/api/v1/admin/reviews",
        headers={"Origin": "https://www.ametheus.games"},
    )
    assert res.status_code == 200, res.text
    assert res.headers.get("access-control-allow-origin") == "https://www.ametheus.games"
    assert res.headers.get("access-control-allow-credentials") == "true"

    data = res.json()
    assert len(data) == 2
    by_id = {r["id"]: r for r in data}
    assert by_id["rev_1"]["user_name"] == "ProGamer99"
    assert by_id["rev_1"]["avatar_url"] == "https://cdn.example/avatar.png"
    assert by_id["rev_2"]["user_name"] == "Player"
    assert by_id["rev_2"]["rating"] == 5

    # Regex special chars in search do not crash
    res_search = await client.get("/api/v1/admin/reviews?search=[broken(")
    assert res_search.status_code == 200
    assert res_search.json() == []


@pytest.mark.asyncio
async def test_cors_preflight_and_unhandled_500_headers(client, mock_db):
    assert is_allowed_cors_origin("https://www.ametheus.games") is True
    assert is_allowed_cors_origin("https://ametheus.games") is True
    assert is_allowed_cors_origin("https://evil.example.com") is False

    # 1. OPTIONS preflight for production origins
    for origin in ("https://www.ametheus.games", "https://ametheus.games"):
        preflight = await client.options(
            "/api/v1/admin/users?limit=100",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == origin
        assert preflight.headers.get("access-control-allow-credentials") == "true"
        allow_headers = (preflight.headers.get("access-control-allow-headers") or "").lower()
        assert "authorization" in allow_headers
        assert "content-type" in allow_headers
        assert preflight.headers.get("access-control-allow-origin") != "*"

    # 2. Authenticate via real HS256 JWT + DB user having null balance fields
    await mock_db.users.insert_one({
        "_id": "adm_jwt_1",
        "email": "admin@ametheus.gg",
        "username": "root_adm",
        "role": "SUPER_ADMIN",
        "inr_balance_paise": None,
        "inr_reserved_paise": None,
        "created_at": None,
        "updated_at": None,
    })
    token = create_access_token({"sub": "adm_jwt_1", "email": "admin@ametheus.gg"})
    res_jwt = await client.get(
        "/api/v1/admin/users?limit=100",
        headers={
            "Origin": "https://www.ametheus.games",
            "Authorization": f"Bearer {token}",
        },
    )
    assert res_jwt.status_code == 200, res_jwt.text
    assert res_jwt.headers.get("access-control-allow-origin") == "https://www.ametheus.games"

    # 3. Unhandled 500 error still emits validated CORS headers for allowed origins (never disallowed origins)
    probe_router = APIRouter()

    @probe_router.get("/__test_unhandled_500")
    async def _boom():
        raise RuntimeError("Simulated unhandled failure")

    orig_count = len(app.router.routes)
    app.include_router(probe_router)
    try:
        err_allowed = await client.get(
            "/__test_unhandled_500",
            headers={"Origin": "https://www.ametheus.games"},
        )
        assert err_allowed.status_code == 500
        assert err_allowed.headers.get("access-control-allow-origin") == "https://www.ametheus.games"
        assert err_allowed.headers.get("access-control-allow-credentials") == "true"

        err_disallowed = await client.get(
            "/__test_unhandled_500",
            headers={"Origin": "https://evil.example.com"},
        )
        assert err_disallowed.status_code == 500
        assert err_disallowed.headers.get("access-control-allow-origin") is None
    finally:
        del app.router.routes[orig_count:]
