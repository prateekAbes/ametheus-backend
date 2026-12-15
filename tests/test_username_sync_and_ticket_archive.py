import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from mongomock_motor import AsyncMongoMockClient
from datetime import datetime, timezone, timedelta
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
import jwt

from app.main import app
from app.core.config import settings
from app.core.database import get_db
from app.api.deps import get_current_user, require_organizer
from app.models.user import User
from app.models.support import SupportTicket, SupportMessage


@pytest.fixture
def mock_db():
    client = AsyncMongoMockClient()
    return client["test_username_and_archive_db"]


@pytest.fixture
def rsa_key_pair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    pub_pem = public_key.public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    priv_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    return priv_pem, pub_pem


@pytest_asyncio.fixture
async def client_with_admin(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db

    admin_user = User(
        id="admin_test_01",
        clerk_user_id="clerk_admin_01",
        email="admin@ametheus.gg",
        username="super_arbiter",
        display_name="Super Arbiter",
        role="SUPER_ADMIN",
    )
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[require_organizer] = lambda: admin_user

    await mock_db.users.insert_one(admin_user.to_mongo())

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac, admin_user, mock_db

    app.dependency_overrides.clear()


# =====================================================================
# PART A: USERNAME SYNCHRONIZATION AND CANONICAL MAPPING TESTS
# =====================================================================

@pytest.mark.asyncio
async def test_clerk_user_sync_new_user(mock_db, rsa_key_pair, monkeypatch):
    """Verifies that a new user syncing from Clerk receives their chosen username and Clerk ID mapping."""
    priv_pem, pub_pem = rsa_key_pair
    monkeypatch.setattr(settings, "CLERK_JWT_KEY", pub_pem)
    monkeypatch.setattr(settings, "CLERK_ISSUER", "https://clerk.ametheus.gg")

    app.dependency_overrides[get_db] = lambda: mock_db
    clerk_id = "user_clerk_new_001"
    token = jwt.encode(
        {"sub": clerk_id, "iss": "https://clerk.ametheus.gg", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        priv_pem,
        algorithm="RS256",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "clerk_user_id": clerk_id,
            "email": "newcontender@example.com",
            "username": "ShadowSniper",
            "display_name": "Shadow Sniper",
            "has_chosen_username": True,
        }
        res = await ac.post("/api/v1/auth/sync", json=payload, headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["username"] == "ShadowSniper"
        assert data["clerk_user_id"] == clerk_id
        assert data["email"] == "newcontender@example.com"

        # Verify DB persistence
        doc = await mock_db.users.find_one({"clerk_user_id": clerk_id})
        assert doc is not None
        assert doc["username"] == "ShadowSniper"
        assert doc["username_lower"] == "射shadowsniper".replace("射", "")
        assert doc["username_lower"] == "shadowsniper"
        assert doc["has_chosen_username"] is True

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_clerk_user_sync_updates_placeholder_username(mock_db, rsa_key_pair, monkeypatch):
    """Verifies that when a user previously had a placeholder username, syncing from Clerk updates to their real username."""
    priv_pem, pub_pem = rsa_key_pair
    monkeypatch.setattr(settings, "CLERK_JWT_KEY", pub_pem)
    monkeypatch.setattr(settings, "CLERK_ISSUER", "https://clerk.ametheus.gg")

    app.dependency_overrides[get_db] = lambda: mock_db
    clerk_id = "user_clerk_placeholder_002"

    # Pre-existing user with placeholder username
    existing_user = User(
        id="user_db_id_002",
        clerk_user_id=clerk_id,
        email="alex@ametheus.games",
        username="player_abc123",
        username_lower="player_abc123",
        has_chosen_username=False,
        needs_username=True,
    )
    await mock_db.users.insert_one(existing_user.to_mongo())

    token = jwt.encode(
        {"sub": clerk_id, "iss": "https://clerk.ametheus.gg", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        priv_pem,
        algorithm="RS256",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "clerk_user_id": clerk_id,
            "email": "alex@ametheus.games",
            "username": "VanguardAce",
            "display_name": "Vanguard Ace",
            "has_chosen_username": True,
        }
        res = await ac.post("/api/v1/auth/sync", json=payload, headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["username"] == "VanguardAce"

        # Check DB updated
        doc = await mock_db.users.find_one({"clerk_user_id": clerk_id})
        assert doc["username"] == "VanguardAce"
        assert doc["username_lower"] == "vanguardace"
        assert doc["has_chosen_username"] is True
        assert doc["needs_username"] is False

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_clerk_user_sync_handles_collision_safely(mock_db, rsa_key_pair, monkeypatch):
    """Verifies that if an incoming Clerk username collides with an existing different user, it does not overwrite the other user."""
    priv_pem, pub_pem = rsa_key_pair
    monkeypatch.setattr(settings, "CLERK_JWT_KEY", pub_pem)
    monkeypatch.setattr(settings, "CLERK_ISSUER", "https://clerk.ametheus.gg")

    app.dependency_overrides[get_db] = lambda: mock_db

    # User 1 who already owns 'Phoenix'
    user_1 = User(
        id="u1_owner",
        clerk_user_id="clerk_u1",
        email="owner@example.com",
        username="Phoenix",
        username_lower="phoenix",
    )
    await mock_db.users.insert_one(user_1.to_mongo())

    # User 2 who logs in and tries to claim 'Phoenix'
    clerk_id_2 = "clerk_u2"
    token = jwt.encode(
        {"sub": clerk_id_2, "iss": "https://clerk.ametheus.gg", "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        priv_pem,
        algorithm="RS256",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "clerk_user_id": clerk_id_2,
            "email": "user2@example.com",
            "username": "Phoenix",
        }
        res = await ac.post("/api/v1/auth/sync", json=payload, headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 200
        data = res.json()
        # Should not collide with user 1: safe suffix appended
        assert data["username"].lower() != "phoenix" or data["id"] == "u1_owner"
        assert "phoenix" in data["username"].lower()

        # User 1's username remains untouched
        owner_doc = await mock_db.users.find_one({"_id": "u1_owner"})
        assert owner_doc["username"] == "Phoenix"

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_update_user_profile_persists_canonical_username(client_with_admin):
    """Verifies that PUT /api/v1/auth/profile validates, normalizes, and persists the new canonical username."""
    ac, admin_user, mock_db = client_with_admin

    res = await ac.put("/api/v1/auth/profile", json={"username": "NeonPhantom", "display_name": "Neon Phantom"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["username"] == "NeonPhantom"
    assert data["display_name"] == "Neon Phantom"

    # Verify DB document
    doc = await mock_db.users.find_one({"_id": admin_user.id})
    assert doc["username"] == "NeonPhantom"
    assert doc["username_lower"] == "neonphantom"


# =====================================================================
# PART B: SUPPORT TICKET ARCHIVE AND RESTORATION TESTS
# =====================================================================

@pytest.mark.asyncio
async def test_archive_support_ticket_preserves_ticket_and_status(client_with_admin):
    """Verifies that archiving a support ticket sets is_archived=True, preserves original status and conversation."""
    ac, admin_user, mock_db = client_with_admin

    # Create a test ticket in IN_PROGRESS status
    ticket = SupportTicket(
        id="AMT-TEST01",
        ticket_id="AMT-TEST01",
        name="Vikram Singh",
        email="vikram@example.com",
        category="PAYMENTS",
        description="Payment verification pending for Match #402",
        status="IN_PROGRESS",
        messages=[
            SupportMessage(
                ticket_id="AMT-TEST01",
                sender_name="Vikram Singh",
                message="Here is the UTR 123456789012",
            )
        ],
    )
    await mock_db.support_tickets.insert_one(ticket.to_mongo())

    # Archive the ticket
    res = await ac.post("/api/v1/support/tickets/AMT-TEST01/archive")
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["is_archived"] is True
    # CRITICAL: Status must NOT be overwritten with "ARCHIVED"
    assert data["status"] == "IN_PROGRESS"
    assert data["description"] == "Payment verification pending for Match #402"
    assert len(data["messages"]) == 1

    # Verify DB persistence
    doc = await mock_db.support_tickets.find_one({"_id": "AMT-TEST01"})
    assert doc["is_archived"] is True
    assert doc["status"] == "IN_PROGRESS"
    assert doc.get("archived_at") is not None
    assert doc.get("archived_by") == admin_user.username


@pytest.mark.asyncio
async def test_active_and_archived_ticket_queries_are_segregated(client_with_admin):
    """Verifies that GET /support/tickets filters active vs archived tickets correctly."""
    ac, admin_user, mock_db = client_with_admin

    # Clear and insert 1 active ticket and 1 archived ticket
    await mock_db.support_tickets.delete_many({})

    active_tix = SupportTicket(
        id="AMT-ACT01",
        ticket_id="AMT-ACT01",
        name="Active Player",
        email="active@example.com",
        category="TECHNICAL",
        description="Cannot connect to server",
        status="OPEN",
        is_archived=False,
    )
    archived_tix = SupportTicket(
        id="AMT-ARC01",
        ticket_id="AMT-ARC01",
        name="Archived Player",
        email="archived@example.com",
        category="ACCOUNT",
        description="Old inquiry from last month",
        status="RESOLVED",
        is_archived=True,
        archived_at=datetime.now(timezone.utc).isoformat(),
        archived_by=admin_user.username,
    )
    await mock_db.support_tickets.insert_one(active_tix.to_mongo())
    await mock_db.support_tickets.insert_one(archived_tix.to_mongo())

    # Query Active Tickets (is_archived=false)
    res_active = await ac.get("/api/v1/support/tickets?is_archived=false")
    assert res_active.status_code == 200
    active_data = res_active.json()
    assert active_data["total"] == 1
    assert active_data["tickets"][0]["ticket_id"] == "AMT-ACT01"

    # Query Archived Tickets (is_archived=true)
    res_archived = await ac.get("/api/v1/support/tickets?is_archived=true")
    assert res_archived.status_code == 200
    archived_data = res_archived.json()
    assert archived_data["total"] == 1
    assert archived_data["tickets"][0]["ticket_id"] == "AMT-ARC01"
    assert archived_data["tickets"][0]["is_archived"] is True
    assert archived_data["tickets"][0]["status"] == "RESOLVED"

    # Query Counts endpoint
    res_counts = await ac.get("/api/v1/support/tickets/counts")
    assert res_counts.status_code == 200
    counts = res_counts.json()
    assert counts["active"] == 1
    assert counts["archived"] == 1
    assert counts["total"] == 2


@pytest.mark.asyncio
async def test_unarchive_support_ticket_restores_to_active(client_with_admin):
    """Verifies that unarchiving/restoring a ticket resets is_archived=False, clears archive timestamps, and retains previous status."""
    ac, admin_user, mock_db = client_with_admin

    archived_tix = SupportTicket(
        id="AMT-RESTORE01",
        ticket_id="AMT-RESTORE01",
        name="Rohan Sharma",
        email="rohan@example.com",
        category="TOURNAMENT",
        description="Disputed match result in Quarterfinals",
        status="RESOLVED",
        is_archived=True,
        archived_at=datetime.now(timezone.utc).isoformat(),
        archived_by=admin_user.username,
    )
    await mock_db.support_tickets.insert_one(archived_tix.to_mongo())

    # Restore ticket
    res = await ac.post("/api/v1/support/tickets/AMT-RESTORE01/unarchive")
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["is_archived"] is False
    assert data["status"] == "RESOLVED"  # Status must remain RESOLVED, NOT mutated to OPEN

    # Verify DB persistence
    doc = await mock_db.support_tickets.find_one({"_id": "AMT-RESTORE01"})
    assert doc["is_archived"] is False
    assert doc["status"] == "RESOLVED"
    assert doc.get("archived_at") is None
    assert doc.get("archived_by") is None
    assert doc.get("unarchived_by") == admin_user.username

    # Now verify it appears in active query again
    res_active = await ac.get("/api/v1/support/tickets?is_archived=false")
    active_ids = [t["ticket_id"] for t in res_active.json()["tickets"]]
    assert "AMT-RESTORE01" in active_ids


@pytest.mark.asyncio
async def test_legacy_datetime_archived_tickets_and_user_groups_render_cleanly(client_with_admin):
    """Archived tickets with datetime fields or nullable metadata serialize without 500s in list and user-groups endpoints."""
    ac, admin_user, mock_db = client_with_admin

    now_dt = datetime.now(timezone.utc)
    await mock_db.support_tickets.insert_one({
        "_id": "AMT-LEG-ARC1",
        "ticket_id": "AMT-LEG-ARC1",
        "name": None,
        "email": None,
        "user_id": None,
        "category": None,
        "description": "Legacy archived thread",
        "status": "ARCHIVED",
        "is_archived": True,
        "archived_at": now_dt,
        "resolved_at": now_dt,
        "last_message_at": now_dt,
        "created_at": now_dt,
        "updated_at": now_dt,
        "messages": [
            {
                "id": "m1",
                "ticket_id": "AMT-LEG-ARC1",
                "sender_name": "Contender",
                "sender_role": "USER",
                "message": "Need help with archived bracket",
                "created_at": now_dt,
            }
        ],
        "logs": [
            {
                "id": "l1",
                "action": "ARCHIVED",
                "timestamp": now_dt,
                "actor": admin_user.username,
                "actor_role": "SUPER_ADMIN",
                "details": "Archived old thread",
            }
        ],
    })

    res_list = await ac.get("/api/v1/support/tickets?is_archived=true")
    assert res_list.status_code == 200, res_list.text
    list_data = res_list.json()
    assert list_data["total"] == 1
    ticket = list_data["tickets"][0]
    assert ticket["ticket_id"] == "AMT-LEG-ARC1"
    assert ticket["is_archived"] is True
    assert len(ticket["messages"]) == 1
    assert isinstance(ticket["archived_at"], str)

    res_groups = await ac.get("/api/v1/support/users-with-tickets?is_archived=true")
    assert res_groups.status_code == 200, res_groups.text
    groups = res_groups.json()
    assert len(groups) == 1
    assert groups[0]["_id"] is not None
    assert groups[0]["tickets"][0]["ticket_id"] == "AMT-LEG-ARC1"


@pytest.mark.asyncio
async def test_update_profile_username_excludes_objectid_and_clerk_id_from_conflict(mock_db):
    """Updating username on first attempt must not 409 against the current user's own ObjectId or clerk_user_id doc."""
    from bson import ObjectId

    oid = ObjectId()
    clerk_id = "clerk_mobile_first_try"
    await mock_db.users.insert_one({
        "_id": oid,
        "clerk_user_id": clerk_id,
        "email": "mobileuser@example.com",
        "username": "MobileAce",
        "username_lower": "mobileace",
        "display_name": "Mobile Ace",
        "role": "PLAYER",
        "has_chosen_username": False,
        "needs_username": True,
    })

    current_user = User(
        id=str(oid),
        clerk_user_id=clerk_id,
        email="mobileuser@example.com",
        username="MobileAce",
        display_name="Mobile Ace",
        role="PLAYER",
        has_chosen_username=False,
        needs_username=True,
    )
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            res = await ac.patch(
                "/api/v1/auth/me",
                json={"username": "MobileAce", "display_name": "Mobile Ace"},
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["username"] == "MobileAce"
            assert body["has_chosen_username"] is True
            assert body["needs_username"] is False

            saved = await mock_db.users.find_one({"_id": oid})
            assert saved["username"] == "MobileAce"
            assert saved["has_chosen_username"] is True
            assert saved["needs_username"] is False
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_support_attachments_user_reply_and_access_control(mock_db, tmp_path, monkeypatch):
    """Users can upload attachments, scan them to clean, attach them to tickets and replies, and fetch on demand with owner/admin RBAC."""
    from app.api.deps import get_current_user_optional
    from app.services.attachment_scanner_client import UnixSocketScannerClient, ScannerScanResult
    from app.services.attachment_scan_orchestrator import scan_attachment_once
    from app.services.attachment_storage import get_attachment_dirs, move_attachment_atomic, safe_attachment_path

    monkeypatch.setattr(settings, "ATTACHMENT_STORAGE_ROOT", str(tmp_path / "attachments"))

    class _MockCleanScanner(UnixSocketScannerClient):
        async def scan_attachment(self, *, attachment_id: str, expected_sha256: str, expected_size_bytes: int) -> ScannerScanResult:
            dirs = get_attachment_dirs()
            q_path = safe_attachment_path(dirs.quarantine, attachment_id)
            c_path = safe_attachment_path(dirs.clean, attachment_id)
            move_attachment_atomic(q_path, c_path)
            return ScannerScanResult(
                verdict="clean",
                reason_code="SCAN_CLEAN",
                verified_sha256=expected_sha256,
                verified_size_bytes=expected_size_bytes,
            )

    scanner = _MockCleanScanner()

    player = User(
        id="player_att_1",
        clerk_user_id="clerk_player_att_1",
        email="player1@example.com",
        username="BladeRunner",
        display_name="Blade Runner",
        role="PLAYER",
    )
    other_player = User(
        id="player_other_2",
        clerk_user_id="clerk_other_2",
        email="other@example.com",
        username="Outsider",
        display_name="Outsider",
        role="PLAYER",
    )
    admin_user = User(
        id="admin_att_1",
        clerk_user_id="clerk_admin_att_1",
        email="admin@ametheus.gg",
        username="super_arbiter",
        display_name="Super Arbiter",
        role="SUPER_ADMIN",
    )

    active_user = {"user": player}
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: active_user["user"]
    app.dependency_overrides[get_current_user_optional] = lambda: active_user["user"]

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Upload screenshot attachment -> starts as pending_scan
            upload_res = await ac.post(
                "/api/v1/support/attachments",
                files={"file": ("utr_proof.png", b"\x89PNG\r\n\x1a\nfakeimgdata", "image/png")},
            )
            assert upload_res.status_code == 201, upload_res.text
            att1 = upload_res.json()
            assert att1["filename"] == "utr_proof.png"
            assert att1["scan_status"] == "pending_scan"
            assert att1["url"] == f"/api/v1/support/attachments/{att1['id']}"

            # Hard gate blocks download while still pending_scan
            pending_dl = await ac.get(att1["url"])
            assert pending_dl.status_code == 409

            # Run clean scan promotion
            await scan_attachment_once(mock_db, att1["id"], scanner_client=scanner)

            # 2. Create support ticket with attachment
            create_res = await ac.post(
                "/api/v1/support/tickets",
                json={
                    "name": "Blade Runner",
                    "email": "player1@example.com",
                    "category": "PAYMENT",
                    "subject": "Deposit Proof",
                    "description": "See attached screenshot.",
                    "attachments": [att1],
                },
            )
            assert create_res.status_code == 201, create_res.text
            tid = create_res.json()["ticket_id"]

            # 3. Upload log file & post user follow-up reply in thread
            log_res = await ac.post(
                "/api/v1/support/attachments",
                files={"file": ("client.log", b"INFO started client\n", "text/plain")},
            )
            assert log_res.status_code == 201, log_res.text
            att2 = log_res.json()
            await scan_attachment_once(mock_db, att2["id"], scanner_client=scanner)

            reply_res = await ac.post(
                f"/api/v1/support/my-tickets/{tid}/reply",
                json={"message": "Added client log too.", "attachments": [att2]},
            )
            assert reply_res.status_code == 200, reply_res.text
            thread_data = reply_res.json()
            assert thread_data["user_handle"] == "BladeRunner"
            assert thread_data["status"] == "WAITING_FOR_ADMIN"
            assert len(thread_data["messages"][0]["attachments"]) == 1
            assert thread_data["messages"][-1]["attachments"][0]["filename"] == "client.log"
            assert thread_data["messages"][-1]["attachments"][0]["scan_status"] == "clean"

            # 4. Owner can download clean attachment
            dl_owner = await ac.get(att2["url"])
            assert dl_owner.status_code == 200
            assert dl_owner.content == b"INFO started client\n"

            # 5. Another unrelated player is denied (403)
            active_user["user"] = other_player
            dl_other = await ac.get(att2["url"])
            assert dl_other.status_code == 403
            t_other = await ac.get(f"/api/v1/support/my-tickets/{tid}")
            assert t_other.status_code == 403

            # 6. Admin can fetch clean attachment on demand
            active_user["user"] = admin_user
            dl_admin = await ac.get(att1["url"])
            assert dl_admin.status_code == 200
            assert dl_admin.content == b"\x89PNG\r\n\x1a\nfakeimgdata"
    finally:
        app.dependency_overrides.clear()
