"""
Comprehensive regression tests for:
1. Archived Support Tickets retrieval, search, pagination, user/admin RBAC,
   unarchiving, and preservation of messages & attachments.
2. No-Reply Email Reply-To header correction (support.inbound@ametheus.games)
   while preserving existing From/Sender identities and unrelated routing.
"""
import email
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from mongomock_motor import AsyncMongoMockClient

from app.main import app
from app.core.config import settings
from app.core.database import get_db
from app.api.deps import get_current_user, get_current_user_optional, require_organizer
from app.models.user import User
from app.models.support import SupportTicket, SupportMessage, SupportAttachment
import app.services.email_service as email_srv
from app.services.email_service import (
    EmailType,
    resolve_email_identity,
    send_ticket_confirmation_email,
    send_notification_email,
    send_security_alert_email,
    send_match_roster_notification_email,
    send_credentials_release_email,
    send_support_email_threaded,
    send_official_announcement_to_recipient,
    send_test_email,
    _send_identity_smtp_sync,
)


@pytest.fixture
def mock_db():
    client = AsyncMongoMockClient()
    return client["test_prod_fixes_db"]


# =====================================================================
# PART 1: ARCHIVED SUPPORT TICKETS END-TO-END REGRESSION TESTS
# =====================================================================

@pytest.mark.asyncio
async def test_archived_tickets_search_pagination_messages_and_permissions(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db

    admin_user = User(
        id="admin_01",
        clerk_user_id="clerk_admin_01",
        email="admin@ametheus.gg",
        username="root_arbiter",
        role="SUPER_ADMIN",
    )
    player_a = User(
        id="player_a",
        clerk_user_id="clerk_player_a",
        email="playera@example.com",
        username="PlayerAlpha",
        role="PLAYER",
    )
    player_b = User(
        id="player_b",
        clerk_user_id="clerk_player_b",
        email="playerb@example.com",
        username="PlayerBravo",
        role="PLAYER",
    )

    await mock_db.users.insert_many([
        admin_user.to_mongo(),
        player_a.to_mongo(),
        player_b.to_mongo(),
    ])

    base_dt = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)

    # Seed 5 tickets for player_a (3 archived, 2 active) and 2 archived tickets for player_b
    tickets = []
    for idx in range(5):
        tid = f"AMT-PA-0{idx+1}"
        is_arch = idx < 3
        ts = (base_dt + timedelta(minutes=idx)).isoformat()
        att = SupportAttachment(
            id=f"att_{idx+1}",
            filename=f"proof_{idx+1}.png",
            content_type="image/png",
            size=2048,
            url=f"https://cdn.ametheus.games/proof_{idx+1}.png",
        )
        msg = SupportMessage(
            id=f"msg_init_{idx+1}",
            ticket_id=tid,
            sender_id="player_a",
            sender_name="PlayerAlpha",
            sender_email="playera@example.com",
            message=f"Player A ticket body #{idx+1}",
            attachments=[att],
            created_at=ts,
        )
        tickets.append(
            SupportTicket(
                id=tid,
                ticket_id=tid,
                user_id="player_a",
                name="PlayerAlpha",
                email="playera@example.com",
                category="PAYMENT",
                description=f"Player A issue #{idx+1}",
                status="RESOLVED" if is_arch else "OPEN",
                is_archived=is_arch,
                archived_at=ts if is_arch else None,
                archived_by="root_arbiter" if is_arch else None,
                messages=[msg],
                created_at=ts,
                updated_at=ts,
            ).to_mongo()
        )
        # Also insert a standalone reply with attachment in db.support_messages for AMT-PA-01
        if idx == 0:
            reply_msg = SupportMessage(
                id="msg_standalone_reply_01",
                ticket_id=tid,
                sender_id="admin_01",
                sender_name="Admin Arbiter",
                sender_role="ADMIN",
                message_type="ADMIN",
                direction="outbound",
                message="Verified your UTR receipt.",
                attachments=[
                    SupportAttachment(
                        id="att_admin_01",
                        filename="receipt_verified.pdf",
                        content_type="application/pdf",
                        size=4096,
                        url="https://cdn.ametheus.games/receipt_verified.pdf",
                    )
                ],
                created_at=(base_dt + timedelta(minutes=10)).isoformat(),
            ).to_mongo()
            await mock_db.support_messages.insert_one(reply_msg)

    for idx in range(2):
        tid = f"AMT-PB-0{idx+1}"
        ts = (base_dt + timedelta(hours=1, minutes=idx)).isoformat()
        tickets.append(
            SupportTicket(
                id=tid,
                ticket_id=tid,
                user_id="player_b",
                name="PlayerBravo",
                email="playerb@example.com",
                category="ACCOUNT",
                description=f"Player B archived issue #{idx+1}",
                status="CLOSED",
                is_archived=True,
                archived_at=ts,
                archived_by="root_arbiter",
                created_at=ts,
                updated_at=ts,
            ).to_mongo()
        )

    await mock_db.support_tickets.insert_many(tickets)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # 1. Admin checks counts (5 archived total, 2 active total)
        app.dependency_overrides[get_current_user] = lambda: admin_user
        app.dependency_overrides[require_organizer] = lambda: admin_user

        c_res = await ac.get("/api/v1/support/tickets/counts")
        assert c_res.status_code == 200
        assert c_res.json() == {"active": 2, "archived": 5, "total": 7}

        # 2. Admin searches inside Archived tickets — MUST NOT leak active tickets!
        search_arch = await ac.get("/api/v1/support/tickets?is_archived=true&search=Player+A")
        assert search_arch.status_code == 200
        s_data = search_arch.json()
        assert s_data["total"] == 3
        assert {t["ticket_id"] for t in s_data["tickets"]} == {"AMT-PA-01", "AMT-PA-02", "AMT-PA-03"}
        for t in s_data["tickets"]:
            assert t["is_archived"] is True

        # 3. Admin searches inside User Groups (users-with-tickets) while Archived — MUST NOT leak active!
        grp_arch = await ac.get("/api/v1/support/users-with-tickets?is_archived=true&search=playera")
        assert grp_arch.status_code == 200
        g_data = grp_arch.json()
        assert len(g_data) == 1
        assert {t["ticket_id"] for t in g_data[0]["tickets"]} == {"AMT-PA-01", "AMT-PA-02", "AMT-PA-03"}

        # 4. Pagination over all 5 archived tickets (limit=2, skip=0,2,4)
        p1 = await ac.get("/api/v1/support/tickets?is_archived=true&limit=2&skip=0")
        p2 = await ac.get("/api/v1/support/tickets?is_archived=true&limit=2&skip=2")
        p3 = await ac.get("/api/v1/support/tickets?is_archived=true&limit=2&skip=4")
        assert p1.status_code == 200 and p2.status_code == 200 and p3.status_code == 200
        assert p1.json()["total"] == 5
        ids_p1 = [t["ticket_id"] for t in p1.json()["tickets"]]
        ids_p2 = [t["ticket_id"] for t in p2.json()["tickets"]]
        ids_p3 = [t["ticket_id"] for t in p3.json()["tickets"]]
        assert len(ids_p1) == 2 and len(ids_p2) == 2 and len(ids_p3) == 1
        all_paginated = ids_p1 + ids_p2 + ids_p3
        assert len(set(all_paginated)) == 5  # No duplicates or missing tickets across pages

        # 5. Verify AMT-PA-01 preserves BOTH embedded attachment and standalone hydrated reply attachment
        pa1 = next(t for t in s_data["tickets"] if t["ticket_id"] == "AMT-PA-01")
        assert len(pa1["messages"]) == 2
        assert pa1["messages"][0]["attachments"][0]["filename"] == "proof_1.png"
        assert pa1["messages"][1]["attachments"][0]["filename"] == "receipt_verified.pdf"
        assert pa1["messages"][1]["sender_role"] == "ADMIN"

        # 6. Player A permissions: can view own archived tickets via /my-tickets?is_archived=true,
        #    cannot see Player B's tickets, and gets 403 on admin endpoints!
        app.dependency_overrides[get_current_user] = lambda: player_a
        app.dependency_overrides.pop(require_organizer, None)

        pa_admin_forbidden = await ac.get("/api/v1/support/tickets?is_archived=true")
        assert pa_admin_forbidden.status_code == 403

        pa_arch = await ac.get("/api/v1/support/my-tickets?is_archived=true")
        assert pa_arch.status_code == 200
        pa_arch_ids = {t["ticket_id"] for t in pa_arch.json()}
        assert pa_arch_ids == {"AMT-PA-01", "AMT-PA-02", "AMT-PA-03"}
        # Check messages & attachments preserved for user view
        pa_arch_1 = next(t for t in pa_arch.json() if t["ticket_id"] == "AMT-PA-01")
        assert len(pa_arch_1["messages"]) == 2
        assert pa_arch_1["messages"][1]["attachments"][0]["filename"] == "receipt_verified.pdf"

        pa_active = await ac.get("/api/v1/support/my-tickets?is_archived=false")
        assert pa_active.status_code == 200
        assert {t["ticket_id"] for t in pa_active.json()} == {"AMT-PA-04", "AMT-PA-05"}

        # 7. Admin unarchives AMT-PA-01 -> returns to active for both Admin & Player A
        app.dependency_overrides[get_current_user] = lambda: admin_user
        app.dependency_overrides[require_organizer] = lambda: admin_user
        unarch = await ac.post("/api/v1/support/tickets/AMT-PA-01/unarchive")
        assert unarch.status_code == 200
        assert unarch.json()["is_archived"] is False

        app.dependency_overrides[get_current_user] = lambda: player_a
        app.dependency_overrides.pop(require_organizer, None)
        pa_arch_after = await ac.get("/api/v1/support/my-tickets?is_archived=true")
        pa_active_after = await ac.get("/api/v1/support/my-tickets?is_archived=false")
        assert {t["ticket_id"] for t in pa_arch_after.json()} == {"AMT-PA-02", "AMT-PA-03"}
        assert {t["ticket_id"] for t in pa_active_after.json()} == {"AMT-PA-01", "AMT-PA-04", "AMT-PA-05"}

    app.dependency_overrides.clear()


# =====================================================================
# PART 2: NO-REPLY EMAIL REPLY-TO & MIME HEADER VERIFICATION
# =====================================================================

@pytest.mark.asyncio
async def test_noreply_reply_to_and_actual_mime_headers(monkeypatch):
    """
    Verifies:
    - settings.NOREPLY_REPLY_TO == 'support.inbound@ametheus.games'
    - Every no-reply email flow produces exact MIME headers:
      From: Ametheus <noreply@ametheus.games>
      Reply-To: support.inbound@ametheus.games (single header, no duplicates)
    - Unrelated identities (SUPPORT_ADMIN_REPLY -> support@inbound.ametheus.games,
      OFFICIAL -> official@ametheus.games) remain unchanged.
    """
    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", "support.inbound@ametheus.games")
    monkeypatch.setattr(settings, "OFFICIAL_REPLY_TO_EMAIL", "support@ametheus.games")
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", "support@ametheus.games")
    monkeypatch.setattr(settings, "SUPPORT_EMAIL_NAME", "Ametheus Support")
    monkeypatch.setattr(settings, "NOREPLY_EMAIL", "noreply@ametheus.games")
    monkeypatch.setattr(settings, "NOREPLY_EMAIL_NAME", "Ametheus")
    monkeypatch.setattr(settings, "OFFICIAL_EMAIL", "official@ametheus.games")
    monkeypatch.setattr(settings, "OFFICIAL_EMAIL_NAME", "Ametheus")

    assert settings.NOREPLY_EMAIL == "noreply@ametheus.games"
    assert settings.INBOUND_REPLY_TO_EMAIL == "support.inbound@ametheus.games"
    assert settings.SUPPORT_EMAIL == "support@ametheus.games"
    assert settings.OFFICIAL_REPLY_TO_EMAIL == "support@ametheus.games"

    sent_raw_messages = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=12):
            self.host = host
            self.port = port

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, user, pwd):
            pass

        def sendmail(self, envelope_from, to_addrs, msg_str):
            sent_raw_messages.append({
                "envelope_from": envelope_from,
                "to_addrs": to_addrs,
                "raw": msg_str,
                "parsed": email.message_from_string(msg_str),
            })

        def quit(self):
            pass

    monkeypatch.setattr(email_srv.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_USERNAME", "brevo_user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "brevo_pass")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp-relay.brevo.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)

    # 1. Support Ticket Confirmation (noreply)
    ok, err, _ = await send_ticket_confirmation_email({
        "ticket_id": "AMT-HDR01",
        "name": "Header Tester",
        "email": "player@example.com",
        "category": "PAYMENT",
        "description": "Verify headers",
    })
    assert ok is True and err is None

    # 2. User Platform Notification (wallet/payment/tournament notification via noreply)
    ok, err = await send_notification_email(
        recipient="player@example.com",
        user_name="Header Tester",
        title="Wallet Deposit Verified",
        message="INR 500 credited to wallet.",
        notification_type="WALLET",
    )
    assert ok is True and err is None

    # 3. Security Login Alert (noreply)
    ok, err = await send_security_alert_email(
        to_email="player@example.com",
        user_name="Header Tester",
        client_ip="203.0.113.10",
        device_info="Chrome / Windows",
        timestamp_str="2026-12-08 21:00 UTC",
    )
    assert ok is True and err is None

    # 4. Match Roster Notification (noreply)
    ok, err = await send_match_roster_notification_email(
        to_email="player@example.com",
        leader_name="Header Tester",
        tournament_title="Winter Cup",
        game_name="Valorant",
        round_name="Quarterfinals",
        match_number=1,
        team_name="Alpha",
        opponent_name="Bravo",
        scheduled_date="2026-12-10",
        scheduled_time="19:00 IST",
        match_id="M-01",
    )
    assert ok is True and err is None

    # 5. Match Credentials Release Email (noreply)
    ok, err = await send_credentials_release_email(
        to_email="player@example.com",
        recipient_name="Header Tester",
        tournament_title="Winter Cup",
        round_or_match_name="Quarterfinals",
        room_id="ROOM123",
        room_password="PASS456",
    )
    assert ok is True and err is None

    # 6. Noreply SMTP Diagnostic
    diag_res = await send_test_email(to_email="player@example.com", service="noreply")
    assert diag_res.success is True

    assert len(sent_raw_messages) == 6
    for idx, entry in enumerate(sent_raw_messages):
        msg = entry["parsed"]
        assert entry["envelope_from"] == "noreply@ametheus.games"
        assert msg.get_all("From") == ["Ametheus <noreply@ametheus.games>"]
        assert msg.get_all("Reply-To") == ["support.inbound@ametheus.games"], f"Flow #{idx+1} had wrong Reply-To: {msg.get_all('Reply-To')}"

    # 7. Confirm unrelated flows remain unchanged!
    sent_raw_messages.clear()
    await send_support_email_threaded(
        to_email="player@example.com",
        subject="Re: [Ticket AMT-HDR01] Support Update",
        text_content="Admin reply text",
        html_content="<p>Admin reply text</p>",
        in_reply_to="<AMT-HDR01@ametheus.games>",
    )
    await send_official_announcement_to_recipient(
        to_email="player@example.com",
        subject="Official Update",
        message="Season schedule published.",
    )
    assert len(sent_raw_messages) == 2

    support_msg = sent_raw_messages[0]["parsed"]
    assert support_msg.get_all("From") == ["Ametheus Support <support@ametheus.games>"]
    assert support_msg.get_all("Reply-To") == ["support.inbound@ametheus.games"]

    official_msg = sent_raw_messages[1]["parsed"]
    assert official_msg.get_all("From") == ["Ametheus <official@ametheus.games>"]
    assert official_msg.get_all("Reply-To") == ["support@ametheus.games"]
