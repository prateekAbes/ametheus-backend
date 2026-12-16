import email
import pytest

from app.core.config import Settings, settings
import app.services.email_service as email_srv
from app.services.email_service import (
    EmailType,
    get_identity_config,
    get_inbound_reply_to,
    get_official_reply_to,
    resolve_email_identity,
    send_admin_ticket_notification_email,
    send_credentials_release_email,
    send_email_by_type,
    send_match_roster_notification_email,
    send_noreply_email,
    send_notification_email,
    send_official_announcement_to_recipient,
    send_official_email,
    send_security_alert_email,
    send_support_email,
    send_support_email_threaded,
    send_ticket_confirmation_email,
    validate_email_configuration,
)


def _install_fake_smtp(monkeypatch):
    sent_messages = []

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
            sent_messages.append({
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
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "super_secret_smtp_password")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp-relay.brevo.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    return sent_messages


@pytest.mark.asyncio
async def test_all_categories_actual_mime_headers_and_dynamic_env_isolation(monkeypatch):
    """
    Verifies real outgoing MIME headers across Support, No-Reply, and Official emails,
    and ensures changing either env var changes only that category's Reply-To.
    """
    sent = _install_fake_smtp(monkeypatch)

    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", "support.inbound@ametheus.games")
    monkeypatch.setattr(settings, "OFFICIAL_REPLY_TO_EMAIL", "support@ametheus.games")
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", "support@ametheus.games")
    monkeypatch.setattr(settings, "SUPPORT_EMAIL_NAME", "Ametheus Support")
    monkeypatch.setattr(settings, "NOREPLY_EMAIL", "noreply@ametheus.games")
    monkeypatch.setattr(settings, "NOREPLY_EMAIL_NAME", "Ametheus")
    monkeypatch.setattr(settings, "OFFICIAL_EMAIL", "official@ametheus.games")
    monkeypatch.setattr(settings, "OFFICIAL_EMAIL_NAME", "Ametheus")

    # 1. Support emails -> From: support@ametheus.games, Reply-To: INBOUND_REPLY_TO_EMAIL
    ok, err = await send_support_email(
        to_email="player@example.com",
        subject="Support Direct Response",
        text_content="Support plain text",
        html_content="<p>Support html</p>",
    )
    assert ok is True and err is None

    ok, err, _ = await send_support_email_threaded(
        to_email="player@example.com",
        subject="Re: [Ticket AMT-1] Support Thread",
        text_content="Threaded support reply",
        html_content="<p>Threaded support reply</p>",
        in_reply_to="<AMT-INIT@ametheus.games>",
    )
    assert ok is True and err is None

    # 2. No-Reply emails -> From: noreply@ametheus.games, Reply-To: INBOUND_REPLY_TO_EMAIL
    ok, err, _ = await send_ticket_confirmation_email({
        "ticket_id": "AMT-1",
        "name": "Player",
        "email": "player@example.com",
        "category": "PAYMENT",
        "description": "Ticket description",
    })
    assert ok is True and err is None

    ok, err = await send_notification_email(
        recipient="player@example.com",
        user_name="Player",
        title="Notice",
        message="Tournament check-in opens soon.",
    )
    assert ok is True and err is None

    ok, err = await send_security_alert_email(
        to_email="player@example.com",
        user_name="Player",
        client_ip="203.0.113.5",
        device_info="Chrome",
        timestamp_str="2026-12-08 22:00 UTC",
    )
    assert ok is True and err is None

    ok, err = await send_match_roster_notification_email(
        to_email="player@example.com",
        leader_name="Leader",
        tournament_title="Cup",
        game_name="Valorant",
        round_name="Round 1",
        match_number=1,
        team_name="Alpha",
        opponent_name="Bravo",
        scheduled_date="2026-12-10",
        scheduled_time="19:00 IST",
        match_id="M1",
    )
    assert ok is True and err is None

    ok, err = await send_credentials_release_email(
        to_email="player@example.com",
        recipient_name="Player",
        tournament_title="Cup",
        round_or_match_name="Round 1",
        room_id="R-99",
    )
    assert ok is True and err is None

    ok, err = await send_noreply_email(
        to_email="player@example.com",
        subject="Automated System Notice",
        text_content="Automated body",
        html_content="<p>Automated body</p>",
    )
    assert ok is True and err is None

    # 3. Official emails -> From: official@ametheus.games, Reply-To: OFFICIAL_REPLY_TO_EMAIL
    ok, err = await send_official_announcement_to_recipient(
        to_email="player@example.com",
        subject="Official Announcement",
        message="Official platform rules update.",
    )
    assert ok is True and err is None

    ok, err = await send_official_email(
        to_email="partner@example.com",
        subject="Official Partner Letter",
        text_content="Official text",
        html_content="<p>Official html</p>",
    )
    assert ok is True and err is None

    ok, err, _ = await send_email_by_type(
        email_type=EmailType.ORGANIZER_COMMUNICATION,
        recipient="org@example.com",
        subject="Organizer Comms",
        text_content="Organizer text",
        html_content="<p>Organizer html</p>",
    )
    assert ok is True and err is None

    assert len(sent) == 11

    # Inspect actual MIME headers for Support (first 2)
    for entry in sent[0:2]:
        msg = entry["parsed"]
        assert msg.get_all("From") == ["Ametheus Support <support@ametheus.games>"]
        assert msg.get_all("Reply-To") == ["support.inbound@ametheus.games"]

    # Inspect actual MIME headers for No-Reply (next 6)
    for entry in sent[2:8]:
        msg = entry["parsed"]
        assert msg.get_all("From") == ["Ametheus <noreply@ametheus.games>"]
        assert msg.get_all("Reply-To") == ["support.inbound@ametheus.games"]

    # Inspect actual MIME headers for Official (last 3)
    for entry in sent[8:11]:
        msg = entry["parsed"]
        assert msg.get_all("From") == ["Ametheus <official@ametheus.games>"]
        assert msg.get_all("Reply-To") == ["support@ametheus.games"]

    # Admin ticket alert uses official sender + inbound support Reply-To
    sent.clear()
    ok, err = await send_admin_ticket_notification_email(
        ticket={"ticket_id": "AMT-2", "name": "User", "email": "u@example.com", "category": "GENERAL", "description": "Help"},
        admin_recipient="desk@ametheus.games",
    )
    assert ok is True and err is None
    alert_msg = sent[0]["parsed"]
    assert alert_msg.get_all("From") == ["Ametheus <official@ametheus.games>"]
    assert alert_msg.get_all("Reply-To") == ["support.inbound@ametheus.games"]

    # Dynamic swap test A: Change ONLY INBOUND_REPLY_TO_EMAIL
    sent.clear()
    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", "inbound-v2@ametheus.games")
    await send_support_email(to_email="u@example.com", subject="Sup", text_content="S", html_content="<p>S</p>")
    await send_noreply_email(to_email="u@example.com", subject="No", text_content="N", html_content="<p>N</p>")
    await send_official_announcement_to_recipient(to_email="u@example.com", subject="Off", message="O")

    assert sent[0]["parsed"].get_all("Reply-To") == ["inbound-v2@ametheus.games"]
    assert sent[1]["parsed"].get_all("Reply-To") == ["inbound-v2@ametheus.games"]
    assert sent[2]["parsed"].get_all("Reply-To") == ["support@ametheus.games"]  # unchanged!

    # Dynamic swap test B: Change ONLY OFFICIAL_REPLY_TO_EMAIL
    sent.clear()
    monkeypatch.setattr(settings, "OFFICIAL_REPLY_TO_EMAIL", "official-desk@ametheus.games")
    await send_support_email(to_email="u@example.com", subject="Sup", text_content="S", html_content="<p>S</p>")
    await send_noreply_email(to_email="u@example.com", subject="No", text_content="N", html_content="<p>N</p>")
    await send_official_announcement_to_recipient(to_email="u@example.com", subject="Off", message="O")

    assert sent[0]["parsed"].get_all("Reply-To") == ["inbound-v2@ametheus.games"]  # unchanged!
    assert sent[1]["parsed"].get_all("Reply-To") == ["inbound-v2@ametheus.games"]  # unchanged!
    assert sent[2]["parsed"].get_all("Reply-To") == ["official-desk@ametheus.games"]


def test_missing_or_invalid_reply_to_env_fails_loudly_without_fallback_or_secrets(monkeypatch):
    """
    Ensures missing or invalid INBOUND_REPLY_TO_EMAIL / OFFICIAL_REPLY_TO_EMAIL never
    falls back to hardcoded addresses and raises clear errors without exposing secrets.
    """
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "SECRET_PASSWORD_SHOULD_NOT_LEAK")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_secret_should_not_leak")
    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", None)
    monkeypatch.setattr(settings, "OFFICIAL_REPLY_TO_EMAIL", None)

    with pytest.raises(RuntimeError) as exc_inb:
        get_inbound_reply_to()
    assert "INBOUND_REPLY_TO_EMAIL" in str(exc_inb.value)
    assert "SECRET_PASSWORD_SHOULD_NOT_LEAK" not in str(exc_inb.value)

    with pytest.raises(RuntimeError) as exc_off:
        get_official_reply_to()
    assert "OFFICIAL_REPLY_TO_EMAIL" in str(exc_off.value)

    with pytest.raises(RuntimeError):
        resolve_email_identity(EmailType.SUPPORT_ADMIN_REPLY)
    with pytest.raises(RuntimeError):
        resolve_email_identity(EmailType.USER_PLATFORM_NOTIFICATION)
    with pytest.raises(RuntimeError):
        resolve_email_identity(EmailType.OFFICIAL_PLATFORM_ANNOUNCEMENT)
    with pytest.raises(RuntimeError):
        get_identity_config("support")

    # Invalid format rejected cleanly
    monkeypatch.setattr(settings, "INBOUND_REPLY_TO_EMAIL", "not-an-email")
    with pytest.raises(RuntimeError) as exc_bad:
        get_inbound_reply_to()
    assert "Invalid email configuration: INBOUND_REPLY_TO_EMAIL" in str(exc_bad.value)

    # Startup validation catches missing config cleanly without leaking secrets
    status = validate_email_configuration(raise_on_error=False)
    assert status["inbound_reply_to"] is False
    assert status["official_reply_to"] is False

    with pytest.raises(RuntimeError) as exc_start:
        validate_email_configuration(raise_on_error=True)
    assert "INBOUND_REPLY_TO_EMAIL" in str(exc_start.value)
    assert "OFFICIAL_REPLY_TO_EMAIL" in str(exc_start.value)
    assert "SECRET_PASSWORD_SHOULD_NOT_LEAK" not in str(exc_start.value)


def test_settings_loads_both_reply_to_vars_from_env(monkeypatch):
    """Verify Settings has ONLY INBOUND_REPLY_TO_EMAIL and OFFICIAL_REPLY_TO_EMAIL and reads from env."""
    monkeypatch.setenv("INBOUND_REPLY_TO_EMAIL", "custom.inbound@ametheus.games")
    monkeypatch.setenv("OFFICIAL_REPLY_TO_EMAIL", "custom.official@ametheus.games")

    loaded = Settings(_env_file=None)
    assert loaded.INBOUND_REPLY_TO_EMAIL == "custom.inbound@ametheus.games"
    assert loaded.OFFICIAL_REPLY_TO_EMAIL == "custom.official@ametheus.games"
    assert not hasattr(loaded, "SUPPORT_REPLY_TO")
    assert not hasattr(loaded, "NOREPLY_REPLY_TO")
    assert not hasattr(loaded, "OFFICIAL_REPLY_TO")
    assert not hasattr(loaded, "SUPPORT_INBOUND_EMAIL")
    assert not hasattr(loaded, "EMAIL_REPLY_TO")
