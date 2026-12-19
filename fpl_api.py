import math
from concurrent.futures import ThreadPoolExecutor
import requests
import urllib3
from config import BASE_URL, HEADERS, POSITION_MAP, HORIZON_WEEKS, DGW_OUTFIELD_FATIGUE

# ซ่อนคำเตือน SSL InsecureRequestWarning กรณี fallback บนเครื่องที่ไม่มี Root CA
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# กฎการคิดคะแนนตามตำแหน่งของ Official FPL
GOAL_POINTS = {1: 6, 2: 6, 3: 5, 4: 4}
CS_POINTS = {1: 4, 2: 4, 3: 1, 4: 0}


# ==========================================
# 1. TEAM STRENGTH & MATCH FACTORS ENGINE (Zero-Division Safe)
# ==========================================
def calculate_match_factors(
    player_team_id: int,
    opp_team_id: int,
    is_home: bool,
    teams_data: dict,
    fdr_fallback: int = 3,
) -> tuple[float, float, float]:
    """คำนวณตัวคูณเกมรุกและโอกาสคลีนชีต พร้อมระบบป้องกัน Division by Zero และปรับสเกลสะท้อนความต่างของโปรแกรมจริง"""
    p_team = teams_data.get(player_team_id)
    opp_team = teams_data.get(opp_team_id)

    if not p_team or not opp_team:
        base_mult = {1: 1.35, 2: 1.18, 3: 1.00, 4: 0.82, 5: 0.65}.get(
            fdr_fallback, 1.0
        )
        return base_mult, 0.28, 1.35

    if is_home:
        my_att = float(p_team.get("att_home") or 1100)
        my_def = float(p_team.get("def_home") or 1100)
        opp_att = float(opp_team.get("att_away") or 1100)
        opp_def = float(opp_team.get("def_away") or 1100)
        home_boost = 1.06
    else:
        my_att = float(p_team.get("att_away") or 1100)
        my_def = float(p_team.get("def_away") or 1100)
        opp_att = float(opp_team.get("att_home") or 1100)
        opp_def = float(opp_team.get("def_home") or 1100)
        home_boost = 0.94

    # 1. คำนวณความได้เปรียบเกมรุก (ขยายความต่างระหว่างทีมเกมรุกจัดกับแนวรับแกร่งให้สมจริง)
    raw_att_ratio = (my_att / max(100.0, opp_def)) * home_boost
    scaled_att = raw_att_ratio ** 1.75
    attack_mult = round(max(0.55, min(1.75, scaled_att)), 2)

    # 2. คำนวณความได้เปรียบเกมรับ (ล็อกตัวหาร opp_att ขั้นต่ำ 100.0)
    def_ratio = (my_def / max(100.0, opp_att)) * (1.15 if is_home else 0.85)

    # 3. คำนวณประตูคาดว่าจะเสียและโอกาสคลีนชีตด้วย Poisson Model (P(X=0) = e^-lambda)
    safe_def_ratio = max(0.20, def_ratio)
    expected_gc = round(max(0.35, min(3.20, 1.32 / safe_def_ratio)), 2)
    cs_prob = round(max(0.04, min(0.68, math.exp(-expected_gc))), 2)

    return attack_mult, cs_prob, expected_gc


def sanitize_stat_per_90(
    raw_val: any, minutes: int, default_cap: float = 1.85
) -> float:
    """แปลงสถิติต่อ 90 นาที พร้อม Bayesian Shrinkage ลด Noise"""
    try:
        val = float(raw_val or 0.0)
    except (ValueError, TypeError):
        return 0.0

    if minutes < 270:
        confidence = minutes / 270.0
        val = (val * confidence) + (0.05 * (1.0 - confidence))

    return min(val, default_cap)


def calculate_player_custom_xp(
    el: dict,
    xmins: float,
    attack_mult: float,
    cs_prob: float,
    expected_gc: float,
) -> float:
    """คำนวณแต้มคาดหวัง (xP) พร้อม Elite Finisher Boost, Recent Form และ High-Ceiling BPS"""
    if xmins <= 0.0:
        return 0.0

    pos_id = el["element_type"]
    total_minutes = el.get("minutes", 0)
    mins_ratio = xmins / 90.0

    # Appearance Points (คิดโอกาสลงเล่นจริง ไม่แจก 1 แต้มฟรีให้ตัวสำรองที่แทบไม่ได้ลง)
    p_appear = min(1.0, max(0.0, xmins / 25.0))
    p_play_60 = 1.0 / (1.0 + math.exp(-0.2 * (xmins - 55.0)))
    appearance_xp = p_appear * ((p_play_60 * 2.0) + ((1.0 - p_play_60) * 1.0))

    # ปลดเพดานสถิติ Underlying Stats และผสานกับประตูที่ยิงได้จริงเมื่อมีนาทีมากพอ
    xg90 = sanitize_stat_per_90(
        el.get("expected_goals_per_90"), total_minutes, default_cap=1.85
    )
    xa90 = sanitize_stat_per_90(
        el.get("expected_assists_per_90"), total_minutes, default_cap=0.90
    )

    if total_minutes >= 450:
        actual_g90 = (float(el.get("goals_scored") or 0) / total_minutes) * 90.0
        blended_xg90 = (0.80 * xg90) + (0.20 * min(actual_g90, 1.85))
    else:
        blended_xg90 = xg90

    # Elite Finisher Boost เฉพาะตัวจบสกอร์ระดับท็อป (ลดการบวกซ้อนตามตำแหน่ง)
    finisher_boost = 1.0
    if blended_xg90 >= 0.50:
        finisher_boost += min(0.15, (blended_xg90 - 0.50) * 0.30)

    # Recent Form Weighting Factor (จำกัดเพดานเมื่อเจอแนวรับแข็ง ไม่ให้ฟอร์มสั้นแซงเกมยากเกินจริง)
    try:
        form_val = float(el.get("form") or 0.0)
        ppg_val = float(el.get("points_per_game") or 0.0)
    except (ValueError, TypeError):
        form_val, ppg_val = 0.0, 0.0

    form_multiplier = 1.0
    if total_minutes >= 180:
        form_diff = form_val - ppg_val
        max_form_boost = 0.10 if attack_mult < 0.85 else 0.15
        form_multiplier = 1.0 + max(-0.15, min(max_form_boost, form_diff * 0.04))

    # มือสังหารจุดโทษและลูกตั้งเตะ (Penalty & Set-Piece Boost ลดโอกาส Double-Counting ใน xG)
    pen_order = el.get("penalties_order")
    if pen_order == 1:
        pen_xg_boost = 0.06 if total_minutes < 450 else 0.03
    elif pen_order == 2:
        pen_xg_boost = 0.015
    else:
        pen_xg_boost = 0.0

    fk_order = el.get("direct_freekicks_order")
    fk_xg_boost = 0.04 if fk_order == 1 else 0.0

    corner_order = el.get("corners_and_indirect_freekicks_order")
    corner_xa_boost = 0.07 if corner_order == 1 else 0.0

    total_xg90 = blended_xg90 + pen_xg_boost + fk_xg_boost
    total_xa90 = xa90 + corner_xa_boost

    match_xg = total_xg90 * mins_ratio * attack_mult * finisher_boost * form_multiplier
    match_xa = total_xa90 * mins_ratio * attack_mult * form_multiplier
    attacking_xp = (match_xg * GOAL_POINTS[pos_id]) + (match_xa * 3.0)

    # Clean Sheet Points
    match_cs_prob = min(0.95, cs_prob * p_play_60)
    clean_sheet_xp = match_cs_prob * CS_POINTS[pos_id]

    # Exact Poisson Goals Conceded Penalty (เสียทุก 2 ประตูจึงโดน -1 แต้ม)
    goals_conceded_penalty = 0.0
    if pos_id in [1, 2]:
        lam = max(0.01, expected_gc * mins_ratio)
        exp_gc_pen = 0.0
        for k in range(2, 9):
            p_k = math.exp(-lam) * (lam ** k) / math.factorial(k)
            exp_gc_pen -= (k // 2) * p_k
        goals_conceded_penalty = exp_gc_pen

    # Saves Points (GKP)
    save_xp = 0.0
    if pos_id == 1:
        saves90 = sanitize_stat_per_90(
            el.get("saves_per_90"), total_minutes, default_cap=6.0
        )
        save_xp = (saves90 * mins_ratio) * 0.33

    # High-Ceiling BPS ผสานกับสถิติ BPS จริงต่อ 90 นาที
    bps_goal_mult = 1.15 if pos_id == 4 else 0.85
    heuristic_bonus = (
        (match_xg * bps_goal_mult)
        + (match_xa * 0.40)
        + (match_cs_prob * 0.30)
    )
    if match_xg >= 0.55:
        heuristic_bonus += 0.60
    if match_xg >= 0.85:
        heuristic_bonus += 0.75

    raw_bps_90 = (float(el.get("bps") or 0) / total_minutes) * 90.0 if total_minutes > 0 else 0.0
    bps90 = sanitize_stat_per_90(raw_bps_90, total_minutes, default_cap=45.0)
    bps_bonus = max(0.0, (bps90 - 14.0) * 0.035) * mins_ratio
    bonus_xp = (0.70 * heuristic_bonus) + (0.30 * bps_bonus)

    # Empirical Card Deduction พร้อม Bayesian Shrinkage เข้าหาค่าเฉลี่ย 0.12
    if total_minutes > 0:
        yc = float(el.get("yellow_cards") or 0)
        rc = float(el.get("red_cards") or 0)
        raw_cards_90 = ((yc * 1.0 + rc * 3.0) / total_minutes) * 90.0
    else:
        raw_cards_90 = 0.12
    card_conf = min(1.0, total_minutes / 900.0)
    shrunk_cards_90 = min(0.45, (raw_cards_90 * card_conf) + (0.12 * (1.0 - card_conf)))
    cards_deduction = -shrunk_cards_90 * mins_ratio

    total_xp = (
        appearance_xp
        + attacking_xp
        + clean_sheet_xp
        + goals_conceded_penalty
        + save_xp
        + bonus_xp
        + cards_deduction
    )

    return round(max(0.0, total_xp), 2)


def calculate_xmins(
    el: dict,
    team_played: int,
    gw_offset: int = 0,
) -> tuple[float, str]:
    """
    ประเมินนาทีลงเล่นคาดหวัง (xMins) โดยวิเคราะห์บทบาทจริง (Role),
    สถานะตัวจริงเมื่อฟิต (Baseline) และการฟื้นตัวของธงสถานะตามสัปดาห์ (Multi-GW Flag Recovery)
    """
    pos_id = el.get("element_type", 3)
    status = el.get("status", "a")
    chance = el.get("chance_of_playing_next_round")
    now_cost = el.get("now_cost", 50)
    minutes = el.get("minutes", 0)
    starts = el.get("starts", 0)
    news = (el.get("news") or "").lower()

    # 1. คำนวณความพร้อม (Availability Factor) ตาม Gameweek Offset
    if status == "u":
        avail_factor = 0.0
    elif status == "s":
        # โทษแบน: ถ้าติดแบน 3 นัด หรือข่าวระบุมากกว่า 1 นัด
        is_multi_match_ban = "3 matches" in news or "2 matches" in news
        if gw_offset == 0:
            avail_factor = 0.0
        elif gw_offset == 1:
            avail_factor = 0.0 if is_multi_match_ban else 1.0
        else:
            avail_factor = 1.0
    elif status == "i":
        # อาการบาดเจ็บ
        if chance is None or chance == 0:
            # เจ็บยาว หรือไม่มีกำหนดกลับ
            avail_factor = 0.0
        else:
            base_chance = chance / 100.0
            # สัปดาห์ถัดๆ ไป อาการเจ็บเบามักจะฟื้นตัวดีขึ้น
            if gw_offset == 0:
                avail_factor = base_chance
            elif gw_offset == 1:
                avail_factor = min(1.0, base_chance + 0.30)
            else:
                avail_factor = min(1.0, base_chance + 0.50)
    elif status == "d":
        # เช็กฟิต (Doubtful)
        base_chance = (chance / 100.0) if chance is not None else 0.75
        if gw_offset == 0:
            avail_factor = base_chance
        elif gw_offset == 1:
            avail_factor = min(1.0, base_chance + 0.25)
        else:
            avail_factor = 1.0
    else:
        # สถานะปกติ ('a')
        if chance is not None:
            base_chance = chance / 100.0
            if gw_offset == 0:
                avail_factor = base_chance
            elif gw_offset == 1:
                avail_factor = min(1.0, base_chance + 0.25)
            else:
                avail_factor = 1.0
        else:
            avail_factor = 1.0

    if avail_factor <= 0.0:
        return 0.0, "🔴 OUT (เจ็บ/แบน)"

    # 2. คำนวณนาทีพื้นฐานเมื่อฟิตสมบูรณ์ (Baseline Minutes)
    safe_played = max(1, team_played)
    mins_per_start = (minutes / max(1, starts)) if starts > 0 else 0.0
    start_rate = starts / safe_played

    if pos_id == 1:
        # ผู้รักษาประตู: ไม่มีการเปลี่ยนตัวระหว่างเกม เล่น 90 หรือ 0 นาที
        if starts >= 2 or (safe_played <= 3 and now_cost >= 45) or start_rate >= 0.40:
            baseline_mins = 90.0
        elif starts == 1 and safe_played <= 2:
            baseline_mins = 90.0
        else:
            baseline_mins = 0.0
    else:
        # นักเตะเอาต์ฟิลด์ (DEF, MID, FWD)
        is_premium = (now_cost >= 80 and pos_id in [3, 4]) or (now_cost >= 60 and pos_id == 2)
        try:
            form_val = float(el.get("form") or 0.0)
        except (ValueError, TypeError):
            form_val = 0.0

        is_chronically_benched = (
            status == "a" and safe_played >= 5 and start_rate < 0.25 and form_val < 2.0
        )

        if is_premium and not is_chronically_benched:
            # ผู้เล่นตัวท็อป แม้เจ็บไปนาน เมื่อฟิตจะการันตีตัวจริง 80-90 นาที (ยกเว้นโดนดร็อปถาวร)
            baseline_mins = 85.0
        elif form_val >= 4.0 and starts >= 2:
            # ฟอร์มกำลังร้อนแรง และสตาร์ตตัวจริงช่วงหลัง
            baseline_mins = min(90.0, max(75.0, mins_per_start))
        elif start_rate >= 0.65:
            # ตัวจริงสม่ำเสมอ
            baseline_mins = min(90.0, max(75.0, mins_per_start))
        elif start_rate >= 0.35:
            # กึ่งตัวจริง กึ่งโรเตชัน
            baseline_mins = min(80.0, max(50.0, (minutes / safe_played) * 1.15))
        elif starts >= 1 or minutes >= 180:
            # ตัวสำรองที่มักได้ลงเล่น
            baseline_mins = max(15.0, min(40.0, minutes / safe_played))
        elif safe_played >= 5:
            # ผ่านไปอย่างน้อย 5 นัดแล้วแต่แทบไม่ได้ลงสนาม (ไม่นับเป็นช่วงต้นฤดูกาล)
            baseline_mins = 0.0 if now_cost <= 45 else round(min(25.0, minutes / safe_played), 1)
        else:
            # ช่วงต้นฤดูกาล (< 5 นัด)
            baseline_mins = 65.0 if now_cost >= 60 else 30.0

    raw_xmins = baseline_mins * avail_factor
    xmins = round(min(90.0, max(0.0, raw_xmins)), 1)

    # 3. กำหนดป้ายความเสี่ยง (Risk Label)
    if avail_factor <= 0.5:
        risk = "🔴 HIGH (เช็กฟิต 50%)"
    elif avail_factor <= 0.75:
        risk = "🟡 MED (เช็กฟิต 75%)"
    elif baseline_mins < 45.0:
        risk = "🟠 HIGH (สำรองบ่อย)"
    elif baseline_mins < 70.0:
        risk = "🟡 MED (เสี่ยงโรเตชัน)"
    else:
        risk = "🟢 LOW (ตัวจริง)"

    return xmins, risk


class FPLGameUpdatingError(Exception):
    """Exception เมื่อเซิร์ฟเวอร์ FPL ปิดปรับปรุงระหว่างการแข่งขันจริง (The game is being updated)"""
    pass


# ==========================================
# 2. DATA PIPELINE & API CALLS
# ==========================================
def fpl_get(url: str, params: dict = None, timeout: int = 10):
    """
    ส่ง HTTP GET ไปยัง FPL API พร้อมระบบ Auto-Fallback SSL และตรวจสอบสถานะ Game Updating
    แก้ปัญหา SSL CERTIFICATE_VERIFY_FAILED บน macOS หรือหลัง Corporate Proxy
    """
    try:
        res = requests.get(url, headers=HEADERS, params=params, timeout=timeout)
    except requests.exceptions.SSLError:
        res = requests.get(url, headers=HEADERS, params=params, timeout=timeout, verify=False)

    if res.status_code in (502, 503):
        raise FPLGameUpdatingError("ระบบ FPL กำลังปิดปรับปรุงระหว่างแข่งขันจริง (The game is being updated)")

    content_type = res.headers.get("Content-Type", "").lower()
    if "application/json" not in content_type and "game is being updated" in res.text.lower():
        raise FPLGameUpdatingError("ระบบ FPL กำลังปิดปรับปรุงระหว่างแข่งขันจริง (The game is being updated)")

    return res


def get_fixture_details(target_gws: list, teams_dict: dict) -> dict:
    fixtures_res = fpl_get(f"{BASE_URL}/fixtures/").json()
    fixture_details = {tid: {gw: [] for gw in target_gws} for tid in teams_dict}

    for fix in fixtures_res:
        gw = fix.get("event")
        if gw in target_gws:
            h_team, a_team = fix["team_h"], fix["team_a"]
            h_diff, a_diff = fix["team_h_difficulty"], fix["team_a_difficulty"]

            fixture_details[h_team][gw].append({
                "opp": teams_dict[a_team],
                "opp_id": a_team,
                "fdr": h_diff,
                "is_home": True,
                "label": f"vs {teams_dict[a_team]} (H) [FDR {h_diff}]",
            })
            fixture_details[a_team][gw].append({
                "opp": teams_dict[h_team],
                "opp_id": h_team,
                "fdr": a_diff,
                "is_home": False,
                "label": f"vs {teams_dict[h_team]} (A) [FDR {a_diff}]",
            })

    return fixture_details


def calculate_accumulated_ft(history_res: dict) -> int:
    """
    คำนวณ Free Transfers สะสมตามกติกา FPL ฤดูกาล 2024/2025+ (สะสมได้สูงสุด 5 ใบ)
    โดยแกะรอยจากประวัติการย้ายตัวจริงตลอดทุก Gameweek ในฤดูกาล
    - ทุกทีมเริ่มต้นเข้าสู่ GW2 ด้วย 1 Free Transfer เสมอ (ไม่มีการสะสมจากพรีซีซัน)
    - Wildcard และ Free Hit คงจำนวน Free Transfers เดิมไว้ (ไม่รีเซ็ตและไม่บวกเพิ่ม)
    """
    try:
        current_history = history_res.get("current", [])
        if not current_history or len(current_history) <= 1:
            return 1

        played_chips = {c.get("event"): c.get("name") for c in history_res.get("chips", [])}

        ft = 1
        # เริ่มนับตั้งแต่ GW2 เป็นต้นไป (current_history[1:])
        for event in current_history[1:]:
            event_gw = event.get("event")
            chip_used = played_chips.get(event_gw)

            if chip_used in ("freehit", "wildcard"):
                # กติกา 2024/25+: ใช้ Wildcard หรือ Free Hit จะคงจำนวน FT เดิมไว้โดยไม่บวกเพิ่ม
                ft = max(1, min(5, ft))
                continue

            transfers = event.get("event_transfers", 0)
            cost = event.get("event_transfers_cost", 0)
            hits = cost // 4
            used_ft = max(0, transfers - hits)
            rem_ft = max(0, ft - used_ft)
            ft = min(5, rem_ft + 1)

        return max(1, min(5, ft))
    except Exception:
        return 1


def fetch_user_chips_status(team_id: int, target_gw: int, history_res: dict = None) -> dict:
    try:
        if history_res is None or not history_res:
            history_res = fpl_get(
                f"{BASE_URL}/entry/{team_id}/history/"
            ).json()
        chips_history = history_res.get("chips", [])
        used_chips = [c.get("name") for c in chips_history]
        wc_events = [c.get("event", 0) for c in chips_history if c.get("name") == "wildcard"]
        if target_gw <= 19:
            wc_avail = not any(e <= 19 for e in wc_events)
        else:
            wc_avail = not any(e > 19 for e in wc_events)

        return {
            "TC": "3xc" not in used_chips,
            "BB": "bboost" not in used_chips,
            "WC": wc_avail,
            "FH": "freehit" not in used_chips,
        }
    except Exception:
        return {"TC": True, "BB": True, "WC": True, "FH": False}


def fetch_fpl_global_market(horizon_weeks: int = HORIZON_WEEKS) -> dict:
    """
    ดึงข้อมูลกลางของทั้งลีก (Market Data) ได้แก่ Bootstrap, Fixtures, ค่าพลังทีม และคำนวณ Custom xP ทุกตัว
    แคชร่วมกันระดับ Global เพื่อป้องกัน FPL API Rate Limit (429) เมื่อมีผู้ใช้หลายคน
    """
    print("[1/2] กำลังดึงข้อมูลกลางตลาดนักเตะและโปรแกรมแข่งขันจาก FPL API...")
    bootstrap = fpl_get(f"{BASE_URL}/bootstrap-static/").json()

    next_event = next((e for e in bootstrap["events"] if e.get("is_next")), None)
    if next_event:
        next_gw = next_event["id"]
        deadline_raw = next_event["deadline_time"]
        gw_name = next_event["name"]
    else:
        current_event = next(
            (e for e in bootstrap["events"] if e.get("is_current")), None
        )
        next_gw = (current_event["id"] + 1) if current_event else 1
        deadline_raw = None
        gw_name = f"Gameweek {next_gw}"

    deadline_info = {
        "gw": next_gw,
        "name": gw_name,
        "deadline_utc": deadline_raw,
    }

    target_gws = [min(38, next_gw + w) for w in range(horizon_weeks)]
    target_gws = sorted(list(set(target_gws)))
    pick_gw = max(1, next_gw - 1)

    teams_dict = {t["id"]: t["short_name"] for t in bootstrap["teams"]}
    teams_info = {
        t["id"]: {
            "id": t["id"],
            "short_name": t["short_name"],
            "name": t["name"],
        }
        for t in bootstrap["teams"]
    }

    teams_strength = {}
    for t in bootstrap["teams"]:
        teams_strength[t["id"]] = {
            "att_home": max(500, int(t.get("strength_attack_home") or 1100)),
            "att_away": max(500, int(t.get("strength_attack_away") or 1100)),
            "def_home": max(500, int(t.get("strength_defence_home") or 1100)),
            "def_away": max(500, int(t.get("strength_defence_away") or 1100)),
        }

    teams_played = {
        t["id"]: max(0, int(t.get("played") or pick_gw)) for t in bootstrap["teams"]
    }
    element_costs = {
        el["id"]: el["now_cost"] / 10.0 for el in bootstrap["elements"]
    }
    element_now_costs_raw = {
        el["id"]: int(el["now_cost"]) for el in bootstrap["elements"]
    }
    element_start_costs_raw = {
        el["id"]: int(el["now_cost"]) - int(el.get("cost_change_start") or 0)
        for el in bootstrap["elements"]
    }

    fixture_details = get_fixture_details(target_gws, teams_dict)

    dgw_bgw_info = {}
    for gw in target_gws:
        dgw_teams = [
            teams_dict[tid]
            for tid in teams_dict
            if len(fixture_details[tid].get(gw, [])) >= 2
        ]
        bgw_teams = [
            teams_dict[tid]
            for tid in teams_dict
            if len(fixture_details[tid].get(gw, [])) == 0
        ]
        dgw_bgw_info[gw] = {"dgw": dgw_teams, "bgw": bgw_teams}

    # ประมวลผล Custom xP นักเตะทุกคนในลีก (คง status == 'u' ไว้เผื่ออยู่ในทีมผู้ใช้)
    market_players = []
    for el in bootstrap["elements"]:
        pid = el["id"]
        buy_price = el["now_cost"] / 10.0
        t_played = teams_played.get(el["team"], pick_gw)

        xmins_by_gw = {}
        risk_by_gw = {}
        xp_by_gw = {}
        next_fixtures = {}
        opponents_by_gw = {}
        is_dgw_by_gw = {}
        is_bgw_by_gw = {}

        for idx, gw in enumerate(target_gws):
            gw_xmins, gw_risk = calculate_xmins(el, t_played, gw_offset=idx)
            xmins_by_gw[gw] = gw_xmins
            risk_by_gw[gw] = gw_risk

            matches = fixture_details.get(el["team"], {}).get(gw, [])
            match_count = len(matches)
            opponents_by_gw[gw] = [m["opp_id"] for m in matches]
            is_dgw_by_gw[gw] = match_count >= 2
            is_bgw_by_gw[gw] = match_count == 0

            if match_count == 0:
                xp_by_gw[gw] = 0.0
                next_fixtures[gw] = "Blank"
            else:
                eff_xmins = (
                    round(gw_xmins * DGW_OUTFIELD_FATIGUE, 1)
                    if (match_count >= 2 and el["element_type"] != 1)
                    else gw_xmins
                )
                total_gw_xp = 0.0
                labels = []
                for m in matches:
                    att_mult, cs_p, exp_gc = calculate_match_factors(
                        player_team_id=el["team"],
                        opp_team_id=m["opp_id"],
                        is_home=m["is_home"],
                        teams_data=teams_strength,
                        fdr_fallback=m["fdr"],
                    )

                    total_gw_xp += calculate_player_custom_xp(
                        el=el,
                        xmins=eff_xmins,
                        attack_mult=att_mult,
                        cs_prob=cs_p,
                        expected_gc=exp_gc,
                    )
                    labels.append(m["label"])

                xp_by_gw[gw] = round(total_gw_xp, 2)
                next_fixtures[gw] = " / ".join(labels)

        first_gw = target_gws[0] if target_gws else 1
        curr_xmins = xmins_by_gw.get(first_gw, 0.0)
        curr_risk = risk_by_gw.get(first_gw, "🟢 LOW (ตัวจริง)")

        market_players.append({
            "id": pid,
            "web_name": el["web_name"],
            "full_name": f"{el['first_name']} {el['second_name']}",
            "team": teams_dict[el["team"]],
            "team_id": el["team"],
            "position": POSITION_MAP[el["element_type"]],
            "pos_id": el["element_type"],
            "buy_price": buy_price,
            "sell_price": buy_price,
            "status": el.get("status", "a"),
            "news": el.get("news") or "",
            "selected_by_percent": float(el.get("selected_by_percent") or 0.0),
            "total_points": int(el.get("total_points") or 0),
            "minutes": int(el.get("minutes") or 0),
            "form": float(el.get("form") or 0.0),
            "xmins": curr_xmins,
            "risk": curr_risk,
            "xmins_by_gw": xmins_by_gw,
            "risk_by_gw": risk_by_gw,
            "xp_by_gw": xp_by_gw,
            "fixtures": next_fixtures,
            "opponents_by_gw": opponents_by_gw,
            "is_dgw": is_dgw_by_gw,
            "is_bgw": is_bgw_by_gw,
            "in_initial_team": 0,
        })

    return {
        "players": market_players,
        "teams_info": teams_info,
        "fixture_details": fixture_details,
        "element_costs": element_costs,
        "element_now_costs_raw": element_now_costs_raw,
        "element_start_costs_raw": element_start_costs_raw,
        "target_gws": target_gws,
        "deadline_info": deadline_info,
        "dgw_bgw_info": dgw_bgw_info,
        "pick_gw": pick_gw,
        "next_gw": next_gw,
    }


def calculate_squad_selling_prices(
    current_pick_ids: list[int],
    element_now_costs_raw: dict[int, int],
    element_start_costs_raw: dict[int, int],
    transfers: list[dict],
    history_res: dict,
    pick_gw: int | None = None,
) -> dict[int, float]:
    """
    คำนวณราคาขายจริง (Selling Price) ของนักเตะในทีมปัจจุบันจากการแกะรอยประวัติการย้ายตัว (/transfers/)
    ตามกติกา FPL: หักกำไร 50% (ปัดลงทีละ 0.1m) และคงราคาเดิมหากขาดทุน พร้อมข้ามสัปดาห์ที่ใช้ Free Hit
    """
    chips = history_res.get("chips", []) if isinstance(history_res, dict) else []
    fh_gws = {c.get("event") for c in chips if c.get("name") == "freehit"}
    current_hist = history_res.get("current", []) if isinstance(history_res, dict) else []
    first_gw = current_hist[0].get("event", 1) if current_hist else 1

    ordered_transfers = sorted(
        reversed(transfers or []),
        key=lambda t: (int(t.get("event") or 0), t.get("time") or ""),
    )

    purchase_costs: dict[int, int] = {}
    for t in ordered_transfers:
        if t.get("event") in fh_gws:
            continue
        el_out = t.get("element_out")
        el_in = t.get("element_in")
        el_in_cost = t.get("element_in_cost")
        if el_out in purchase_costs:
            del purchase_costs[el_out]
        if el_in is not None and el_in_cost is not None:
            purchase_costs[el_in] = int(el_in_cost)

    selling_prices: dict[int, float] = {}
    for pid in current_pick_ids:
        now_c = element_now_costs_raw.get(pid)
        if now_c is None:
            continue
        if pid in purchase_costs:
            buy_c = purchase_costs[pid]
        elif first_gw == 1 and (pick_gw is None or pick_gw not in fh_gws):
            buy_c = element_start_costs_raw.get(pid, now_c)
        else:
            buy_c = now_c

        diff = now_c - buy_c
        sell_c = (buy_c + (diff // 2)) if diff > 0 else now_c
        selling_prices[pid] = round(sell_c / 10.0, 1)

    return selling_prices


def fetch_fpl_user_squad(team_id: int, global_market: dict) -> tuple:
    """
    ดึงเฉพาะข้อมูลส่วนตัวของผู้ใช้ (Picks, Bank, History, ชิป) แล้วประกบกับ Global Market Data
    ทำงานได้เร็วมาก (<0.3 วินาที) และยิง FPL API เพียง 2 endpoints สั้นๆ
    """
    pick_gw = global_market["pick_gw"]
    next_gw = global_market["next_gw"]
    element_costs = global_market["element_costs"]

    print(f"[2/2] ดึงข้อมูลทีมส่วนบุคคล (Team ID: {team_id})...")
    picks_res = fpl_get(f"{BASE_URL}/entry/{team_id}/event/{pick_gw}/picks/").json()
    if "picks" not in picks_res:
        raise ValueError(
            f"ไม่พบข้อมูล Picks สำหรับ Team ID {team_id} ใน Gameweek {pick_gw} (กรุณาตรวจสอบว่ากรอก Team ID ถูกต้อง)"
        )

    bank = picks_res["entry_history"]["bank"] / 10.0
    current_picks = picks_res["picks"]
    my_player_ids = [p["element"] for p in current_picks]

    history_res = {}
    try:
        history_res = fpl_get(f"{BASE_URL}/entry/{team_id}/history/").json()
    except Exception:
        pass

    transfers_res = []
    try:
        raw_transfers = fpl_get(f"{BASE_URL}/entry/{team_id}/transfers/").json()
        if isinstance(raw_transfers, list):
            transfers_res = raw_transfers
    except Exception:
        pass

    now_costs_raw = global_market.get("element_now_costs_raw") or {
        pid: int(round(cost * 10)) for pid, cost in element_costs.items()
    }
    start_costs_raw = global_market.get("element_start_costs_raw") or now_costs_raw
    reconstructed_selling_prices = calculate_squad_selling_prices(
        current_pick_ids=my_player_ids,
        element_now_costs_raw=now_costs_raw,
        element_start_costs_raw=start_costs_raw,
        transfers=transfers_res,
        history_res=history_res,
        pick_gw=pick_gw,
    )

    selling_prices = {
        p["element"]: (
            (p.get("selling_price") / 10.0)
            if p.get("selling_price") is not None
            else reconstructed_selling_prices.get(
                p["element"], element_costs.get(p["element"], 0.0)
            )
        )
        for p in current_picks
    }

    chips_available = fetch_user_chips_status(team_id, next_gw, history_res=history_res)
    initial_ft = calculate_accumulated_ft(history_res)

    # ปรับ selling_price และ in_initial_team ให้เฉพาะผู้เล่น 15 คนในทีมของผู้ใช้
    my_ids_set = set(my_player_ids)
    user_players = []
    for p in global_market["players"]:
        pid = p["id"]
        if pid in my_ids_set:
            p_copy = p.copy()
            p_copy["in_initial_team"] = 1
            p_copy["sell_price"] = selling_prices.get(pid, p["buy_price"])
            user_players.append(p_copy)
        else:
            user_players.append(p)

    return (
        user_players,
        my_player_ids,
        bank,
        initial_ft,
        global_market["target_gws"],
        chips_available,
        global_market["deadline_info"],
        global_market["dgw_bgw_info"],
    )


# ==========================================
# 3. MINI-LEAGUE & EO ANALYSIS ENGINE
# ==========================================
def fetch_minileague_eo(league_id: int, pick_gw: int, max_managers: int = 25):
    """วิเคราะห์ไลน์อัปคู่แข่งและคำนวณ EO จริง"""
    if not league_id or league_id <= 0:
        return None

    try:
        league_res = fpl_get(
            f"{BASE_URL}/leagues-classic/{league_id}/standings/",
            timeout=8,
        ).json()

        if "standings" not in league_res:
            return None

        league_name = league_res.get("league", {}).get("name", "Mini-League")
        managers = league_res["standings"].get("results", [])[:max_managers]

        if not managers:
            return None

        eo_counts = {}
        own_counts = {}
        cap_counts = {}
        analyzed_count = 0

        def _fetch_mgr_picks(mgr):
            try:
                entry_id = mgr["entry"]
                picks_url = f"{BASE_URL}/entry/{entry_id}/event/{pick_gw}/picks/"
                return fpl_get(picks_url, timeout=5).json()
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=5) as executor:
            picks_results = list(executor.map(_fetch_mgr_picks, managers))

        for p_res in picks_results:
            if not p_res or "picks" not in p_res:
                continue

            analyzed_count += 1
            for pick in p_res["picks"]:
                pid = pick["element"]
                multiplier = pick.get("multiplier", 1)
                is_cap = pick.get("is_captain", False)

                eo_counts[pid] = eo_counts.get(pid, 0) + multiplier
                own_counts[pid] = own_counts.get(pid, 0) + (
                    1 if multiplier >= 0 else 0
                )
                if is_cap:
                    cap_counts[pid] = cap_counts.get(pid, 0) + 1

        if analyzed_count == 0:
            return None

        league_eo_data = {}
        for pid, total_mult in eo_counts.items():
            league_eo_data[pid] = {
                "eo_pct": round((total_mult / analyzed_count) * 100.0, 1),
                "ownership_pct": round(
                    (own_counts.get(pid, 0) / analyzed_count) * 100.0, 1
                ),
                "captain_pct": round(
                    (cap_counts.get(pid, 0) / analyzed_count) * 100.0, 1
                ),
            }

        return {
            "league_name": league_name,
            "total_analyzed": analyzed_count,
            "standings": managers,
            "eo_dict": league_eo_data,
        }

    except Exception as e:
        print(f"[Mini-League Error] ไม่สามารถดึงข้อมูลลีก {league_id} ได้: {e}")
        return None


def _parse_optional_float(val) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except (ValueError, TypeError):
        return None


def apply_external_csv_projections(
    players: list,
    csv_rows: list[dict],
    target_gws: list,
    blend_weight: float = 0.7,
) -> tuple[list, dict]:
    """
    ผสานค่า xP / xMins จากไฟล์ CSV ภายนอก (เช่น Solio / FPL Review) เข้ากับค่าในระบบ
    โดยจับคู่ด้วย ID ก่อนแล้ว fallback ด้วยชื่อ web_name (ไม่แก้ไขข้อมูลต้นฉบับ)
    """
    w = max(0.0, min(1.0, float(blend_weight)))
    by_id: dict[int, dict] = {}
    by_name: dict[str, dict] = {}

    for row in csv_rows or []:
        if not isinstance(row, dict):
            continue
        for id_key in ("ID", "id", "fpl_id", "element"):
            raw_id = row.get(id_key)
            if raw_id is not None and raw_id != "":
                try:
                    by_id[int(float(raw_id))] = row
                    break
                except (ValueError, TypeError):
                    continue
        for name_key in ("Name", "name", "web_name", "Player"):
            raw_name = row.get(name_key)
            if isinstance(raw_name, str) and raw_name.strip():
                by_name.setdefault(raw_name.strip().lower(), row)
                break

    updated_players = []
    matched_count = 0
    matched_gws = set()

    for p in players:
        p_copy = p.copy()
        xp_map = dict(p.get("xp_by_gw", {}))
        xmins_map = dict(p.get("xmins_by_gw", {}))

        row = by_id.get(p["id"])
        if row is None:
            row = by_name.get((p.get("web_name") or "").strip().lower())

        if row is not None:
            player_updated = False
            for gw in target_gws:
                ext_xp = None
                for xp_key in (f"{gw}_Pts", f"GW{gw}_xP", f"gw{gw}_xp", f"{gw}_xP", f"{gw}"):
                    if xp_key in row:
                        ext_xp = _parse_optional_float(row.get(xp_key))
                        if ext_xp is not None:
                            break
                if ext_xp is not None and ext_xp >= 0.0:
                    orig_xp = float(xp_map.get(gw, 0.0))
                    xp_map[gw] = round((1.0 - w) * orig_xp + w * ext_xp, 2)
                    matched_gws.add(gw)
                    player_updated = True

                ext_xmins = None
                for xm_key in (f"{gw}_xMins", f"GW{gw}_xMins", f"{gw}_xmins"):
                    if xm_key in row:
                        ext_xmins = _parse_optional_float(row.get(xm_key))
                        if ext_xmins is not None:
                            break
                if ext_xmins is not None and ext_xmins >= 0.0:
                    orig_xm = float(xmins_map.get(gw, p.get("xmins", 0.0)))
                    blended_xm = (1.0 - w) * orig_xm + w * ext_xmins
                    xmins_map[gw] = round(max(0.0, min(90.0, blended_xm)), 1)
                    player_updated = True

            if player_updated:
                matched_count += 1
                if target_gws and target_gws[0] in xmins_map:
                    p_copy["xmins"] = xmins_map[target_gws[0]]

        p_copy["xp_by_gw"] = xp_map
        p_copy["xmins_by_gw"] = xmins_map
        updated_players.append(p_copy)

    return updated_players, {
        "matched_players": matched_count,
        "matched_gws": sorted(matched_gws),
    }


def apply_manual_player_overrides(
    players: list,
    overrides: dict[int, dict],
    target_gws: list,
) -> list:
    """ปรับค่า xP / xMins ของ GW แรกรายนักเตะตามที่ผู้ใช้กำหนดเอง (ไม่แก้ไขข้อมูลต้นฉบับ)"""
    if not overrides or not target_gws:
        return [p.copy() for p in players]

    gw0 = target_gws[0]
    updated_players = []
    for p in players:
        p_copy = p.copy()
        ov = overrides.get(p["id"])
        if ov:
            xp_map = dict(p.get("xp_by_gw", {}))
            xmins_map = dict(p.get("xmins_by_gw", {}))
            if ov.get("gw1_xp") is not None:
                xp_map[gw0] = round(max(0.0, float(ov["gw1_xp"])), 2)
            if ov.get("gw1_xmins") is not None:
                val_xm = round(max(0.0, min(90.0, float(ov["gw1_xmins"]))), 1)
                xmins_map[gw0] = val_xm
                p_copy["xmins"] = val_xm
            p_copy["xp_by_gw"] = xp_map
            p_copy["xmins_by_gw"] = xmins_map
        updated_players.append(p_copy)

    return updated_players