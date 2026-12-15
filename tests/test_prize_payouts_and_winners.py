import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

from app.core.database import get_db
from app.core.security import create_access_token
from app.main import app


@pytest_asyncio.fixture
async def mock_db():
    client = AsyncMongoMockClient()
    return client["ametheus_prize_payouts_test"]


@pytest_asyncio.fixture
async def client(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as ac:
        yield ac
    app.dependency_overrides.clear()


async def _seed_users_and_tournament(mock_db):
    admin = {
        "_id": "usr_admin_001",
        "id": "usr_admin_001",
        "email": "superadmin@ametheus.gg",
        "username": "master_admin",
        "display_name": "Master Admin",
        "role": "SUPER_ADMIN",
        "inr_balance_paise": 0,
        "inr_balance": "0.00",
    }
    player_one = {
        "_id": "usr_alpha_101",
        "id": "usr_alpha_101",
        "email": "alpha@ametheus.gg",
        "username": "alpha_fragger",
        "display_name": "Alpha Fragger",
        "role": "PLAYER",
        "inr_balance_paise": 50000,  # ₹500.00
        "inr_reserved_paise": 0,
        "inr_balance": "500.00",
    }
    # Adversarial player whose username deliberately matches player_one's email/name pattern or test lookup trap
    player_two = {
        "_id": "usr_beta_202",
        "id": "usr_beta_202",
        "email": "beta@ametheus.gg",
        "username": "usr_alpha_101",
        "display_name": "Beta Duelist",
        "role": "PLAYER",
        "inr_balance_paise": 10000,  # ₹100.00
        "inr_reserved_paise": 0,
        "inr_balance": "100.00",
    }
    organizer = {
        "_id": "usr_org_303",
        "id": "usr_org_303",
        "email": "org@ametheus.gg",
        "username": "circuit_org",
        "role": "ORGANIZER",
        "inr_balance_paise": 0,
        "inr_balance": "0.00",
    }
    game = {
        "_id": "game_val_01",
        "id": "game_val_01",
        "slug": "valorant",
        "name": "Valorant",
    }
    tournament = {
        "_id": "tour_val_masters_1",
        "id": "tour_val_masters_1",
        "slug": "val-masters-1",
        "title": "Ametheus Valorant Showdown",
        "game_id": "game_val_01",
        "game_name": "Valorant",
        "prize_pool_inr": 10000,
        "status": "COMPLETED",
    }

    await mock_db.users.insert_many([admin, player_one, player_two, organizer])
    await mock_db.games.insert_one(game)
    await mock_db.tournaments.insert_one(tournament)
    return {
        "admin": admin,
        "player_one": player_one,
        "player_two": player_two,
        "organizer": organizer,
        "tournament": tournament,
    }


def _auth_header(user_doc):
    token = create_access_token({"sub": user_doc["id"], "role": user_doc["role"]})
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_prize_payout_and_winners_enforce_admin_authorization(client, mock_db):
    seeded = await _seed_users_and_tournament(mock_db)
    player_headers = _auth_header(seeded["player_one"])
    org_headers = _auth_header(seeded["organizer"])

    payload = {
        "user_id": seeded["player_one"]["id"],
        "tournament_id": seeded["tournament"]["id"],
        "placement": "1st",
        "amount_inr": 1000,
        "destination": "WALLET",
    }

    # Unauthenticated calls fail closed
    assert (await client.post("/api/v1/admin/tournaments/payouts", json=payload)).status_code == 401
    assert (await client.get("/api/v1/admin/tournaments/winners/latest")).status_code == 401
    assert (await client.get("/api/admin/tournaments/winners/latest")).status_code == 401

    # Player & Organizer roles receive 403 Forbidden
    for bad_headers in (player_headers, org_headers):
        res_post_v1 = await client.post("/api/v1/admin/tournaments/payouts", json=payload, headers=bad_headers)
        assert res_post_v1.status_code == 403

        res_post_legacy = await client.post("/api/v1/admin/payouts/create-winning", json=payload, headers=bad_headers)
        assert res_post_legacy.status_code == 403

        res_post_alias = await client.post("/api/admin/tournaments/payouts", json=payload, headers=bad_headers)
        assert res_post_alias.status_code == 403

        res_get_v1 = await client.get("/api/v1/admin/tournaments/winners/latest", headers=bad_headers)
        assert res_get_v1.status_code == 403

        res_get_alias = await client.get("/api/admin/tournaments/winners/latest", headers=bad_headers)
        assert res_get_alias.status_code == 403


@pytest.mark.asyncio
async def test_prize_payout_strictly_targets_canonical_user_id_and_rejects_invalid_inputs(client, mock_db):
    seeded = await _seed_users_and_tournament(mock_db)
    admin_headers = _auth_header(seeded["admin"])

    # Sending existing player's username instead of user_id -> 404
    res_username = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "alpha_fragger",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "1st",
            "amount_inr": 1000,
        },
        headers=admin_headers,
    )
    assert res_username.status_code == 404

    # Sending existing player's email instead of user_id -> 404
    res_email = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "alpha@ametheus.gg",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "1st",
            "amount_inr": 1000,
        },
        headers=admin_headers,
    )
    assert res_email.status_code == 404

    # Sending nonexistent user_id -> 404
    res_missing = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "usr_does_not_exist_999",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "1st",
            "amount_inr": 1000,
        },
        headers=admin_headers,
    )
    assert res_missing.status_code == 404

    # Even though player_two.username == "usr_alpha_101", passing user_id="usr_alpha_101"
    # MUST credit player_one (whose canonical _id/id is usr_alpha_101), NOT player_two!
    res_canonical = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "usr_alpha_101",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "1st",
            "team_name": "Team Zenith",
            "amount_inr": "1250.75",
            "destination": "WALLET",
        },
        headers=admin_headers,
    )
    assert res_canonical.status_code == 200, res_canonical.text
    body = res_canonical.json()
    assert body["recipient_user_id"] == "usr_alpha_101"
    assert body["recipient_username"] == "alpha_fragger"
    assert body["amount"] == 1250.75
    assert body["type"] == "prize_payout"
    assert body["payout_status"] == "paid"

    p1 = await mock_db.users.find_one({"_id": "usr_alpha_101"})
    p2 = await mock_db.users.find_one({"_id": "usr_beta_202"})
    assert p1["inr_balance_paise"] == 50000 + 125075
    assert p1["inr_balance"] == "1750.75"
    assert p2["inr_balance_paise"] == 10000  # Unchanged!

    # Zero, negative, and non-numeric amounts -> 422
    for bad_amt in (0, -250, "0.00", "not_a_number"):
        res_bad = await client.post(
            "/api/v1/admin/tournaments/payouts",
            json={
                "user_id": "usr_beta_202",
                "tournament_id": seeded["tournament"]["id"],
                "placement": "2nd",
                "amount_inr": bad_amt,
            },
            headers=admin_headers,
        )
        assert res_bad.status_code == 422

    # Nonexistent tournament -> 404
    res_bad_tour = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "usr_beta_202",
            "tournament_id": "tour_missing_999",
            "placement": "2nd",
            "amount_inr": 500,
        },
        headers=admin_headers,
    )
    assert res_bad_tour.status_code == 404


@pytest.mark.asyncio
async def test_prize_payout_ledger_fields_and_prize_pool_cap(client, mock_db):
    seeded = await _seed_users_and_tournament(mock_db)
    admin_headers = _auth_header(seeded["admin"])

    # Exceeds tournament prize pool (₹10,000) -> 400
    res_over = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "usr_alpha_101",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "1st",
            "amount_inr": 10001,
        },
        headers=admin_headers,
    )
    assert res_over.status_code == 400
    assert (await mock_db.users.find_one({"_id": "usr_alpha_101"}))["inr_balance_paise"] == 50000

    # Valid payout of ₹6,500.50 -> credits + creates exact immutable ledger doc
    res_ok = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "recipient_user_id": "usr_alpha_101",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "1st Place",
            "team_name": "Phantom Squad",
            "amount_inr": 6500.50,
            "destination": "WALLET",
        },
        headers=admin_headers,
    )
    assert res_ok.status_code == 200, res_ok.text
    res_data = res_ok.json()

    ledger_doc = await mock_db.wallet_ledger.find_one({"transaction_id": res_data["transaction_id"]})
    assert ledger_doc is not None
    assert ledger_doc["payout_id"] == res_data["payout_id"]
    assert ledger_doc["transaction_id"] == res_data["transaction_id"]
    assert ledger_doc["type"] == "prize_payout"
    assert ledger_doc["txn_type"] == "PRIZE_PAYOUT"
    assert ledger_doc["tournament_id"] == seeded["tournament"]["id"]
    assert ledger_doc["tournament_title"] == "Ametheus Valorant Showdown"
    assert ledger_doc["game"] == "Valorant"
    assert ledger_doc["placement"] == "1st Place"
    assert ledger_doc["recipient_user_id"] == "usr_alpha_101"
    assert ledger_doc["recipient_username"] == "alpha_fragger"
    assert ledger_doc["team_name"] == "Phantom Squad"
    assert ledger_doc["amount"] == 6500.50
    assert ledger_doc["amount_paise"] == 650050
    assert ledger_doc["status"] == "paid"
    assert ledger_doc["issued_by_admin_id"] == seeded["admin"]["id"]
    assert ledger_doc["issued_at"] is not None

    # Second payout pushing total over ₹10,000 remaining pool -> 400
    res_over_second = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "usr_beta_202",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "2nd Place",
            "amount_inr": 4000,
        },
        headers=admin_headers,
    )
    assert res_over_second.status_code == 400


@pytest.mark.asyncio
async def test_prize_payout_idempotency_and_concurrent_double_click_protection(client, mock_db):
    seeded = await _seed_users_and_tournament(mock_db)
    admin_headers = _auth_header(seeded["admin"])

    payload = {
        "user_id": "usr_alpha_101",
        "tournament_id": seeded["tournament"]["id"],
        "placement": "1st",
        "amount_inr": 2500,
        "destination": "WALLET",
    }

    # 1. Exact retry with same Idempotency-Key returns replay and credits wallet only once
    headers_idem = {**admin_headers, "Idempotency-Key": "req-prize-key-001"}
    r1 = await client.post("/api/v1/admin/tournaments/payouts", json=payload, headers=headers_idem)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["idempotent_replay"] is False

    r2 = await client.post("/api/v1/admin/tournaments/payouts", json=payload, headers=headers_idem)
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["idempotent_replay"] is True
    assert d2["transaction_id"] == d1["transaction_id"]
    assert d2["payout_id"] == d1["payout_id"]

    # Reusing same Idempotency-Key with a DIFFERENT payload -> 409 Conflict
    r_mismatch = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={**payload, "amount_inr": 3000},
        headers=headers_idem,
    )
    assert r_mismatch.status_code == 409

    # 2. Duplicate payout without Idempotency-Key (even different whitespace/case on placement) -> 409 Conflict
    r_dup = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={**payload, "placement": " 1ST "},
        headers=admin_headers,
    )
    assert r_dup.status_code == 409

    p1 = await mock_db.users.find_one({"_id": "usr_alpha_101"})
    assert p1["inr_balance_paise"] == 50000 + 250000

    # 3. Concurrent double-click race on a second user -> strictly ONE succeeds and ONE gets 409
    concurrent_payload = {
        "user_id": "usr_beta_202",
        "tournament_id": seeded["tournament"]["id"],
        "placement": "2nd",
        "amount_inr": 1500,
        "destination": "WALLET",
    }
    res_a, res_b = await asyncio.gather(
        client.post("/api/admin/tournaments/payouts", json=concurrent_payload, headers=admin_headers),
        client.post("/api/admin/tournaments/payouts", json=concurrent_payload, headers=admin_headers),
    )
    statuses = sorted([res_a.status_code, res_b.status_code])
    assert statuses == [200, 409]

    p2 = await mock_db.users.find_one({"_id": "usr_beta_202"})
    assert p2["inr_balance_paise"] == 10000 + 150000


@pytest.mark.asyncio
async def test_latest_tournament_winners_sorted_descending_and_supports_limit(client, mock_db):
    seeded = await _seed_users_and_tournament(mock_db)
    admin_headers = _auth_header(seeded["admin"])

    # Issue 1st winner via WALLET (paid)
    r_wallet = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "usr_alpha_101",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "2nd",
            "team_name": "Team Silver",
            "amount_inr": 2000,
            "destination": "WALLET",
        },
        headers=admin_headers,
    )
    assert r_wallet.status_code == 200

    # Issue 2nd winner via UPI (pending)
    r_upi = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "user_id": "usr_beta_202",
            "tournament_id": seeded["tournament"]["id"],
            "placement": "1st",
            "team_name": "Team Gold",
            "amount_inr": 5000,
            "destination": "UPI",
            "upi_id": "beta@okaxis",
        },
        headers=admin_headers,
    )
    assert r_upi.status_code == 200

    # Adjust first payout timestamp slightly older so descending sort order is deterministic
    older_dt = datetime.now(timezone.utc) - timedelta(minutes=10)
    await mock_db.payouts.update_one(
        {"_id": r_wallet.json()["payout_id"]},
        {"$set": {"issued_at": older_dt, "created_at": older_dt}},
    )

    # Also seed an archived record & a dummy record that MUST NOT appear
    await mock_db.payouts.insert_many([
        {
            "_id": "pay_archived",
            "payout_type": "GAME_WINNING",
            "user_id": "usr_alpha_101",
            "recipient_user_id": "usr_alpha_101",
            "amount_paise": 99900,
            "status": "PAID",
            "is_archived": True,
            "issued_at": datetime.now(timezone.utc),
        },
        {
            "_id": "pay_dummy",
            "payout_type": "GAME_WINNING",
            "user_id": "usr_alpha_101",
            "recipient_user_id": "usr_alpha_101",
            "amount_paise": 99900,
            "status": "PAID",
            "is_dummy": True,
            "issued_at": datetime.now(timezone.utc),
        },
    ])

    # Check both /api/admin/... and /api/v1/admin/... routes
    res_alias = await client.get("/api/admin/tournaments/winners/latest", headers=admin_headers)
    assert res_alias.status_code == 200
    winners = res_alias.json()
    assert len(winners) == 2

    newest, older = winners[0], winners[1]
    assert newest["user_id"] == "usr_beta_202"
    assert newest["username"] == "usr_alpha_101"  # actual username of usr_beta_202
    assert newest["tournament_id"] == seeded["tournament"]["id"]
    assert newest["tournament_title"] == "Ametheus Valorant Showdown"
    assert newest["game"] == "Valorant"
    assert newest["placement"] == "1st"
    assert newest["team_name"] == "Team Gold"
    assert newest["prize_amount"] == 5000.0
    assert newest["payout_status"] == "pending"
    assert newest["transaction_id"] == r_upi.json()["transaction_id"]
    assert newest["issued_at"]

    assert older["user_id"] == "usr_alpha_101"
    assert older["username"] == "alpha_fragger"
    assert older["payout_status"] == "paid"
    assert older["prize_amount"] == 2000.0

    # Verify limit=1 returns only the latest winner
    res_limited = await client.get("/api/v1/admin/tournaments/winners/latest?limit=1", headers=admin_headers)
    assert res_limited.status_code == 200
    assert len(res_limited.json()) == 1
    assert res_limited.json()[0]["user_id"] == "usr_beta_202"
