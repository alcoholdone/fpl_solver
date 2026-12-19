import importlib
import pandas as pd
import streamlit as st

import config
import fpl_api
import optimizer
import ui_components

# ป้องกันปัญหา Stale Cache ใน sys.modules ของ Streamlit Cloud เมื่อมีการ Deploy โค้ดใหม่
if not hasattr(fpl_api, "apply_external_csv_projections"):
    importlib.reload(fpl_api)
if not hasattr(optimizer, "compare_transfer_strategies"):
    importlib.reload(optimizer)
if not hasattr(ui_components, "render_gw_meta_bar"):
    importlib.reload(ui_components)

from config import MY_TEAM_ID, MAX_PLAYERS_PER_TEAM
from fpl_api import (
    fetch_fpl_global_market,
    fetch_fpl_user_squad,
    fetch_minileague_eo,
    apply_external_csv_projections,
    apply_manual_player_overrides,
    FPLGameUpdatingError,
)
from optimizer import (
    solve_multi_period_fpl_alternatives,
    run_sensitivity_analysis,
    compare_transfer_strategies,
)
from ui_components import (
    inject_custom_css,
    render_sidebar_brand,
    render_sidebar_section,
    render_top_bar,
    render_gw_meta_bar,
    render_section_divider,
    render_strategic_roadmap,
    render_transfer_cards,
    render_top_captains,
    render_pitch_view,
    render_chip_advisor,
    render_fixture_ticker,
    _parse_next_fixture,
)

st.set_page_config(
    page_title="FPL Strategist · Transfer & Squad Planner",
    layout="wide",
    page_icon="⚽",
    initial_sidebar_state="auto",
)

inject_custom_css()


# 2-Tier Caching: ข้อมูลตลาดกลางแคช 15 นาทีร่วมกันทุกคน ป้องกัน FPL Rate Limit (429)
@st.cache_data(ttl=900)
def load_global_market(horizon_weeks: int = 3):
    return fetch_fpl_global_market(horizon_weeks=horizon_weeks)


# ข้อมูลผู้ใช้แคชสั้น 2 นาทีเพื่อความสดใหม่ ดึงเฉพาะ Picks และชิป
@st.cache_data(ttl=120)
def load_user_squad(team_id: int, _global_market: dict):
    return fetch_fpl_user_squad(team_id, _global_market)


@st.cache_data(ttl=600)
def load_league_data(league_id: int, pick_gw: int):
    return fetch_minileague_eo(league_id, pick_gw)


# =============================================================================
# SIDEBAR & QUERY PARAMS (?team=XXXXXX&league=YYYYYY)
# =============================================================================
query_params = st.query_params

url_team_raw = query_params.get("team")
default_team_val = MY_TEAM_ID
if url_team_raw:
    try:
        parsed_t = int(url_team_raw)
        if parsed_t > 0:
            default_team_val = parsed_t
    except (ValueError, TypeError):
        pass

url_league_raw = query_params.get("league", "")
url_league_ids = []
if url_league_raw:
    for item in str(url_league_raw).split(","):
        item = item.strip()
        if item.isdigit() and int(item) > 0:
            url_league_ids.append(int(item))

render_sidebar_brand()
input_team_id = st.sidebar.number_input(
    "Team ID",
    value=default_team_val if default_team_val > 0 else 0,
    step=1,
    help="ดู Team ID ได้จาก URL หน้า Points บนเว็บ FPL (เช่น /entry/XXXXXX/event/...)",
)

if input_team_id > 0:
    st.query_params["team"] = str(input_team_id)
elif "team" in st.query_params:
    del st.query_params["team"]

if st.sidebar.button("อัปเดตข้อมูลและคำนวณใหม่", width="stretch"):
    st.cache_data.clear()
    st.rerun()

# จองลำดับ Sidebar Containers ตามลำดับการใช้งานจริง
pref_box = st.sidebar.container()
transfer_box = st.sidebar.container()
chip_box = st.sidebar.container()
model_box = st.sidebar.container()

with model_box:
    render_sidebar_section("ตั้งค่าโมเดล")
    with st.expander("ปรับแต่งโมเดล (ขั้นสูง)", expanded=False):
        horizon_slider = st.slider(
            "ระยะวางแผน (Gameweeks)",
            min_value=1,
            max_value=5,
            value=3,
            step=1,
            help="จำนวนสัปดาห์ล่วงหน้าที่นำมาจำลองการย้ายตัวและชิป (1–5 สัปดาห์)",
        )
        no_tr_last_gw = st.checkbox(
            "งดย้ายตัวใน GW สุดท้ายของ Horizon",
            value=True,
            help="ป้องกันการย้ายตัวระยะสั้นช่วงท้ายแผน (Horizon-end bias) เมื่อวางแผนตั้งแต่ 3 สัปดาห์ขึ้นไป",
        )
        num_alternatives_slider = st.slider(
            "จำนวนแผนทางเลือก (Top-K)",
            min_value=1,
            max_value=3,
            value=1,
            step=1,
            help="สร้างแผนทางเลือกเพิ่มเติม (1–3 แผน) เพื่อเปรียบเทียบกลยุทธ์การย้ายตัวใน GW แรก",
        )

if input_team_id <= 0:
    st.info("กรอก **Team ID** ในแถบด้านซ้าย (บนมือถือแตะปุ่มเมนู `>` มุมซ้ายบน) หรือเปิดลิงก์แบบ `?team=XXXXXX` เพื่อเริ่มวิเคราะห์ทีมของคุณ")
    st.stop()

try:
    with st.spinner("กำลังโหลดข้อมูลตลาดนักเตะและคำนวณ xP..."):
        global_market = load_global_market(5)
    with st.spinner(f"กำลังดึงข้อมูลทีม (ID: {input_team_id})..."):
        (
            players,
            my_team_ids,
            bank,
            initial_ft,
            all_target_gws,
            chips_available,
            deadline_info,
            all_dgw_bgw_info,
        ) = load_user_squad(input_team_id, global_market)

    target_gws = all_target_gws[:horizon_slider]
    dgw_bgw_info = {
        gw: all_dgw_bgw_info.get(gw, {"dgw": [], "bgw": []})
        for gw in target_gws
    }

    my_squad = [p for p in players if p["id"] in my_team_ids]
    squad_value = sum(p["sell_price"] for p in my_squad)

    teams_info = global_market.get("teams_info") or {
        p["team_id"]: {"id": p["team_id"], "short_name": p["team"], "name": p["team"]}
        for p in players
    }

    # 1. เจาะจงรายนักเตะ (Lock / Ban)
    with pref_box:
        render_sidebar_section("เจาะจงรายนักเตะ (Lock / Ban)")

        sorted_players = sorted(players, key=lambda x: (x["pos_id"], x["team"], -x["buy_price"]))
        player_label_map = {
            p["id"]: f"{p['web_name']} ({p['position']} · {p['team']}) £{p['buy_price']:.1f}M"
            for p in sorted_players
        }
        all_player_ids = [p["id"] for p in sorted_players]

        locked_ids = st.multiselect(
            "บังคับมีในทีม (Lock)",
            options=all_player_ids,
            default=[],
            format_func=lambda pid: player_label_map[pid],
        )

        available_ban_ids = [pid for pid in all_player_ids if pid not in locked_ids]
        banned_ids = st.multiselect(
            "ห้ามมีในทีม (Ban)",
            options=available_ban_ids,
            default=[],
            format_func=lambda pid: player_label_map[pid],
        )

    # 2. โควตาย้ายตัว & แต้มลบ
    with transfer_box:
        render_sidebar_section("งบประมาณ & โควตาย้ายตัว")
        custom_bank = st.number_input(
            "เงินในคลังจริง (£M)",
            min_value=0.0,
            max_value=100.0,
            value=round(float(bank), 1),
            step=0.1,
            format="%.1f",
            help="คำนวณราคาขายจริงหักกำไร 50% จากประวัติการย้ายตัวแล้ว (ปรับแก้ได้หากต้องการจำลองงบ)",
        )
        custom_ft = st.number_input(
            "Free Transfers ในมือ (1–5)",
            min_value=1,
            max_value=5,
            value=int(initial_ft),
            step=1,
            help="คำนวณสะสมจากประวัติย้ายตัวตามกติกา 2024/25+ (ปรับแก้ได้หากต้องการจำลอง)",
        )

        hit_policies = {
            "ไม่ยอมเสียแต้มลบ (0 Hits)": 0,
            "ยอมเสียได้ไม่เกิน 1 ครั้ง (-4 pts)": 1,
            "ยอมเสียได้ไม่เกิน 2 ครั้ง (-8 pts)": 2,
            "ให้โมเดลคำนวณความคุ้มเอง (Auto ≥ 6.5 xP)": None,
        }
        selected_hit_label = st.selectbox(
            "นโยบายแต้มลบ (Hits Policy)",
            options=list(hit_policies.keys()),
            index=0,
        )
        max_hits_allowed = hit_policies[selected_hit_label]

        strategy_options = {
            "Balanced (เน้น xP สูงสุด)": "balanced",
            "Chase (ไล่แซง · เน้น Differential)": "chase",
            "Shield (รักษาอันดับ · กัน EO สูง)": "shield",
        }
        selected_strategy_label = st.selectbox(
            "สไตล์การจัดทีม (Mini-League EO)",
            options=list(strategy_options.keys()),
            index=0,
            help="เชื่อมค่า EO จริงจากมินิลีกเพื่อเลือกตัวฉีกอันดับ (Chase) หรือป้องกันอันดับ (Shield)",
        )
        strategy_mode = strategy_options[selected_strategy_label]
        active_eo_dict = None
        eo_league_id = 0
        if strategy_mode != "balanced":
            if len(url_league_ids) > 1:
                eo_league_map = {f"ลีกจาก URL (ID: {lid})": lid for lid in url_league_ids}
                eo_league_map["กรอก League ID เอง"] = 0
                sel_eo_label = st.selectbox(
                    "มินิลีกอ้างอิง EO",
                    options=list(eo_league_map.keys()),
                    index=0,
                )
                eo_league_id = eo_league_map[sel_eo_label]
                if eo_league_id == 0:
                    eo_league_id = st.number_input("League ID อ้างอิง EO", value=0, step=1)
            else:
                default_eo_lid = url_league_ids[0] if url_league_ids else 0
                eo_league_id = st.number_input(
                    "League ID อ้างอิง EO",
                    value=int(default_eo_lid),
                    step=1,
                )
            if eo_league_id > 0:
                strategy_league_data = load_league_data(int(eo_league_id), max(1, target_gws[0] - 1))
                if strategy_league_data and strategy_league_data.get("eo_dict"):
                    active_eo_dict = strategy_league_data["eo_dict"]
                    st.caption(
                        f"เชื่อม EO จาก: **{strategy_league_data['league_name']}** ({strategy_league_data['total_analyzed']} ทีม)"
                    )
                else:
                    st.caption("ไม่สามารถดึงข้อมูล EO ของลีกนี้ได้ ใช้โหมด Balanced ชั่วคราว")
            else:
                st.caption("กรอก League ID เพื่อเปิดใช้โหมด Chase/Shield")

    # ปรับ xP / อัปโหลด CSV (อินฟลู / บ่อน)
    csv_matched_count = 0
    csv_file_sig = None
    manual_overrides = st.session_state.setdefault("manual_xp_overrides", {})
    with model_box:
        with st.expander("ปรับ xP / อัปโหลด CSV (อินฟลู / บ่อน)", expanded=False):
            uploaded_csv = st.file_uploader(
                "อัปโหลด Projection CSV (Solio / FPL Review)",
                type=["csv"],
                help="รองรับคอลัมน์ ID/Name และ {GW}_Pts, {GW}_xMins หรือ GW{GW}_xP",
            )
            if uploaded_csv is not None:
                csv_blend_weight = st.slider(
                    "น้ำหนักไฟล์ CSV (%)",
                    min_value=25,
                    max_value=100,
                    value=70,
                    step=5,
                ) / 100.0
                try:
                    uploaded_csv.seek(0)
                    csv_df = pd.read_csv(uploaded_csv)
                    players, csv_stats = apply_external_csv_projections(
                        players,
                        csv_df.to_dict("records"),
                        all_target_gws,
                        blend_weight=csv_blend_weight,
                    )
                    csv_matched_count = csv_stats["matched_players"]
                    csv_file_sig = (uploaded_csv.name, getattr(uploaded_csv, "size", 0), round(csv_blend_weight, 2))
                    gw_str = ", ".join(map(str, csv_stats["matched_gws"])) or "-"
                    st.caption(f"จับคู่นักเตะสำเร็จ {csv_matched_count} คน (GW {gw_str})")
                except Exception as csv_err:
                    st.error(f"อ่านไฟล์ CSV ไม่สำเร็จ: {csv_err}")

            st.markdown("---")
            st.caption(f"ปรับค่า xP / xMins เองเฉพาะ GW {target_gws[0]}")
            ov_pid = st.selectbox(
                "เลือกนักเตะ",
                options=all_player_ids,
                format_func=lambda pid: player_label_map[pid],
                key="manual_ov_pid",
            )
            current_ov_p = next((p for p in players if p["id"] == ov_pid), None)
            gw0_key = target_gws[0]
            default_ov_xp = (
                float(manual_overrides[ov_pid]["gw1_xp"])
                if ov_pid in manual_overrides and manual_overrides[ov_pid].get("gw1_xp") is not None
                else float(current_ov_p["xp_by_gw"].get(gw0_key, 0.0)) if current_ov_p else 0.0
            )
            default_ov_xm = (
                float(manual_overrides[ov_pid]["gw1_xmins"])
                if ov_pid in manual_overrides and manual_overrides[ov_pid].get("gw1_xmins") is not None
                else float(current_ov_p["xmins_by_gw"].get(gw0_key, current_ov_p.get("xmins", 0.0))) if current_ov_p else 0.0
            )
            ov_xp = st.number_input("xP GW นี้", min_value=0.0, max_value=30.0, value=round(default_ov_xp, 2), step=0.25, key=f"ov_xp_{ov_pid}")
            ov_xm = st.number_input("xMins GW นี้", min_value=0.0, max_value=90.0, value=round(default_ov_xm, 1), step=5.0, key=f"ov_xm_{ov_pid}")
            ov_c1, ov_c2 = st.columns(2)
            with ov_c1:
                if st.button("บันทึกค่าปรับ", width="stretch"):
                    manual_overrides[ov_pid] = {"gw1_xp": float(ov_xp), "gw1_xmins": float(ov_xm)}
                    st.rerun()
            with ov_c2:
                if st.button("ล้างทั้งหมด", width="stretch"):
                    st.session_state["manual_xp_overrides"] = {}
                    st.rerun()

            if manual_overrides:
                players = apply_manual_player_overrides(players, manual_overrides, all_target_gws)
                ov_names = [
                    next((p["web_name"] for p in players if p["id"] == pid), str(pid))
                    for pid in manual_overrides
                ]
                st.caption(f"ปรับค่าเองแล้ว ({len(ov_names)} คน): {', '.join(ov_names)}")

    if csv_matched_count > 0 or manual_overrides:
        my_squad = [p for p in players if p["id"] in my_team_ids]
        squad_value = sum(p["sell_price"] for p in my_squad)

    override_sig = (
        csv_file_sig,
        tuple(sorted((int(k), v.get("gw1_xp"), v.get("gw1_xmins")) for k, v in manual_overrides.items())),
    )

    # 3. กลยุทธ์ชิป
    next_gw = target_gws[0]
    with chip_box:
        render_sidebar_section("กลยุทธ์ชิป (Chips)")
        if next_gw < 20:
            wc_weeks_left = 20 - next_gw
            st.caption(f"Wildcard 1 หมดอายุสิ้นสุด GW 19 (เหลืออีก {wc_weeks_left} สัปดาห์)")
        else:
            st.caption("Wildcard 2 ใช้งานได้ถึงจบฤดูกาล (GW 38)")

        chip_action = st.radio(
            "รูปแบบการใช้ชิป",
            [
                "Smart Auto (ใช้เมื่อคุ้มจริง)",
                "บังคับเปิดใช้ใน GW นี้",
                "ปิดการใช้ชิปทั้งหมด",
            ],
            index=0,
        )

        forced_chip = None
        allowed_chips_list = []

        if chip_action == "Smart Auto (ใช้เมื่อคุ้มจริง)":
            has_bgw = any(len(info.get("bgw", [])) >= 2 for info in dgw_bgw_info.values()) if dgw_bgw_info else False
            has_dgw = any(len(info.get("dgw", [])) >= 1 for info in dgw_bgw_info.values()) if dgw_bgw_info else False

            auto_allowed = []
            if has_dgw:
                auto_allowed.extend(["TC", "BB"])
            if has_bgw:
                auto_allowed.append("FH")
            if 16 <= next_gw < 20:
                auto_allowed.append("WC")

            allowed_chips_list = [c for c in auto_allowed if chips_available.get(c, False)]
            if allowed_chips_list:
                st.caption(f"ชิปที่เปิดให้พิจารณาอัตโนมัติ: {', '.join(allowed_chips_list)}")
            else:
                st.caption("สัปดาห์ปกติ: เก็บชิปไว้ใช้ช่วง Double / Blank GW")

        elif chip_action == "บังคับเปิดใช้ใน GW นี้":
            chip_labels = {
                "WC": "Wildcard (WC) — จัดใหม่ทั้ง 15 คน",
                "TC": "Triple Captain (TC) — กัปตัน x3",
                "BB": "Bench Boost (BB) — นับแต้มสำรองทั้ง 4 คน",
                "FH": "Free Hit (FH) — จัดทีมชั่วคราว 1 สัปดาห์",
            }
            avail_options = [label for c, label in chip_labels.items() if chips_available.get(c, False)]
            if not avail_options:
                st.error("ไม่มีชิปเหลือให้ใช้งานในครึ่งฤดูกาลนี้")
            else:
                selected_chip_label = st.selectbox("เลือกชิปที่ต้องการใช้:", options=avail_options)
                for c, label in chip_labels.items():
                    if label == selected_chip_label:
                        forced_chip = c
                        allowed_chips_list = [c]
                        st.success(f"จำลองเปิดใช้ {c} ใน GW {next_gw}")
                        break
        else:
            st.caption("ปิดการใช้ชิปทุกชนิด")

    no_tr_last_val = 1 if (no_tr_last_gw and len(target_gws) >= 3) else 0

    # แก้สมการหาแผนที่ดีที่สุดก่อนแสดงผล Top Bar & Tabs
    with st.spinner("กำลังคำนวณแผนการจัดทีมและย้ายตัวที่ดีที่สุด..."):
        try:
            alternatives = solve_multi_period_fpl_alternatives(
                players,
                my_team_ids,
                custom_bank,
                custom_ft,
                target_gws,
                chips_available,
                enable_chips=True,
                locked_player_ids=locked_ids,
                banned_player_ids=banned_ids,
                dgw_bgw_info=dgw_bgw_info,
                max_hits_per_gw=max_hits_allowed,
                allowed_chips=allowed_chips_list,
                forced_chip=forced_chip,
                no_transfer_last_gws=no_tr_last_val,
                num_alternatives=num_alternatives_slider,
                eo_dict=active_eo_dict,
                strategy_mode=strategy_mode,
            )
        except ValueError as solve_err:
            st.error(f"ไม่สามารถจัดทีมตามเงื่อนไขที่เลือกได้: {solve_err}")
            st.stop()

    selected_alt_idx = 0
    if len(alternatives) > 1:
        best_obj = alternatives[0]["objective_score"]
        with st.expander("เปรียบเทียบแผนทางเลือก (Top-K)", expanded=True):
            alt_rows = [
                {
                    "อันดับ": f"แผน #{alt['rank']}",
                    "แผน GW แรก": alt["gw1_summary"],
                    "xP รวม Horizon": alt["total_horizon_xp"],
                    "Objective Score": alt["objective_score"],
                    "ส่วนต่าง Obj": round(alt["objective_score"] - best_obj, 2),
                }
                for alt in alternatives
            ]
            st.dataframe(pd.DataFrame(alt_rows), width="stretch", hide_index=True)
            alt_labels = [f"แผน #{alt['rank']} · {alt['gw1_summary']}" for alt in alternatives]
            selected_label = st.radio(
                "เลือกแผนที่ต้องการดูรายละเอียด:",
                options=alt_labels,
                horizontal=True,
                key="selected_alternative_plan",
            )
            selected_alt_idx = alt_labels.index(selected_label) if selected_label in alt_labels else 0

    plans = alternatives[selected_alt_idx]["plans"]

    # TOP SUMMARY BAR
    render_top_bar(
        deadline_info=deadline_info,
        bank=custom_bank,
        squad_value=squad_value,
        custom_ft=custom_ft,
        gw1_xp=plans[0]["total_xp"],
        next_gw=next_gw,
    )

    # DGW / BGW Alerts (แสดงเฉพาะเมื่อมีจริง)
    alert_messages = []
    for gw, info in dgw_bgw_info.items():
        if info["dgw"]:
            alert_messages.append(f"**GW {gw} Double Gameweek:** {', '.join(info['dgw'])}")
        if info["bgw"]:
            alert_messages.append(f"**GW {gw} Blank Gameweek:** {', '.join(info['bgw'])}")

    if alert_messages:
        with st.expander("แจ้งเตือนโปรแกรมพิเศษ (DGW / BGW)", expanded=True):
            for msg in alert_messages:
                st.markdown(f"- {msg}")

    # TABS
    tab1, tab2, tab3, tab4 = st.tabs([
        "แผนรายสัปดาห์",
        "ขุมกำลังปัจจุบัน",
        "วิเคราะห์มินิลีก (EO)",
        "ตารางโปรแกรม (FDR)",
    ])

    # -------------------------------------------------------------------------
    # TAB 1: ROADMAP & SOLVER
    # -------------------------------------------------------------------------
    with tab1:
        pref_parts = []
        if locked_ids:
            pref_parts.append(f"Lock รายคน: {len(locked_ids)} คน")
        if banned_ids:
            pref_parts.append(f"Ban รายคน: {len(banned_ids)} คน")
        if strategy_mode != "balanced" and active_eo_dict:
            mode_name = "Chase (ไล่แซง)" if strategy_mode == "chase" else "Shield (รักษาอันดับ)"
            pref_parts.append(f"โหมด EO: {mode_name}")
        if csv_matched_count > 0:
            pref_parts.append(f"CSV Blend: {csv_matched_count} คน")
        if manual_overrides:
            pref_parts.append(f"Manual Override: {len(manual_overrides)} คน")

        if pref_parts:
            st.info("เงื่อนไขที่ใช้งาน: " + " | ".join(pref_parts))

        # แจ้งเตือนหากมีนักเตะที่แบนอยู่ในทีมเดิมแต่ยังขายออกไม่หมดใน GW1 เพราะติดเพดาน FT/Hits
        gw1_ids = {p["id"] for p in plans[0]["starters"] + plans[0]["bench"]}
        effective_banned_ids = set(banned_ids) - set(locked_ids)
        still_banned_gw1 = [p for p in my_squad if p["id"] in effective_banned_ids and p["id"] in gw1_ids]
        if still_banned_gw1:
            phase_notes = []
            for p in still_banned_gw1:
                sold_gw = next(
                    (
                        pl["gw"]
                        for pl in plans[1:]
                        if p["id"] not in {x["id"] for x in pl["starters"] + pl["bench"]}
                    ),
                    None,
                )
                if sold_gw:
                    phase_notes.append(f"{p['web_name']} ({p['team']}) → ขายออกใน GW {sold_gw}")
                else:
                    phase_notes.append(f"{p['web_name']} ({p['team']}) → รอโควตา FT ถัดไป")
            st.warning(
                "ยังมีนักเตะที่ Ban ค้างอยู่ใน GW แรกเนื่องจากจำกัดจำนวนย้ายฟรี/แต้มลบ: "
                + ", ".join(phase_notes)
                + " (หากต้องการขายทันที ให้ปรับนโยบายแต้มลบหรือใช้ Wildcard)"
            )

        render_strategic_roadmap(plans)
        render_chip_advisor(plans, my_squad, dgw_bgw_info, custom_bank, custom_ft, next_gw)

        gw_tab_labels = [
            f"GW {plan['gw']}" + (f" · {plan['chip']}" if plan["chip"] else "")
            for plan in plans
        ]
        gw_tabs = st.tabs(gw_tab_labels)

        for idx, plan in enumerate(plans):
            gw = plan["gw"]
            with gw_tabs[idx]:
                render_gw_meta_bar(plan)
                render_transfer_cards(plan)
                render_top_captains(plan)
                render_pitch_view(plan, locked_ids)

        render_section_divider()
        with st.expander("จำลองกลยุทธ์ & จุดแซงอันดับ (ประคอง vs ยอม Hit vs Wildcard)", expanded=False):
            sim_horizon_options = [h for h in (3, 4, 5) if h <= len(all_target_gws)] or [len(all_target_gws)]
            strat_ctrl1, strat_ctrl2 = st.columns([2, 2], vertical_alignment="bottom")
            with strat_ctrl1:
                sim_horizon = st.radio(
                    "จำนวนสัปดาห์ที่ใช้จำลองจุดแซง (GW)",
                    options=sim_horizon_options,
                    index=len(sim_horizon_options) - 1,
                    horizontal=True,
                    key="strat_sim_horizon",
                )
            with strat_ctrl2:
                run_strat_clicked = st.button("จำลองเทียบทุกกลยุทธ์", type="primary", width="stretch")

            sim_gws = all_target_gws[:sim_horizon]
            sim_dgw_bgw = {
                gw: all_dgw_bgw_info.get(gw, {"dgw": [], "bgw": []})
                for gw in sim_gws
            }
            sim_no_tr_last = 1 if (no_tr_last_gw and len(sim_gws) >= 3) else 0

            if strategy_mode == "chase" and active_eo_dict:
                eo_mode_caption = "Chase (ไล่แซง · Differential)"
            elif strategy_mode == "shield" and active_eo_dict:
                eo_mode_caption = "Shield (รักษาอันดับ · EO สูง)"
            else:
                eo_mode_caption = "Balanced (เน้น xP สูงสุด)"

            st.caption(
                f"เปรียบเทียบคะแนนสุทธิสะสม (บังคับลอง -4 และ -8 ใน GW แรกจริง) ตลอด {len(sim_gws)} สัปดาห์ (GW {sim_gws[0]}–{sim_gws[-1]}) · โหมดปัจจุบัน: **{eo_mode_caption}**"
            )

            strat_context_key = (
                int(input_team_id),
                round(float(custom_bank), 1),
                int(custom_ft),
                tuple(sim_gws),
                tuple(sorted(locked_ids)),
                tuple(sorted(banned_ids)),
                int(sim_no_tr_last),
                strategy_mode,
                int(eo_league_id),
                override_sig,
                bool(chips_available.get("WC", False)),
            )

            if run_strat_clicked:
                with st.spinner("กำลังจำลองเปรียบเทียบกลยุทธ์ทั้งหมด..."):
                    strat_results = compare_transfer_strategies(
                        players=players,
                        my_player_ids=my_team_ids,
                        bank=custom_bank,
                        initial_ft=custom_ft,
                        target_gws=sim_gws,
                        chips_available=chips_available,
                        locked_player_ids=locked_ids,
                        banned_player_ids=banned_ids,
                        dgw_bgw_info=sim_dgw_bgw,
                        no_transfer_last_gws=sim_no_tr_last,
                        eo_dict=active_eo_dict,
                        strategy_mode=strategy_mode,
                    )
                    st.session_state["strategy_sim_cache"] = {
                        "key": strat_context_key,
                        "result": strat_results,
                    }

            cached_strat = st.session_state.get("strategy_sim_cache")
            if cached_strat and cached_strat.get("key") == strat_context_key:
                strat_results = cached_strat["result"]
                if not strat_results:
                    st.warning("ไม่สามารถจำลองกลยุทธ์ได้ภายใต้เงื่อนไข Lock/Ban ปัจจุบัน")
                else:
                    best_strat = max(strat_results, key=lambda r: r["total_xp"])
                    if best_strat["key"] != "safe_0hit" and best_strat["net_gain_vs_safe"] > 0.05:
                        be_text = f"GW {best_strat['break_even_gw']}" if best_strat["break_even_gw"] else "-"
                        st.success(
                            f"กลยุทธ์ที่ได้แต้มสุทธิสูงสุดคือ **{best_strat['label']}** "
                            f"(นำแผนประคอง **{best_strat['net_gain_vs_safe']:+.1f} xP** · เริ่มแซงใน **{be_text}**)"
                        )
                    else:
                        st.info("แผน **ประคองทีม (0 Hits)** ยังให้คะแนนสุทธิคุ้มค่าที่สุดในช่วง Horizon นี้ — แนะนำไม่รีบเสีย Hit")

                    chart_data = {
                        r["label"]: r["cumulative_xp"]
                        for r in strat_results
                    }
                    chart_df = pd.DataFrame(chart_data, index=[f"GW {gw}" for gw in sim_gws])
                    st.line_chart(chart_df, width="stretch")

                    strat_rows = []
                    for r in strat_results:
                        row = {
                            "กลยุทธ์": r["label"],
                            "แผน GW แรก": r["gw1_summary"],
                            "กัปตัน GW1": r["gw1_captain"],
                        }
                        if active_eo_dict:
                            row["EO เฉลี่ยตัวจริง"] = (
                                f"{r['gw1_avg_eo']:.1f}%" if r.get("gw1_avg_eo") is not None else "-"
                            )
                        row.update({
                            "Hits รวม": r["total_hits"],
                            "แต้มสุทธิรวม (xP)": r["total_xp"],
                            "ส่วนต่าง vs ประคอง": f"{r['net_gain_vs_safe']:+.2f}",
                            "เริ่มแซงใน GW": f"GW {r['break_even_gw']}" if r["break_even_gw"] else ("ฐานเทียบ" if r["key"] == "safe_0hit" else "ยังไม่แซง"),
                        })
                        strat_rows.append(row)
                    st.dataframe(pd.DataFrame(strat_rows), hide_index=True, width="stretch")

        with st.expander("ทดสอบความเสถียรของแผน (Sensitivity / Robustness Check)", expanded=False):
            st.caption(
                "จำลองความผันผวนของ xP ตามโอกาสลงสนาม (xMins) หลายรอบ เพื่อดูว่าแผนการย้ายตัวและกัปตันใดชนะบ่อยที่สุด ลดโอกาส Overfit กับตัวเลขคาดการณ์ชุดเดียว"
            )
            sim_col1, sim_col2, sim_col3 = st.columns([2, 2, 1.5], vertical_alignment="bottom")
            with sim_col1:
                sim_runs = st.slider("จำนวนรอบจำลอง", min_value=5, max_value=20, value=10, step=5)
            with sim_col2:
                sim_noise = st.slider("ระดับความผันผวน (Noise)", min_value=0.5, max_value=1.5, value=1.0, step=0.25)
            with sim_col3:
                run_sim_clicked = st.button("เริ่มทดสอบความเสถียร", type="primary", width="stretch")

            sim_context_key = (
                int(input_team_id),
                round(float(custom_bank), 1),
                int(custom_ft),
                tuple(target_gws),
                tuple(sorted(locked_ids)),
                tuple(sorted(banned_ids)),
                max_hits_allowed,
                tuple(sorted(allowed_chips_list)),
                forced_chip,
                int(no_tr_last_val),
                strategy_mode,
                int(eo_league_id),
                override_sig,
                int(sim_runs),
                float(sim_noise),
            )

            if run_sim_clicked:
                progress_bar = st.progress(0.0, text="กำลังเตรียมจำลอง Sensitivity Analysis...")
                try:
                    sim_res = run_sensitivity_analysis(
                        players=players,
                        my_player_ids=my_team_ids,
                        bank=custom_bank,
                        initial_ft=custom_ft,
                        target_gws=target_gws,
                        chips_available=chips_available,
                        enable_chips=True,
                        locked_player_ids=locked_ids,
                        banned_player_ids=banned_ids,
                        dgw_bgw_info=dgw_bgw_info,
                        max_hits_per_gw=max_hits_allowed,
                        allowed_chips=allowed_chips_list,
                        forced_chip=forced_chip,
                        no_transfer_last_gws=no_tr_last_val,
                        num_runs=sim_runs,
                        noise_strength=sim_noise,
                        eo_dict=active_eo_dict,
                        strategy_mode=strategy_mode,
                        progress_callback=lambda done, total: progress_bar.progress(
                            done / total, text=f"จำลองรอบที่ {done}/{total}..."
                        ),
                    )
                    st.session_state["sensitivity_cache"] = {"key": sim_context_key, "result": sim_res}
                except ValueError as sim_err:
                    st.error(f"ไม่สามารถทดสอบความเสถียรได้: {sim_err}")
                finally:
                    progress_bar.empty()

            cached_sim = st.session_state.get("sensitivity_cache")
            if cached_sim and cached_sim.get("key") == sim_context_key:
                sim_res = cached_sim["result"]
                top_move = sim_res["top_moves"][0]
                summary_msg = (
                    f"GW {sim_res['gw']} (สำเร็จ {sim_res['successful_runs']}/{sim_res['num_runs']} รอบ) — "
                    f"แผนอันดับ 1: **{top_move['move']}** (ชนะ **{top_move['pct']:.1f}%**)"
                )
                if top_move["pct"] >= 60.0:
                    st.success(summary_msg)
                elif top_move["pct"] >= 40.0:
                    st.info(summary_msg)
                else:
                    st.warning(summary_msg + " · สูสีมาก ควรพิจารณาแผนรองร่วมด้วย")

                st.markdown("**แผน GW แรกที่ถูกเลือกบ่อยที่สุด (Move Confidence)**")
                moves_df = pd.DataFrame([
                    {"แผน GW แรก": m["move"], "จำนวนครั้ง": m["count"], "ความถี่ (%)": m["pct"]}
                    for m in sim_res["top_moves"]
                ])
                st.dataframe(moves_df, hide_index=True, width="stretch")
                st.markdown('<div style="height:8px;"></div>', unsafe_allow_html=True)

                bs_col1, bs_col2 = st.columns(2)
                with bs_col1:
                    st.markdown("**ตัวที่ถูกซื้อบ่อยสุด (Top Buys)**")
                    buys_df = pd.DataFrame([
                        {"นักเตะ": b["player"], "จำนวนครั้ง": b["count"], "ความถี่ (%)": b["pct"]}
                        for b in sim_res["top_buys"]
                    ])
                    st.dataframe(buys_df, hide_index=True, width="stretch")
                with bs_col2:
                    st.markdown("**ตัวที่ถูกขายบ่อยสุด (Top Sells)**")
                    sells_df = pd.DataFrame([
                        {"นักเตะ": s["player"], "จำนวนครั้ง": s["count"], "ความถี่ (%)": s["pct"]}
                        for s in sim_res["top_sells"]
                    ])
                    st.dataframe(sells_df, hide_index=True, width="stretch")

                st.markdown('<div style="height:8px;"></div>', unsafe_allow_html=True)
                st.markdown("**กัปตันที่ถูกเลือกบ่อยสุด**")
                caps_df = pd.DataFrame([
                    {"กัปตัน": c["captain"], "จำนวนครั้ง": c["count"], "ความถี่ (%)": c["pct"]}
                    for c in sim_res["top_captains"]
                ])
                st.dataframe(caps_df, hide_index=True, width="stretch")

                if forced_chip in ("WC", "FH") and sim_res.get("squad_psb"):
                    st.markdown('<div style="height:8px;"></div>', unsafe_allow_html=True)
                    st.markdown("**ความถี่นักเตะติดทีม (Squad PSB%)**")
                    psb_df = pd.DataFrame([
                        {
                            "นักเตะ": item["player"],
                            "ตำแหน่ง": item["pos"],
                            "ติดทีม 15 คน (%)": item["squad_pct"],
                            "ติด 11 ตัวจริง (%)": item["starter_pct"],
                        }
                        for item in sim_res["squad_psb"]
                    ])
                    st.dataframe(psb_df, hide_index=True, width="stretch")

    # -------------------------------------------------------------------------
    # TAB 2: CURRENT SQUAD OVERVIEW
    # -------------------------------------------------------------------------
    with tab2:
        st.subheader("ขุมกำลัง 15 คนปัจจุบันและโปรแกรมล่วงหน้า")
        sorted_squad = sorted(my_squad, key=lambda p: (p["pos_id"], -p["buy_price"]))
        overview_list = []
        for p in sorted_squad:
            total_horizon_xp = round(sum(p["xp_by_gw"].get(gw, 0.0) for gw in target_gws), 2)
            news_txt = (p.get("news") or "").strip()
            status_txt = f"{p['risk']} · {news_txt}" if news_txt else p["risk"]
            row = {
                "ตำแหน่ง": p["position"],
                "ชื่อ": p["web_name"],
                "ทีม": p["team"],
                "ขาย": f"£{p['sell_price']:.1f}M",
                "xMins": f"{p['xmins']} น.",
                "สถานะ": status_txt,
                "ฟอร์ม": p["form"],
            }
            for gw in target_gws:
                fix_short, _ = _parse_next_fixture(p["fixtures"].get(gw, "-"))
                gw_xp = p["xp_by_gw"].get(gw, 0.0)
                row[f"GW {gw}"] = f"{fix_short} · {gw_xp:.1f}"
            row[f"รวม {len(target_gws)} นัด"] = total_horizon_xp
            overview_list.append(row)

        st.dataframe(pd.DataFrame(overview_list), width="stretch", hide_index=True)

    # -------------------------------------------------------------------------
    # TAB 3: MINI-LEAGUE & EO ANALYSIS
    # -------------------------------------------------------------------------
    with tab3:
        st.subheader("วิเคราะห์คู่แข่งใน Mini-League และ Effective Ownership (EO)")

        league_options = {}
        if url_league_ids:
            for idx, lid in enumerate(url_league_ids, 1):
                league_options[f"มินิลีกจาก URL #{idx} (ID: {lid})"] = lid

        league_options["กรอก League ID เอง"] = 0

        sel_col1, sel_col2 = st.columns([2, 1])
        with sel_col1:
            selected_league_label = st.selectbox(
                "เลือก Mini-League ที่ต้องการวิเคราะห์",
                options=list(league_options.keys()),
                index=0,
            )

        active_league_id = league_options[selected_league_label]
        if active_league_id == 0:
            with sel_col2:
                active_league_id = st.number_input("ระบุ League ID", value=0, step=1)

        if active_league_id > 0:
            if url_league_ids and active_league_id not in url_league_ids:
                combined = [str(active_league_id)] + [str(x) for x in url_league_ids]
                st.query_params["league"] = ",".join(combined)
            elif not url_league_ids:
                st.query_params["league"] = str(active_league_id)

        if active_league_id <= 0:
            st.info("กรุณาระบุ Mini-League ID ที่ถูกต้องเพื่อเริ่มวิเคราะห์คู่แข่ง")
        else:
            pick_gw = max(1, target_gws[0] - 1)
            with st.spinner(f"กำลังดึงข้อมูลไลน์อัปคู่แข่งจาก League ID {active_league_id}..."):
                league_data = load_league_data(active_league_id, pick_gw)

            if not league_data:
                st.error(
                    f"ไม่สามารถดึงข้อมูล League ID {active_league_id} ได้ (อาจเป็นลีกที่ยังไม่มีข้อมูลคะแนน หรือ ID ไม่ถูกต้อง)"
                )
            else:
                st.success(
                    f"วิเคราะห์: **{league_data['league_name']}** (จากคู่แข่งอันดับต้น {league_data['total_analyzed']} ทีม)"
                )

                eo_map = league_data["eo_dict"]
                players_dict = {p["id"]: p for p in players}

                planned_starter_ids = {p["id"] for p in plans[0]["starters"]}
                planned_squad_ids = {p["id"] for p in plans[0]["starters"] + plans[0]["bench"]}

                shield_threats = []
                my_differentials = []

                for pid, stat in eo_map.items():
                    p_info = players_dict.get(pid)
                    if not p_info:
                        continue

                    if stat["eo_pct"] >= 60.0 and pid not in planned_starter_ids:
                        shield_threats.append({
                            "นักเตะ": p_info["web_name"],
                            "ทีม": p_info["team"],
                            "ตำแหน่ง": p_info["position"],
                            "League EO": f"{stat['eo_pct']}%",
                            "คนเลือก (C)": f"{stat['captain_pct']}%",
                            "xP นัดถัดไป": p_info["xp_by_gw"].get(target_gws[0], 0.0),
                        })

                    if stat["eo_pct"] <= 35.0 and pid in planned_starter_ids:
                        my_differentials.append({
                            "นักเตะ": p_info["web_name"],
                            "ทีม": p_info["team"],
                            "ตำแหน่ง": p_info["position"],
                            "League EO": f"{stat['eo_pct']}%",
                            "คนในลีกถือ": f"{stat['ownership_pct']}%",
                            "xP นัดถัดไป": p_info["xp_by_gw"].get(target_gws[0], 0.0),
                        })

                col_eo1, col_eo2 = st.columns(2)
                with col_eo1:
                    st.markdown("#### ความเสี่ยง EO สูง (Threats)")
                    st.caption("ผู้เล่นที่คู่แข่งถือหรือตั้งกัปตันสูง แต่ไม่อยู่ใน 11 ตัวจริงตามแผน")
                    if shield_threats:
                        st.dataframe(pd.DataFrame(shield_threats), hide_index=True, width="stretch")
                    else:
                        st.success("ครอบคลุมตัวหลักของลีกนี้ครบแล้ว ไม่มีจุดเสี่ยง EO สูง")

                with col_eo2:
                    st.markdown("#### ตัวทำแต้มฉีกอันดับ (Differentials)")
                    st.caption("11 ตัวจริงตามแผนของคุณที่คู่แข่งในลีกถือน้อย")
                    if my_differentials:
                        st.dataframe(pd.DataFrame(my_differentials), hide_index=True, width="stretch")
                    else:
                        st.info("ตัวจริงส่วนใหญ่สอดคล้องกับค่าเฉลี่ยของลีก")

                st.markdown("---")
                st.markdown(f"#### สถิติ Effective Ownership ทั้งหมดใน {league_data['league_name']}")
                all_eo_list = []
                for pid, stat in sorted(eo_map.items(), key=lambda x: x[1]["eo_pct"], reverse=True):
                    p_info = players_dict.get(pid)
                    if not p_info:
                        continue

                    if pid in planned_starter_ids:
                        status_in_plan = "ตัวจริง (ตามแผน)"
                    elif pid in planned_squad_ids:
                        status_in_plan = "สำรอง (ตามแผน)"
                    else:
                        status_in_plan = "ไม่มีในทีม"

                    all_eo_list.append({
                        "นักเตะ": p_info["web_name"],
                        "ทีม": p_info["team"],
                        "ตำแหน่ง": p_info["position"],
                        "สถานะในแผน": status_in_plan,
                        "EO": f"{stat['eo_pct']}%",
                        "Ownership": f"{stat['ownership_pct']}%",
                        "Captain %": f"{stat['captain_pct']}%",
                        "ราคา": f"£{p_info['buy_price']:.1f}M",
                        "xP นัดถัดไป": p_info["xp_by_gw"].get(target_gws[0], 0.0),
                    })

                st.dataframe(pd.DataFrame(all_eo_list), hide_index=True, width="stretch")

    # -------------------------------------------------------------------------
    # TAB 4: FIXTURE DIFFICULTY TICKER
    # -------------------------------------------------------------------------
    with tab4:
        st.subheader(f"ตารางความยากโปรแกรมล่วงหน้า (GW {target_gws[0]}–{target_gws[-1]})")
        st.caption("เรียงจากทีมที่โปรแกรมง่ายสุดไปยากสุด เพื่อช่วยวางแผนการย้ายตัวและเลือกใช้ชิป")
        render_fixture_ticker(teams_info, global_market.get("fixture_details", {}), target_gws)

except FPLGameUpdatingError as e:
    st.warning(
        f"**ระบบ FPL ปิดปรับปรุงชั่วคราวระหว่างแข่งขัน (Game Updating)**\n\n{e}\n\n"
        "*กรุณารอสักครู่แล้วกดคำนวณใหม่เมื่อระบบประมวลผลคะแนนเสร็จสิ้น*"
    )
except ValueError as e:
    st.error(f"{e}\n\n*กรุณาตรวจสอบว่ากรอก FPL Team ID ถูกต้อง*")
except Exception as e:
    st.error(f"เกิดข้อผิดพลาดในการคำนวณ: {e}")
