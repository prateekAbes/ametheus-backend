import pytest
import pytest_asyncio
from mongomock_motor import AsyncMongoMockClient
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.core.database import get_db


@pytest_asyncio.fixture
async def mock_db():
    mongo_client = AsyncMongoMockClient()
    return mongo_client["ametheus_test"]


@pytest_asyncio.fixture
async def client(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_live_tournament_detail_counts_only_active_confirmed_teams_and_structures(client, mock_db):
    """
    Verifies GET /api/v1/tournaments/{slug} returns:
    - confirmed_teams / registered_teams counting ONLY active PAID/FREE registrations
      (excluding PENDING, PENDING_VERIFICATION, REJECTED, CANCELLED, REFUNDED, WITHDRAWN)
    - registered_rosters matching only active confirmed teams with logo_url
    - competition_structure and participation_mode preserved from real tournament data
    """
    await mock_db.games.insert_one({
        "_id": "val-live-test",
        "id": "val-live-test",
        "name": "Valorant",
        "slug": "valorant",
        "min_team_size": 5,
        "max_team_size": 5,
    })

    tourn_id = "tourn-live-cleanup-1"
    await mock_db.tournaments.insert_one({
        "_id": tourn_id,
        "id": tourn_id,
        "slug": "valorant-masters-qualifier",
        "title": "Valorant Masters Qualifier",
        "game_id": "val-live-test",
        "status": "LIVE",
        "format": "Knockout",
        "match_format": "Double Elimination",
        "tournament_type": "Double Elimination",
        "participation_mode": "TRIO",
        "max_teams": 12,
        "starts_at": "2026-12-15T14:00:00Z",
        "is_dummy": False,
    })

    # Seed teams
    await mock_db.teams.insert_many([
        {"_id": "team-paid", "id": "team-paid", "name": "Alpha Five", "tag": "A5", "logo_url": "https://cdn.example/a5.png", "members": []},
        {"_id": "team-free", "id": "team-free", "name": "Beta Squad", "tag": "BETA", "members": []},
        {"_id": "team-pending", "id": "team-pending", "name": "Pending Club", "tag": "PEND", "members": []},
        {"_id": "team-withdrawn", "id": "team-withdrawn", "name": "Withdrawn Unit", "tag": "WTH", "members": []},
        {"_id": "team-cancelled", "id": "team-cancelled", "name": "Cancelled Org", "tag": "CAN", "members": []},
        {"_id": "team-rejected", "id": "team-rejected", "name": "Rejected Roster", "tag": "REJ", "members": []},
    ])

    await mock_db.tournament_registrations.insert_many([
        {"_id": "reg-1", "tournament_id": tourn_id, "team_id": "team-paid", "payment_status": "PAID", "status": "CONFIRMED"},
        {"_id": "reg-2", "tournament_id": tourn_id, "team_id": "team-free", "payment_status": "FREE", "status": "CONFIRMED"},
        {"_id": "reg-3", "tournament_id": tourn_id, "team_id": "team-pending", "payment_status": "PENDING", "status": "PENDING"},
        {"_id": "reg-4", "tournament_id": tourn_id, "team_id": "team-withdrawn", "payment_status": "PAID", "status": "WITHDRAWN"},
        {"_id": "reg-5", "tournament_id": tourn_id, "team_id": "team-cancelled", "payment_status": "CANCELLED", "status": "CANCELLED"},
        {"_id": "reg-6", "tournament_id": tourn_id, "team_id": "team-rejected", "payment_status": "REJECTED", "status": "REJECTED"},
    ])

    res = await client.get("/api/v1/tournaments/valorant-masters-qualifier")
    assert res.status_code == 200, res.text
    data = res.json()

    assert data["confirmed_teams"] == 2
    assert data["registered_teams"] == 2
    assert data["max_teams"] == 12
    assert data["participation_mode"] == "TRIO"
    assert data["competition_structure"] == "Double Elimination"

    roster_names = [r["name"] for r in data["registered_rosters"]]
    assert roster_names == ["Alpha Five", "Beta Squad"]
    assert data["registered_rosters"][0]["logo_url"] == "https://cdn.example/a5.png"

    # Admin/team withdrawal later decrements active confirmed_teams immediately
    await mock_db.tournament_registrations.update_one(
        {"_id": "reg-2"},
        {"$set": {"status": "WITHDRAWN"}},
    )
    res_after = await client.get("/api/v1/tournaments/valorant-masters-qualifier")
    assert res_after.status_code == 200
    after_data = res_after.json()
    assert after_data["confirmed_teams"] == 1
    assert [r["name"] for r in after_data["registered_rosters"]] == ["Alpha Five"]
