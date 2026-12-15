import os
import streamlit as st


def get_config_val(key, default):
    # ดักจับกรณีที่ไม่มีไฟล์ secrets.toml ในเครื่อง Local
    try:
        if key in st.secrets:
            return st.secrets[key]
    except Exception:
        pass

    return os.getenv(key, default)



# ค่า Configuration หลักของระบบ
# MY_TEAM_ID = 6539550  # <-- เปลี่ยนเป็น FPL Team ID ของคุณ
BASE_URL = "https://fantasy.premierleague.com/api"
# HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

HEADERS = {
    "User-Agent": get_config_val("FPL_USER_AGENT", "FPL-Optimizer-Public/1.0")
}
MY_TEAM_ID = int(get_config_val("DEFAULT_TEAM_ID", 0))

# การวางแผนระยะยาว (Multi-Gameweek)
HORIZON_WEEKS = 3          # วางแผนล่วงหน้า 3 สัปดาห์
DISCOUNT_FACTOR = 0.90     # อัตราลดทอนความไม่แน่นอนสัปดาห์ถัดๆ ไป (10%)
FT_ROLL_VALUE = 1.5        # มูลค่าคาดหวังของการเก็บ Free Transfer ไว้ใช้สัปดาห์ถัดไป
ITB_VALUE = 0.08           # มูลค่าคาดหวังของเงินคงเหลือในธนาคาร (ต่อ £1.0m ต่อสัปดาห์)
FT_VALUE_BY_STATE = {1: 0.0, 2: 2.0, 3: 1.6, 4: 1.3, 5: 1.1}  # มูลค่าส่วนเพิ่มของ FT แต่ละใบ (Diminishing Returns)
FT_USE_PENALTY = 0.2       # ค่าเสียโอกาสต่อการย้ายตัว 1 ครั้ง (กันย้ายตัวที่ส่วนต่าง xP น้อยมาก)
BENCH_WEIGHTS = {0: 0.03, 1: 0.21, 2: 0.06, 3: 0.002}  # น้ำหนักแต้มสำรอง: GKP2, Sub1, Sub2, Sub3
DGW_OUTFIELD_FATIGUE = 0.93  # ตัวคูณลดความฟิตผู้เล่นเอาต์ฟิลด์เมื่อเตะ 2 นัดในสัปดาห์เดียว
CAPTAIN_DEF_CONFLICT_PENALTY = 0.6  # ลดแต้มเชิงกลยุทธ์เมื่อส่ง GKP/DEF ตัวจริงชนทีมของกัปตันตัวเอง

# กติกา FPL มาตรฐาน
MAX_FREE_TRANSFERS = 5
HIT_PENALTY_COST = 4.0
MAX_PLAYERS_PER_TEAM = 3
TOTAL_SQUAD_SIZE = 15
STARTING_XI_SIZE = 11

POSITION_MAP = {
    1: "GKP",
    2: "DEF",
    3: "MID",
    4: "FWD"
}
# รายชื่อ Mini-League เริ่มต้น (สามารถเปลี่ยนชื่อป้ายกำกับตามชื่อลีกจริงของคุณได้)
DEFAULT_LEAGUES = {
    # "🏆 Mini-League 1 (ID: 1089641)": 1089641,
    # "🥈 Mini-League 2 (ID: 1433756)": 1433756,
    "✏️ กรอก League ID อื่นๆ เอง": 0
}