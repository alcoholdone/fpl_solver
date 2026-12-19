from collections import Counter
import random

import pulp
from config import (
    HORIZON_WEEKS,
    DISCOUNT_FACTOR,
    MAX_FREE_TRANSFERS,
    HIT_PENALTY_COST,
    MAX_PLAYERS_PER_TEAM,
    TOTAL_SQUAD_SIZE,
    STARTING_XI_SIZE,
    ITB_VALUE,
    FT_VALUE_BY_STATE,
    FT_USE_PENALTY,
    BENCH_WEIGHTS,
    CAPTAIN_DEF_CONFLICT_PENALTY,
)


def _build_mip_solver(gap_rel: float = 0.01, time_limit: int = 20):
    """สร้าง MIP Solver โดยเลือกใช้ HiGHS เป็นหลักเพื่อความเร็ว และสลับเป็น CBC หากไม่มี highspy"""
    highs_solver = pulp.HiGHS(
        msg=False,
        gapRel=gap_rel,
        timeLimit=time_limit,
        parallel="on",
        presolve="on",
    )
    if highs_solver.available():
        return highs_solver
    return pulp.PULP_CBC_CMD(msg=False, gapRel=gap_rel, timeLimit=time_limit)


def _val(var) -> float:
    v = pulp.value(var)
    return float(v) if v is not None else 0.0


def _is_one(var) -> bool:
    return _val(var) >= 0.5


def filter_candidate_pool(
    players: list,
    my_player_ids: list,
    locked_player_ids: list = None,
    banned_player_ids: list = None,
    max_per_pos: tuple = (12, 35, 45, 25),
    target_gws: list = None,
) -> list:
    locked_set = set(locked_player_ids or [])
    banned_set = set(banned_player_ids or []) - locked_set
    my_set = set(my_player_ids)

    # ผู้เล่นในทีมปัจจุบันและผู้เล่นที่ถูก Lock ต้องอยู่ใน Candidate Pool เสมอ 100%
    must_include = [p for p in players if p["id"] in my_set or p["id"] in locked_set]
    must_ids = {p["id"] for p in must_include}

    candidates_by_pos = {1: [], 2: [], 3: [], 4: []}

    for p in players:
        if p["id"] in must_ids:
            continue
        # ตัดผู้เล่นที่ถูกแบนออกก่อนจัดอันดับ Candidate Pool
        if p["id"] in banned_set:
            continue
        # ตัดตัวที่เจ็บยาว/ไม่พร้อมลงสนาม และไม่มีโอกาสได้แต้มออก
        if p.get("status") in ["u", "i"] and p.get("xmins", 0) < 15.0:
            continue

        pos = p.get("pos_id", 3)
        if pos in candidates_by_pos:
            candidates_by_pos[pos].append(p)

    selected_map = {p["id"]: p for p in must_include}
    pos_limits = {1: max_per_pos[0], 2: max_per_pos[1], 3: max_per_pos[2], 4: max_per_pos[3]}

    def _score_key(p: dict) -> float:
        xp_map = p.get("xp_by_gw") or {}
        if target_gws:
            total_xp = sum(xp_map.get(gw, 0.0) for gw in target_gws)
        else:
            total_xp = sum(xp_map.values()) if xp_map else 0.0
        return total_xp + (p.get("form", 0.0) * 0.5)

    for pos, cands in candidates_by_pos.items():
        cands.sort(key=_score_key, reverse=True)
        limit = pos_limits.get(pos, 30)
        top_players = cands[:limit]

        # รับประกันตัวเลือกสายประหยัด (Budget Enablers) ชั้นดีเพื่อให้ระบบหมุนเงินได้ยืดหยุ่น
        budget_cutoff = {1: 4.2, 2: 4.5, 3: 5.2, 4: 5.5}.get(pos, 4.5)
        budget_options = [
            p for p in cands
            if p.get("buy_price", 99.0) <= budget_cutoff and p.get("xmins", 0) >= 45.0
        ][:6]

        for p in top_players:
            selected_map[p["id"]] = p
        for b in budget_options:
            selected_map[b["id"]] = b

    return list(selected_map.values())


def solve_multi_period_fpl(
    players,
    my_player_ids,
    bank,
    initial_ft,
    target_gws,
    chips_available: dict,
    enable_chips: bool = True,
    locked_player_ids: list = None,
    banned_player_ids: list = None,
    dgw_bgw_info: dict = None,
    max_hits_per_gw: int = None,
    allowed_chips: list = None,
    forced_chip: str = None,
    no_transfer_last_gws: int = 0,
    eo_dict: dict = None,
    strategy_mode: str = "balanced",
    hit_penalty: float = None,
    exact_hits_gw1: int = None,
):
    """คำนวณแผนที่ดีที่สุดเพียง 1 แผน (คง signature เดิมเพื่อ backward-compatibility)"""
    alternatives = solve_multi_period_fpl_alternatives(
        players=players,
        my_player_ids=my_player_ids,
        bank=bank,
        initial_ft=initial_ft,
        target_gws=target_gws,
        chips_available=chips_available,
        enable_chips=enable_chips,
        locked_player_ids=locked_player_ids,
        banned_player_ids=banned_player_ids,
        dgw_bgw_info=dgw_bgw_info,
        max_hits_per_gw=max_hits_per_gw,
        allowed_chips=allowed_chips,
        forced_chip=forced_chip,
        no_transfer_last_gws=no_transfer_last_gws,
        num_alternatives=1,
        eo_dict=eo_dict,
        strategy_mode=strategy_mode,
        hit_penalty=hit_penalty,
        exact_hits_gw1=exact_hits_gw1,
    )
    return alternatives[0]["plans"]


def solve_multi_period_fpl_alternatives(
    players,
    my_player_ids,
    bank,
    initial_ft,
    target_gws,
    chips_available: dict,
    enable_chips: bool = True,
    locked_player_ids: list = None,
    banned_player_ids: list = None,
    dgw_bgw_info: dict = None,
    max_hits_per_gw: int = None,
    allowed_chips: list = None,
    forced_chip: str = None,
    no_transfer_last_gws: int = 0,
    num_alternatives: int = 1,
    gap_rel: float = 0.002,
    time_limit: int = 20,
    eo_dict: dict = None,
    strategy_mode: str = "balanced",
    hit_penalty: float = None,
    exact_hits_gw1: int = None,
) -> list[dict]:
    locked_ids = set(locked_player_ids or [])
    my_set = set(my_player_ids)

    filtered_players = filter_candidate_pool(
        players,
        my_player_ids,
        locked_player_ids=locked_ids,
        banned_player_ids=banned_player_ids,
        target_gws=target_gws,
    )
    print(f"[4/4] กำลังประมวลผล Multi-GW (Pool: {len(filtered_players)} คน | DGW Trigger: Active)...")

    # ตรวจสอบเงื่อนไข Lock เบื้องต้นก่อนสร้างตัวแปร
    if locked_ids:
        locked_players = [p for p in filtered_players if p["id"] in locked_ids]
        pos_names = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
        pos_quotas_lock = {1: 2, 2: 5, 3: 5, 4: 3}
        lock_team_counts = {}
        lock_pos_counts = {}
        for lp in locked_players:
            tid = lp["team_id"]
            pid_pos = lp["pos_id"]
            lock_team_counts[tid] = lock_team_counts.get(tid, 0) + 1
            if lock_team_counts[tid] > MAX_PLAYERS_PER_TEAM:
                raise ValueError(
                    f"ไม่สามารถ Lock นักเตะจากทีม {lp['team']} เกิน {MAX_PLAYERS_PER_TEAM} คนได้"
                )
            lock_pos_counts[pid_pos] = lock_pos_counts.get(pid_pos, 0) + 1
            if lock_pos_counts[pid_pos] > pos_quotas_lock[pid_pos]:
                raise ValueError(
                    f"ไม่สามารถ Lock ตำแหน่ง {pos_names[pid_pos]} เกินโควตา {pos_quotas_lock[pid_pos]} คนได้"
                )

    effective_banned_ids = set(banned_player_ids or []) - locked_ids
    non_owned_banned_ids = {pid for pid in effective_banned_ids if pid not in my_set}
    owned_banned_ids = {pid for pid in effective_banned_ids if pid in my_set}

    prob = pulp.LpProblem("FPL_Multi_Week_Planner", pulp.LpMaximize)

    price_modified_ids = {
        p["id"]
        for p in filtered_players
        if p.get("in_initial_team") == 1
        and abs(p.get("sell_price", p["buy_price"]) - p["buy_price"]) > 1e-6
    }

    # 1. นิยามตัวแปร
    squad_vars = {}
    perm_squad_vars = {}
    start_vars = {}
    bench_vars = {}
    cap_vars = {}
    vice_vars = {}
    tin_vars = {}
    tout_reg_vars = {}
    tout_first_vars = {}

    for gw in target_gws:
        for p in filtered_players:
            pid = p["id"]
            squad_vars[(pid, gw)] = pulp.LpVariable(f"squad_{pid}_{gw}", cat="Binary")
            perm_squad_vars[(pid, gw)] = pulp.LpVariable(f"perm_{pid}_{gw}", cat="Binary")
            start_vars[(pid, gw)] = pulp.LpVariable(f"start_{pid}_{gw}", cat="Binary")
            if p["pos_id"] == 1:
                bench_vars[(pid, gw, 0)] = pulp.LpVariable(f"bench_{pid}_{gw}_0", cat="Binary")
            else:
                for slot in (1, 2, 3):
                    bench_vars[(pid, gw, slot)] = pulp.LpVariable(f"bench_{pid}_{gw}_{slot}", cat="Binary")
            cap_vars[(pid, gw)] = pulp.LpVariable(f"cap_{pid}_{gw}", cat="Binary")
            vice_vars[(pid, gw)] = pulp.LpVariable(f"vice_{pid}_{gw}", cat="Binary")
            tin_vars[(pid, gw)] = pulp.LpVariable(f"tin_{pid}_{gw}", cat="Binary")
            tout_reg_vars[(pid, gw)] = pulp.LpVariable(f"tout_reg_{pid}_{gw}", cat="Binary")
            if pid in price_modified_ids:
                tout_first_vars[(pid, gw)] = pulp.LpVariable(f"tout_first_{pid}_{gw}", cat="Binary")

    def _tout_expr(pid, gw):
        if pid in price_modified_ids:
            return tout_reg_vars[(pid, gw)] + tout_first_vars[(pid, gw)]
        return tout_reg_vars[(pid, gw)]

    # ตัวแปรลดความขัดแย้งเมื่อส่ง GKP/DEF ตัวจริงชนกับทีมคู่แข่งของกัปตันตัวเอง
    cap_def_conflict = {}
    team_ids_in_pool = sorted({p["team_id"] for p in filtered_players if p.get("team_id") is not None})
    for gw in target_gws:
        for tid in team_ids_in_pool:
            cap_facing_pids = [
                p["id"] for p in filtered_players
                if tid in p.get("opponents_by_gw", {}).get(gw, [])
            ]
            team_def_pids = [
                p["id"] for p in filtered_players
                if p.get("team_id") == tid and p.get("pos_id") in (1, 2)
            ]
            if cap_facing_pids and team_def_pids:
                conf_var = pulp.LpVariable(
                    f"cap_def_conf_{tid}_{gw}", lowBound=0.0, upBound=float(MAX_PLAYERS_PER_TEAM)
                )
                cap_def_conflict[(tid, gw)] = conf_var
                cap_faces = pulp.lpSum([cap_vars[(pid, gw)] for pid in cap_facing_pids])
                def_starts = pulp.lpSum([start_vars[(pid, gw)] for pid in team_def_pids])
                prob += conf_var >= def_starts - MAX_PLAYERS_PER_TEAM * (1 - cap_faces)

    # 2. ตัวแปร Chips พร้อมควบคุมสิทธิ์เจาะจง
    allowed_chip_set = set(allowed_chips) if allowed_chips is not None else None
    chip_types = [
        c for c, avail in chips_available.items()
        if avail and enable_chips and (allowed_chip_set is None or c in allowed_chip_set)
    ]
    chip_vars = {}
    for c in chip_types:
        for gw in target_gws:
            chip_vars[(c, gw)] = pulp.LpVariable(f"chip_{c}_{gw}", cat="Binary")

    tc_active = {}
    if "TC" in chip_types:
        for gw in target_gws:
            for p in filtered_players:
                tc_active[(p["id"], gw)] = pulp.LpVariable(f"tc_{p['id']}_{gw}", cat="Binary")

    # 3. ตัวแปร Free Transfers (Exact State 0..5 + Diminishing Value) และ Hits
    num_gws = len(target_gws)
    ft_states = list(range(MAX_FREE_TRANSFERS + 1))
    ft_vars = {
        k: pulp.LpVariable(
            f"ft_{k}",
            lowBound=(0 if k == 0 else 1),
            upBound=MAX_FREE_TRANSFERS,
            cat="Integer",
        )
        for k in range(num_gws + 1)
    }
    ft_state_vars = {
        (k, s): pulp.LpVariable(f"ft_state_{k}_{s}", cat="Binary")
        for k in range(num_gws + 1)
        for s in ft_states
    }
    tr_count_vars = {
        gw: pulp.LpVariable(f"trc_{gw}", lowBound=0, upBound=TOTAL_SQUAD_SIZE, cat="Integer")
        for gw in target_gws
    }
    hits_vars = {gw: pulp.LpVariable(f"hits_{gw}", lowBound=0, cat="Integer") for gw in target_gws}
    ft_above_ub = {gw: pulp.LpVariable(f"ft_above_{gw}", cat="Binary") for gw in target_gws}
    ft_below_lb = {gw: pulp.LpVariable(f"ft_below_{gw}", cat="Binary") for gw in target_gws}

    # 4. ตัวแปร Dynamic Bank Balance
    bank_vars = {gw: pulp.LpVariable(f"bank_{gw}", lowBound=0.0) for gw in target_gws}

    clamped_initial_ft = max(0, min(MAX_FREE_TRANSFERS, int(initial_ft)))
    prob += ft_vars[0] == clamped_initial_ft

    for k in range(num_gws + 1):
        prob += pulp.lpSum([ft_state_vars[(k, s)] for s in ft_states]) == 1
        prob += ft_vars[k] == pulp.lpSum([s * ft_state_vars[(k, s)] for s in ft_states])

    ft_cum_values = {0: 0.0}
    for s in range(1, MAX_FREE_TRANSFERS + 1):
        ft_cum_values[s] = ft_cum_values[s - 1] + FT_VALUE_BY_STATE.get(s, 0.0)
    ft_val_expr = {
        k: pulp.lpSum([ft_cum_values[s] * ft_state_vars[(k, s)] for s in ft_states])
        for k in range(num_gws + 1)
    }

    # 5. Objective Function พร้อม Dynamic Hurdle Rates, Explicit Bench Order และ Diminishing FT Value
    objective_terms = []
    for idx, gw in enumerate(target_gws):
        discount = DISCOUNT_FACTOR ** idx

        gw_points = pulp.lpSum([
            (
                start_vars[(p["id"], gw)]
                + cap_vars[(p["id"], gw)]
                + 0.10 * vice_vars[(p["id"], gw)]
                + (
                    BENCH_WEIGHTS[0] * bench_vars[(p["id"], gw, 0)]
                    if p["pos_id"] == 1
                    else pulp.lpSum([BENCH_WEIGHTS[slot] * bench_vars[(p["id"], gw, slot)] for slot in (1, 2, 3)])
                )
            ) * p["xp_by_gw"][gw]
            for p in filtered_players
        ])

        if "TC" in chip_types:
            gw_points += pulp.lpSum([tc_active[(p["id"], gw)] * p["xp_by_gw"][gw] for p in filtered_players])

        # --- EO-Aware Objective (โหมด Chase ไล่แซง / Shield รักษาอันดับ) ---
        if eo_dict and strategy_mode in ("chase", "shield") and idx <= 2:
            eo_decay = (1.0, 0.6, 0.3)[idx]
            eo_bonus_terms = []
            for p in filtered_players:
                pid = p["id"]
                xp_val = float(p["xp_by_gw"].get(gw, 0.0))
                eo_frac = min(2.0, float(eo_dict.get(pid, {}).get("eo_pct", 0.0)) / 100.0)
                if strategy_mode == "chase":
                    if xp_val >= 3.5:
                        eo_bonus_terms.append(
                            eo_decay * 0.25 * (0.6 - min(1.5, eo_frac)) * xp_val * start_vars[(pid, gw)]
                        )
                    if xp_val >= 4.5:
                        eo_bonus_terms.append(
                            eo_decay * 0.22 * (0.8 - min(2.0, eo_frac)) * xp_val * cap_vars[(pid, gw)]
                        )
                elif strategy_mode == "shield":
                    if eo_frac >= 0.30 and xp_val >= 2.5:
                        eo_bonus_terms.append(
                            eo_decay * 0.22 * min(1.8, eo_frac) * xp_val * start_vars[(pid, gw)]
                        )
                        eo_bonus_terms.append(
                            eo_decay * 0.20 * min(2.0, eo_frac) * xp_val * cap_vars[(pid, gw)]
                        )
            if eo_bonus_terms:
                gw_points += pulp.lpSum(eo_bonus_terms)

        # --- คำนวณ Hurdle Rate แบบไดนามิกตามสภาพ DGW/BGW ---
        dgw_list = dgw_bgw_info.get(gw, {}).get("dgw", []) if dgw_bgw_info else []
        bgw_list = dgw_bgw_info.get(gw, {}).get("bgw", []) if dgw_bgw_info else []
        has_dgw = len(dgw_list) > 0
        has_bgw = len(bgw_list) >= 2

        tc_threshold = 7.0 if has_dgw else 13.0
        bb_threshold = 10.0 if len(dgw_list) >= 2 else 16.0
        fh_threshold = 12.0 if has_bgw else 22.0
        wc_threshold = 25.0

        gw_hurdles = {"TC": tc_threshold, "BB": bb_threshold, "FH": fh_threshold, "WC": wc_threshold}

        chip_penalties = pulp.lpSum([
            chip_vars[(c, gw)] * gw_hurdles.get(c, 0.0)
            for c in chip_types
        ])

        owned_banned_penalty = (
            30.0 * pulp.lpSum([squad_vars[(pid, gw)] for pid in owned_banned_ids if (pid, gw) in squad_vars])
            if owned_banned_ids
            else 0.0
        )
        cap_def_penalty = (
            CAPTAIN_DEF_CONFLICT_PENALTY
            * pulp.lpSum([var for (_tid, g), var in cap_def_conflict.items() if g == gw])
        )

        # ปรับ Hit Hurdle (ค่าเริ่มต้น 6.5 แต้ม กันย้ายตัวพร่ำเพรื่อ หรือกำหนดเองในโหมดจำลองกลยุทธ์)
        effective_hit_penalty = (
            float(hit_penalty) if hit_penalty is not None else max(HIT_PENALTY_COST, 6.5)
        )
        gw_net_points = (
            gw_points
            + (ft_val_expr[idx + 1] - ft_val_expr[idx])
            - (FT_USE_PENALTY * tr_count_vars[gw])
            + (ITB_VALUE * bank_vars[gw])
            - (effective_hit_penalty * hits_vars[gw])
            - chip_penalties
            - owned_banned_penalty
            - cap_def_penalty
        )
        objective_terms.append(discount * gw_net_points)

    prob += pulp.lpSum(objective_terms)

    # 6. Constraints ของ Chips
    if chip_types:
        for c in chip_types:
            prob += pulp.lpSum([chip_vars[(c, gw)] for gw in target_gws]) <= 1
        for gw in target_gws:
            prob += pulp.lpSum([chip_vars[(c, gw)] for c in chip_types]) <= 1

        if forced_chip and forced_chip in chip_types:
            prob += chip_vars[(forced_chip, target_gws[0])] == 1

    if "TC" in chip_types:
        for gw in target_gws:
            dgw_list = dgw_bgw_info.get(gw, {}).get("dgw", []) if dgw_bgw_info else []
            has_dgw = len(dgw_list) > 0

            for p in filtered_players:
                pid = p["id"]
                prob += tc_active[(pid, gw)] <= cap_vars[(pid, gw)]
                prob += tc_active[(pid, gw)] <= chip_vars[("TC", gw)]
                prob += tc_active[(pid, gw)] >= cap_vars[(pid, gw)] + chip_vars[("TC", gw)] - 1

            # Quality Guardrail: หากไม่ใช่สัปดาห์ DGW กัปตันที่ติด TC ต้องมี xP ไม่น้อยกว่า 9.0 แต้ม
            if not has_dgw:
                prob += pulp.lpSum([cap_vars[(p["id"], gw)] * p["xp_by_gw"][gw] for p in filtered_players]) >= 9.0 * chip_vars[("TC", gw)]

    if "BB" in chip_types:
        for gw in target_gws:
            # BB Safety Guardrail: สมาชิกในทีมอย่างน้อย 14 คนต้องมี xMins >= 50 นาที
            prob += pulp.lpSum([
                squad_vars[(p["id"], gw)] * (1 if p.get("xmins_by_gw", {}).get(gw, p.get("xmins", 0)) >= 50.0 else 0)
                for p in filtered_players
            ]) >= 14 * chip_vars[("BB", gw)]

    fh_price = {
        p["id"]: (p["sell_price"] if p["id"] in price_modified_ids else p["buy_price"])
        for p in filtered_players
    }

    # 7. Constraints รายสัปดาห์
    for idx, gw in enumerate(target_gws):
        prev_gw = target_gws[idx - 1] if idx > 0 else None

        is_wc = chip_vars[("WC", gw)] if "WC" in chip_types else 0
        is_fh = chip_vars[("FH", gw)] if "FH" in chip_types else 0

        # กฎ Lock & Ban (รายนักเตะ)
        for pid in locked_ids:
            if (pid, gw) in squad_vars:
                prob += squad_vars[(pid, gw)] == 1

        for pid in non_owned_banned_ids:
            if (pid, gw) in squad_vars:
                prob += squad_vars[(pid, gw)] == 0
                prob += perm_squad_vars[(pid, gw)] == 0

        # Active Squad 15 คน
        prob += pulp.lpSum([squad_vars[(p["id"], gw)] for p in filtered_players]) == TOTAL_SQUAD_SIZE
        prob += pulp.lpSum([squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 1]) == 2
        prob += pulp.lpSum([squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 2]) == 5
        prob += pulp.lpSum([squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 3]) == 5
        prob += pulp.lpSum([squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 4]) == 3

        for tid in set(p["team_id"] for p in filtered_players):
            prob += pulp.lpSum([squad_vars[(p["id"], gw)] for p in filtered_players if p["team_id"] == tid]) <= MAX_PLAYERS_PER_TEAM

        # หากใช้ชิป Free Hit (is_fh = 1) คิดมูลค่าทีมจาก fh_price (ตัวเดิมที่กำไรใช้ sell_price ตัวใหม่ใช้ buy_price)
        if "FH" in chip_types:
            prev_bank_expr = bank if prev_gw is None else bank_vars[prev_gw]
            prev_perm_val = pulp.lpSum([
                (p["in_initial_team"] if prev_gw is None else perm_squad_vars[(p["id"], prev_gw)]) * fh_price[p["id"]]
                for p in filtered_players
            ])
            prob += (
                pulp.lpSum([squad_vars[(p["id"], gw)] * fh_price[p["id"]] for p in filtered_players])
                <= prev_perm_val + prev_bank_expr + 1000.0 * (1 - is_fh)
            )

        # Permanent Squad 15 คน
        prob += pulp.lpSum([perm_squad_vars[(p["id"], gw)] for p in filtered_players]) == TOTAL_SQUAD_SIZE
        prob += pulp.lpSum([perm_squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 1]) == 2
        prob += pulp.lpSum([perm_squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 2]) == 5
        prob += pulp.lpSum([perm_squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 3]) == 5
        prob += pulp.lpSum([perm_squad_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 4]) == 3

        for tid in set(p["team_id"] for p in filtered_players):
            prob += pulp.lpSum([perm_squad_vars[(p["id"], gw)] for p in filtered_players if p["team_id"] == tid]) <= MAX_PLAYERS_PER_TEAM

        # เชื่อมโยง Free Hit
        for p in filtered_players:
            pid = p["id"]
            tout_expr = _tout_expr(pid, gw)
            prob += squad_vars[(pid, gw)] - perm_squad_vars[(pid, gw)] <= is_fh
            prob += perm_squad_vars[(pid, gw)] - squad_vars[(pid, gw)] <= is_fh

            prob += tin_vars[(pid, gw)] <= 1 - is_fh
            prob += tout_expr <= 1 - is_fh

            prev_perm = p["in_initial_team"] if prev_gw is None else perm_squad_vars[(pid, prev_gw)]
            prob += perm_squad_vars[(pid, gw)] - prev_perm == tin_vars[(pid, gw)] - tout_expr
            prob += tout_expr <= prev_perm
            prob += tin_vars[(pid, gw)] <= 1 - prev_perm
            prob += tin_vars[(pid, gw)] + tout_expr <= 1

        # Dynamic Bank Balance (Multiple-Sell Fix: ขายครั้งแรกได้ sell_price ครั้งถัดไปได้ buy_price)
        sales_revenue = pulp.lpSum([
            (
                tout_first_vars[(p["id"], gw)] * p["sell_price"]
                + tout_reg_vars[(p["id"], gw)] * p["buy_price"]
            )
            if p["id"] in price_modified_ids
            else tout_reg_vars[(p["id"], gw)] * p["buy_price"]
            for p in filtered_players
        ])
        purchase_cost = pulp.lpSum([tin_vars[(p["id"], gw)] * p["buy_price"] for p in filtered_players])

        if prev_gw is None:
            prob += bank_vars[gw] == bank + sales_revenue - purchase_cost
        else:
            prob += bank_vars[gw] == bank_vars[prev_gw] + sales_revenue - purchase_cost

        # 11 ตัวจริง, กัปตัน และลำดับตัวสำรอง
        is_bb = chip_vars[("BB", gw)] if "BB" in chip_types else 0
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players]) == STARTING_XI_SIZE + (4 * is_bb)
        prob += pulp.lpSum([bench_vars[(p["id"], gw, 0)] for p in filtered_players if p["pos_id"] == 1]) == 1 - is_bb
        for slot in (1, 2, 3):
            prob += pulp.lpSum([bench_vars[(p["id"], gw, slot)] for p in filtered_players if p["pos_id"] != 1]) == 1 - is_bb

        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 1]) >= 1
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 1]) <= 1 + is_bb
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 2]) >= 3
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 2]) <= 5
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 3]) >= 2
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 3]) <= 5
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 4]) >= 1
        prob += pulp.lpSum([start_vars[(p["id"], gw)] for p in filtered_players if p["pos_id"] == 4]) <= 3

        prob += pulp.lpSum([cap_vars[(p["id"], gw)] for p in filtered_players]) == 1
        prob += pulp.lpSum([vice_vars[(p["id"], gw)] for p in filtered_players]) == 1

        for p in filtered_players:
            pid = p["id"]
            if p["pos_id"] == 1:
                prob += start_vars[(pid, gw)] + bench_vars[(pid, gw, 0)] == squad_vars[(pid, gw)]
            else:
                prob += (
                    start_vars[(pid, gw)]
                    + bench_vars[(pid, gw, 1)]
                    + bench_vars[(pid, gw, 2)]
                    + bench_vars[(pid, gw, 3)]
                    == squad_vars[(pid, gw)]
                )
            prob += cap_vars[(pid, gw)] <= start_vars[(pid, gw)]
            prob += vice_vars[(pid, gw)] <= start_vars[(pid, gw)]
            prob += cap_vars[(pid, gw)] + vice_vars[(pid, gw)] <= 1

        # Free Transfers & Hits (Exact Clamping [1, 5], กติกา 2024/25+: WC และ FH คงจำนวน FT เดิมไว้)
        total_in = pulp.lpSum([tin_vars[(p["id"], gw)] for p in filtered_players])
        prob += tr_count_vars[gw] >= total_in - TOTAL_SQUAD_SIZE * is_wc
        prob += tr_count_vars[gw] <= total_in
        prob += tr_count_vars[gw] <= TOTAL_SQUAD_SIZE * (1 - is_wc)

        prob += hits_vars[gw] >= tr_count_vars[gw] - ft_vars[idx]
        if max_hits_per_gw is not None:
            prob += hits_vars[gw] <= max_hits_per_gw
        if idx == 0 and exact_hits_gw1 is not None:
            req_hits = int(exact_hits_gw1)
            prob += hits_vars[gw] == req_hits
            if req_hits > 0:
                prob += tr_count_vars[gw] == clamped_initial_ft + req_hits

        big_m = 20
        raw_next_ft = ft_vars[idx] - tr_count_vars[gw] + 1 - is_wc - is_fh
        prob += raw_next_ft >= (MAX_FREE_TRANSFERS + 1) - big_m * (1 - ft_above_ub[gw])
        prob += raw_next_ft <= MAX_FREE_TRANSFERS + big_m * ft_above_ub[gw]
        prob += raw_next_ft <= 0 + big_m * (1 - ft_below_lb[gw])
        prob += raw_next_ft >= 1 - big_m * ft_below_lb[gw]

        prob += ft_vars[idx + 1] <= MAX_FREE_TRANSFERS + big_m * (1 - ft_above_ub[gw])
        prob += ft_vars[idx + 1] >= MAX_FREE_TRANSFERS - big_m * (1 - ft_above_ub[gw])
        prob += ft_vars[idx + 1] <= 1 + big_m * (1 - ft_below_lb[gw])
        prob += ft_vars[idx + 1] >= 1 - big_m * (1 - ft_below_lb[gw])
        prob += ft_vars[idx + 1] - raw_next_ft <= big_m * (ft_above_ub[gw] + ft_below_lb[gw])
        prob += raw_next_ft - ft_vars[idx + 1] <= big_m * (ft_above_ub[gw] + ft_below_lb[gw])

    # Multiple-Sell Constraints: จำกัด tout_first ใช้ได้ครั้งเดียว และต้องเกิดก่อน tout_reg
    for pid in price_modified_ids:
        prob += pulp.lpSum([tout_first_vars[(pid, g)] for g in target_gws]) <= 1
        for idx, gw in enumerate(target_gws):
            prob += tout_first_vars[(pid, gw)] + tout_reg_vars[(pid, gw)] <= 1
            prob += len(target_gws) * pulp.lpSum([tout_first_vars[(pid, g)] for g in target_gws[: idx + 1]]) >= pulp.lpSum([tout_reg_vars[(pid, g)] for g in target_gws[idx:]])

    # งดย้ายตัวในช่วงปลาย Horizon (แก้ Horizon-End Bias) ยกเว้นใช้ Wildcard
    no_tr_last = max(0, int(no_transfer_last_gws or 0))
    if no_tr_last > 0 and len(target_gws) > no_tr_last:
        for blocked_gw in target_gws[-no_tr_last:]:
            is_wc_gw = chip_vars[("WC", blocked_gw)] if "WC" in chip_types else 0
            prob += (
                pulp.lpSum([tin_vars[(p["id"], blocked_gw)] for p in filtered_players])
                <= TOTAL_SQUAD_SIZE * is_wc_gw
            )

    k_target = max(1, int(num_alternatives or 1))
    alternatives = []
    pos_quotas = {1: 2, 2: 5, 3: 5, 4: 3}

    for iter_idx in range(k_target):
        solver_cmd = _build_mip_solver(
            gap_rel=gap_rel,
            time_limit=(time_limit if iter_idx == 0 else min(12, time_limit)),
        )
        solve_failed_status = None
        try:
            prob.solve(solver_cmd)
        except IndexError:
            highs_model = getattr(prob, "solverModel", None)
            model_status = highs_model.getModelStatus() if highs_model is not None else None
            solve_failed_status = str(model_status) if model_status is not None else "Infeasible"

        if solve_failed_status is not None:
            if iter_idx > 0:
                break
            if "Infeasible" in solve_failed_status or "Unbounded" in solve_failed_status:
                raise ValueError(
                    "ไม่สามารถจัดทีมตามเงื่อนไขได้ (Infeasible) — กรุณาตรวจสอบว่า Lock นักเตะเกินโควตา 3 คน/ทีม, "
                    "เกินงบ, เกินจำนวนย้ายตัวฟรี (FT/Hits) หรือบังคับใช้ชิปที่ยังไม่เข้าเงื่อนไขหรือไม่"
                )
            raise ValueError(
                f"Solver หยุดทำงานก่อนพบผลลัพธ์ (สถานะ: {solve_failed_status}) กรุณาลด Horizon หรือปรับผ่อนปรนเงื่อนไข"
            )

        status_name = pulp.LpStatus.get(prob.status, "Unknown")
        if prob.status == pulp.LpStatusInfeasible or status_name in ("Infeasible", "Unbounded", "Undefined"):
            if iter_idx > 0:
                break
            raise ValueError(
                "ไม่สามารถจัดทีมตามเงื่อนไขได้ (Infeasible) — กรุณาตรวจสอบว่า Lock นักเตะเกินโควตา 3 คน/ทีม, "
                "เกินงบ, เกินจำนวนย้ายตัวฟรี (FT/Hits) หรือบังคับใช้ชิปที่ยังไม่เข้าเงื่อนไขหรือไม่"
            )

        has_solution = any(pulp.value(start_vars[(p["id"], target_gws[0])]) is not None for p in filtered_players)
        if prob.status != pulp.LpStatusOptimal and not has_solution:
            if iter_idx > 0:
                break
            raise ValueError(
                f"Solver หยุดทำงานก่อนพบผลลัพธ์ (สถานะ: {status_name}) กรุณาลด Horizon หรือปรับผ่อนปรนเงื่อนไข"
            )

        # 8. สรุปแผน (Float-safe extraction)
        plans = []
        for idx, gw in enumerate(target_gws):
            prev_gw = target_gws[idx - 1] if idx > 0 else None

            active_chip = None
            for c in chip_types:
                if _is_one(chip_vars[(c, gw)]):
                    active_chip = c
                    break

            if active_chip == "FH":
                prev_team_ids = {
                    p["id"] for p in filtered_players
                    if (p["in_initial_team"] == 1 if prev_gw is None else _is_one(perm_squad_vars[(p["id"], prev_gw)]))
                }
                active_team_ids = {p["id"] for p in filtered_players if _is_one(squad_vars[(p["id"], gw)])}
                tin = [p for p in filtered_players if p["id"] in active_team_ids and p["id"] not in prev_team_ids]
                tout = [p for p in filtered_players if p["id"] in prev_team_ids and p["id"] not in active_team_ids]
            else:
                tin = [p for p in filtered_players if _is_one(tin_vars[(p["id"], gw)])]
                tout = [
                    p for p in filtered_players
                    if _is_one(tout_reg_vars[(p["id"], gw)])
                    or (p["id"] in price_modified_ids and _is_one(tout_first_vars[(p["id"], gw)]))
                ]

            starters = [p for p in filtered_players if _is_one(start_vars[(p["id"], gw)])]
            starters.sort(key=lambda x: x["pos_id"])

            bench_gkp = [
                p for p in filtered_players
                if p["pos_id"] == 1 and _is_one(bench_vars[(p["id"], gw, 0)])
            ]
            bench_outfield = []
            for slot in (1, 2, 3):
                bench_outfield.extend([
                    p for p in filtered_players
                    if p["pos_id"] != 1 and _is_one(bench_vars[(p["id"], gw, slot)])
                ])

            captain = next((p for p in filtered_players if _is_one(cap_vars[(p["id"], gw)])), starters[0])
            vice = next(
                (p for p in filtered_players if _is_one(vice_vars[(p["id"], gw)])),
                starters[1] if len(starters) > 1 else starters[0],
            )

            cap_multiplier = 2 if active_chip == "TC" else 1
            starters_xp = sum(p["xp_by_gw"][gw] for p in starters) + (captain["xp_by_gw"][gw] * cap_multiplier)
            bench_xp = sum(p["xp_by_gw"][gw] for p in (bench_gkp + bench_outfield)) if active_chip == "BB" else 0.0
            hits_count = int(round(_val(hits_vars[gw])))
            hits_deduction = hits_count * 4
            gw_total_xp = round(starters_xp + bench_xp - hits_deduction, 2)

            if active_chip == "FH":
                prev_team_val = sum(fh_price[p["id"]] for p in filtered_players if p["id"] in prev_team_ids)
                prev_bank_val = bank if prev_gw is None else _val(bank_vars[prev_gw])
                fh_squad_cost = sum(fh_price[p["id"]] for p in (starters + bench_gkp + bench_outfield))
                plan_bank = round(max(0.0, (prev_team_val + prev_bank_val) - fh_squad_cost), 2)
            else:
                plan_bank = round(_val(bank_vars[gw]), 2)

            plans.append({
                "gw": gw,
                "chip": active_chip,
                "bank_remaining": plan_bank,
                "transfers_in": tin,
                "transfers_out": tout,
                "hits": hits_count,
                "ft_available": int(round(_val(ft_vars[idx]))),
                "starters": starters,
                "captain": captain,
                "vice_captain": vice,
                "bench": bench_gkp + bench_outfield,
                "total_xp": gw_total_xp,
            })

        # 9. ตรวจสอบความถูกต้องตามกติกา FPL ทุกสัปดาห์ก่อนส่งคืนผลลัพธ์
        for plan in plans:
            gw_squad = plan["starters"] + plan["bench"]
            if len(gw_squad) != TOTAL_SQUAD_SIZE:
                raise ValueError("Solver ไม่พบแผนที่ถูกต้องตามกติกา FPL (จำนวนผู้เล่นไม่ครบ 15 คน) กรุณาปรับผ่อนปรนเงื่อนไข")

            team_counts = {}
            pos_counts = {}
            for sp in gw_squad:
                tid = sp["team_id"]
                team_counts[tid] = team_counts.get(tid, 0) + 1
                if team_counts[tid] > MAX_PLAYERS_PER_TEAM:
                    raise ValueError(
                        f"Solver ไม่พบแผนที่ถูกต้องตามกติกา FPL (ทีม {sp['team']} เกิน {MAX_PLAYERS_PER_TEAM} คน) กรุณาปรับผ่อนปรนเงื่อนไข"
                    )
                pos_counts[sp["pos_id"]] = pos_counts.get(sp["pos_id"], 0) + 1

            if any(pos_counts.get(pos_k, 0) != quota for pos_k, quota in pos_quotas.items()):
                raise ValueError("Solver ไม่พบแผนที่ถูกต้องตามกติกา FPL (สัดส่วนตำแหน่งไม่ถูกต้อง) กรุณาปรับผ่อนปรนเงื่อนไข")

            if plan["bank_remaining"] < -0.05:
                raise ValueError("Solver ไม่พบแผนที่ถูกต้องตามกติกา FPL (งบประมาณติดลบ) กรุณาปรับผ่อนปรนเงื่อนไข")

            expected_starters = TOTAL_SQUAD_SIZE if plan["chip"] == "BB" else STARTING_XI_SIZE
            if len(plan["starters"]) != expected_starters:
                raise ValueError("Solver ไม่พบแผนที่ถูกต้องตามกติกา FPL (จำนวนตัวจริงไม่ถูกต้อง) กรุณาปรับผ่อนปรนเงื่อนไข")

        p0 = plans[0]
        if p0["chip"] == "FH":
            gw1_summary = "Free Hit"
        elif not p0["transfers_in"]:
            gw1_summary = "Roll FT (ไม่ย้ายตัว)"
        else:
            outs_txt = ", ".join(p["web_name"] for p in p0["transfers_out"])
            ins_txt = ", ".join(p["web_name"] for p in p0["transfers_in"])
            gw1_summary = f"ขาย {outs_txt} → ซื้อ {ins_txt}"
            if p0["chip"]:
                gw1_summary += f" [{p0['chip']}]"

        alternatives.append({
            "rank": iter_idx + 1,
            "objective_score": round(_val(prob.objective), 2),
            "total_horizon_xp": round(sum(pl["total_xp"] for pl in plans), 2),
            "gw1_summary": gw1_summary,
            "plans": plans,
        })

        # เพิ่ม No-Good Cut สำหรับรอบถัดไป เพื่อบังคับให้ได้แผน GW แรกที่ต่างออกไป
        if iter_idx + 1 < k_target:
            gw0 = target_gws[0]
            if p0["chip"] == "FH":
                selected_starters = [p["id"] for p in filtered_players if _is_one(start_vars[(p["id"], gw0)])]
                prob += pulp.lpSum([start_vars[(pid, gw0)] for pid in selected_starters]) <= len(selected_starters) - 1
            else:
                cut_terms = []
                for p in filtered_players:
                    pid = p["id"]
                    tin_v = tin_vars[(pid, gw0)]
                    cut_terms.append((1 - tin_v) if _is_one(tin_v) else tin_v)
                    tout_e = _tout_expr(pid, gw0)
                    is_out = _is_one(tout_reg_vars[(pid, gw0)]) or (
                        pid in price_modified_ids and _is_one(tout_first_vars[(pid, gw0)])
                    )
                    cut_terms.append((1 - tout_e) if is_out else tout_e)
                prob += pulp.lpSum(cut_terms) >= 1

    return alternatives


def apply_xp_noise(
    players: list,
    target_gws: list,
    rng: random.Random,
    noise_strength: float = 1.0,
) -> list:
    """จำลองความไม่แน่นอนของแต้มคาดหวัง (xP) ตามโอกาสลงสนาม (xMins) โดยไม่แก้ข้อมูลต้นฉบับ"""
    perturbed_players = []
    strength = float(noise_strength)
    for p in players:
        p_copy = p.copy()
        orig_xp_by_gw = p.get("xp_by_gw", {})
        xmins_by_gw = p.get("xmins_by_gw", {})
        default_xmins = float(p.get("xmins", 0.0))

        noisy_xp = {}
        for gw in target_gws:
            base_xp = float(orig_xp_by_gw.get(gw, 0.0))
            if base_xp <= 0.0:
                noisy_xp[gw] = 0.0
            else:
                xmins = float(xmins_by_gw.get(gw, default_xmins))
                sigma = base_xp * (max(8.0, 95.0 - min(90.0, xmins)) / 120.0) * strength
                noisy_xp[gw] = round(max(0.0, base_xp + rng.gauss(0.0, sigma)), 3)

        p_copy["xp_by_gw"] = noisy_xp
        perturbed_players.append(p_copy)

    return perturbed_players


def run_sensitivity_analysis(
    players,
    my_player_ids,
    bank,
    initial_ft,
    target_gws,
    chips_available: dict,
    enable_chips: bool = True,
    locked_player_ids: list = None,
    banned_player_ids: list = None,
    dgw_bgw_info: dict = None,
    max_hits_per_gw: int = None,
    allowed_chips: list = None,
    forced_chip: str = None,
    no_transfer_last_gws: int = 0,
    num_runs: int = 10,
    noise_strength: float = 1.0,
    seed: int = 42,
    progress_callback=None,
    eo_dict: dict = None,
    strategy_mode: str = "balanced",
    hit_penalty: float = None,
) -> dict:
    """รัน Monte Carlo Sensitivity Analysis หลายรอบด้วย HiGHS เพื่อหาความถี่ของการย้ายตัวและกัปตันที่เสถียรที่สุด"""
    locked_ids = set(locked_player_ids or [])

    base_pool = filter_candidate_pool(
        players,
        my_player_ids,
        locked_player_ids=locked_ids,
        banned_player_ids=banned_player_ids,
        target_gws=target_gws,
    )

    total_runs = max(1, int(num_runs or 1))
    rng = random.Random(seed)

    move_counts = Counter()
    buy_counts = Counter()
    sell_counts = Counter()
    captain_counts = Counter()
    squad_counts = Counter()
    starter_counts = Counter()
    player_meta = {}
    successful_runs = 0

    for run_idx in range(total_runs):
        noisy_players = apply_xp_noise(base_pool, target_gws, rng, noise_strength=noise_strength)
        try:
            alts = solve_multi_period_fpl_alternatives(
                players=noisy_players,
                my_player_ids=my_player_ids,
                bank=bank,
                initial_ft=initial_ft,
                target_gws=target_gws,
                chips_available=chips_available,
                enable_chips=enable_chips,
                locked_player_ids=locked_player_ids,
                banned_player_ids=banned_player_ids,
                dgw_bgw_info=dgw_bgw_info,
                max_hits_per_gw=max_hits_per_gw,
                allowed_chips=allowed_chips,
                forced_chip=forced_chip,
                no_transfer_last_gws=no_transfer_last_gws,
                num_alternatives=1,
                gap_rel=0.01,
                time_limit=8,
                eo_dict=eo_dict,
                strategy_mode=strategy_mode,
                hit_penalty=hit_penalty,
            )
            p0 = alts[0]["plans"][0]
            move_label = alts[0]["gw1_summary"]

            successful_runs += 1
            move_counts[move_label] += 1

            if p0["chip"] == "FH":
                buy_counts["Free Hit"] += 1
                sell_counts["Free Hit"] += 1
            elif not p0["transfers_in"]:
                buy_counts["ไม่ซื้อ (Roll FT)"] += 1
                sell_counts["ไม่ขาย (Roll FT)"] += 1
            else:
                for p in p0["transfers_in"]:
                    buy_counts[f"{p['web_name']} ({p['team']})"] += 1
                for p in p0["transfers_out"]:
                    sell_counts[f"{p['web_name']} ({p['team']})"] += 1

            cap = p0["captain"]
            captain_counts[f"{cap['web_name']} ({cap['team']})"] += 1

            for p in p0["starters"]:
                squad_counts[p["id"]] += 1
                starter_counts[p["id"]] += 1
                player_meta[p["id"]] = (f"{p['web_name']} ({p['team']})", p["position"])
            for p in p0["bench"]:
                squad_counts[p["id"]] += 1
                player_meta[p["id"]] = (f"{p['web_name']} ({p['team']})", p["position"])
        except ValueError:
            pass
        finally:
            if progress_callback is not None:
                progress_callback(run_idx + 1, total_runs)

    if successful_runs == 0:
        raise ValueError("ไม่สามารถรัน Sensitivity Analysis ได้ภายใต้เงื่อนไขปัจจุบัน")

    return {
        "num_runs": total_runs,
        "successful_runs": successful_runs,
        "gw": target_gws[0],
        "top_moves": [
            {"move": m, "count": c, "pct": round(c * 100.0 / successful_runs, 1)}
            for m, c in move_counts.most_common(10)
        ],
        "top_buys": [
            {"player": name, "count": c, "pct": round(c * 100.0 / successful_runs, 1)}
            for name, c in buy_counts.most_common(10)
        ],
        "top_sells": [
            {"player": name, "count": c, "pct": round(c * 100.0 / successful_runs, 1)}
            for name, c in sell_counts.most_common(10)
        ],
        "top_captains": [
            {"captain": name, "count": c, "pct": round(c * 100.0 / successful_runs, 1)}
            for name, c in captain_counts.most_common(5)
        ],
        "squad_psb": [
            {
                "player": player_meta[pid][0],
                "pos": player_meta[pid][1],
                "squad_pct": round(c * 100.0 / successful_runs, 1),
                "starter_pct": round(starter_counts.get(pid, 0) * 100.0 / successful_runs, 1),
            }
            for pid, c in squad_counts.most_common(20)
        ],
    }


def compare_transfer_strategies(
    players,
    my_player_ids,
    bank,
    initial_ft,
    target_gws,
    chips_available: dict,
    locked_player_ids: list = None,
    banned_player_ids: list = None,
    dgw_bgw_info: dict = None,
    no_transfer_last_gws: int = 0,
    eo_dict: dict = None,
    strategy_mode: str = "balanced",
) -> list[dict]:
    """เปรียบเทียบกลยุทธ์: ประคอง 0 Hit vs ยอม -4 vs ยอม -8 vs Wildcard ทันที พร้อมคำนวณจุดคุ้มทุน (Break-even GW)"""
    locked_ids = set(locked_player_ids or [])
    base_pool = filter_candidate_pool(
        players,
        my_player_ids,
        locked_player_ids=locked_ids,
        banned_player_ids=banned_player_ids,
        target_gws=target_gws,
    )

    scenarios = [
        (
            "safe_0hit",
            "ประคองทีม (0 Hits)",
            {
                "enable_chips": False,
                "max_hits_per_gw": 0,
                "exact_hits_gw1": None,
                "hit_penalty": None,
                "allowed_chips": [],
                "forced_chip": None,
            },
        ),
        (
            "hit_1",
            "ยอม -4 ใน GW แรก (1 Hit)",
            {
                "enable_chips": False,
                "max_hits_per_gw": 1,
                "exact_hits_gw1": 1,
                "hit_penalty": HIT_PENALTY_COST,
                "allowed_chips": [],
                "forced_chip": None,
            },
        ),
        (
            "hit_2",
            "ระเบิดทีม -8 ใน GW แรก (2 Hits)",
            {
                "enable_chips": False,
                "max_hits_per_gw": 2,
                "exact_hits_gw1": 2,
                "hit_penalty": HIT_PENALTY_COST,
                "allowed_chips": [],
                "forced_chip": None,
            },
        ),
    ]
    if chips_available.get("WC", False):
        scenarios.append((
            "wc_now",
            f"Wildcard ทันที (GW {target_gws[0]})",
            {
                "enable_chips": True,
                "max_hits_per_gw": 0,
                "exact_hits_gw1": None,
                "hit_penalty": None,
                "allowed_chips": ["WC"],
                "forced_chip": "WC",
            },
        ))

    raw_results = []
    for key, label, cfg in scenarios:
        try:
            alts = solve_multi_period_fpl_alternatives(
                players=base_pool,
                my_player_ids=my_player_ids,
                bank=bank,
                initial_ft=initial_ft,
                target_gws=target_gws,
                chips_available=chips_available,
                enable_chips=cfg["enable_chips"],
                locked_player_ids=locked_player_ids,
                banned_player_ids=banned_player_ids,
                dgw_bgw_info=dgw_bgw_info,
                max_hits_per_gw=cfg["max_hits_per_gw"],
                allowed_chips=cfg["allowed_chips"],
                forced_chip=cfg["forced_chip"],
                no_transfer_last_gws=no_transfer_last_gws,
                num_alternatives=1,
                gap_rel=0.002,
                time_limit=12,
                eo_dict=eo_dict,
                strategy_mode=strategy_mode,
                hit_penalty=cfg["hit_penalty"],
                exact_hits_gw1=cfg["exact_hits_gw1"],
            )
        except ValueError:
            continue

        plans = alts[0]["plans"]
        gw_xps = [round(float(pl["total_xp"]), 2) for pl in plans]
        cum_xp = []
        running = 0.0
        for val in gw_xps:
            running += val
            cum_xp.append(round(running, 2))

        p0 = plans[0]
        summary = alts[0]["gw1_summary"]
        if p0["hits"] > 0 and f"(-{p0['hits'] * 4})" not in summary:
            summary += f" (-{p0['hits'] * 4})"

        cap = p0["captain"]
        if eo_dict:
            cap_eo = float(eo_dict.get(cap["id"], {}).get("eo_pct", 0.0))
            gw1_captain = f"{cap['web_name']} ({cap['team']} · EO {cap_eo:.0f}%)"
            gw1_avg_eo = round(
                sum(float(eo_dict.get(sp["id"], {}).get("eo_pct", 0.0)) for sp in p0["starters"])
                / max(1, len(p0["starters"])),
                1,
            )
        else:
            gw1_captain = f"{cap['web_name']} ({cap['team']})"
            gw1_avg_eo = None

        raw_results.append({
            "key": key,
            "label": label,
            "gw1_summary": summary,
            "gw1_hits": int(p0["hits"]),
            "gw1_captain": gw1_captain,
            "gw1_avg_eo": gw1_avg_eo,
            "total_hits": sum(int(pl["hits"]) for pl in plans),
            "gw_xps": gw_xps,
            "cumulative_xp": cum_xp,
            "total_xp": cum_xp[-1] if cum_xp else 0.0,
            "plans": plans,
        })

    if not raw_results:
        return []

    base_item = next((r for r in raw_results if r["key"] == "safe_0hit"), raw_results[0])
    base_cum = base_item["cumulative_xp"]
    base_total = base_item["total_xp"]

    for r in raw_results:
        r["net_gain_vs_safe"] = round(r["total_xp"] - base_total, 2)
        if r["key"] == base_item["key"]:
            r["break_even_gw"] = None
        else:
            overtake_gw = None
            for i, gw in enumerate(target_gws):
                if r["cumulative_xp"][i] > base_cum[i] + 0.05:
                    overtake_gw = gw
                    break
            r["break_even_gw"] = overtake_gw

    return raw_results
