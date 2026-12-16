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
