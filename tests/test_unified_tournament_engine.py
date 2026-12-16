import asyncio
import math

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
    return client["ametheus_unified_tournament_engine_test"]


@pytest_asyncio.fixture
async def client(mock_db):
    app.dependency_overrides[get_db] = lambda: mock_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as ac:
        yield ac
    app.dependency_overrides.clear()


def _headers(user_id: str, role: str):
    tok = create_access_token({"sub": user_id, "role": role})
    return {"Authorization": f"Bearer {tok}"}


async def _seed_admin_game_and_players(mock_db, count: int, prefix: str = "u"):
    await mock_db.users.insert_one({
        "_id": "admin_master",
        "id": "admin_master",
        "email": "admin@ametheus.gg",
        "username": "admin_master",
        "role": "SUPER_ADMIN",
    })
    await mock_db.users.insert_one({
        "_id": "outsider_player",
        "id": "outsider_player",
        "email": "outsider@ametheus.gg",
        "username": "outsider_player",
        "role": "PLAYER",
    })
    await mock_db.games.insert_many([
        {"_id": "game_val", "id": "game_val", "slug": "valorant", "name": "Valorant"},
        {"_id": "game_bgmi", "id": "game_bgmi", "slug": "bgmi", "name": "BGMI"},
    ])
    users = []
    for i in range(1, count + 1):
        uid = f"{prefix}_{i:03d}"
        doc = {
            "_id": uid,
            "id": uid,
            "email": f"{uid}@ametheus.gg",
            "username": f"player_{uid}",
            "display_name": f"Team {i:02d}",
            "role": "PLAYER",
        }
        users.append(doc)
    if users:
        await mock_db.users.insert_many(users)
    return users


async def _seed_parent_tournament(
    mock_db,
    tournament_id: str,
    *,
    title: str,
    game: str = "Valorant",
    game_id: str = "game_val",
    status: str = "REGISTRATION_CLOSED",
    max_teams: int = 16,
    team_size: int = 1,
    prize_pool_inr: int = 0,
):
    doc = {
        "_id": tournament_id,
        "id": tournament_id,
        "tournament_id": tournament_id,
        "slug": tournament_id,
        "name": title,
        "title": title,
        "game": game,
        "game_name": game,
        "game_id": game_id,
        "status": status,
        "max_teams": max_teams,
        "registration_capacity": max_teams,
        "team_size": team_size,
        "min_team_size": team_size,
        "max_team_size": team_size,
        "is_solo": team_size == 1,
        "prize_pool": prize_pool_inr,
        "prize_pool_inr": prize_pool_inr,
        "is_dummy": False,
        "live_tournament_scheduled": False,
    }
    await mock_db.tournaments.insert_one(doc)
    return tournament_id


async def _register_players(mock_db, tournament_id: str, users: list):
    regs = [
        {
            "_id": f"reg_{tournament_id}_{u['id']}",
            "tournament_id": tournament_id,
            "player_id": u["id"],
            "user_id": u["id"],
            "team_name": u["display_name"],
            "username": u["username"],
            "payment_status": "PAID",
            "status": "CONFIRMED",
            "seed": idx,
        }
        for idx, u in enumerate(users, start=1)
    ]
    await mock_db.tournament_registrations.insert_many(regs)


async def _move_match_to_status(client, tid: str, mid: str, target_chain: list, admin_headers: dict, **extra):
    for st in target_chain:
        body = {"status": st}
        body.update(extra)
        res = await client.patch(
            f"/api/admin/tournaments/{tid}/matches/{mid}/status",
            json=body,
            headers=admin_headers,
        )
        assert res.status_code == 200, f"Transition to {st} failed: {res.text}"
        extra = {}  # send extra fields only on first step


@pytest.mark.asyncio
async def test_elimination_power_of_2_and_odd_13_teams_with_byes(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 13, prefix="elim")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    parent_tid = await _seed_parent_tournament(
        mock_db,
        "parent_elim_13",
        title="Valorant 13-Team Swiss-Cut Knockout",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=16,
        team_size=1,
        prize_pool_inr=10000,
    )
    await _register_players(mock_db, parent_tid, users)

    # 1. Schedule Live Tournament extension from Registration Closed parent
    res_t = await client.post(
        "/api/admin/tournaments",
        json={
            "tournament_id": parent_tid,
            "format": "elimination",
            "format_config": {"third_place_match": False},
        },
        headers=admin_hdr,
    )
    assert res_t.status_code == 201, res_t.text
    tid = res_t.json()["tournament_id"]
    assert tid == parent_tid

    # Preview structure first (zero DB mutation)
    prev_res = await client.post(
        f"/api/admin/tournaments/{tid}/generate-structure",
        json={"preview": True},
        headers=admin_hdr,
    )
    assert prev_res.status_code == 200
    prev_data = prev_res.json()
    assert prev_data["preview"] is True
    assert prev_data["participant_count"] == 13
    assert prev_data["bracket_size"] == 16
    assert prev_data["bye_count"] == 3
    assert await mock_db.matches.count_documents({"tournament_id": tid}) == 0

    # Commit structure
    commit_res = await client.post(
        f"/api/admin/tournaments/{tid}/generate-structure",
        json={"preview": False},
        headers=admin_hdr,
    )
    assert commit_res.status_code == 200
    struct_res = await client.get(f"/api/tournaments/{tid}/structure")
    assert struct_res.status_code == 200
    struct = struct_res.json()

    rounds = struct["rounds"]
    matches = struct["matches"]
    assert len(rounds) == 4  # R16, QF, SF, GF
    assert len(matches) == 15  # 8 + 4 + 2 + 1

    r1_matches = [m for m in matches if m["round_id"] == rounds[0]["round_id"]]
    r2_matches = [m for m in matches if m["round_id"] == rounds[1]["round_id"]]
    bye_matches = [m for m in r1_matches if m["is_bye"]]
    assert len(bye_matches) == 3

    # Verify top 3 bye winners immediately occupy their next_match_id slots
    for bm in bye_matches:
        assert bm["status"] == "Approved"
        assert bm["next_match_id"]
        assert bm["next_slot"] in {"slot_a", "slot_b"}
        target_r2 = next(m for m in r2_matches if m["match_id"] == bm["next_match_id"])
        assert any(p["slot"] == bm["next_slot"] for p in target_r2["participants"])

    # Every non-final match has next_match_id & next_slot
    gf_round_id = rounds[-1]["round_id"]
    for m in matches:
        if m["round_id"] != gf_round_id:
            assert m["next_match_id"]
            assert m["next_slot"] in {"slot_a", "slot_b"}


@pytest.mark.asyncio
async def test_elimination_pending_approval_isolation_idempotency_and_champion(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="ko4")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    parent_tid = await _seed_parent_tournament(
        mock_db,
        "parent_ko_4",
        title="Valorant 4-Team Showdown",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=4,
        team_size=1,
        prize_pool_inr=4000,
    )
    await _register_players(mock_db, parent_tid, users)

    res_t = await client.post(
        "/api/admin/tournaments",
        json={
            "tournament_id": parent_tid,
            "format": "elimination",
            "format_config": {"third_place_match": True},
        },
        headers=admin_hdr,
    )
    assert res_t.status_code == 201, res_t.text
    tid = res_t.json()["tournament_id"]

    gen = await client.post(f"/api/admin/tournaments/{tid}/generate-structure", json={}, headers=admin_hdr)
    assert gen.status_code == 200
    struct = (await client.get(f"/api/tournaments/{tid}/structure")).json()
    matches = struct["matches"]
    # 2 Semis + 1 Grand Final + 1 Third-Place Match = 4 matches
    assert len(matches) == 4
    m1, m2, gf = matches[0], matches[1], matches[2]
    m3p = next(m for m in matches if m.get("is_third_place"))
    assert len(m1["participants"]) == 2
    assert len(m2["participants"]) == 2
    assert len(gf["participants"]) == 0

    m1_id, m2_id, gf_id = m1["match_id"], m2["match_id"], gf["match_id"]
    m1_w = m1["participants"][0]
    m1_l = m1["participants"][1]

    await _move_match_to_status(client, tid, m1_id, ["Check-in", "Ready", "Live", "Completed"], admin_hdr)

    # Submit M1 -> moves to Pending Approval ONLY (zero advancement!)
    sub1 = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1_id}/submit-result",
        json={"winner_participant_id": m1_w["participant_id"], "score_a": 13, "score_b": 7},
        headers=admin_hdr,
    )
    assert sub1.status_code == 200
    assert sub1.json()["status"] == "Pending Approval"

    gf_midway = await client.get(f"/api/tournaments/{tid}/matches/{gf_id}")
    assert len(gf_midway.json()["participants"]) == 0  # NO advancement before approval!

    # Idempotent Approve M1
    idem_hdr = {**admin_hdr, "Idempotency-Key": "approve-m1-once"}
    app1 = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1_id}/approve-result",
        json={},
        headers=idem_hdr,
    )
    assert app1.status_code == 200
    assert app1.json()["idempotent_replay"] is False

    # Same key -> idempotent replay
    app1_replay = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1_id}/approve-result",
        json={},
        headers=idem_hdr,
    )
    assert app1_replay.status_code == 200
    assert app1_replay.json()["idempotent_replay"] is True

    # Different/missing key on already approved match -> 409 Conflict
    app1_conflict = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1_id}/approve-result",
        json={},
        headers=admin_hdr,
    )
    assert app1_conflict.status_code == 409

    # Verify M1 winner sits in GF[slot_a] and M1 loser sits in M3P[slot_a]
    gf_after_m1 = (await client.get(f"/api/tournaments/{tid}/matches/{gf_id}")).json()
    assert len(gf_after_m1["participants"]) == 1
    assert gf_after_m1["participants"][0]["user_id"] == m1_w["user_id"]
    assert gf_after_m1["participants"][0]["slot"] == "slot_a"

    m3p_after_m1 = (await client.get(f"/api/tournaments/{tid}/matches/{m3p['match_id']}")).json()
    assert m3p_after_m1["participants"][0]["user_id"] == m1_l["user_id"]

    # Complete & Submit M2, then test concurrent double-click approval
    await _move_match_to_status(client, tid, m2_id, ["Ready", "Live", "Completed"], admin_hdr)
    m2_w = m2["participants"][0]
    await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m2_id}/submit-result",
        json={"winner_participant_id": m2_w["participant_id"], "score_a": 13, "score_b": 10},
        headers=admin_hdr,
    )
    r_a, r_b = await asyncio.gather(
        client.post(f"/api/admin/tournaments/{tid}/matches/{m2_id}/approve-result", json={}, headers=admin_hdr),
        client.post(f"/api/admin/tournaments/{tid}/matches/{m2_id}/approve-result", json={}, headers=admin_hdr),
    )
    assert sorted([r_a.status_code, r_b.status_code]) == [200, 409]

    # Play Grand Final & Approve -> Champion declared & tournament completed
    await _move_match_to_status(client, tid, gf_id, ["Ready", "Live", "Completed"], admin_hdr)
    gf_live = (await client.get(f"/api/tournaments/{tid}/matches/{gf_id}")).json()
    gf_winner = gf_live["participants"][0]
    await client.post(
        f"/api/admin/tournaments/{tid}/matches/{gf_id}/submit-result",
        json={"winner_participant_id": gf_winner["participant_id"], "score_a": 13, "score_b": 5},
        headers=admin_hdr,
    )
    app_gf = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{gf_id}/approve-result",
        json={},
        headers=admin_hdr,
    )
    assert app_gf.status_code == 200
    assert app_gf.json()["champion"]["user_id"] == gf_winner["user_id"]

    final_struct = (await client.get(f"/api/tournaments/{tid}/structure")).json()
    assert final_struct["tournament"]["status"] == "completed"
    assert final_struct["tournament"]["champion"]["user_id"] == gf_winner["user_id"]


@pytest.mark.asyncio
async def test_elimination_walkover_dq_and_override_guards(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="ov")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    parent_ov = await _seed_parent_tournament(
        mock_db,
        "parent_override_4",
        title="Override Cup",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=4,
        team_size=1,
    )
    await _register_players(mock_db, parent_ov, users)
    res_ov = await client.post(
        "/api/admin/tournaments",
        json={"tournament_id": parent_ov, "format": "elimination"},
        headers=admin_hdr,
    )
    assert res_ov.status_code == 201, res_ov.text
    tid = res_ov.json()["tournament_id"]
    await client.post(f"/api/admin/tournaments/{tid}/generate-structure", json={}, headers=admin_hdr)

    struct = (await client.get(f"/api/tournaments/{tid}/structure")).json()
    m1, m2, gf = struct["matches"][0], struct["matches"][1], struct["matches"][2]

    await _move_match_to_status(client, tid, m1["match_id"], ["Ready", "Live", "Completed"], admin_hdr)
    orig_w, orig_l = m1["participants"][0], m1["participants"][1]
    await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1['match_id']}/submit-result",
        json={"winner_participant_id": orig_w["participant_id"], "score_a": 1, "score_b": 0, "resolution_type": "dq"},
        headers=admin_hdr,
    )
    await client.post(f"/api/admin/tournaments/{tid}/matches/{m1['match_id']}/approve-result", json={}, headers=admin_hdr)

    # Verify loser marked DQ
    m1_done = (await client.get(f"/api/tournaments/{tid}/matches/{m1['match_id']}")).json()
    loser_doc = next(p for p in m1_done["participants"] if p["participant_id"] == orig_l["participant_id"])
    assert loser_doc["result_status"] == "dq"

    # Start M2 & GF so downstream match is Live -> silent override without force_recalculate blocked!
    await _move_match_to_status(client, tid, m2["match_id"], ["Ready", "Live", "Completed"], admin_hdr)
    await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m2['match_id']}/submit-result",
        json={"winner_participant_id": m2["participants"][0]["participant_id"], "score_a": 1, "score_b": 0, "resolution_type": "walkover"},
        headers=admin_hdr,
    )
    await client.post(f"/api/admin/tournaments/{tid}/matches/{m2['match_id']}/approve-result", json={}, headers=admin_hdr)
    await _move_match_to_status(client, tid, gf["match_id"], ["Ready", "Live"], admin_hdr)

    # Override without reason -> 422
    no_reason = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1['match_id']}/override",
        json={"reason": "   ", "winner_participant_id": orig_l["participant_id"], "force_recalculate": True},
        headers=admin_hdr,
    )
    assert no_reason.status_code == 422

    # Override when GF is Live without force_recalculate -> 409
    blocked = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1['match_id']}/override",
        json={"reason": "Admin referee correction", "winner_participant_id": orig_l["participant_id"], "force_recalculate": False},
        headers=admin_hdr,
    )
    assert blocked.status_code == 409

    # Controlled override with reason & force_recalculate=True -> succeeds + creates audit log
    ok_ov = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{m1['match_id']}/override",
        json={
            "reason": "Video review reversed DQ decision",
            "winner_participant_id": orig_l["participant_id"],
            "score_a": 0,
            "score_b": 1,
            "force_recalculate": True,
        },
        headers=admin_hdr,
    )
    assert ok_ov.status_code == 200
    gf_reset = (await client.get(f"/api/tournaments/{tid}/matches/{gf['match_id']}")).json()
    assert gf_reset["status"] == "Scheduled"
    assert any(p["slot"] == "slot_a" and p["user_id"] == orig_l["user_id"] for p in gf_reset["participants"])

    logs = (await client.get(f"/api/admin/tournaments/{tid}/audit-logs", headers=admin_hdr)).json()["audit_logs"]
    ov_logs = [l for l in logs if l["action"] == "OVERRIDE_MATCH_RESULT"]
    assert len(ov_logs) == 1
    assert ov_logs[0]["reason"] == "Video review reversed DQ decision"
    assert ov_logs[0]["actor_admin_id"] == "admin_master"
    assert ov_logs[0]["previous_value"]["winner_participant_id"] == orig_w["participant_id"]


@pytest.mark.asyncio
async def test_battle_royale_48_teams_scoring_tiebreakers_scoped_boards_and_top_k_qualification(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 48, prefix="br")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    parent_br = await _seed_parent_tournament(
        mock_db,
        "parent_br_48",
        title="BGMI Pro Scrims 48",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=48,
        team_size=1,
        prize_pool_inr=25000,
    )
    await _register_players(mock_db, parent_br, users)

    points_table = {str(p): float(max(0, 17 - p)) for p in range(1, 17)}
    res_t = await client.post(
        "/api/admin/tournaments",
        json={
            "tournament_id": parent_br,
            "format": "battle_royale",
            "format_config": {
                "lobby_capacity": 16,
                "matches_per_round": 1,
                "rounds_count": 1,
                "points_per_kill": 2.0,
                "points_table": points_table,
                "allocation_strategy": "balanced",
                "stages": [
                    {
                        "name": "Qualifiers",
                        "order_index": 1,
                        "stage_type": "battle_royale",
                        "rounds_count": 1,
                        "matches_per_round": 1,
                        "qualification_cutoff": 16,
                        "lobby_capacity": 16,
                        "allocation_strategy": "balanced",
                    },
                    {
                        "name": "Grand Finals",
                        "order_index": 2,
                        "stage_type": "battle_royale",
                        "rounds_count": 1,
                        "matches_per_round": 1,
                        "qualification_cutoff": None,
                        "lobby_capacity": 16,
                        "allocation_strategy": "seeded",
                    },
                ],
            },
        },
        headers=admin_hdr,
    )
    assert res_t.status_code == 201, res_t.text
    tid = res_t.json()["tournament_id"]

    gen = await client.post(f"/api/admin/tournaments/{tid}/generate-structure", json={}, headers=admin_hdr)
    assert gen.status_code == 200
    struct = (await client.get(f"/api/tournaments/{tid}/structure")).json()

    stages = struct["stages"]
    assert [s["name"] for s in stages] == ["Qualifiers", "Grand Finals"]
    qual_stage = stages[0]
    finals_stage = stages[1]

    qual_matches = [m for m in struct["matches"] if m["stage_id"] == qual_stage["stage_id"]]
    assert len(qual_matches) == 3  # 48 / 16 = 3 balanced lobbies
    assert all(len(m["participants"]) == 16 for m in qual_matches)
    qual_round_id = qual_matches[0]["round_id"]

    # Helper to submit & check pending isolation before approval
    for idx, lobby in enumerate(qual_matches):
        mid = lobby["match_id"]
        await _move_match_to_status(client, tid, mid, ["Ready", "Live", "Completed"], admin_hdr)

        # In Lobby 1, engineer a tie on total_points between rank #2 (place 2 -> 15 + 1*2 = 17)
        # and rank #3 (place 4 -> 13 + 2*2 = 17) -> rank 2 wins tiebreaker on total_placement_points (15 > 13)!
        entries = []
        for p_idx, part in enumerate(lobby["participants"], start=1):
            if idx == 0 and p_idx == 2:
                elims = 1
            elif idx == 0 and p_idx == 3:
                elims = 2
            elif idx == 0 and p_idx == 4:
                elims = 0
            else:
                elims = max(0, 6 - p_idx)
            place = 4 if (idx == 0 and p_idx == 3) else (3 if (idx == 0 and p_idx == 4) else p_idx)
            entries.append({
                "participant_id": part["participant_id"],
                "placement": place,
                "eliminations": elims,
            })

        sub = await client.post(
            f"/api/admin/tournaments/{tid}/matches/{mid}/submit-result",
            json={"results": entries},
            headers=admin_hdr,
        )
        assert sub.status_code == 200
        assert sub.json()["status"] == "Pending Approval"

        # Before approval of Lobby 1, scope=match returns 0 approved entries
        if idx == 0:
            lb_unapproved = (
                await client.get(f"/api/tournaments/{tid}/leaderboards?scope=match&match_id={mid}")
            ).json()
            assert lb_unapproved["standings"] == []

        app_res = await client.post(
            f"/api/admin/tournaments/{tid}/matches/{mid}/approve-result",
            json={},
            headers=admin_hdr,
        )
        assert app_res.status_code == 200

    # Verify tiebreaker resolution inside Lobby 1
    lb_l1 = (
        await client.get(f"/api/tournaments/{tid}/leaderboards?scope=match&match_id={qual_matches[0]['match_id']}")
    ).json()
    assert len(lb_l1["standings"]) == 16
    assert lb_l1["standings"][1]["total_points"] == lb_l1["standings"][2]["total_points"] == 17.0
    assert lb_l1["standings"][1]["total_placement_points"] > lb_l1["standings"][2]["total_placement_points"]

    # Round leaderboard & overall leaderboard aggregate all 48 approved teams
    lb_round = (
        await client.get(f"/api/tournaments/{tid}/leaderboards?scope=round&round_id={qual_round_id}")
    ).json()
    assert len(lb_round["standings"]) == 48
    qualified = [r for r in lb_round["standings"] if r["qualification_status"] == "qualified"]
    eliminated = [r for r in lb_round["standings"] if r["qualification_status"] == "eliminated"]
    assert len(qualified) == 16
    assert len(eliminated) == 32

    # Grand Finals was automatically generated with strictly those top 16 qualified contenders!
    post_qual_struct = (await client.get(f"/api/tournaments/{tid}/structure")).json()
    finals_matches = [m for m in post_qual_struct["matches"] if m["stage_id"] == finals_stage["stage_id"]]
    assert len(finals_matches) == 1
    assert len(finals_matches[0]["participants"]) == 16
    assert {p["user_id"] for p in finals_matches[0]["participants"]} == {r["user_id"] for r in qualified}

    # Complete Grand Finals -> crowns #1 official Champion
    gf_id = finals_matches[0]["match_id"]
    await _move_match_to_status(client, tid, gf_id, ["Ready", "Live", "Completed"], admin_hdr)
    gf_entries = [
        {"participant_id": p["participant_id"], "placement": idx, "eliminations": max(0, 10 - idx)}
        for idx, p in enumerate(finals_matches[0]["participants"], start=1)
    ]
    await client.post(
        f"/api/admin/tournaments/{tid}/matches/{gf_id}/submit-result",
        json={"results": gf_entries},
        headers=admin_hdr,
    )
    gf_app = await client.post(
        f"/api/admin/tournaments/{tid}/matches/{gf_id}/approve-result",
        json={},
        headers=admin_hdr,
    )
    assert gf_app.status_code == 200
    assert gf_app.json()["champion"]["user_id"] == finals_matches[0]["participants"][0]["user_id"]


@pytest.mark.asyncio
async def test_security_redaction_check_in_broadcast_allowlist_and_invalid_transitions(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 2, prefix="sec")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    p1_hdr = _headers(users[0]["id"], "PLAYER")
    outsider_hdr = _headers("outsider_player", "PLAYER")

    # Non-admin blocked with 403 on admin endpoints
    assert (await client.post("/api/admin/tournaments", json={"tournament_id": "any", "format": "elimination"}, headers=p1_hdr)).status_code == 403
    assert (await client.get("/api/admin/live-tournaments/eligible", headers=p1_hdr)).status_code == 403
    assert (await client.get("/api/admin/tournaments/any/audit-logs", headers=p1_hdr)).status_code == 403

    parent_sec = await _seed_parent_tournament(
        mock_db,
        "parent_sec_arena",
        title="Security Arena",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=4,
        team_size=1,
    )
    await _register_players(mock_db, parent_sec, users)

    # Format validation rejects invalid competition formats, best_of=5, or negative points_per_kill
    bad_fmt = await client.post(
        "/api/admin/tournaments",
        json={"tournament_id": parent_sec, "format": "round_robin"},
        headers=admin_hdr,
    )
    assert bad_fmt.status_code == 422

    bad_bo = await client.post(
        "/api/admin/tournaments",
        json={"tournament_id": parent_sec, "format": "elimination", "format_config": {"best_of": 5}},
        headers=admin_hdr,
    )
    assert bad_bo.status_code == 422

    bad_br = await client.post(
        "/api/admin/tournaments",
        json={"tournament_id": parent_sec, "format": "battle_royale", "format_config": {"points_per_kill": -1}},
        headers=admin_hdr,
    )
    assert bad_br.status_code == 422

    # Valid Registration Closed parent -> scheduled as Live Tournament
    tid = (await client.post(
        "/api/admin/tournaments",
        json={"tournament_id": parent_sec, "format": "elimination"},
        headers=admin_hdr,
    )).json()["tournament_id"]
    await client.post(f"/api/admin/tournaments/{tid}/generate-structure", json={}, headers=admin_hdr)

    struct = (await client.get(f"/api/tournaments/{tid}/structure")).json()
    mid = struct["matches"][0]["match_id"]

    # Broadcast allowlist rejects unsafe / non-allowlisted URLs and accepts YouTube/Twitch HTTPS
    for bad_url in ("http://youtube.com/watch?v=dQw4w9WgXcQ", "https://evil.example.com/live", "javascript:alert(1)"):
        r_b = await client.patch(
            f"/api/admin/tournaments/{tid}/broadcast",
            json={"stream_url": bad_url, "is_live": True},
            headers=admin_hdr,
        )
        assert r_b.status_code == 422

    good_b = await client.patch(
        f"/api/admin/tournaments/{tid}/broadcast",
        json={"stream_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "is_live": True, "featured_match_id": mid},
        headers=admin_hdr,
    )
    assert good_b.status_code == 200

    # Invalid lifecycle transitions fail with 400
    bad_trans = await client.patch(
        f"/api/admin/tournaments/{tid}/matches/{mid}/status",
        json={"status": "Approved"},
        headers=admin_hdr,
    )
    assert bad_trans.status_code == 400
    bad_jump = await client.patch(
        f"/api/admin/tournaments/{tid}/matches/{mid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )
    assert bad_jump.status_code == 400

    # Set secret room credentials while match is Scheduled
    await client.patch(
        f"/api/admin/tournaments/{tid}/matches/{mid}/status",
        json={"status": "Scheduled", "room_credentials": {"room_id": "SECRET-999", "room_password": "TOPSECRET"}},
        headers=admin_hdr,
    )

    # Check-in rejected while Scheduled
    assert (await client.post(f"/api/tournaments/{tid}/matches/{mid}/check-in", headers=p1_hdr)).status_code == 400

    # While Scheduled, room_credentials MUST be hidden from ALL public endpoints AND even participant my-matches
    pub_struct = (await client.get(f"/api/tournaments/{tid}/structure")).json()
    assert "room_credentials" not in pub_struct["matches"][0]
    pub_match = (await client.get(f"/api/tournaments/{tid}/matches/{mid}")).json()
    assert "room_credentials" not in pub_match
    pub_live = (await client.get("/api/tournaments/live")).json()
    assert pub_live["tournaments"][0]["currently_challenging"]["match_id"] == mid

    my_before = (await client.get(f"/api/tournaments/{tid}/my-matches", headers=p1_hdr)).json()
    assert len(my_before["matches"]) == 1
    assert my_before["matches"][0]["credentials_visible"] is False
    assert my_before["matches"][0]["room_credentials"] is None

    # Open Check-in -> outsider check-in rejected with 403 & my-matches empty; assigned player sees credentials & checks in!
    await client.patch(
        f"/api/admin/tournaments/{tid}/matches/{mid}/status",
        json={"status": "Check-in"},
        headers=admin_hdr,
    )
    assert (await client.post(f"/api/tournaments/{tid}/matches/{mid}/check-in", headers=outsider_hdr)).status_code == 403
    outsider_my = (await client.get(f"/api/tournaments/{tid}/my-matches", headers=outsider_hdr)).json()
    assert outsider_my["matches"] == []

    p1_checkin = await client.post(f"/api/tournaments/{tid}/matches/{mid}/check-in", headers=p1_hdr)
    assert p1_checkin.status_code == 200
    assert p1_checkin.json()["participant"]["checked_in"] is True

    my_active = (await client.get(f"/api/tournaments/{tid}/my-matches", headers=p1_hdr)).json()
    assert my_active["matches"][0]["credentials_visible"] is True
    assert my_active["matches"][0]["room_credentials"]["room_id"] == "SECRET-999"
    assert my_active["matches"][0]["room_credentials"]["room_password"] == "TOPSECRET"
    assert my_active["matches"][0]["my_participant"]["checked_in"] is True

    # Live telemetry works ONLY while Live
    await _move_match_to_status(client, tid, mid, ["Ready", "Live"], admin_hdr)
    telem = await client.patch(
        f"/api/admin/tournaments/{tid}/matches/{mid}/live-telemetry",
        json={"score_a": 7, "score_b": 4},
        headers=admin_hdr,
    )
    assert telem.status_code == 200
    live_pub = (await client.get("/api/tournaments/live")).json()
    assert live_pub["tournaments"][0]["currently_challenging"]["score_a"] == 7
    assert live_pub["tournaments"][0]["currently_challenging"]["score_b"] == 4


@pytest.mark.asyncio
async def test_registration_closed_gate_public_visibility_and_minimal_creation(client, mock_db, monkeypatch):
    from app.core.ws import ws_manager

    users = await _seed_admin_game_and_players(mock_db, 4, prefix="gate")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    emitted_events = []

    async def _capture_broadcast(event):
        emitted_events.append(event)

    monkeypatch.setattr(ws_manager, "broadcast", _capture_broadcast)

    # Seed tournaments in different parent statuses (all initially unscheduled for Live)
    await _seed_parent_tournament(
        mock_db,
        "parent_open",
        title="Open Registration Cup",
        status="REGISTRATION_OPEN",
        max_teams=16,
        team_size=5,
        prize_pool_inr=50000,
    )
    await _seed_parent_tournament(
        mock_db,
        "parent_draft",
        title="Draft Cup",
        status="DRAFT",
        max_teams=16,
        team_size=1,
    )
    await _seed_parent_tournament(
        mock_db,
        "parent_closed_elim",
        title="Closed Qualifiers Elimination",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=16,
        team_size=1,
        prize_pool_inr=75000,
    )
    await _seed_parent_tournament(
        mock_db,
        "parent_closed_br",
        title="Closed Scrims Battle Royale",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=32,
        team_size=4,
        prize_pool_inr=120000,
    )
    await _register_players(mock_db, "parent_closed_elim", users)
    await _register_players(mock_db, "parent_closed_br", users)

    # 1. Unscheduled tournaments must NOT appear on public live endpoints
    assert (await client.get("/api/tournaments/live")).json()["tournaments"] == []
    assert (await client.get("/api/v1/tournaments/live")).json()["tournaments"] == []

    # 2. Eligible endpoint returns ONLY Registration Closed unscheduled parents
    elig_res = await client.get("/api/v1/admin/live-tournaments/eligible", headers=admin_hdr)
    assert elig_res.status_code == 200
    elig_ids = {t["tournament_id"] for t in elig_res.json()["tournaments"]}
    assert elig_ids == {"parent_closed_elim", "parent_closed_br"}
    closed_elim_entry = next(t for t in elig_res.json()["tournaments"] if t["tournament_id"] == "parent_closed_elim")
    assert closed_elim_entry["registered_teams_count"] == 4
    assert closed_elim_entry["game"] == "Valorant"

    # 3. Non-Registration Closed parents and missing parent_id must be rejected
    no_parent = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"format": "elimination"},
        headers=admin_hdr,
    )
    assert no_parent.status_code == 422

    open_reject = await client.post(
        "/api/admin/tournaments",
        json={"tournament_id": "parent_open", "format": "elimination"},
        headers=admin_hdr,
    )
    assert open_reject.status_code == 400

    draft_reject = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": "parent_draft", "format": "elimination"},
        headers=admin_hdr,
    )
    assert draft_reject.status_code == 400

    # Still nothing public after rejections
    assert (await client.get("/api/tournaments/live")).json()["tournaments"] == []

    # 4. Minimal creation (ONLY tournament_id + format) succeeds and inherits parent fields
    elim_res = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": "parent_closed_elim", "format": "elimination"},
        headers=admin_hdr,
    )
    assert elim_res.status_code == 201, elim_res.text
    elim_data = elim_res.json()
    assert elim_data["tournament_id"] == "parent_closed_elim"
    assert elim_data["parent_tournament_id"] == "parent_closed_elim"
    assert elim_data["name"] == "Closed Qualifiers Elimination"
    assert elim_data["game"] == "Valorant"
    assert elim_data["format"] == "elimination"
    assert elim_data["registration_capacity"] == 16
    assert elim_data["team_size"] == 1
    assert elim_data["prize_pool_inr"] == 75000
    assert elim_data["registered_teams_count"] == 4
    assert elim_data["live_tournament_scheduled"] is True

    # Live update WS event emitted
    assert any(
        e.get("event") == "LIVE_TOURNAMENT_SCHEDULED" and e.get("tournament_id") == "parent_closed_elim"
        for e in emitted_events
    )

    # Duplicate scheduling blocked (409) & removed from eligible list
    dup_res = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": "parent_closed_elim", "format": "elimination"},
        headers=admin_hdr,
    )
    assert dup_res.status_code == 409

    elig_after = {t["tournament_id"] for t in (await client.get("/api/v1/admin/live-tournaments/eligible", headers=admin_hdr)).json()["tournaments"]}
    assert elig_after == {"parent_closed_br"}

    # Minimal Battle Royale creation succeeds & inherits squad size + capacity + prize pool
    br_res = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": "parent_closed_br", "format": "battle_royale"},
        headers=admin_hdr,
    )
    assert br_res.status_code == 201, br_res.text
    br_data = br_res.json()
    assert br_data["format"] == "battle_royale"
    assert br_data["registration_capacity"] == 32
    assert br_data["team_size"] == 4
    assert br_data["prize_pool_inr"] == 120000
    assert br_data["registered_teams_count"] == 4

    # Public live endpoint shows ONLY scheduled tournaments, with real counts & never registration_open
    pub_list = (await client.get("/api/v1/tournaments/live")).json()["tournaments"]
    pub_ids = {t["tournament_id"] for t in pub_list}
    assert pub_ids == {"parent_closed_elim", "parent_closed_br"}
    for item in pub_list:
        assert item["status"] != "registration_open"
        assert item["registered_teams"] == 4
        assert item["confirmed_teams"] == 4

    # Generating bracket automatically loads inherited registered teams from parent
    gen_res = await client.post(
        "/api/admin/tournaments/parent_closed_elim/generate-structure",
        json={},
        headers=admin_hdr,
    )
    assert gen_res.status_code == 200
    assert gen_res.json()["participant_count"] == 4


@pytest.mark.asyncio
async def test_format_driven_battle_royale_rounds_no_sub_matches_and_advancement(client, mock_db, monkeypatch):
    users = await _seed_admin_game_and_players(mock_db, 5, prefix="fdbr")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    import app.api.v1.endpoints.tournament_engine as ep_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)
    monkeypatch.setattr(ep_te, "emit_tournament_event", _capture_ws)

    parent_tid = await _seed_parent_tournament(
        mock_db,
        "parent_fdbr_squad",
        title="BGMI Squad Series",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=25,
        team_size=4,
    )
    # Seed Squad teams linked to tournament_registrations
    for i, u in enumerate(users, start=1):
        team_id = f"team_fdbr_{i}"
        await mock_db.teams.insert_one({
            "_id": team_id,
            "id": team_id,
            "name": f"Squad Alpha {i}",
            "captain_id": u["id"],
            "members": [{"user_id": u["id"]}],
        })
        await mock_db.tournament_registrations.insert_one({
            "_id": f"reg_fdbr_{i}",
            "tournament_id": parent_tid,
            "team_id": team_id,
            "player_id": u["id"],
            "user_id": u["id"],
            "payment_status": "PAID",
            "status": "CONFIRMED",
            "seed": i,
        })

    sched = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": parent_tid, "format": "battle_royale"},
        headers=admin_hdr,
    )
    assert sched.status_code == 201, sched.text
    assert sched.json()["default_lobby_capacity"] == 25

    # Create Round 1 inheriting all parent participants; zero sub-matches allowed
    r1_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds",
        json={"name": "Round 1", "status": "Live", "assign_all_parent": True, "notes": "Erangel"},
        headers=admin_hdr,
    )
    assert r1_res.status_code == 201, r1_res.text
    r1 = r1_res.json()
    r1_id = r1["round_id"]
    assert r1["lobby_capacity"] == 25
    assert r1["status"] == "Live"
    assert len(r1["standings"]) == 5
    assert await mock_db.matches.count_documents({"tournament_id": parent_tid}) == 0

    # Creating a sub-match on a Battle Royale round must fail closed (400)
    bad_match = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r1_id}/matches",
        json={"auto_pair": True},
        headers=admin_hdr,
    )
    assert bad_match.status_code == 400

    # Update standings (kills, placement_points, total_points auto-computed & sorted)
    updated_rows = []
    for idx, row in enumerate(r1["standings"], start=1):
        # Reverse points so team 5 finishes Rank 1, team 1 Rank 5
        kills = idx * 2
        place = idx * 5
        updated_rows.append({
            "participant_key": row["participant_key"],
            "kills": kills,
            "placement_points": place,
            "auto_compute_total": True,
            "qualified": idx >= 3,
        })

    # Transition Live Tournament status explicitly from Scheduled to Live before scoring
    st_live = await client.patch(
        f"/api/v1/admin/live-tournaments/{parent_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )
    assert st_live.status_code == 200
    assert st_live.json()["status"] == "live"

    upd_res = await client.patch(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r1_id}",
        json={"status": "Completed", "standings": updated_rows},
        headers=admin_hdr,
    )
    assert upd_res.status_code == 200, upd_res.text
    r1_updated = upd_res.json()
    assert r1_updated["status"] == "Completed"
    assert r1_updated["standings"][0]["rank"] == 1
    assert r1_updated["standings"][0]["total_points"] == 35  # 5*2 kills + 5*5 placement

    # Public /structure returns Rounds without sub-matches and sorted standings
    pub_struct = await client.get(f"/api/v1/tournaments/{parent_tid}/structure")
    assert pub_struct.status_code == 200
    s_data = pub_struct.json()
    assert s_data["tournament"]["format"] == "battle_royale"
    assert len(s_data["rounds"]) == 1
    assert s_data["rounds"][0]["matches"] == []
    assert s_data["rounds"][0]["standings"][0]["rank"] == 1

    pub_lb = await client.get(f"/api/v1/tournaments/{parent_tid}/leaderboards")
    assert pub_lb.status_code == 200
    assert pub_lb.json()["standings"][0]["total_points"] == 35

    # Advance Top 3 to Round 2 (creates Round 2 automatically, still 0 sub-matches)
    adv_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r1_id}/advance",
        json={"top_n": 3},
        headers=admin_hdr,
    )
    assert adv_res.status_code == 200, adv_res.text
    r2 = adv_res.json()["target_round"]
    assert len(r2["standings"]) == 3
    assert await mock_db.matches.count_documents({"tournament_id": parent_tid}) == 0
    assert any(ev[0] == "STANDINGS_RECALCULATED" for ev in ws_events)
    assert any(ev[0] == "ROUND_ADVANCED" for ev in ws_events)

    # Delete Round 2
    del_res = await client.delete(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r2['round_id']}",
        headers=admin_hdr,
    )
    assert del_res.status_code == 200


@pytest.mark.asyncio
async def test_format_driven_elimination_rounds_matches_scores_and_winner_advancement(client, mock_db, monkeypatch):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="fdel")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    import app.api.v1.endpoints.tournament_engine as ep_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)
    monkeypatch.setattr(ep_te, "emit_tournament_event", _capture_ws)

    parent_tid = await _seed_parent_tournament(
        mock_db,
        "parent_fdel_val",
        title="Valorant 5v5 Open",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=8,
        team_size=5,
    )
    team_keys = []
    for i, u in enumerate(users, start=1):
        team_id = f"team_fdel_{i}"
        await mock_db.teams.insert_one({
            "_id": team_id,
            "id": team_id,
            "name": f"Roster {i}",
            "captain_id": u["id"],
            "members": [{"user_id": u["id"]}],
        })
        await mock_db.tournament_registrations.insert_one({
            "_id": f"reg_fdel_{i}",
            "tournament_id": parent_tid,
            "team_id": team_id,
            "player_id": u["id"],
            "user_id": u["id"],
            "payment_status": "PAID",
            "status": "CONFIRMED",
            "seed": i,
        })
        team_keys.append(f"team:{team_id}")

    sched = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": parent_tid, "format": "elimination"},
        headers=admin_hdr,
    )
    assert sched.status_code == 201

    r1_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds",
        json={"name": "Semi-finals", "status": "Live"},
        headers=admin_hdr,
    )
    assert r1_res.status_code == 201
    r1_id = r1_res.json()["round_id"]

    # Reject identical competitor slots
    dup_slot = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r1_id}/matches",
        json={"competitor_a_id": team_keys[0], "competitor_b_id": team_keys[0]},
        headers=admin_hdr,
    )
    assert dup_slot.status_code in (400, 422)

    # Create 2 manual head-to-head matches (strictly 2 competitor slots)
    m1_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r1_id}/matches",
        json={"competitor_a_id": team_keys[0], "competitor_b_id": team_keys[1], "status": "Live"},
        headers=admin_hdr,
    )
    assert m1_res.status_code == 201, m1_res.text
    m1_id = m1_res.json()["match_id"]

    m2_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r1_id}/matches",
        json={"competitor_a_id": team_keys[2], "competitor_b_id": team_keys[3], "status": "Live"},
        headers=admin_hdr,
    )
    assert m2_res.status_code == 201, m2_res.text
    m2_id = m2_res.json()["match_id"]

    # Explicitly set Live Tournament status to Live before recording match scores
    st_live = await client.patch(
        f"/api/v1/admin/live-tournaments/{parent_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )
    assert st_live.status_code == 200

    # Update scores & winners on Match 1 and Match 2
    u1 = await client.patch(
        f"/api/v1/admin/live-tournaments/{parent_tid}/matches/{m1_id}",
        json={"status": "Completed", "score_a": 13, "score_b": 7, "winner_id": team_keys[0]},
        headers=admin_hdr,
    )
    assert u1.status_code == 200, u1.text
    u2 = await client.patch(
        f"/api/v1/admin/live-tournaments/{parent_tid}/matches/{m2_id}",
        json={"status": "Completed", "score_a": 10, "score_b": 13, "winner_id": team_keys[3]},
        headers=admin_hdr,
    )
    assert u2.status_code == 200, u2.text

    # Advance winners to Round 2 (Final) automatically creating paired 2-competitor match
    adv_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{r1_id}/advance",
        json={},
        headers=admin_hdr,
    )
    assert adv_res.status_code == 200, adv_res.text
    adv_data = adv_res.json()
    assert adv_data["advanced_count"] == 2
    assert len(adv_data["matches"]) == 1

    pub_struct = await client.get(f"/api/v1/tournaments/{parent_tid}/structure")
    assert pub_struct.status_code == 200
    rounds = pub_struct.json()["rounds"]
    assert len(rounds) == 2
    final_match = rounds[1]["matches"][0]
    assert {p["participant_key"] for p in final_match["participants"]} == {
        team_keys[0],
        team_keys[3],
    }
    assert any(ev[0] == "MATCH_UPDATED" for ev in ws_events)

    # Delete a match cleanly
    del_m = await client.delete(
        f"/api/v1/admin/live-tournaments/{parent_tid}/matches/{final_match['match_id']}",
        headers=admin_hdr,
    )
    assert del_m.status_code == 200


@pytest.mark.asyncio
async def test_solo_parent_inheritance_zero_teams_loads_all_solo_players(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 5, prefix="solop")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    parent_tid = await _seed_parent_tournament(
        mock_db,
        "parent_solo_bgmi",
        title="BGMI Solo Showdown",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=100,
        team_size=1,
    )
    # Zero docs in mock_db.teams! Pure solo individual player registrations.
    await _register_players(mock_db, parent_tid, users)

    elig = await client.get("/api/v1/admin/live-tournaments/eligible", headers=admin_hdr)
    assert elig.status_code == 200
    match_entry = next(t for t in elig.json()["tournaments"] if t["tournament_id"] == parent_tid)
    assert match_entry["is_solo"] is True
    assert match_entry["registered_team_rosters_count"] == 0
    assert match_entry["registered_players_count"] == 5
    assert len(match_entry["participants"]) == 5
    assert match_entry["default_lobby_capacity"] == 100

    # Tournament detail registered_rosters also lists all 5 solo players
    detail_res = await client.get(f"/api/v1/tournaments/{parent_tid}")
    assert detail_res.status_code == 200
    assert len(detail_res.json()["registered_rosters"]) == 5

    # Schedule Solo Battle Royale Live Tournament
    sched = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": parent_tid, "format": "battle_royale"},
        headers=admin_hdr,
    )
    assert sched.status_code == 201
    assert len(sched.json()["participants"]) == 5

    # Admin inherited participants endpoint exposes all 5 solo players
    parts_res = await client.get(
        f"/api/v1/admin/live-tournaments/{parent_tid}/participants",
        headers=admin_hdr,
    )
    assert parts_res.status_code == 200
    assert parts_res.json()["is_solo"] is True
    assert parts_res.json()["total_participants"] == 5

    # Create Round 1 assigning all solo players
    r1_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds",
        json={"name": "Round 1", "assign_all_parent": True},
        headers=admin_hdr,
    )
    assert r1_res.status_code == 201
    assert len(r1_res.json()["standings"]) == 5

    # Schedule a second Solo Elimination tournament & auto-pair 4 solo contenders
    solo_elim_tid = await _seed_parent_tournament(
        mock_db,
        "parent_solo_elim",
        title="Valorant Solo 1v1",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=16,
        team_size=1,
    )
    await _register_players(mock_db, solo_elim_tid, users[:4])
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": solo_elim_tid, "format": "elimination"},
        headers=admin_hdr,
    )
    er1 = await client.post(
        f"/api/v1/admin/live-tournaments/{solo_elim_tid}/rounds",
        json={"name": "Quarter-finals"},
        headers=admin_hdr,
    )
    assert er1.status_code == 201
    er1_id = er1.json()["round_id"]
    auto_m = await client.post(
        f"/api/v1/admin/live-tournaments/{solo_elim_tid}/rounds/{er1_id}/matches",
        json={"auto_pair": True},
        headers=admin_hdr,
    )
    assert auto_m.status_code == 201
    assert len(auto_m.json()["matches"]) == 2
    for m in auto_m.json()["matches"]:
        assert len(m["participants"]) == 2
        assert all(not p.get("team_id") for p in m["participants"])


@pytest.mark.asyncio
async def test_live_desk_locked_until_tournament_live_for_both_formats(client, mock_db, monkeypatch):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="ldlock")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    import app.api.v1.endpoints.tournament_engine as ep_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)
    monkeypatch.setattr(ep_te, "emit_tournament_event", _capture_ws)

    # 1. Battle Royale Live Desk lock while Scheduled
    br_tid = await _seed_parent_tournament(
        mock_db,
        "parent_ldlock_br",
        title="BGMI Lock Test",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=25,
        team_size=4,
    )
    await _register_players(mock_db, br_tid, users)
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": br_tid, "format": "battle_royale"},
        headers=admin_hdr,
    )
    br_r1 = (await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds",
        json={"name": "Round 1", "status": "Scheduled", "assign_all_parent": True},
        headers=admin_hdr,
    )).json()
    br_rid = br_r1["round_id"]

    # Score update rejected while Scheduled
    locked_br_1 = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_rid}/scores",
        json={"standings": [{"participant_key": br_r1["standings"][0]["participant_key"], "kills": 5, "placement_points": 10, "auto_compute_total": True}]},
        headers=admin_hdr,
    )
    assert locked_br_1.status_code == 400

    locked_br_2 = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_rid}",
        json={"standings": [{"participant_key": br_r1["standings"][0]["participant_key"], "kills": 5, "placement_points": 10, "auto_compute_total": True}]},
        headers=admin_hdr,
    )
    assert locked_br_2.status_code == 400

    # Transition tournament to Live -> Live Desk unlocks cleanly
    go_live_br = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )
    assert go_live_br.status_code == 200
    assert go_live_br.json()["display_status"] == "Live"

    ok_br = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_rid}/scores",
        json={
            "standings": [
                {
                    "participant_key": row["participant_key"],
                    "kills": 4 if idx == 0 else 1,
                    "placement_points": 10 if idx == 0 else 2,
                    "auto_compute_total": True,
                    "qualified": idx == 0,
                }
                for idx, row in enumerate(br_r1["standings"])
            ]
        },
        headers=admin_hdr,
    )
    assert ok_br.status_code == 200, ok_br.text
    assert ok_br.json()["standings"][0]["total_points"] == 14
    assert any(ev[0] == "TOURNAMENT_STATUS_UPDATED" and ev[1] == br_tid for ev in ws_events)
    assert any(ev[0] == "STANDINGS_RECALCULATED" and ev[1] == br_tid for ev in ws_events)

    # 2. Elimination Live Desk lock while Scheduled
    el_tid = await _seed_parent_tournament(
        mock_db,
        "parent_ldlock_el",
        title="Valorant Lock Test",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=8,
        team_size=1,
    )
    await _register_players(mock_db, el_tid, users)
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": el_tid, "format": "elimination"},
        headers=admin_hdr,
    )
    el_r1 = (await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/rounds",
        json={"name": "Round 1", "status": "Scheduled"},
        headers=admin_hdr,
    )).json()
    el_rid = el_r1["round_id"]
    m_res = await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/rounds/{el_rid}/matches",
        json={"auto_pair": True},
        headers=admin_hdr,
    )
    el_mid = m_res.json()["matches"][0]["match_id"]

    # Score update rejected while Scheduled on both Live Desk score route & match route
    locked_el_1 = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{el_mid}/scores",
        json={"score_a": 13, "score_b": 8},
        headers=admin_hdr,
    )
    assert locked_el_1.status_code == 400

    locked_el_2 = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{el_mid}",
        json={"score_a": 13, "score_b": 8},
        headers=admin_hdr,
    )
    assert locked_el_2.status_code == 400

    # Structure-only edits (label rename) while Scheduled remain permitted
    struct_ok = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{el_mid}",
        json={"label": "Quarterfinal 1"},
        headers=admin_hdr,
    )
    assert struct_ok.status_code == 200

    # Transition tournament to Live -> Elimination Live Desk unlocks cleanly
    assert (await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )).status_code == 200

    ok_el = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{el_mid}/scores",
        json={"score_a": 13, "score_b": 9, "status": "Live"},
        headers=admin_hdr,
    )
    assert ok_el.status_code == 200, ok_el.text
    assert ok_el.json()["score_a"] == 13
    assert ok_el.json()["score_b"] == 9
    assert any(ev[0] == "MATCH_UPDATED" and ev[1] == el_tid for ev in ws_events)

    # Transition tournament to Completed -> Live Desk locks again
    assert (await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/status",
        json={"status": "Completed"},
        headers=admin_hdr,
    )).status_code == 200

    locked_completed = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{el_mid}/scores",
        json={"score_a": 14, "score_b": 12},
        headers=admin_hdr,
    )
    assert locked_completed.status_code == 400


@pytest.mark.asyncio
async def test_standalone_broadcast_youtube_url_and_three_stream_statuses_without_obs(client, mock_db, monkeypatch):
    await _seed_admin_game_and_players(mock_db, 2, prefix="bcast3")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    import app.api.v1.endpoints.tournament_engine as ep_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)
    monkeypatch.setattr(ep_te, "emit_tournament_event", _capture_ws)

    tid = await _seed_parent_tournament(
        mock_db,
        "parent_bcast3",
        title="YouTube Broadcast Test",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=8,
        team_size=5,
    )
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": tid, "format": "elimination"},
        headers=admin_hdr,
    )

    yt_link = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    # Invalid stream status rejected cleanly
    bad_st = await client.patch(
        f"/api/v1/admin/live-tournaments/{tid}/broadcast",
        json={"youtube_url": yt_link, "stream_status": "ended"},
        headers=admin_hdr,
    )
    assert bad_st.status_code == 422

    for st_val, expected_live in (("not_started", False), ("live", True), ("paused", False)):
        res = await client.patch(
            f"/api/v1/admin/live-tournaments/{tid}/broadcast",
            json={"youtube_url": yt_link, "stream_status": st_val},
            headers=admin_hdr,
        )
        assert res.status_code == 200, res.text
        b = res.json()["broadcast"]
        assert b["youtube_url"] == yt_link
        assert b["stream_url"] == yt_link
        assert b["stream_status"] == st_val
        assert b["is_live"] is expected_live
        assert "overlay_enabled" not in b

        pub = (await client.get(f"/api/v1/tournaments/{tid}/structure")).json()
        assert pub["tournament"]["broadcast"]["stream_status"] == st_val
        assert pub["tournament"]["broadcast"]["youtube_url"] == yt_link
        assert "overlay_enabled" not in pub["tournament"]["broadcast"]

    assert sum(1 for ev in ws_events if ev[0] == "BROADCAST_UPDATED" and ev[1] == tid) == 3


@pytest.mark.asyncio
async def test_preconfigured_scoring_and_rating_rules_patch_and_validation(client, mock_db, monkeypatch):
    await _seed_admin_game_and_players(mock_db, 2, prefix="rules")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)

    br_tid = await _seed_parent_tournament(
        mock_db,
        "parent_rules_br",
        title="Rules Preset Cup",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=25,
        team_size=4,
    )
    sched_res = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": br_tid, "format": "battle_royale"},
        headers=admin_hdr,
    )
    assert sched_res.status_code == 201

    patch_res = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rules",
        json={
            "points_per_kill": 2,
            "points_per_zone": 2,
            "points_table": {"1": 15, "2": 12, "3": 10},
            "quick_bonus_presets": [1, 2, 4, 5, 10],
            "winner_rating_delta": 20,
            "mvp_rating_delta": 12,
            "most_kills_rating_delta": 8,
        },
        headers=admin_hdr,
    )
    assert patch_res.status_code == 200, patch_res.text
    cfg = patch_res.json()["format_config"]
    assert cfg["points_per_kill"] == 2.0
    assert cfg["points_per_zone"] == 2.0
    assert cfg["points_table"]["1"] == 15.0
    assert cfg["quick_bonus_presets"] == [1.0, 2.0, 4.0, 5.0, 10.0]
    assert cfg["winner_rating_delta"] == 20
    assert cfg["mvp_rating_delta"] == 12
    assert cfg["most_kills_rating_delta"] == 8

    # Negative zone points / zero rating delta rejected cleanly
    bad_zone = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rules",
        json={"points_per_zone": -1},
        headers=admin_hdr,
    )
    assert bad_zone.status_code == 422

    bad_delta = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rules",
        json={"winner_rating_delta": 0},
        headers=admin_hdr,
    )
    assert bad_delta.status_code == 422

    pub = (await client.get(f"/api/v1/tournaments/{br_tid}/structure")).json()
    assert pub["tournament"]["format_config"]["points_per_zone"] == 2.0
    assert pub["tournament"]["format_config"]["winner_rating_delta"] == 20
    assert any(ev[0] == "RULES_UPDATED" and ev[1] == br_tid for ev in ws_events)


@pytest.mark.asyncio
async def test_br_25_team_bulk_scoring_auto_placement_and_player_kill_rollup(client, mock_db, monkeypatch):
    # Seed 25 captains + 3 teammates for team 1 so squad player kill roll-up is tested alongside 25 teams
    captains = await _seed_admin_game_and_players(mock_db, 25, prefix="br25")
    extra_members = []
    for m_idx in range(1, 4):
        uid = f"br25_squad1_m{m_idx}"
        extra_members.append({
            "_id": uid,
            "id": uid,
            "email": f"{uid}@ametheus.gg",
            "username": f"squad1_p{m_idx}",
            "display_name": f"Squad1 Player {m_idx}",
            "role": "PLAYER",
        })
    await mock_db.users.insert_many(extra_members)

    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)

    parent_tid = await _seed_parent_tournament(
        mock_db,
        "parent_br25_bulk",
        title="BGMI 25-Team Pro Lobby",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=25,
        team_size=4,
    )
    team_keys = []
    for idx, cap in enumerate(captains, start=1):
        team_id = f"team_br25_{idx:02d}"
        members = [{"user_id": cap["id"]}]
        if idx == 1:
            members.extend({"user_id": m["id"]} for m in extra_members)
        await mock_db.teams.insert_one({
            "_id": team_id,
            "id": team_id,
            "name": f"Squad {idx:02d}",
            "captain_id": cap["id"],
            "members": members,
        })
        await mock_db.tournament_registrations.insert_one({
            "_id": f"reg_br25_{idx:02d}",
            "tournament_id": parent_tid,
            "team_id": team_id,
            "player_id": cap["id"],
            "user_id": cap["id"],
            "payment_status": "PAID",
            "status": "CONFIRMED",
            "seed": idx,
        })
        team_keys.append(f"team:{team_id}")

    sched_res = await client.post(
        "/api/v1/admin/live-tournaments",
        json={
            "tournament_id": parent_tid,
            "format": "battle_royale",
            "format_config": {
                "points_per_kill": 2,
                "points_per_zone": 2,
                "points_table": {"1": 15, "2": 12, "3": 10, "4": 8, "24": 1, "25": 0},
                "quick_bonus_presets": [1, 2, 4, 5, 10],
            },
        },
        headers=admin_hdr,
    )
    assert sched_res.status_code == 201

    assert (await client.patch(
        f"/api/v1/admin/live-tournaments/{parent_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )).status_code == 200

    round_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds",
        json={"name": "Finals Lobby", "status": "Live", "assign_all_parent": True},
        headers=admin_hdr,
    )
    assert round_res.status_code == 201, round_res.text
    rid = round_res.json()["round_id"]
    assert len(round_res.json()["standings"]) == 25
    assert len(round_res.json()["standings"][0]["roster_members"]) in (1, 4)

    # 1. Bulk +1 zone survived across all 25 teams -> +2 zone points each
    zone_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{rid}/bulk-action",
        json={"action": "increment_zone", "participant_keys": team_keys, "delta": 1},
        headers=admin_hdr,
    )
    assert zone_res.status_code == 200, zone_res.text
    for row in zone_res.json()["standings"]:
        assert row["zones_survived"] == 1
        assert row["zone_points"] == 2
        assert row["total_points"] == 2

    # 2. Bulk +4 bonus across all 25 teams -> total_points becomes 6
    bonus_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{rid}/bulk-action",
        json={"action": "add_bonus", "participant_keys": team_keys, "delta": 4},
        headers=admin_hdr,
    )
    assert bonus_res.status_code == 200
    for row in bonus_res.json()["standings"]:
        assert row["bonus_points"] == 4
        assert row["total_points"] == 6

    # 3. Eliminate teams 25 down to 2 sequentially (team_keys[24] -> #25 ... team_keys[1] -> #2)
    for elim_idx in range(24, 0, -1):
        res = await client.post(
            f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{rid}/bulk-action",
            json={"action": "set_eliminated", "participant_keys": [team_keys[elim_idx]]},
            headers=admin_hdr,
        )
        assert res.status_code == 200
        by_key = {r["participant_key"]: r for r in res.json()["standings"]}
        expected_place = elim_idx + 1
        assert by_key[team_keys[elim_idx]]["placement"] == expected_place
        assert by_key[team_keys[elim_idx]]["is_alive"] is False

    # Last surviving team (team_keys[0]) auto-receives Rank #1 and 15 placement pts (total = 2 + 4 + 15 = 21)
    by_key = {r["participant_key"]: r for r in res.json()["standings"]}
    winner_row = by_key[team_keys[0]]
    assert winner_row["is_alive"] is True
    assert winner_row["placement"] == 1
    assert winner_row["placement_points"] == 15
    assert winner_row["total_points"] == 21
    assert len(winner_row["roster_members"]) == 4

    # 4. Mark team 2 back Alive -> clears team 2's #2 and clears team 1's auto-#1
    revive_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{rid}/bulk-action",
        json={"action": "set_alive", "participant_keys": [team_keys[1]]},
        headers=admin_hdr,
    )
    assert revive_res.status_code == 200
    revived_by_key = {r["participant_key"]: r for r in revive_res.json()["standings"]}
    assert revived_by_key[team_keys[1]]["is_alive"] is True
    assert revived_by_key[team_keys[1]]["placement"] is None
    assert revived_by_key[team_keys[0]]["placement"] is None

    # Re-eliminate team 2 -> team 1 becomes #1 again
    await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{rid}/bulk-action",
        json={"action": "set_eliminated", "participant_keys": [team_keys[1]]},
        headers=admin_hdr,
    )

    # 5. Individual player kills on team 1 member br25_squad1_m2 -> rolls up to team kills + top_fragger
    star_player_id = "br25_squad1_m2"
    pk_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{rid}/bulk-action",
        json={
            "action": "player_kill",
            "participant_keys": [team_keys[0]],
            "player_user_id": star_player_id,
            "delta": 3,
        },
        headers=admin_hdr,
    )
    assert pk_res.status_code == 200, pk_res.text
    pk_by_key = {r["participant_key"]: r for r in pk_res.json()["standings"]}
    t1_row = pk_by_key[team_keys[0]]
    assert t1_row["kills"] == 3
    # Total: 3 kills * 2 (6) + 1 zone * 2 (2) + #1 placement (15) + bonus (4) = 27
    assert t1_row["total_points"] == 27
    assert pk_res.json()["top_fragger"]["user_id"] == star_player_id
    assert pk_res.json()["top_fragger"]["kills"] == 3

    # Manual placement override works cleanly without changing alive flag
    ov_res = await client.post(
        f"/api/v1/admin/live-tournaments/{parent_tid}/rounds/{rid}/bulk-action",
        json={"action": "set_placement", "participant_keys": [team_keys[24]], "placement": 4},
        headers=admin_hdr,
    )
    assert ov_res.status_code == 200
    ov_by_key = {r["participant_key"]: r for r in ov_res.json()["standings"]}
    assert ov_by_key[team_keys[24]]["placement"] == 4
    assert ov_by_key[team_keys[24]]["placement_points"] == 8
    assert any(ev[0] == "STANDINGS_RECALCULATED" and ev[1] == parent_tid for ev in ws_events)


@pytest.mark.asyncio
async def test_post_match_website_leaderboard_rating_awards_and_duplicate_guard_both_formats(client, mock_db, monkeypatch):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="awd")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    player_hdr = _headers("outsider_player", "PLAYER")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)

    # --- A. Battle Royale Completed Round Rating Awards ---
    br_tid = await _seed_parent_tournament(
        mock_db,
        "parent_award_br",
        title="BGMI Rating Cup",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=16,
        team_size=1,
    )
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": br_tid, "format": "battle_royale"},
        headers=admin_hdr,
    )
    await client.patch(f"/api/v1/admin/live-tournaments/{br_tid}/status", json={"status": "Live"}, headers=admin_hdr)

    for u in users[:2]:
        await mock_db.tournament_registrations.insert_one({
            "_id": f"reg_awdbr_{u['id']}",
            "tournament_id": br_tid,
            "user_id": u["id"],
            "player_id": u["id"],
            "payment_status": "PAID",
            "status": "CONFIRMED",
        })
    br_round = (await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds",
        json={"name": "Final Zone", "status": "Live", "assign_all_parent": True},
        headers=admin_hdr,
    )).json()
    br_rid = br_round["round_id"]

    # Blocked while round is still Live (must be Completed)
    not_done = await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rating-awards",
        json={"round_id": br_rid, "awards": [{"player_id": users[0]["id"], "delta": 15, "role_tag": "Winner"}]},
        headers=admin_hdr,
    )
    assert not_done.status_code == 400

    # Mark round Completed -> admin awards Winner (+15) and Most Kills (+7)
    await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_rid}",
        json={"status": "Completed"},
        headers=admin_hdr,
    )

    # Non-admin denied
    forb = await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rating-awards",
        json={"round_id": br_rid, "awards": [{"player_id": users[0]["id"], "delta": 15, "role_tag": "Winner"}]},
        headers=player_hdr,
    )
    assert forb.status_code == 403

    br_awd = await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rating-awards",
        json={
            "round_id": br_rid,
            "awards": [
                {"player_id": users[0]["id"], "delta": 15, "role_tag": "Winner"},
                {"player_id": users[1]["id"], "delta": 7, "role_tag": "Most Kills"},
            ],
        },
        headers=admin_hdr,
    )
    assert br_awd.status_code == 200, br_awd.text
    assert len(br_awd.json()["awards"]) == 2

    # Check player_ratings (game + all) and public leaderboard API
    pr_game = await mock_db.player_ratings.find_one({"user_id": users[0]["id"], "game_id": "game_bgmi"})
    pr_all = await mock_db.player_ratings.find_one({"user_id": users[0]["id"], "game_id": "all"})
    assert pr_game["rating"] == 515
    assert pr_all["rating"] == 515

    lb_game_res = await client.get("/api/v1/leaderboard?game=bgmi")
    assert lb_game_res.status_code == 200
    lb_row = next(r for r in lb_game_res.json() if r["id"] == users[0]["id"])
    assert lb_row["rating"] == 515

    lb_all_res = await client.get("/api/v1/leaderboard")
    assert lb_all_res.status_code == 200
    lb_all_row = next(r for r in lb_all_res.json() if r["id"] == users[0]["id"])
    assert lb_all_row["rating"] == 515

    # Duplicate award for the same player & BR round returns 409 and does NOT double-credit
    dup_br = await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rating-awards",
        json={"round_id": br_rid, "awards": [{"player_id": users[0]["id"], "delta": 15, "role_tag": "Winner"}]},
        headers=admin_hdr,
    )
    assert dup_br.status_code == 409
    assert (await mock_db.player_ratings.find_one({"user_id": users[0]["id"], "game_id": "all"}))["rating"] == 515

    # --- B. Elimination Completed Match + Champion + Rating Award ---
    el_tid = await _seed_parent_tournament(
        mock_db,
        "parent_award_el",
        title="Valorant Rating Clash",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=8,
        team_size=1,
    )
    for u in users[2:4]:
        await mock_db.tournament_registrations.insert_one({
            "_id": f"reg_awdel_{u['id']}",
            "tournament_id": el_tid,
            "user_id": u["id"],
            "player_id": u["id"],
            "payment_status": "PAID",
            "status": "CONFIRMED",
        })
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": el_tid, "format": "elimination"},
        headers=admin_hdr,
    )
    await client.patch(f"/api/v1/admin/live-tournaments/{el_tid}/status", json={"status": "Live"}, headers=admin_hdr)

    el_round = (await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/rounds",
        json={"name": "Final", "status": "Live"},
        headers=admin_hdr,
    )).json()
    el_match = (await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/rounds/{el_round['round_id']}/matches",
        json={"competitor_a_id": f"user:{users[2]['id']}", "competitor_b_id": f"user:{users[3]['id']}", "status": "Live"},
        headers=admin_hdr,
    )).json()
    el_mid = el_match["match_id"]
    winner_pid = el_match["participants"][0]["participant_id"]

    # Score match -> Completed + crown_champion=True
    score_res = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{el_mid}/scores",
        json={
            "score_a": 13,
            "score_b": 10,
            "winner_id": winner_pid,
            "status": "Completed",
            "crown_champion": True,
        },
        headers=admin_hdr,
    )
    assert score_res.status_code == 200, score_res.text

    pub_el = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert pub_el["tournament"]["champion"]["user_id"] == users[2]["id"]

    el_awd = await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/rating-awards",
        json={
            "round_id": el_round["round_id"],
            "match_id": el_mid,
            "awards": [
                {"player_id": users[2]["id"], "delta": 20, "role_tag": "Winner"},
                {"player_id": users[3]["id"], "delta": 10, "role_tag": "MVP"},
            ],
        },
        headers=admin_hdr,
    )
    assert el_awd.status_code == 200, el_awd.text
    assert (await mock_db.player_ratings.find_one({"user_id": users[2]["id"], "game_id": "all"}))["rating"] == 520

    # Duplicate Elimination match award returns 409
    dup_el = await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/rating-awards",
        json={
            "round_id": el_round["round_id"],
            "match_id": el_mid,
            "awards": [{"player_id": users[2]["id"], "delta": 20, "role_tag": "Winner"}],
        },
        headers=admin_hdr,
    )
    assert dup_el.status_code == 409
    assert (await mock_db.player_ratings.find_one({"user_id": users[2]["id"], "game_id": "all"}))["rating"] == 520
    assert any(ev[0] == "RATINGS_AWARDED" and ev[1] == el_tid for ev in ws_events)


@pytest.mark.asyncio
async def test_live_tournament_operational_statuses_scheduled_live_paused_never_registration(
    client, mock_db, monkeypatch
):
    users = await _seed_admin_game_and_players(mock_db, 2, prefix="st3")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)

    tid = await _seed_parent_tournament(
        mock_db,
        "parent_status_3mode",
        title="Three Operational Statuses Cup",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=8,
        team_size=1,
    )
    await _register_players(mock_db, tid, users)

    created = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": tid, "format": "elimination"},
        headers=admin_hdr,
    )
    assert created.status_code == 201, created.text
    c_json = created.json()
    assert c_json["status"] == "scheduled"
    assert c_json["display_status"] == "Scheduled"
    assert c_json["status"] not in ("registration_open", "registration_closed")

    # Public hub & structure report operational 'scheduled', never registration_closed
    pub_list = (await client.get("/api/v1/tournaments/live")).json()["tournaments"]
    pub_item = next(t for t in pub_list if t["tournament_id"] == tid)
    assert pub_item["status"] == "scheduled"
    assert pub_item["display_status"] == "Scheduled"

    # Transition Scheduled -> Live -> Paused -> Live -> Completed
    for target, expected_eng, expected_disp in [
        ("Live", "live", "Live"),
        ("Paused", "paused", "Paused"),
        ("Scheduled", "scheduled", "Scheduled"),
        ("Live", "live", "Live"),
        ("Completed", "completed", "Completed"),
    ]:
        res = await client.patch(
            f"/api/v1/admin/live-tournaments/{tid}/status",
            json={"status": target},
            headers=admin_hdr,
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == expected_eng
        assert res.json()["display_status"] == expected_disp

        pub_struct = (await client.get(f"/api/v1/tournaments/{tid}/structure")).json()
        assert pub_struct["tournament"]["status"] == expected_eng
        assert pub_struct["tournament"]["display_status"] == expected_disp
        assert pub_struct["tournament"]["status"] not in ("registration_open", "registration_closed")

    # Paused state locks Live Desk scoring
    await client.patch(
        f"/api/v1/admin/live-tournaments/{tid}/status",
        json={"status": "Paused"},
        headers=admin_hdr,
    )
    r1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{tid}/rounds",
            json={"name": "Round 1", "status": "Live"},
            headers=admin_hdr,
        )
    ).json()
    m1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{tid}/rounds/{r1['round_id']}/matches",
            json={"competitor_a_id": f"user:{users[0]['id']}", "competitor_b_id": f"user:{users[1]['id']}"},
            headers=admin_hdr,
        )
    ).json()
    locked_paused = await client.patch(
        f"/api/v1/admin/live-tournaments/{tid}/matches/{m1['match_id']}/scores",
        json={"score_a": 13, "score_b": 5},
        headers=admin_hdr,
    )
    assert locked_paused.status_code == 400
    assert "Paused" in locked_paused.json()["detail"]

    assert any(
        ev[0] == "TOURNAMENT_STATUS_UPDATED"
        and ev[1] == tid
        and ev[2]["payload"]["status"] == "paused"
        for ev in ws_events
    )


@pytest.mark.asyncio
async def test_progressive_round_visibility_history_and_dynamic_winner_allocation_to_next_round(
    client, mock_db, monkeypatch
):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="prog")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")
    ws_events = []

    async def _capture_ws(event_type: str, tournament_id: str, **kwargs):
        ws_events.append((event_type, tournament_id, kwargs))

    import app.services.tournament_engine as svc_te
    monkeypatch.setattr(svc_te, "emit_tournament_event", _capture_ws)

    # --- A. Elimination: Progressive Round Visibility, History & Dynamic Winner Allocation ---
    el_tid = await _seed_parent_tournament(
        mock_db,
        "parent_prog_elim",
        title="Progressive Knockout Cup",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=8,
        team_size=1,
    )
    await _register_players(mock_db, el_tid, users)
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": el_tid, "format": "elimination"},
        headers=admin_hdr,
    )
    await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )

    # Zero placeholder rounds initially
    init_pub = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert init_pub["rounds"] == []
    assert init_pub["previous_round_winners"] == []

    # Admin creates Round 1 only -> only Round 1 visible (Round 2 not rendered yet)
    r1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{el_tid}/rounds",
            json={"name": "Round 1", "status": "Live"},
            headers=admin_hdr,
        )
    ).json()
    r1_id = r1["round_id"]
    m1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{el_tid}/rounds/{r1_id}/matches",
            json={
                "competitor_a_id": f"user:{users[0]['id']}",
                "competitor_b_id": f"user:{users[1]['id']}",
                "status": "Live",
            },
            headers=admin_hdr,
        )
    ).json()
    m2 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{el_tid}/rounds/{r1_id}/matches",
            json={
                "competitor_a_id": f"user:{users[2]['id']}",
                "competitor_b_id": f"user:{users[3]['id']}",
                "status": "Live",
            },
            headers=admin_hdr,
        )
    ).json()

    after_r1_create = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert len(after_r1_create["rounds"]) == 1
    assert after_r1_create["rounds"][0]["name"] == "Round 1"
    assert after_r1_create["rounds"][0]["is_completed"] is False

    # Complete both Round 1 matches on Live Desk (winners: users[0] and users[2])
    m1_win_pid = m1["participants"][0]["participant_id"]
    m2_win_pid = m2["participants"][0]["participant_id"]
    await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{m1['match_id']}/scores",
        json={"score_a": 13, "score_b": 6, "winner_id": m1_win_pid, "status": "Completed"},
        headers=admin_hdr,
    )
    await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/matches/{m2['match_id']}/scores",
        json={"score_a": 13, "score_b": 10, "winner_id": m2_win_pid, "status": "Completed"},
        headers=admin_hdr,
    )
    await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/rounds/{r1_id}",
        json={"status": "Completed"},
        headers=admin_hdr,
    )

    # Verify History readiness & dynamic winner pool
    part_pool_res = await client.get(
        f"/api/v1/admin/live-tournaments/{el_tid}/participants",
        headers=admin_hdr,
    )
    assert part_pool_res.status_code == 200
    winner_keys = [w["participant_key"] for w in part_pool_res.json()["previous_round_winners"]]
    assert winner_keys == [f"user:{users[0]['id']}", f"user:{users[2]['id']}"]

    pub_after_r1_done = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert pub_after_r1_done["rounds"][0]["is_completed"] is True
    assert [w["participant_key"] for w in pub_after_r1_done["previous_round_winners"]] == winner_keys

    # Admin creates Round 2 and assigns Round 1 winners into Round 2 Match 1
    r2 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{el_tid}/rounds",
            json={"name": "Final", "status": "Scheduled"},
            headers=admin_hdr,
        )
    ).json()
    r2_m1 = await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/rounds/{r2['round_id']}/matches",
        json={
            "competitor_a_id": winner_keys[0],
            "competitor_b_id": winner_keys[1],
            "status": "Scheduled",
        },
        headers=admin_hdr,
    )
    assert r2_m1.status_code == 201, r2_m1.text
    r2_parts = r2_m1.json()["participants"]
    assert [p["user_id"] for p in r2_parts] == [users[0]["id"], users[2]["id"]]

    pub_r2 = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert [r["name"] for r in pub_r2["rounds"]] == ["Round 1", "Final"]

    # --- B. Battle Royale: Real Rating + Rating Award History Deltas + Qualifier Pool ---
    await mock_db.player_ratings.insert_one({
        "_id": "pr_prog_custom",
        "user_id": users[0]["id"],
        "game_id": "game_bgmi",
        "game_slug": "bgmi",
        "rating": 650,
        "highest_rating": 650,
    })
    br_tid = await _seed_parent_tournament(
        mock_db,
        "parent_prog_br",
        title="Progressive BR History",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=16,
        team_size=1,
    )
    await _register_players(mock_db, br_tid, users)
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": br_tid, "format": "battle_royale"},
        headers=admin_hdr,
    )
    await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )

    br_r1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{br_tid}/rounds",
            json={"name": "Lobby 1", "status": "Live", "assign_all_parent": True},
            headers=admin_hdr,
        )
    ).json()
    # Mark users[0] and users[1] qualified & complete Lobby 1
    await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_r1['round_id']}/scores",
        json={
            "standings": [
                {"participant_key": f"user:{users[0]['id']}", "kills": 5, "placement": 1, "qualified": True, "auto_compute_total": True},
                {"participant_key": f"user:{users[1]['id']}", "kills": 2, "placement": 2, "qualified": True, "auto_compute_total": True},
            ]
        },
        headers=admin_hdr,
    )
    await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_r1['round_id']}",
        json={"status": "Completed"},
        headers=admin_hdr,
    )
    await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rating-awards",
        json={
            "round_id": br_r1["round_id"],
            "awards": [{"player_id": users[0]["id"], "delta": 15, "role_tag": "Winner"}],
        },
        headers=admin_hdr,
    )

    pub_br = (await client.get(f"/api/v1/tournaments/{br_tid}/structure")).json()
    br_r1_out = pub_br["rounds"][0]
    assert br_r1_out["is_completed"] is True
    u0_row = next(s for s in br_r1_out["standings"] if s["user_id"] == users[0]["id"])
    assert u0_row["rating"] == 665
    assert u0_row["rating_delta"] == 15
    assert any("Winner" in tag for tag in u0_row["rating_award_tags"])
    assert [w["participant_key"] for w in pub_br["previous_round_winners"]] == [
        f"user:{users[0]['id']}",
        f"user:{users[1]['id']}",
    ]
    assert any(ev[0] == "MATCH_CREATED" and ev[1] == el_tid for ev in ws_events)


@pytest.mark.asyncio
async def test_status_live_auto_activates_round_and_match_and_is_live_flag(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="st_u")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    # 1. Elimination: Scheduled -> Live auto-promotes Round 1 + Match 1 -> Paused -> Live
    el_tid = await _seed_parent_tournament(
        mock_db,
        "parent_autolive_el",
        title="Auto Live Elimination",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=8,
        team_size=1,
    )
    await _register_players(mock_db, el_tid, users)
    res_ext = await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": el_tid, "format": "elimination"},
        headers=admin_hdr,
    )
    assert res_ext.status_code == 201, res_ext.text
    assert res_ext.json()["is_live"] is False

    r1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{el_tid}/rounds",
            json={"name": "Round 1", "status": "Scheduled", "participant_keys": [f"user:{u['id']}" for u in users]},
            headers=admin_hdr,
        )
    ).json()
    m1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{el_tid}/rounds/{r1['round_id']}/matches",
            json={
                "competitor_a_id": f"user:{users[0]['id']}",
                "competitor_b_id": f"user:{users[1]['id']}",
                "status": "Scheduled",
            },
            headers=admin_hdr,
        )
    ).json()
    assert r1["status"] == "Scheduled"
    assert m1["status"] == "Scheduled"

    pub_before = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert pub_before["tournament"]["is_live"] is False
    assert pub_before["rounds"][0]["status"] == "Scheduled"

    go_live = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )
    assert go_live.status_code == 200, go_live.text
    assert go_live.json()["status"] == "live"
    assert go_live.json()["display_status"] == "Live"
    assert go_live.json()["is_live"] is True

    pub_live = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert pub_live["tournament"]["is_live"] is True
    assert pub_live["rounds"][0]["status"] == "Live"
    assert pub_live["matches"][0]["status"] == "Live"

    pub_list = (await client.get("/api/v1/tournaments/live")).json()["tournaments"]
    el_list_item = next(t for t in pub_list if t["tournament_id"] == el_tid)
    assert el_list_item["is_live"] is True
    assert el_list_item["display_status"] == "Live"

    pause_res = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/status",
        json={"status": "Paused"},
        headers=admin_hdr,
    )
    assert pause_res.status_code == 200
    assert pause_res.json()["display_status"] == "Paused"
    assert pause_res.json()["is_live"] is False


@pytest.mark.asyncio
async def test_lobby_capacity_100_persists_through_create_edit_and_round_creation(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="cap_u")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    # Seed BGMI Squad tournament (team_size=4) which used to fall back to hardcoded 25
    br_tid = await _seed_parent_tournament(
        mock_db,
        "parent_cap_100",
        title="BGMI 100 Lobby Squad",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=100,
        team_size=4,
    )
    await _register_players(mock_db, br_tid, users)

    res_create = await client.post(
        "/api/v1/admin/live-tournaments",
        json={
            "tournament_id": br_tid,
            "format": "battle_royale",
            "format_config": {
                "lobby_capacity": 100,
                "points_per_kill": 2,
                "points_per_zone": 1,
                "points_table": {"1": 15, "2": 12},
            },
        },
        headers=admin_hdr,
    )
    assert res_create.status_code == 201, res_create.text
    created = res_create.json()
    assert created["lobby_capacity"] == 100
    assert created["default_lobby_capacity"] == 100
    assert created["format_config"]["lobby_capacity"] == 100

    # Verify update via /rules and /admin/tournaments preserve explicit capacity
    res_rules = await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rules",
        json={"lobby_capacity": 80},
        headers=admin_hdr,
    )
    assert res_rules.status_code == 200, res_rules.text
    assert res_rules.json()["format_config"]["lobby_capacity"] == 80

    res_patch = await client.patch(
        f"/api/v1/admin/tournaments/{br_tid}",
        json={"lobby_capacity": 100, "format_config": {"lobby_capacity": 100}},
        headers=admin_hdr,
    )
    assert res_patch.status_code == 200, res_patch.text
    assert res_patch.json()["lobby_capacity"] == 100

    pub_struct = (await client.get(f"/api/v1/tournaments/{br_tid}/structure")).json()
    assert pub_struct["tournament"]["lobby_capacity"] == 100
    assert pub_struct["tournament"]["default_lobby_capacity"] == 100
    assert pub_struct["tournament"]["format_config"]["lobby_capacity"] == 100

    # Create round without explicit lobby_capacity -> inherits 100, not 25
    r1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{br_tid}/rounds",
            json={"name": "Lobby Alpha", "status": "Scheduled", "assign_all_parent": True},
            headers=admin_hdr,
        )
    ).json()
    assert r1["lobby_capacity"] == 100


@pytest.mark.asyncio
async def test_custom_scoring_rules_increment_action_and_total_points_recalculation(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="cust_u")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    br_tid = await _seed_parent_tournament(
        mock_db,
        "parent_custom_rules",
        title="Custom Rules BR Cup",
        game="BGMI",
        game_id="game_bgmi",
        status="REGISTRATION_CLOSED",
        max_teams=16,
        team_size=1,
    )
    await _register_players(mock_db, br_tid, users)
    res_ext = await client.post(
        "/api/v1/admin/live-tournaments",
        json={
            "tournament_id": br_tid,
            "format": "battle_royale",
            "format_config": {
                "lobby_capacity": 64,
                "points_per_kill": 1,
                "points_per_zone": 2,
                "points_table": {"1": 15, "2": 12},
                "custom_scoring_rules": [
                    {"id": "first_blood", "label": "First Blood", "points": 5},
                    {"id": "airdrop_claim", "label": "Airdrop Claim", "points": 3},
                ],
            },
        },
        headers=admin_hdr,
    )
    assert res_ext.status_code == 201, res_ext.text

    await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )
    br_r1 = (
        await client.post(
            f"/api/v1/admin/live-tournaments/{br_tid}/rounds",
            json={"name": "Matchday 1", "status": "Live", "assign_all_parent": True},
            headers=admin_hdr,
        )
    ).json()
    pk0 = f"user:{users[0]['id']}"

    # Apply +2 clicks on First Blood (2*5=10), +3 kills (3*1=3), +1 zone (1*2=2) => total 15
    await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_r1['round_id']}/bulk-action",
        json={"action": "increment_custom_rule", "rule_id": "first_blood", "participant_keys": [pk0], "delta": 2},
        headers=admin_hdr,
    )
    await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_r1['round_id']}/bulk-action",
        json={"action": "increment_kill", "participant_keys": [pk0], "delta": 3},
        headers=admin_hdr,
    )
    res_z = await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_r1['round_id']}/bulk-action",
        json={"action": "increment_zone", "participant_keys": [pk0], "delta": 1},
        headers=admin_hdr,
    )
    assert res_z.status_code == 200, res_z.text
    row0 = next(r for r in res_z.json()["standings"] if r["participant_key"] == pk0)
    assert row0["custom_counts"]["first_blood"] == 2
    assert row0["custom_points"] == 10
    assert row0["zone_points"] == 2
    assert row0["total_points"] == 15
    assert row0["rank"] == 1

    pub_struct = (await client.get(f"/api/v1/tournaments/{br_tid}/structure")).json()
    assert len(pub_struct["tournament"]["format_config"]["custom_scoring_rules"]) == 2
    pub_row0 = next(r for r in pub_struct["rounds"][0]["standings"] if r["participant_key"] == pk0)
    assert pub_row0["custom_points"] == 10
    assert pub_row0["total_points"] == 15

    # Also test R1 -> R2 winner advancement resets custom_counts on R2 cleanly
    await client.patch(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_r1['round_id']}",
        json={"status": "Completed"},
        headers=admin_hdr,
    )
    adv_res = await client.post(
        f"/api/v1/admin/live-tournaments/{br_tid}/rounds/{br_r1['round_id']}/advance",
        json={"top_n": 2},
        headers=admin_hdr,
    )
    assert adv_res.status_code == 200, adv_res.text
    r2_row0 = adv_res.json()["target_round"]["standings"][0]
    assert r2_row0["custom_points"] == 0
    assert r2_row0["total_points"] == 0


@pytest.mark.asyncio
async def test_completed_tournament_finalize_awards_winners_and_payout_integration(client, mock_db):
    users = await _seed_admin_game_and_players(mock_db, 4, prefix="fin_u")
    admin_hdr = _headers("admin_master", "SUPER_ADMIN")

    await mock_db.player_ratings.insert_one({
        "_id": "pr_fin_u0_val",
        "user_id": users[0]["id"],
        "game_id": "game_val",
        "game_slug": "valorant",
        "rating": 700,
        "highest_rating": 700,
    })

    el_tid = await _seed_parent_tournament(
        mock_db,
        "parent_fin_awards",
        title="Finals Masters Cup",
        game="Valorant",
        game_id="game_val",
        status="REGISTRATION_CLOSED",
        max_teams=4,
        team_size=1,
        prize_pool_inr=5000,
    )
    await _register_players(mock_db, el_tid, users)
    await client.post(
        "/api/v1/admin/live-tournaments",
        json={"tournament_id": el_tid, "format": "elimination"},
        headers=admin_hdr,
    )
    await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/status",
        json={"status": "Live"},
        headers=admin_hdr,
    )

    # Guard: cannot call finalize-awards before Tournament Status == Completed
    premature = await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/finalize-awards",
        json={
            "final_winners": [{"placement": "1st", "participant_key": f"user:{users[0]['id']}"}],
            "awards": [{"player_id": users[0]["id"], "title": "MVP of the Tournament", "rating_delta": 50}],
        },
        headers=admin_hdr,
    )
    assert premature.status_code == 400

    # Mark Tournament Completed
    comp = await client.patch(
        f"/api/v1/admin/live-tournaments/{el_tid}/status",
        json={"status": "Completed"},
        headers=admin_hdr,
    )
    assert comp.status_code == 200
    assert comp.json()["display_status"] == "Completed"

    fin = await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/finalize-awards",
        json={
            "final_winners": [{"placement": "1st", "participant_key": f"user:{users[0]['id']}"}],
            "awards": [
                {"player_id": users[0]["id"], "title": "MVP of the Tournament", "rating_delta": 50, "reason": "Clutch IGL"},
                {"player_id": users[1]["id"], "title": "Most Kills", "rating_delta": 30},
                {"player_id": users[2]["id"], "title": "Most Survived Player", "rating_delta": 20},
                {"player_id": users[3]["id"], "title": "Most Damage", "rating_delta": 0},
                {"player_id": users[0]["id"], "title": "Clutch God", "rating_delta": 15},
            ],
        },
        headers=admin_hdr,
    )
    assert fin.status_code == 200, fin.text
    fin_body = fin.json()
    assert fin_body["champion"]["user_id"] == users[0]["id"]
    assert len(fin_body["final_winners"]) == 1
    assert len(fin_body["tournament_awards"]) == 5

    # Verify both game bucket and "all" bucket updated (users[0]: 700 + 50 + 15 = 765)
    game_bucket = await mock_db.player_ratings.find_one({"user_id": users[0]["id"], "game_id": {"$in": ["game_val", "valorant"]}})
    all_bucket = await mock_db.player_ratings.find_one({"user_id": users[0]["id"], "game_id": "all"})
    assert game_bucket["rating"] == 765
    assert all_bucket["rating"] == 565

    # Duplicate exact (player_id, title) is blocked with 409
    dup = await client.post(
        f"/api/v1/admin/live-tournaments/{el_tid}/finalize-awards",
        json={"awards": [{"player_id": users[0]["id"], "title": "MVP of the Tournament", "rating_delta": 10}]},
        headers=admin_hdr,
    )
    assert dup.status_code == 409

    # Public structure reflects champion, final_winners, and tournament_awards
    pub_fin = (await client.get(f"/api/v1/tournaments/{el_tid}/structure")).json()
    assert pub_fin["tournament"]["champion"]["user_id"] == users[0]["id"]
    assert len(pub_fin["tournament"]["final_winners"]) == 1
    assert len(pub_fin["tournament"]["tournament_awards"]) == 5

    # Prize payout integration for canonical user_id works
    payout = await client.post(
        "/api/v1/admin/tournaments/payouts",
        json={
            "recipient_user_id": users[0]["id"],
            "tournament_id": el_tid,
            "placement": "1st",
            "amount_inr": 2500,
        },
        headers=admin_hdr,
    )
    assert payout.status_code == 200, payout.text
    assert payout.json()["recipient_user_id"] == users[0]["id"]
    assert payout.json()["amount_inr"] == 2500.0
