import math
import random
import unittest
from unittest.mock import MagicMock, patch

import pulp

import fpl_api
from fpl_api import (
    apply_external_csv_projections,
    apply_manual_player_overrides,
    calculate_accumulated_ft,
    calculate_match_factors,
    calculate_player_custom_xp,
    calculate_squad_selling_prices,
    calculate_xmins,
    fetch_minileague_eo,
    fetch_user_chips_status,
)
from optimizer import (
    _build_mip_solver,
    apply_xp_noise,
    compare_transfer_strategies,
    run_sensitivity_analysis,
    solve_multi_period_fpl,
    solve_multi_period_fpl_alternatives,
)


def _make_player(
    pid: int,
    pos_id: int,
    team_id: int,
    price: float,
    xp: float,
    in_team: int = 0,
    xmins: float = 90.0,
    status: str = "a",
    gws=(10, 11, 12),
):
    pos_names = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
    return {
        "id": pid,
        "web_name": f"P{pid}",
        "full_name": f"Player {pid}",
        "team": f"T{team_id}",
        "team_id": team_id,
        "position": pos_names[pos_id],
        "pos_id": pos_id,
        "buy_price": price,
        "sell_price": price,
        "status": status,
        "news": "",
        "selected_by_percent": 10.0,
        "total_points": 50,
        "minutes": 900 if status == "a" else 0,
        "form": round(xp, 1),
        "xmins": xmins,
        "risk": "🟢 LOW (ตัวจริง)" if xmins >= 70 else "🔴 OUT (เจ็บ/แบน)",
        "xmins_by_gw": {gw: xmins for gw in gws},
        "risk_by_gw": {gw: "🟢 LOW (ตัวจริง)" for gw in gws},
        "xp_by_gw": {gw: xp for gw in gws},
        "fixtures": {gw: f"vs T99 (H) [FDR 2]" for gw in gws},
        "is_dgw": {gw: False for gw in gws},
        "is_bgw": {gw: False for gw in gws},
        "in_initial_team": in_team,
    }


def _build_base_universe(gws=(10, 11, 12)):
    """สร้างชุดนักเตะจำลองที่มีทีม 15 คนในทีมเริ่มต้น (Pos: 2 GKP, 5 DEF, 5 MID, 3 FWD) และตลาดนักเตะครบทุกตำแหน่ง"""
    players = []
    my_ids = []
    pid = 1

    # Squad ปัจจุบัน: ใช้ทีม id 1..8 (ไม่มีทีม 15, 16, 17 เพื่อทดสอบดึงทีมที่ชอบ)
    squad_spec = [
        (1, 1, 4.5, 3.5), (1, 2, 4.5, 3.5),
        (2, 3, 4.5, 4.0), (2, 4, 4.5, 4.0), (2, 5, 4.5, 4.0), (2, 6, 4.5, 4.0), (2, 7, 4.5, 4.0),
        (3, 1, 6.0, 4.5), (3, 2, 6.0, 4.5), (3, 3, 6.0, 4.5), (3, 4, 6.0, 4.5), (3, 5, 6.0, 4.5),
        (4, 6, 7.0, 5.0), (4, 7, 7.0, 5.0), (4, 8, 7.0, 5.0),
    ]
    for pos_id, tid, price, xp in squad_spec:
        players.append(_make_player(pid, pos_id, tid, price, xp, in_team=1, gws=gws))
        my_ids.append(pid)
        pid += 1

    # ตลาดกลาง: ทีม 10..17 มีตัวเก่งทุกตำแหน่ง
    for tid in range(10, 18):
        for pos_id, price, xp in [(1, 4.5, 4.2), (2, 4.5, 4.6), (3, 6.0, 5.2), (4, 7.0, 5.6)]:
            players.append(_make_player(pid, pos_id, tid, price, xp, in_team=0, gws=gws))
            pid += 1

    return players, my_ids


class TestFplRulesAndXp(unittest.TestCase):
    def test_accumulated_ft_2024_rules_wc_and_fh_preserve(self):
        # GW1 baseline -> GW2 (0 transfers -> ft=2), GW3 WC (ft stays 2), GW4 (0 transfers -> ft=3),
        # GW5 FH (ft stays 3), GW6 (1 transfer -> rem=2, next=3), GW7 (5 transfers, 2 hits -> rem=0, next=1)
        history = {
            "current": [
                {"event": 1, "event_transfers": 0, "event_transfers_cost": 0},
                {"event": 2, "event_transfers": 0, "event_transfers_cost": 0},
                {"event": 3, "event_transfers": 8, "event_transfers_cost": 0},
                {"event": 4, "event_transfers": 0, "event_transfers_cost": 0},
                {"event": 5, "event_transfers": 11, "event_transfers_cost": 0},
                {"event": 6, "event_transfers": 1, "event_transfers_cost": 0},
            ],
            "chips": [
                {"event": 3, "name": "wildcard"},
                {"event": 5, "name": "freehit"},
            ],
        }
        self.assertEqual(calculate_accumulated_ft(history), 3)

        # ทดสอบกรณีใช้ Hits จนเกลี้ยงแล้ว
        history_hits = {
            "current": history["current"] + [
                {"event": 7, "event_transfers": 5, "event_transfers_cost": 8},
            ],
            "chips": history["chips"],
        }
        self.assertEqual(calculate_accumulated_ft(history_hits), 1)

        # ทดสอบ Cap สูงสุดที่ 5
        history_cap = {
            "current": [{"event": i, "event_transfers": 0, "event_transfers_cost": 0} for i in range(1, 10)],
            "chips": [],
        }
        self.assertEqual(calculate_accumulated_ft(history_cap), 5)

    def test_wildcard_availability_by_half_season_event(self):
        # ไม่ได้ใช้ WC1 แต่ใช้ WC2 ไปแล้วที่ GW 25 -> GW 28 ต้อง WC: False
        hist_wc2_only = {"chips": [{"event": 25, "name": "wildcard"}]}
        self.assertFalse(fetch_user_chips_status(1, 28, hist_wc2_only)["WC"])
        self.assertTrue(fetch_user_chips_status(1, 15, hist_wc2_only)["WC"])

        # ใช้ WC1 ที่ GW 12 -> GW 16 ต้อง False แต่ GW 20 ต้อง True
        hist_wc1_only = {"chips": [{"event": 12, "name": "wildcard"}]}
        self.assertFalse(fetch_user_chips_status(1, 16, hist_wc1_only)["WC"])
        self.assertTrue(fetch_user_chips_status(1, 20, hist_wc1_only)["WC"])

    def test_match_factors_poisson_and_zero_division_safe(self):
        teams = {
            1: {"att_home": 1350, "def_home": 1350, "att_away": 1250, "def_away": 1250},
            2: {"att_home": 900, "def_home": 900, "att_away": 850, "def_away": 850},
            3: {"att_home": 0, "def_home": 0, "att_away": 0, "def_away": 0},
        }
        att, cs, exp_gc = calculate_match_factors(1, 2, True, teams)
        self.assertTrue(0.55 <= att <= 1.75)
        self.assertTrue(0.04 <= cs <= 0.68)
        self.assertAlmostEqual(cs, round(max(0.04, min(0.68, math.exp(-exp_gc))), 2))

        # ทีมที่ข้อมูลเป็น 0 หรือไม่มีข้อมูลต้องไม่ crash
        att0, cs0, gc0 = calculate_match_factors(3, 999, False, teams)
        self.assertGreater(att0, 0)
        self.assertGreater(cs0, 0)
        self.assertGreater(gc0, 0)

    def test_poisson_gc_penalty_and_bps_and_cards_and_benched_premium(self):
        base_def = {
            "element_type": 2,
            "minutes": 1800,
            "starts": 20,
            "now_cost": 55,
            "status": "a",
            "expected_goals_per_90": 0.1,
            "expected_assists_per_90": 0.1,
            "goals_scored": 2,
            "form": "4.0",
            "points_per_game": "4.0",
            "bps": 450,
            "yellow_cards": 1,
            "red_cards": 0,
        }
        low_bps_card_def = dict(base_def, bps=100, yellow_cards=10)
        xp_good = calculate_player_custom_xp(base_def, 90.0, 1.0, 0.37, 1.0)
        xp_bad = calculate_player_custom_xp(low_bps_card_def, 90.0, 1.0, 0.37, 1.0)
        self.assertGreater(xp_good, xp_bad)

        # ผู้เล่นราคาแพง (>=8.0M) ที่ฟิตแต่โดนดร็อปถาวรไม่ควรได้ 85 นาทีอัตโนมัติ
        benched_star = {
            "element_type": 3,
            "status": "a",
            "chance_of_playing_next_round": None,
            "now_cost": 85,
            "minutes": 20,
            "starts": 0,
            "form": "0.5",
        }
        xmins, _ = calculate_xmins(benched_star, team_played=10, gw_offset=0)
        self.assertLess(xmins, 40.0)

        # ทดสอบ Poisson GC penalty ที่ xGC=1.0 (ควรโดนหักประมาณ -0.285 น้อยกว่า linear -0.50)
        base_mid = dict(base_def, element_type=3)
        xp_def = calculate_player_custom_xp(base_def, 90.0, 1.0, 0.37, 1.0)
        xp_mid = calculate_player_custom_xp(base_mid, 90.0, 1.0, 0.37, 1.0)
        # DEF ได้ CS 4 pts vs MID 1 pt (+3*0.37=1.11) หัก Poisson GC (~-0.285) และส่วนต่าง Goal (6 vs 5) + BPS
        self.assertGreater(xp_def, xp_mid)

    def test_tough_fixture_dampens_hot_streak_underdog_captain(self):
        teams = {
            1: {"att_home": 1360, "def_home": 1350, "att_away": 1340, "def_away": 1330},  # ทีมลุ้นแชมป์ (เช่น LIV)
            2: {"att_home": 1020, "def_home": 1000, "att_away": 990, "def_away": 980},   # ทีมกลาง-ล่าง (เช่น EVE)
        }
        # ตัวรุกทีมรองเล่นในบ้านเจอแนวรับแกร่ง (แม้ฟอร์มกำลังฮอต)
        att_underdog, cs_u, gc_u = calculate_match_factors(2, 1, True, teams)
        # ตัวรุกทีมใหญ่เล่นเกมเยือนเจอแนวรับทีมรอง
        att_fav, cs_f, gc_f = calculate_match_factors(1, 2, False, teams)

        hot_underdog_fwd = {
            "element_type": 4,
            "minutes": 900,
            "starts": 10,
            "now_cost": 65,
            "status": "a",
            "expected_goals_per_90": 0.50,
            "expected_assists_per_90": 0.10,
            "goals_scored": 5,
            "form": "7.5",
            "points_per_game": "4.0",
            "bps": 220,
            "yellow_cards": 1,
            "red_cards": 0,
        }
        elite_fav_fwd = {
            "element_type": 4,
            "minutes": 900,
            "starts": 10,
            "now_cost": 105,
            "status": "a",
            "expected_goals_per_90": 0.58,
            "expected_assists_per_90": 0.22,
            "goals_scored": 6,
            "form": "6.5",
            "points_per_game": "6.0",
            "bps": 260,
            "yellow_cards": 1,
            "red_cards": 0,
        }

        xp_underdog = calculate_player_custom_xp(hot_underdog_fwd, 85.0, att_underdog, cs_u, gc_u)
        xp_fav = calculate_player_custom_xp(elite_fav_fwd, 85.0, att_fav, cs_f, gc_f)
        self.assertGreater(xp_fav, xp_underdog)


class TestOptimizerPreferencesAndRealism(unittest.TestCase):
    def test_banned_player_never_bought_and_owned_phased_out(self):
        players, my_ids = _build_base_universe()
        chips = {"TC": False, "BB": False, "WC": False, "FH": False}

        # id=14 อยู่ใน squad เดิม, id=26 (ทีม 12) ไม่อยู่ใน squad แต่แต้มสูงมากและถูกแบน
        for p in players:
            if p["id"] == 26:
                for gw in p["xp_by_gw"]:
                    p["xp_by_gw"][gw] = 9.0

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=2.0,
            initial_ft=1,
            target_gws=[10, 11, 12],
            chips_available=chips,
            enable_chips=False,
            max_hits_per_gw=0,
            banned_player_ids=[14, 26],
        )
        # id=26 ต้องไม่ถูกซื้อเข้ามาเลยสักสัปดาห์
        for pl in plans:
            sq = pl["starters"] + pl["bench"]
            self.assertFalse(any(p["id"] == 26 for p in sq))

        # id=14 ในทีมเดิมต้องถูกขายออกหมดภายใน horizon
        last_sq = plans[-1]["starters"] + plans[-1]["bench"]
        self.assertFalse(any(p["id"] == 14 for p in last_sq))

    def test_owned_unavailable_player_does_not_crash_and_sells(self):
        players, my_ids = _build_base_universe()
        # ทำให้ FWD id=15 ในทีมเดิมเป็น status='u', xmins=0, xp=0
        for p in players:
            if p["id"] == 15:
                p["status"] = "u"
                p["xmins"] = 0.0
                for gw in p["xp_by_gw"]:
                    p["xp_by_gw"][gw] = 0.0
                    p["xmins_by_gw"][gw] = 0.0

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=1.0,
            initial_ft=1,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
        )
        gw1_out_ids = {p["id"] for p in plans[0]["transfers_out"]}
        self.assertIn(15, gw1_out_ids)

    def test_ft_roll_value_avoids_tiny_upgrade(self):
        players, my_ids = _build_base_universe(gws=(10, 11))
        # ทำให้ตลาดดีกว่าทีมเดิมแค่ +0.2 xP ต่อสัปดาห์ (น้อยกว่ามูลค่าเก็บ FT)
        for p in players:
            if p["in_initial_team"] == 0:
                base_xp = 3.7 if p["pos_id"] == 1 else (4.2 if p["pos_id"] == 2 else (4.7 if p["pos_id"] == 3 else 5.2))
                for gw in p["xp_by_gw"]:
                    p["xp_by_gw"][gw] = base_xp

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=1.0,
            initial_ft=1,
            target_gws=[10, 11],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
        )
        self.assertEqual(len(plans[0]["transfers_in"]), 0)

    def test_bb_chip_and_wc_ft_preservation(self):
        players, my_ids = _build_base_universe(gws=(10, 11, 12))
        # ทดสอบ BB
        bb_plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=2.0,
            initial_ft=2,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": True, "WC": False, "FH": False},
            enable_chips=True,
            allowed_chips=["BB"],
            forced_chip="BB",
            max_hits_per_gw=0,
        )
        self.assertEqual(bb_plans[0]["chip"], "BB")
        self.assertEqual(len(bb_plans[0]["starters"]), 15)
        self.assertEqual(len(bb_plans[0]["bench"]), 0)

        # ทดสอบ WC คงจำนวน FT (initial_ft=3 -> ใช้ WC ใน GW10 -> GW11 ต้องมี ft_available == 3 ไม่รีเซ็ตและไม่บวกเป็น 4)
        wc_plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=2.0,
            initial_ft=3,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": True, "FH": False},
            enable_chips=True,
            allowed_chips=["WC"],
            forced_chip="WC",
            max_hits_per_gw=0,
        )
        self.assertEqual(wc_plans[0]["chip"], "WC")
        self.assertEqual(wc_plans[1]["ft_available"], 3)

    def test_player_lock_and_ban_respected(self):
        players, my_ids = _build_base_universe(gws=(10, 11, 12))
        # Lock ผู้เล่น id=20 (team 11, DEF) และ Ban ผู้เล่น id=19 (team 10, FWD)
        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=5.0,
            initial_ft=2,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            locked_player_ids=[20],
            banned_player_ids=[19],
            max_hits_per_gw=0,
        )
        gw1_ids = {p["id"] for p in plans[0]["starters"] + plans[0]["bench"]}
        self.assertIn(20, gw1_ids)
        self.assertNotIn(19, gw1_ids)

    def test_captain_vs_own_def_conflict_prefers_non_conflicting_starter(self):
        players, my_ids = _build_base_universe(gws=(10,))
        for p in players:
            if p["in_initial_team"] == 0:
                p["xp_by_gw"][10] = 1.0  # ไม่ต้องย้ายตัวเพื่อโฟกัสการจัด 11 ตัวจริง
            if p["id"] == 15:
                # กัปตัน (team 8) เจอ team 3
                p["xp_by_gw"][10] = 12.0
                p["opponents_by_gw"] = {10: [3]}
            elif p["id"] == 3:
                # DEF ของ team 3 มี xP สูงกว่า DEF คนอื่น 0.2 (น้อยกว่า penalty 0.6)
                p["xp_by_gw"][10] = 4.2
                p["opponents_by_gw"] = {10: [8]}
            elif p["pos_id"] == 2 and p["in_initial_team"] == 1:
                p["xp_by_gw"][10] = 4.0
                p["opponents_by_gw"] = {10: [99]}
            else:
                p["opponents_by_gw"] = {10: [99]}

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=0.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
        )
        self.assertEqual(plans[0]["captain"]["id"], 15)
        starter_ids = {p["id"] for p in plans[0]["starters"]}
        bench_ids = {p["id"] for p in plans[0]["bench"]}
        self.assertNotIn(3, starter_ids)
        self.assertIn(3, bench_ids)

    def test_infeasible_lock_raises_instead_of_illegal_squad(self):
        players, my_ids = _build_base_universe(gws=(10, 11))
        # กรณี A: Lock นักเตะทีมเดียวกัน (team 10) 4 คน ต้อง raise ValueError ทันที
        team10_ids = [p["id"] for p in players if p["team_id"] == 10]
        self.assertEqual(len(team10_ids), 4)
        with self.assertRaises(ValueError):
            solve_multi_period_fpl(
                players,
                my_ids,
                bank=20.0,
                initial_ft=5,
                target_gws=[10, 11],
                chips_available={"TC": False, "BB": False, "WC": True, "FH": False},
                enable_chips=True,
                locked_player_ids=team10_ids,
                max_hits_per_gw=0,
            )

        # กรณี B: Lock นักเตะใหม่ 2 คน (team 11) แต่ตั้ง 0 Hits และมีแค่ 1 FT ใน GW แรก -> Infeasible ต้อง raise ValueError
        new_t11_ids = [p["id"] for p in players if p["team_id"] == 11][:2]
        with self.assertRaises(ValueError):
            solve_multi_period_fpl(
                players,
                my_ids,
                bank=10.0,
                initial_ft=1,
                target_gws=[10, 11],
                chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
                enable_chips=False,
                locked_player_ids=new_t11_ids,
                max_hits_per_gw=0,
            )

    def test_all_plans_never_exceed_three_per_team(self):
        players, my_ids = _build_base_universe(gws=(10, 11, 12))
        for p in players:
            if p["team_id"] == 15:
                p["xp_by_gw"] = {10: 12.0, 11: 12.0, 12: 12.0}
        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=5.0,
            initial_ft=2,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=1,
        )
        for pl in plans:
            counts = {}
            for p in pl["starters"] + pl["bench"]:
                counts[p["team_id"]] = counts.get(p["team_id"], 0) + 1
            self.assertLessEqual(max(counts.values()), 3)

    def test_free_hit_bank_remaining_reflects_fh_budget(self):
        players, my_ids = _build_base_universe(gws=(10, 11))
        bank = 5.0
        current_team_value = sum(p["sell_price"] for p in players if p["id"] in my_ids)
        total_budget_cap = bank + current_team_value

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=bank,
            initial_ft=1,
            target_gws=[10, 11],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": True},
            enable_chips=True,
            allowed_chips=["FH"],
            forced_chip="FH",
            max_hits_per_gw=0,
        )
        self.assertEqual(plans[0]["chip"], "FH")
        fh_squad = plans[0]["starters"] + plans[0]["bench"]
        fh_cost = sum(p["buy_price"] for p in fh_squad)
        expected_bank = round(max(0.0, total_budget_cap - fh_cost), 2)
        self.assertAlmostEqual(plans[0]["bank_remaining"], expected_bank, places=2)

    def test_minileague_eo_ignores_failed_manager_in_denominator(self):
        standings_payload = {
            "league": {"name": "Test League"},
            "standings": {
                "results": [{"entry": 101}, {"entry": 102}, {"entry": 103}],
            },
        }
        picks_payload = {
            "picks": [
                {"element": 10, "multiplier": 2, "is_captain": True},
                {"element": 20, "multiplier": 1, "is_captain": False},
            ]
        }

        def fake_fpl_get(url, params=None, timeout=10):
            resp = MagicMock()
            if "leagues-classic" in url:
                resp.json.return_value = standings_payload
            elif "/entry/102/" in url:
                raise RuntimeError("timeout")
            else:
                resp.json.return_value = picks_payload
            return resp

        with patch.object(fpl_api, "fpl_get", side_effect=fake_fpl_get):
            res = fetch_minileague_eo(999, pick_gw=9, max_managers=10)

        self.assertIsNotNone(res)
        # 1 จาก 3 ทีมดึงไม่สำเร็จ -> total_analyzed ต้องเป็น 2 และ % ของ element 20 ที่ทุกคนถือต้องเป็น 100.0% (ไม่ใช่ 66.7%)
        self.assertEqual(res["total_analyzed"], 2)
        self.assertEqual(res["eo_dict"][20]["eo_pct"], 100.0)
        self.assertEqual(res["eo_dict"][10]["eo_pct"], 200.0)
        self.assertEqual(res["eo_dict"][10]["captain_pct"], 100.0)

    def test_calculate_squad_selling_prices_from_transfers_and_fh(self):
        # ทดสอบการคำนวณ selling_price จากประวัติย้ายตัวจริง + ข้าม Free Hit
        # pid 1: ถือตั้งแต่ GW1 (start=50, now=54 -> กำไร 4 -> sell = 52 = 5.2)
        # pid 2: ถือตั้งแต่ GW1 (start=70, now=73 -> กำไร 3 -> sell = 71 = 7.1, ปัดลง)
        # pid 3: ถือตั้งแต่ GW1 (start=65, now=63 -> ขาดทุน -> sell = 63 = 6.3)
        # pid 4: ซื้อตอน GW3 ที่ 80, ช่วง GW5 กด Free Hit ขาย 4->ซื้อมั่ว, ปัจจุบัน now=84 -> ยังต้องใช้ทุน 80 -> sell = 82 = 8.2
        # pid 5: ถือ GW1 (60), ขาย GW4, ซื้อกลับ GW7 ที่ 64, ปัจจุบัน now=66 -> ทุนใหม่ 64 -> sell = 65 = 6.5
        now_costs = {1: 54, 2: 73, 3: 63, 4: 84, 5: 66}
        start_costs = {1: 50, 2: 70, 3: 65, 4: 78, 5: 60}
        # ลำดับจาก FPL API (/transfers/) จะเรียงใหม่สุด -> เก่าสุด
        transfers = [
            {"event": 7, "element_in": 5, "element_in_cost": 64, "element_out": 99, "time": "2026-10-01T10:00:00Z"},
            {"event": 5, "element_in": 99, "element_in_cost": 70, "element_out": 4, "time": "2026-09-20T10:00:00Z"},
            {"event": 4, "element_in": 99, "element_in_cost": 60, "element_out": 5, "time": "2026-09-13T10:00:00Z"},
            {"event": 3, "element_in": 4, "element_in_cost": 80, "element_out": 98, "time": "2026-09-01T10:00:00Z"},
        ]
        history = {
            "current": [{"event": 1}, {"event": 2}, {"event": 3}, {"event": 4}, {"event": 5}, {"event": 6}, {"event": 7}],
            "chips": [{"event": 5, "name": "freehit"}],
        }

        result = calculate_squad_selling_prices(
            current_pick_ids=[1, 2, 3, 4, 5],
            element_now_costs_raw=now_costs,
            element_start_costs_raw=start_costs,
            transfers=transfers,
            history_res=history,
            pick_gw=7,
        )
        self.assertEqual(result[1], 5.2)
        self.assertEqual(result[2], 7.1)
        self.assertEqual(result[3], 6.3)
        self.assertEqual(result[4], 8.2)
        self.assertEqual(result[5], 6.5)

    def test_multiple_sell_fix_uses_buy_price_on_second_sale(self):
        players, my_ids = _build_base_universe(gws=(10, 11, 12))
        for p in players:
            if p["id"] == 8:
                # ถือตั้งแต่ต้น: ราคาตลาด 6.5 แต่ราคาขายติดกำไรได้แค่ 6.0
                p["buy_price"] = 6.5
                p["sell_price"] = 6.0
                p["xp_by_gw"] = {10: 0.0, 11: 30.0, 12: 0.0}
            elif p["id"] in (9, 10, 11, 12):
                # ตัวอื่นในทีมมีราคาขาย 4.5 และแต้มสูง จึงไม่สามารถใช้ขายแทน id=8 เพื่อซื้อ id=18 (6.3) ได้
                p["buy_price"] = 4.5
                p["sell_price"] = 4.5
                p["xp_by_gw"] = {10: 15.0, 11: 15.0, 12: 15.0}
            elif p["id"] == 18:
                # ตัวตลาดราคา 6.3 ที่จะสลับเข้า-ออกกับ id=8
                p["buy_price"] = 6.3
                p["sell_price"] = 6.3
                p["xp_by_gw"] = {10: 30.0, 11: 0.0, 12: 30.0}
            elif p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0, 11: 0.0, 12: 0.0}

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=0.5,
            initial_ft=1,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
        )
        self.assertEqual({p["id"] for p in plans[0]["transfers_out"]}, {8})
        self.assertEqual({p["id"] for p in plans[0]["transfers_in"]}, {18})
        self.assertAlmostEqual(plans[0]["bank_remaining"], 0.2, places=2)

        self.assertEqual({p["id"] for p in plans[1]["transfers_out"]}, {18})
        self.assertEqual({p["id"] for p in plans[1]["transfers_in"]}, {8})
        self.assertAlmostEqual(plans[1]["bank_remaining"], 0.0, places=2)

        # ขาย id=8 รอบที่สองใน GW12 ต้องได้ราคาตลาดเต็ม (6.5) ไม่ใช่ sell_price เดิม (6.0) มิฉะนั้นงบจะไม่พอซื้อ id=18 (6.3)
        self.assertEqual({p["id"] for p in plans[2]["transfers_out"]}, {8})
        self.assertEqual({p["id"] for p in plans[2]["transfers_in"]}, {18})
        self.assertAlmostEqual(plans[2]["bank_remaining"], 0.2, places=2)

    def test_highs_solver_is_selected(self):
        solver = _build_mip_solver()
        self.assertIsInstance(solver, pulp.HiGHS)
        self.assertTrue(solver.available())

    def test_diminishing_ft_value_prefers_rolling_at_1ft_over_5ft(self):
        players, my_ids = _build_base_universe(gws=(10,))
        for p in players:
            if p["id"] == 8:
                p["xp_by_gw"] = {10: 5.0}
            elif p["id"] == 18:
                # ส่วนต่าง +0.6 xP: มากกว่า FT_USE_PENALTY (0.2) แต่น้อยกว่ามูลค่าเก็บ FT จาก 1->2 (2.0)
                p["xp_by_gw"] = {10: 5.6}
            elif p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0}

        # มี 1 FT: การ Roll FT ได้มูลค่า +2.0 ชนะส่วนต่างสุทธิ +0.4 (0.6 - 0.2) -> ไม่ย้ายตัว
        plans_1ft = solve_multi_period_fpl(
            players,
            my_ids,
            bank=2.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
        )
        self.assertEqual(len(plans_1ft[0]["transfers_in"]), 0)

        # มี 5 FT (เต็มเพดานแล้ว): การ Roll ไม่ได้มูลค่าเพิ่ม (0.0) -> ยอมย้ายตัวเอา +0.4 xP
        plans_5ft = solve_multi_period_fpl(
            players,
            my_ids,
            bank=2.0,
            initial_ft=5,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
        )
        self.assertEqual({p["id"] for p in plans_5ft[0]["transfers_in"]}, {18})

    def test_explicit_bench_ordering_assigns_highest_xp_to_sub1(self):
        players, my_ids = _build_base_universe(gws=(10,))
        # กำหนดให้ 11 ตัวจริง (GKP 1 คน, DEF 4 คน, MID 4 คน, FWD 2 คน) มี xP สูง (>= 8.0)
        # และสำรองเอาต์ฟิลด์ 3 คน (DEF id=7, MID id=12, FWD id=15) มี xP เรียงกันชัด (5.0, 3.0, 1.0)
        starter_ids = {1, 3, 4, 5, 6, 8, 9, 10, 11, 13, 14}
        bench_xp_map = {2: 2.0, 7: 3.0, 12: 5.0, 15: 1.0}
        for p in players:
            if p["id"] in starter_ids:
                p["xp_by_gw"] = {10: 8.0}
            elif p["id"] in bench_xp_map:
                p["xp_by_gw"] = {10: bench_xp_map[p["id"]]}
            elif p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0}

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=0.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
        )
        bench = plans[0]["bench"]
        self.assertEqual(len(bench), 4)
        self.assertEqual(bench[0]["pos_id"], 1)
        self.assertEqual([p["xp_by_gw"][10] for p in bench[1:]], [5.0, 3.0, 1.0])

    def test_top_k_alternatives_returns_distinct_gw1_moves_in_order(self):
        players, my_ids = _build_base_universe(gws=(10, 11))
        alts = solve_multi_period_fpl_alternatives(
            players,
            my_ids,
            bank=2.0,
            initial_ft=1,
            target_gws=[10, 11],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
            num_alternatives=3,
        )
        self.assertEqual(len(alts), 3)
        self.assertGreaterEqual(alts[0]["objective_score"], alts[1]["objective_score"])
        self.assertGreaterEqual(alts[1]["objective_score"], alts[2]["objective_score"])
        signatures = [
            (
                frozenset(p["id"] for p in alt["plans"][0]["transfers_in"]),
                frozenset(p["id"] for p in alt["plans"][0]["transfers_out"]),
            )
            for alt in alts
        ]
        self.assertEqual(len(set(signatures)), 3)

    def test_top_k_alternatives_stops_gracefully_when_no_more_feasible(self):
        players, my_ids = _build_base_universe(gws=(10,))
        alts = solve_multi_period_fpl_alternatives(
            players,
            my_ids,
            bank=0.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            locked_player_ids=my_ids,
            max_hits_per_gw=0,
            num_alternatives=3,
        )
        self.assertEqual(len(alts), 1)

    def test_apply_xp_noise_preserves_zeros_and_does_not_mutate(self):
        players = [
            _make_player(1, 3, 1, 6.0, xp=0.0, xmins=0.0, gws=(10, 11)),
            _make_player(2, 3, 2, 7.5, xp=6.0, xmins=85.0, gws=(10, 11)),
        ]
        orig_xp = dict(players[1]["xp_by_gw"])

        noisy_a = apply_xp_noise(players, [10, 11], random.Random(123), noise_strength=1.0)
        noisy_b = apply_xp_noise(players, [10, 11], random.Random(123), noise_strength=1.0)

        # ต้นฉบับต้องไม่ถูกแก้ไข และค่า 0.0 ต้องยังคงเป็น 0.0 เสมอ
        self.assertEqual(players[1]["xp_by_gw"], orig_xp)
        self.assertEqual(noisy_a[0]["xp_by_gw"], {10: 0.0, 11: 0.0})
        self.assertGreaterEqual(noisy_a[1]["xp_by_gw"][10], 0.0)
        self.assertGreaterEqual(noisy_a[1]["xp_by_gw"][11], 0.0)
        self.assertEqual(noisy_a[1]["xp_by_gw"], noisy_b[1]["xp_by_gw"])

    def test_run_sensitivity_analysis_returns_robust_move_and_captain_stats(self):
        players, my_ids = _build_base_universe(gws=(10,))
        for p in players:
            if p["id"] == 8:
                p["xp_by_gw"] = {10: 1.0}
            elif p["id"] == 18:
                p["xp_by_gw"] = {10: 14.0}
                p["xmins"] = 90.0
                p["xmins_by_gw"] = {10: 90.0}
            elif p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0}

        progress_events = []
        res = run_sensitivity_analysis(
            players=players,
            my_player_ids=my_ids,
            bank=2.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
            num_runs=5,
            noise_strength=1.0,
            seed=7,
            progress_callback=lambda done, total: progress_events.append((done, total)),
        )
        self.assertEqual(res["num_runs"], 5)
        self.assertEqual(res["successful_runs"], 5)
        self.assertEqual(len(progress_events), 5)
        self.assertEqual(res["top_moves"][0]["pct"], 100.0)
        self.assertEqual(res["top_buys"][0]["player"], "P18 (T10)")
        self.assertEqual(res["top_captains"][0]["captain"], "P18 (T10)")
        self.assertTrue(len(res["squad_psb"]) >= 15)

    def test_no_transfer_last_gws_blocks_horizon_end_transfer(self):
        players, my_ids = _build_base_universe(gws=(10, 11, 12))
        for p in players:
            if p["id"] == 18:
                # แต้มสูงมากเฉพาะ GW12 (สัปดาห์สุดท้ายของ Horizon)
                p["xp_by_gw"] = {10: 0.0, 11: 0.0, 12: 20.0}
            elif p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0, 11: 0.0, 12: 0.0}

        plans_blocked = solve_multi_period_fpl(
            players,
            my_ids,
            bank=2.0,
            initial_ft=1,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
            no_transfer_last_gws=1,
        )
        self.assertEqual(len(plans_blocked[2]["transfers_in"]), 0)

        plans_allowed = solve_multi_period_fpl(
            players,
            my_ids,
            bank=2.0,
            initial_ft=1,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
            no_transfer_last_gws=0,
        )
        self.assertGreaterEqual(len(plans_allowed[2]["transfers_in"]), 1)

    def test_free_hit_budget_uses_sell_price_for_retained_profit_player(self):
        players, my_ids = _build_base_universe(gws=(10,))
        for p in players:
            if p["id"] == 8:
                # ถืออยู่แล้ว: sell_price=6.0, buy_price=6.5 -> เก็บไว้ในทีม FH ต้องคิดต้นทุนเพียง 6.0
                p["sell_price"] = 6.0
                p["buy_price"] = 6.5
                p["xp_by_gw"] = {10: 20.0}
            elif p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0}

        plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=0.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": True},
            enable_chips=True,
            allowed_chips=["FH"],
            forced_chip="FH",
            max_hits_per_gw=0,
        )
        fh_ids = {p["id"] for p in plans[0]["starters"] + plans[0]["bench"]}
        self.assertIn(8, fh_ids)
        self.assertAlmostEqual(plans[0]["bank_remaining"], 0.0, places=2)

    def test_chase_and_shield_modes_respect_minileague_eo(self):
        players, my_ids = _build_base_universe(gws=(10,))
        # ให้กองหน้าในทีม 2 คน (id=13, id=14) มี xP เท่ากันที่ 7.0
        # id=13 EO สูงมาก (160% -> Template/Shield), id=14 EO ต่ำมาก (5% -> Differential/Chase)
        for p in players:
            if p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0}
            elif p["id"] in (13, 14):
                p["xp_by_gw"] = {10: 7.0}
            else:
                p["xp_by_gw"] = {10: 3.0}

        eo_dict = {
            13: {"eo_pct": 160.0, "ownership_pct": 90.0, "captain_pct": 70.0},
            14: {"eo_pct": 5.0, "ownership_pct": 5.0, "captain_pct": 0.0},
        }
        chase_plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=0.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
            eo_dict=eo_dict,
            strategy_mode="chase",
        )
        shield_plans = solve_multi_period_fpl(
            players,
            my_ids,
            bank=0.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
            eo_dict=eo_dict,
            strategy_mode="shield",
        )
        # โหมด Chase ต้องเลือก id=14 (Differential) เป็นกัปตัน, Shield ต้องเลือก id=13 (Template)
        self.assertEqual(chase_plans[0]["captain"]["id"], 14)
        self.assertEqual(shield_plans[0]["captain"]["id"], 13)

    def test_compare_transfer_strategies_computes_breakeven_and_wc(self):
        players, my_ids = _build_base_universe(gws=(10, 11, 12))
        # ทำให้ตลาดมีตัวเทพ 4 คน (ทีม 10..13 ตำแหน่ง MID) แต้มสูงมาก (12.0) เพื่อกระตุ้นให้ Hits / WC คุ้มกว่า 0 Hits
        for p in players:
            if p["id"] in (18, 22, 26, 30):
                p["xp_by_gw"] = {10: 12.0, 11: 12.0, 12: 12.0}
            elif p["in_initial_team"] == 1 and p["pos_id"] == 3:
                p["xp_by_gw"] = {10: 1.0, 11: 1.0, 12: 1.0}

        results = compare_transfer_strategies(
            players=players,
            my_player_ids=my_ids,
            bank=4.0,
            initial_ft=1,
            target_gws=[10, 11, 12],
            chips_available={"TC": False, "BB": False, "WC": True, "FH": False},
            no_transfer_last_gws=0,
        )
        keys = {r["key"] for r in results}
        self.assertEqual(keys, {"safe_0hit", "hit_1", "hit_2", "wc_now"})
        for r in results:
            self.assertEqual(len(r["gw_xps"]), 3)
            self.assertEqual(len(r["cumulative_xp"]), 3)
        wc_res = next(r for r in results if r["key"] == "wc_now")
        self.assertGreater(wc_res["net_gain_vs_safe"], 0.0)
        self.assertEqual(wc_res["break_even_gw"], 10)

    def test_apply_external_csv_projections_blends_by_id_and_name(self):
        players = [
            _make_player(1, 3, 1, 7.0, xp=4.0, xmins=80.0, gws=(10, 11)),
            _make_player(2, 4, 2, 8.0, xp=5.0, xmins=70.0, gws=(10, 11)),
        ]
        csv_rows = [
            {"ID": 1, "Name": "Other", "10_Pts": 8.0, "10_xMins": 90, "11_Pts": 6.0},
            {"Name": "P2", "GW10_xP": 10.0, "GW10_xMins": 90},
        ]
        blended, stats = apply_external_csv_projections(
            players, csv_rows, target_gws=[10, 11], blend_weight=0.5
        )
        # ข้อมูลต้นฉบับต้องไม่ถูกแก้ไข
        self.assertEqual(players[0]["xp_by_gw"][10], 4.0)
        self.assertEqual(stats["matched_players"], 2)
        self.assertEqual(stats["matched_gws"], [10, 11])
        self.assertAlmostEqual(blended[0]["xp_by_gw"][10], 6.0, places=2)
        self.assertAlmostEqual(blended[0]["xp_by_gw"][11], 5.0, places=2)
        self.assertAlmostEqual(blended[0]["xmins"], 85.0, places=1)
        self.assertAlmostEqual(blended[1]["xp_by_gw"][10], 7.5, places=2)
        self.assertAlmostEqual(blended[1]["xmins"], 80.0, places=1)

    def test_apply_manual_player_overrides_updates_gw1_without_mutating(self):
        players = [_make_player(1, 3, 1, 7.0, xp=4.0, xmins=80.0, gws=(10, 11))]
        updated = apply_manual_player_overrides(
            players, {1: {"gw1_xp": 9.5, "gw1_xmins": 60.0}}, target_gws=[10, 11]
        )
        self.assertEqual(players[0]["xp_by_gw"][10], 4.0)
        self.assertEqual(players[0]["xmins"], 80.0)
        self.assertEqual(updated[0]["xp_by_gw"][10], 9.5)
        self.assertEqual(updated[0]["xp_by_gw"][11], 4.0)
        self.assertEqual(updated[0]["xmins"], 60.0)
        self.assertEqual(updated[0]["xmins_by_gw"][10], 60.0)

    def test_chase_mode_flips_close_captain_to_differential(self):
        players, my_ids = _build_base_universe(gws=(10,))
        for p in players:
            if p["in_initial_team"] == 0:
                p["xp_by_gw"] = {10: 0.0}
            elif p["id"] == 13:
                p["xp_by_gw"] = {10: 7.3}
            elif p["id"] == 14:
                p["xp_by_gw"] = {10: 6.9}
            else:
                p["xp_by_gw"] = {10: 3.0}

        eo_dict = {
            13: {"eo_pct": 150.0, "ownership_pct": 85.0, "captain_pct": 65.0},
            14: {"eo_pct": 10.0, "ownership_pct": 10.0, "captain_pct": 0.0},
        }
        common = dict(
            players=players,
            my_player_ids=my_ids,
            bank=0.0,
            initial_ft=1,
            target_gws=[10],
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            enable_chips=False,
            max_hits_per_gw=0,
            eo_dict=eo_dict,
        )
        balanced_plans = solve_multi_period_fpl(strategy_mode="balanced", **common)
        shield_plans = solve_multi_period_fpl(strategy_mode="shield", **common)
        chase_plans = solve_multi_period_fpl(strategy_mode="chase", **common)

        self.assertEqual(balanced_plans[0]["captain"]["id"], 13)
        self.assertEqual(shield_plans[0]["captain"]["id"], 13)
        self.assertEqual(chase_plans[0]["captain"]["id"], 14)

    def test_compare_transfer_strategies_forces_real_gw1_hits_without_phantom_hits(self):
        gws = (10, 11, 12, 13, 14)
        players, my_ids = _build_base_universe(gws=gws)
        for p in players:
            if p["in_initial_team"] == 1:
                p["xp_by_gw"] = {gw: 5.0 for gw in gws}
            else:
                p["xp_by_gw"] = {gw: 5.2 for gw in gws}

        eo_dict = {
            p["id"]: {"eo_pct": 50.0 if p["in_initial_team"] == 1 else 10.0, "ownership_pct": 25.0, "captain_pct": 5.0}
            for p in players
        }
        results = compare_transfer_strategies(
            players=players,
            my_player_ids=my_ids,
            bank=2.0,
            initial_ft=1,
            target_gws=list(gws),
            chips_available={"TC": False, "BB": False, "WC": False, "FH": False},
            no_transfer_last_gws=1,
            eo_dict=eo_dict,
            strategy_mode="balanced",
        )
        by_key = {r["key"]: r for r in results}
        self.assertEqual(set(by_key.keys()), {"safe_0hit", "hit_1", "hit_2"})

        self.assertEqual(by_key["safe_0hit"]["gw1_hits"], 0)
        self.assertEqual(by_key["hit_1"]["gw1_hits"], 1)
        self.assertEqual(len(by_key["hit_1"]["plans"][0]["transfers_in"]), 2)
        self.assertEqual(by_key["hit_2"]["gw1_hits"], 2)
        self.assertEqual(len(by_key["hit_2"]["plans"][0]["transfers_in"]), 3)

        for r in results:
            self.assertTrue(r["gw1_captain"])
            self.assertIsNotNone(r["gw1_avg_eo"])
            self.assertIn("EO", r["gw1_captain"])


if __name__ == "__main__":
    unittest.main()
