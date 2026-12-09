import pytest
import pytest_asyncio
from fastapi import HTTPException
from httpx import AsyncClient, ASGITransport
from mongomock_motor import AsyncMongoMockClient

from app.main import app
from app.core.database import get_db
from app.core.security import create_access_token
from app.models.user import User
from app.services.wallet_service import (
    get_user_wallet_balances,
    reserve_wallet_funds,
    debit_wallet_funds,
)


@pytest_asyncio.fixture
async def mock_db():
    client = AsyncMongoMockClient()
    return client["ametheus_wallet_fixes_test"]


@pytest_asyncio.fixture
async def client(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_reserve_wallet_funds_normalizes_string_and_null_balances(mock_db):
    """
    Regression test for false 'Insufficient available balance to reserve ₹3000.00. Available: ₹20000.00':
    when MongoDB stores inr_balance_paise as a string (or None) or inr_reserved_paise as None/string,
    normalization must persist integer paise before atomic $gte/$inc.
    """
    await mock_db.users.insert_one({
        "_id": "w_str_user",
        "id": "w_str_user",
        "email": "str@ametheus.gg",
        "username": "str_player",
        "role": "PLAYER",
        "inr_balance_paise": "2000000",
        "inr_reserved_paise": None,
        "inr_balance": "20000.00",
    })

    result = await reserve_wallet_funds(mock_db, "w_str_user", 300000)
    assert result["available_paise"] == 1700000
    assert result["reserved_paise"] == 300000

    doc = await mock_db.users.find_one({"_id": "w_str_user"})
    assert type(doc["inr_balance_paise"]) is int
    assert type(doc["inr_reserved_paise"]) is int
    assert doc["inr_balance_paise"] == 1700000
    assert doc["inr_reserved_paise"] == 300000
    assert doc["inr_balance"] == "17000.00"


@pytest.mark.asyncio
async def test_reserve_and_debit_fallback_from_rupee_decimal_string_without_float_drift(mock_db):
    await mock_db.users.insert_one({
        "_id": "w_dec_user",
        "id": "w_dec_user",
        "email": "dec@ametheus.gg",
        "username": "dec_player",
        "role": "PLAYER",
        "inr_balance_paise": None,
        "inr_reserved_paise": "0",
        "inr_balance": "20000.00",
    })

    balances = await get_user_wallet_balances(mock_db, "w_dec_user")
    assert balances["available_paise"] == 2000000
    assert balances["available_inr"] == 20000.0

    reserved = await reserve_wallet_funds(mock_db, "w_dec_user", 300000)
    assert reserved["available_paise"] == 1700000
    assert reserved["reserved_paise"] == 300000

    # Test Decimal precision for tricky float-like values (e.g. 19.99 INR)
    await mock_db.users.insert_one({
        "_id": "w_drift_user",
        "id": "w_drift_user",
        "email": "drift@ametheus.gg",
        "username": "drift_player",
        "role": "PLAYER",
        "inr_balance_paise": 0,
        "inr_balance": "19.99",
    })
    new_avail = await debit_wallet_funds(
        mock_db, "w_drift_user", 1999, "GAME_ENTRY_PAYMENT", "ref-1999", "Exact paise check"
    )
    assert new_avail == 0


@pytest.mark.asyncio
async def test_reserve_wallet_funds_rejects_genuinely_insufficient_balance(mock_db):
    await mock_db.users.insert_one({
        "_id": "w_low_user",
        "id": "w_low_user",
        "email": "low@ametheus.gg",
        "username": "low_player",
        "role": "PLAYER",
        "inr_balance_paise": 100000,
        "inr_reserved_paise": 0,
        "inr_balance": "1000.00",
    })

    with pytest.raises(HTTPException) as exc_info:
        await reserve_wallet_funds(mock_db, "w_low_user", 300000)

    assert exc_info.value.status_code == 400
    assert "Insufficient available balance to reserve ₹3000.00. Available: ₹1000.00" in exc_info.value.detail


@pytest.mark.asyncio
async def test_wallet_withdraw_endpoint_methods_and_trailing_slash(client, mock_db):
    player = User(
        id="w_api_user",
        email="apiwallet@ametheus.gg",
        username="apiwallet",
        role="PLAYER",
        inr_balance_paise=2000000,
        inr_balance="20000.00",
    )
    doc = player.to_mongo()
    # Simulate string storage in MongoDB before withdrawal API call
    doc["inr_balance_paise"] = "2000000"
    doc["inr_reserved_paise"] = None
    await mock_db.users.insert_one(doc)

    token = create_access_token({"sub": player.id, "role": "PLAYER"})
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Canonical POST /api/v1/wallet/withdraw succeeds directly
    res1 = await client.post(
        "/api/v1/wallet/withdraw",
        json={"amount_inr": 3000, "upi_id": "player@oksbi"},
        headers=headers,
    )
    assert res1.status_code == 200, res1.text
    data1 = res1.json()
    assert data1["available_inr"] == 17000.0
    assert data1["reserved_inr"] == 3000.0

    # 2. Trailing slash POST /api/v1/wallet/withdraw/ does NOT issue 307 redirect or 405
    res2 = await client.post(
        "/api/v1/wallet/withdraw/",
        json={"amount_inr": 2000, "upi_id": "player@oksbi"},
        headers=headers,
    )
    assert res2.status_code == 200, res2.text
    data2 = res2.json()
    assert data2["available_inr"] == 15000.0
    assert data2["reserved_inr"] == 5000.0

    # 3. GET /api/v1/wallet/withdraw remains rejected cleanly with 405
    res_get = await client.get("/api/v1/wallet/withdraw", headers=headers)
    assert res_get.status_code == 405
