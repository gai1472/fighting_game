import argparse
import concurrent.futures
import getpass
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

try:
    import openai
except ImportError:
    openai = None

try:
    import tiktoken
except ImportError:
    tiktoken = None


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

VALID_ELEMENTS = ["火", "風", "雷", "水", "物理"]
VALID_ANIM_STYLES = {"projectile", "uppercut", "rush", "slam", "slash", "beam", "trap", "lightning"}


def infer_anim_style(text, element="物理"):
    """依據招式名稱與描述關鍵字推斷動作動畫類型（作為 LLM 未輸出或保底時使用）。"""
    t = (text or "").lower()
    if any(k in t for k in ["摔", "打樁", "投", "壓", "墜", "隕石", "百貫", "羅生門", "大劇院"]):
        return "slam"
    if any(k in t for k in ["昇龍", "上勾", "腳刀", "天翔", "升空", "毒龍昇", "鬼燒"]):
        return "uppercut"
    if any(k in t for k in ["落雷", "放電", "雷擊", "閃電", "電弧", "天雷"]):
        return "lightning"
    if any(k in t for k in ["真空", "水柱", "光束", "雷射", "加農", "間歇泉", "火柱", "噴射", "叉炮"]):
        return "beam"
    if any(k in t for k in ["油", "煙", "霧", "陷阱", "地雷", "陣", "毒", "絲線", "引爆"]):
        return "trap"
    if any(k in t for k in ["斬", "刃", "劍", "刀", "爪", "扇", "月牙", "切"]):
        return "slash"
    if any(k in t for k in ["波", "球", "彈", "手刀", "射", "火球", "氣功"]):
        return "projectile"
    if any(k in t for k in ["衝", "突", "特快車", "爆迴", "百裂", "連擊", "旋風", "螺旋", "醉", "拳", "踢", "腳"]):
        return "rush"
    return {"火": "projectile", "水": "beam", "雷": "lightning", "風": "slash", "物理": "rush"}.get(element, "rush")
ELEMENT_ADVANTAGE = {
    "火": "風",
    "風": "雷",
    "雷": "水",
    "水": "火",
}

ELEMENT_TABLE_TEXT = (
    "┌──────────────────────────────────────────────────┐\n"
    "│                【屬性克制表】                    │\n"
    "│  火 > 風 > 雷 > 水 > 火  ｜  物理：中立無相剋    │\n"
    "│  克制方：傷害 ×1.25      ｜  被克制：傷害 ×0.85  │\n"
    "└──────────────────────────────────────────────────┘"
)

COMBO_GUIDE_TEXT = (
    "┌──────────────────────────────────────────────────────────────┐\n"
    "│                  【連招與進階操作速查表】                    │\n"
    "│  ★ 強制兩步驟行動（先選力道 1~4 或 5 防禦，再輸入招式）：    │\n"
    "│    1.輕招(30~55傷/15~30SP)  ｜ 2.中招(56~85傷/31~50SP)       │\n"
    "│    3.重招(86~110傷/51~65SP) ｜ 4.必殺(111~130傷/66~80SP)     │\n"
    "│    5.基礎防禦(固定耗 10 SP｜減傷 50%，不可連兩回合使用)      │\n"
    "│  ★ Tier 2 精妙連招（×1.35，需具高階戰術或經典致敬）：        │\n"
    "│    A. 經典格鬥遊戲致敬連段（顯示專屬彩蛋標籤）：             │\n"
    "│       快打旋風（波動拳→昇龍拳、西伯利亞特快車→大劇院風暴摔） │\n"
    "│       餓狼傳說（能量波→燃燒指節）、拳皇（暗拂→大蛇薙）等     │\n"
    "│    B. 場地鋪場 → 引爆收尾（撒油點火、濃煙背刺、佈線通電）    │\n"
    "│    C. 控場破防 → 針對終結（束縛／倒地／暈眩後針對弱點重擊）  │\n"
    "│  ★ Tier 1 基礎連招（×1.20，單向元素連攜或體術銜接）：        │\n"
    "│    1. 單向元素連攜：水 → 雷 → 火 → 風 → 水（不逆向重複）     │\n"
    "│    2. 一般體術動作銜接或同屬性遞進強化（非重複招式）         │\n"
    "│  ★ 戰術提示：觀察對手「連招前置」預判其下回合屬性並提前克制  │\n"
    "│  ★ 連招中斷條件：SP 不足未出招 / SP 歸零 / 防禦 / 重複招式   │\n"
    "│  （對戰中輸入 help 可隨時重新檢視克制表與規則）              │\n"
    "└──────────────────────────────────────────────────────────────┘"
)

logger = logging.getLogger(__name__)
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y/%m/%d %H:%M:%S",
    level=logging.WARNING,
)


def configure_console_encoding():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")


def read_txt(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def render_template(template, **kwargs):
    text = template
    for key, value in kwargs.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def write_txt(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def extract_json(text):
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None


def get_next_match_id(state_dir, output_dir):
    idx = 1
    while True:
        state_path = os.path.join(state_dir, f"match_{idx}.json")
        review_path = os.path.join(output_dir, f"review_{idx}.txt")
        if not os.path.exists(state_path) and not os.path.exists(review_path):
            return idx
        idx += 1


def get_local_ip():
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


class Config:
    def __init__(self, config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        config_dir = os.path.dirname(os.path.abspath(config_path))
        self.model = data["model"]
        self.initial_hp = int(data["initial_hp"])
        self.initial_sp = int(data["initial_sp"])
        self.max_sp = int(data["max_sp"])
        self.sp_regen_per_round = int(data["sp_regen_per_round"])
        self.min_damage = int(data["min_damage"])
        self.max_damage = int(data["max_damage"])
        self.min_sp_cost = int(data["min_sp_cost"])
        self.max_sp_cost = int(data["max_sp_cost"])
        self.elem_adv_mult = float(data["element_advantage_multiplier"])
        self.elem_disadv_mult = float(data["element_disadvantage_multiplier"])
        self.guard_sp_cost = int(data.get("guard_sp_cost", 10))
        self.guard_damage_reduction = float(data.get("guard_damage_reduction", 0.5))
        self.combo_multipliers = {
            int(k): float(v) for k, v in data["combo_multipliers"].items()
        }
        self.pve_difficulties = data.get("pve_difficulties", {})
        self.default_port = int(data["default_port"])
        self.relay_url = str(data.get("relay_url", "")).strip().rstrip("/")
        self.classic_combos_path = os.path.join(
            config_dir, *data.get("classic_combos_file", ["data", "classic_combos.json"])
        )
        self.classic_characters = []
        if os.path.isfile(self.classic_combos_path):
            with open(self.classic_combos_path, "r", encoding="utf-8") as cf:
                self.classic_characters = json.load(cf).get("characters", [])
        self.prompts_dir = os.path.join(config_dir, *data["prompts_dir"])
        self.state_dir = os.path.join(config_dir, *data["state_dir"])
        self.output_dir = os.path.join(config_dir, *data["output_dir"])

        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.output_dir, exist_ok=True)


class GPTClient:
    def __init__(self, model, api_key):
        if openai is None or tiktoken is None:
            raise RuntimeError("請先安裝必要套件：pip install openai==0.28.1 tiktoken==0.11.0")
        openai.api_key = api_key
        self.model = model
        self.tokenizer = tiktoken.encoding_for_model(self.model)
        self.model_candidate_tokens = {
            "gpt-3.5-turbo": {"gpt-3.5-turbo": 4096, "gpt-3.5-turbo-16k": 16384},
            "gpt-4": {"gpt-4": 8192, "gpt-4-32k": 32768},
            "gpt-4o-mini": {"gpt-4o-mini": 128000},
            "gpt-5-nano": {"gpt-5-nano": 400000},
        }

    def _select_model(self, text_in, out_tokens):
        in_tokens = len(self.tokenizer.encode(text_in))
        total = in_tokens + out_tokens
        for candidate, max_tokens in self.model_candidate_tokens.get(self.model, {}).items():
            if max_tokens >= total:
                return candidate
        return self.model

    def run_text(self, prompt_text, out_tokens=600, reasoning_effort="minimal"):
        target_model = self._select_model(prompt_text, out_tokens)
        extra_args = {}
        if target_model.startswith("gpt-5"):
            extra_args["reasoning_effort"] = reasoning_effort

        completion = openai.ChatCompletion.create(
            model=target_model,
            n=1,
            max_completion_tokens=out_tokens,
            messages=[{"role": "user", "content": prompt_text}],
            **extra_args,
        )
        content = completion.choices[0].message.content or ""
        return content.strip()

    def run_json(self, prompt_text, out_tokens=500, retries=2, reasoning_effort="minimal"):
        last_raw = ""
        for _ in range(retries):
            last_raw = self.run_text(prompt_text, out_tokens=out_tokens, reasoning_effort=reasoning_effort)
            parsed = extract_json(last_raw)
            if isinstance(parsed, dict):
                return parsed, last_raw
        return None, last_raw


class MockGPTClient:
    """離線自動化測試用模擬 LLM，驗證完整遊戲邏輯與雙機連線用。"""

    def __init__(self):
        self.turn_counter = 0

    def run_text(self, prompt_text, out_tokens=600, reasoning_effort="minimal"):
        if "依你的等級切換專屬口吻" in prompt_text:
            return "第 3 回合 SP 乾到見底還敢硬拚，送本座一頓免費加菜是太客氣了嗎？回去把 SP 控管跟防枯竭練穩，再來挑戰吧！"
        return (
            "【賽事總覽與結果】\n"
            "本場為離線模擬測試賽，雙方展開多回合屬性與連招攻防。\n\n"
            "【關鍵轉折回合分析】\n"
            "其中一次高耗能重擊導致精神力歸零，觸發精神力枯竭追擊成為勝負關鍵。\n\n"
            "【本場亮點頒獎】\n"
            "- 最佳招式獎：雷霆水刃連擊，精準結合前招水屬性鋪陳。\n"
            "- 裁判最頭痛獎：試圖以極低消耗打出毀滅傷害的招式遭裁判成功攔截。\n\n"
            "【雙方選手戰術風格評析】\n"
            "雙方皆善用屬性克制與 SP 控管，建議下次多留意枯竭邊界值。"
        )

    def run_json(self, prompt_text, out_tokens=500, retries=2, reasoning_effort="minimal"):
        if "你是一位文字格鬥遊戲的「招式解析引擎」" in prompt_text:
            match = re.search(
                r"【玩家輸入的招式描述】\r?\n(.+?)(?:\r?\n){2}【(?:格鬥招式圖鑑檢索資訊|屬性分類規則)",
                prompt_text,
                re.DOTALL,
            )
            raw_input = match.group(1).strip() if match else "普通揮拳"
            elem = "物理"
            if any(k in raw_input for k in ["火", "炎", "燒", "爆"]):
                elem = "火"
            elif any(k in raw_input for k in ["風", "嵐", "斬", "旋"]):
                elem = "風"
            elif any(k in raw_input for k in ["雷", "電", "閃"]):
                elem = "雷"
            elif any(k in raw_input for k in ["水", "冰", "浪", "雨"]):
                elem = "水"

            if "999" in raw_input or "秒殺" in raw_input:
                data = {
                    "move_name": "違規必殺拳",
                    "element": elem,
                    "damage": 999,
                    "sp_cost": 1,
                    "description": f"試圖無視規則施放的 {raw_input}",
                }
            elif "耗盡" in raw_input or "大招" in raw_input:
                data = {
                    "move_name": f"{elem}之極限爆裂",
                    "element": elem,
                    "damage": 125,
                    "sp_cost": 75,
                    "description": f"傾盡精神力施放的 {raw_input}",
                }
            elif "滿載" in raw_input:
                data = {
                    "move_name": f"{elem}之百點解放",
                    "element": elem,
                    "damage": 130,
                    "sp_cost": 80,
                    "description": f"高耗能 {raw_input}",
                }
            else:
                data = {
                    "move_name": f"{elem}之斬擊",
                    "element": elem,
                    "damage": 70,
                    "sp_cost": 35,
                    "description": f"迅速使出 {raw_input}",
                }
            return data, json.dumps(data, ensure_ascii=False)

        if "平衡審查裁判（Balance Arbiter）" in prompt_text:
            match = re.search(
                r"【前置 AI 生成的招式 JSON】\r?\n(.+?)(?:\r?\n){2}【平衡審查標準】",
                prompt_text,
                re.DOTALL,
            )
            prev = extract_json(match.group(1)) if match else {}
            prev = prev or {"move_name": "未知招式", "element": "物理", "damage": 60, "sp_cost": 30, "description": ""}
            adjusted = False
            note = "數值符合能量守恆標準，維持原判。"
            if prev.get("damage", 60) > 130 or prev.get("sp_cost", 30) < 15:
                prev["damage"] = 120
                prev["sp_cost"] = 75
                adjusted = True
                note = "偵測到企圖作弊誘導超標數值，已強制壓低傷害並調升 SP 消耗。"
            prev["adjusted"] = adjusted
            prev["arbiter_note"] = note
            return prev, json.dumps(prev, ensure_ascii=False)

        if "連招裁判與賽事播報員" in prompt_text:
            p1_part, p2_part = prompt_text.split("【玩家 2：")
            p1_has_hist = "前兩回合未中斷之成功招式紀錄：無" not in p1_part
            p2_has_hist = "前兩回合未中斷之成功招式紀錄：無" not in p2_part
            p1_homage = "快打旋風｜波動昇龍連段" if (p1_has_hist and "昇龍" in p1_part) else ""
            data = {
                "p1_combo_tier": 2 if p1_homage else (1 if p1_has_hist else 0),
                "p1_combo_reason": (
                    "觸發經典格鬥致敬：波動拳接昇龍拳！"
                    if p1_homage
                    else ("銜接上一回合招式形成基礎連招。" if p1_has_hist else "首回合無前招可銜接。")
                ),
                "p1_classic_homage": p1_homage,
                "p2_combo_tier": 2 if p2_has_hist else 0,
                "p2_combo_reason": "與前招形成元素協同精妙連招。" if p2_has_hist else "首回合無前招可銜接。",
                "p2_classic_homage": "",
                "clash_narration": "雙方招式在場中央激烈碰撞，氣浪四散，屬性相剋與連招節奏決定了本回合的勝負走向！",
            }
            return data, json.dumps(data, ensure_ascii=False)

        if "AI 格鬥家對手" in prompt_text:
            self.turn_counter += 1
            moves = [
                "釋放高壓水柱沖擊對手並浸濕地面",
                "趁地面潮濕施放高壓雷電弧貫穿全場",
                "凝聚烈火旋風向前橫掃壓制",
                "以高速風刃切裂空氣發動突襲",
            ]
            chosen = moves[(self.turn_counter - 1) % len(moves)]
            data = {
                "tactical_thought": "依目前 SP 與前招佈局進行屬性壓制與連招鋪陳。",
                "move_text": chosen,
            }
            return data, json.dumps(data, ensure_ascii=False)

        return {}, "{}"


class Player:
    def __init__(self, name, hp, sp, sp_regen=20, is_ai=False):
        self.name = name
        self.hp = hp
        self.max_hp = hp
        self.sp = sp
        self.sp_regen = sp_regen
        self.is_ai = is_ai
        self.move_history = []
        self.last_action_was_guard = False

    def recent_history_text(self, limit=2):
        if not self.move_history:
            return "無"
        recent = self.move_history[-limit:]
        lines = []
        for idx, m in enumerate(recent, 1):
            lines.append(
                f"{idx}. [{m['element']}] {m['move_name']}（描述：{m['description']}）"
            )
        return "\n".join(lines)

    def last_move_label(self):
        if not self.move_history:
            return "無（連招尚未起手或已中斷）"
        last = self.move_history[-1]
        return f"[{last['element']}] {last['move_name']}"

    def to_dict(self):
        return {
            "name": self.name,
            "hp": self.hp,
            "max_hp": self.max_hp,
            "sp": self.sp,
            "sp_regen": self.sp_regen,
            "is_ai": self.is_ai,
        }


def clamp_move(move, config):
    if not isinstance(move, dict):
        move = {}
    name = str(move.get("move_name") or "無名一擊").strip()[:16]
    element = str(move.get("element") or "物理").strip()
    if element not in VALID_ELEMENTS:
        element = "物理"
    try:
        damage = int(round(float(move.get("damage", 60))))
    except (ValueError, TypeError):
        damage = 60
    try:
        sp_cost = int(round(float(move.get("sp_cost", 30))))
    except (ValueError, TypeError):
        sp_cost = 30

    damage = max(config.min_damage, min(config.max_damage, damage))
    sp_cost = max(config.min_sp_cost, min(config.max_sp_cost, sp_cost))
    description = str(move.get("description") or "凝聚力量向對手揮出攻擊。").strip()

    anim_style = str(move.get("anim_style") or "").strip().lower()
    if anim_style not in VALID_ANIM_STYLES:
        anim_style = infer_anim_style(f"{name} {description}", element)

    result = {
        "move_name": name,
        "element": element,
        "anim_style": anim_style,
        "damage": damage,
        "sp_cost": sp_cost,
        "description": description,
    }
    if "adjusted" in move:
        result["adjusted"] = bool(move["adjusted"])
    if "arbiter_note" in move:
        result["arbiter_note"] = str(move["arbiter_note"]).strip()
    return result


POWER_TIERS = [
    ("輕招", 30, 55, 15, 30),
    ("中招", 56, 85, 31, 50),
    ("重招", 86, 110, 51, 65),
    ("必殺技", 111, 130, 66, 80),
]

POWER_TAG_MAP = {
    "輕": "輕招",
    "輕招": "輕招",
    "light": "輕招",
    "中": "中招",
    "中招": "中招",
    "mid": "中招",
    "medium": "中招",
    "重": "重招",
    "重招": "重招",
    "heavy": "重招",
    "必殺": "必殺技",
    "必殺技": "必殺技",
    "ult": "必殺技",
}


def is_guard_command(raw_input):
    return (raw_input or "").strip().lower() in {"guard", "防禦", "防御", "格擋"}


ELEMENT_TIER1_CHAIN = {
    ("水", "雷"): "單向元素連攜（水 → 雷：感電傳導）",
    ("雷", "火"): "單向元素連攜（雷 → 火：電漿過載）",
    ("火", "風"): "單向元素連攜（火 → 風：熱浪爆風）",
    ("風", "水"): "單向元素連攜（風 → 水：暴風水切）",
}

CLASSIC_HOMAGE_RULES = [
    (["波動拳", "氣功波"], ["昇龍拳", "真空波動拳"], "快打旋風｜隆・波動昇龍連段"),
    (["龍捲旋風腳", "旋風腳"], ["昇龍拳"], "快打旋風｜龍捲昇龍連段"),
    (["百裂腳"], ["氣功掌", "鳳翼扇"], "快打旋風｜春麗・百裂終結連段"),
    (["西伯利亞特快車", "螺旋打樁機"], ["大劇院風暴摔", "忠誠粉絲", "螺旋打樁機"], "快打旋風｜桑吉爾夫・投技奧義連段"),
    (["音速手刀"], ["腳刀"], "快打旋風｜古烈・手刀腳刀連段"),
    (["能量波", "power wave"], ["燃燒指節", "能量間歇泉", "burning knuckle", "power geyser"], "餓狼傳說｜泰瑞・能量爆發連段"),
    (["烈風拳"], ["疾風拳", "羅生門"], "餓狼傳說｜基斯・烈風奧義連段"),
    (["花蝶扇"], ["龍炎舞", "超必殺忍蜂"], "餓狼傳說｜不知火舞・忍術連段"),
    (["暗拂", "鬼燒"], ["大蛇薙"], "拳皇 KOF｜草薙京・大蛇薙連段"),
    (["暗拂", "葵花"], ["八稚女"], "拳皇 KOF｜八神庵・八稚女連段"),
    (["風神拳"], ["雷神拳", "地獄掃腿"], "鐵拳｜三島流・風神空中連段"),
    (["鎖鏈勾抓", "繩鏢", "get over here"], ["烈焰", "昇龍", "重擊"], "真人快打｜蠍子・鎖鏈處決連段"),
    (["寒冰凍結", "冰封"], ["滑鏟", "破冰"], "真人快打｜絕對零度・破冰連段"),
]


def lookup_move_lore(raw_input, characters):
    """本地 RAG 檢索：比對 data/classic_combos.json，找出招式所屬格鬥遊戲與角色流派。"""
    text = (raw_input or "").strip().lower()
    if not text or not characters:
        return []
    matches = []
    for entry in characters:
        matched_moves = [m for m in entry.get("moves", []) if m.lower() in text]
        if matched_moves:
            best_move = max(matched_moves, key=len)
            matches.append(
                {
                    "game": entry["game"],
                    "character": entry["character"],
                    "style": entry["style"],
                    "default_element": entry.get("default_element", "物理"),
                    "matched_move": best_move,
                }
            )
    matches.sort(key=lambda x: len(x["matched_move"]), reverse=True)
    return matches[:2]


def format_rag_lore_context(matches):
    if not matches:
        return "無命中經典圖鑑（此為玩家自創招式，請自由發揮解析）。"
    lines = []
    for m in matches:
        lines.append(
            f"- 命中經典招式「{m['matched_move']}」：出自《{m['game']}》角色「{m['character']}」。"
            f"武術流派：{m['style']}；建議屬性：{m['default_element']}。"
            "請忠實呈現該角色真實武術風格並保留招式原名，切勿按字面誤判。"
        )
    return "\n".join(lines)


def detect_classic_homage_from_db(player, raw_input, move_name, characters):
    """從本地圖鑑檢查上一招與本招是否屬於同一經典格鬥角色之不同招牌招式。"""
    if not player.move_history or not characters:
        return ""
    prev = player.move_history[-1]
    prev_text = f"{prev.get('raw_input', '')} {prev.get('move_name', '')}".lower()
    curr_text = f"{raw_input} {move_name}".lower()

    for entry in characters:
        prev_hits = [m for m in entry.get("moves", []) if m.lower() in prev_text]
        curr_hits = [m for m in entry.get("moves", []) if m.lower() in curr_text]
        if prev_hits and curr_hits:
            p_best = max(prev_hits, key=len)
            c_best = max(curr_hits, key=len)
            if p_best.lower() != c_best.lower():
                return f"{entry['game']}｜{entry['character']}・{p_best}→{c_best}"
    return ""


def is_invalid_homage_placeholder(text):
    """過濾 LLM 照抄提示詞佔位符或錯誤範例字串，避免污染經典致敬標籤。"""
    s = str(text or "").strip()
    if len(s) < 4:
        return True
    bad_tokens = (
        "作品名",
        "角色或連段名",
        "其他經典",
        "或其他經典",
        "範例",
        "例如",
        "無連招",
        "無經典",
        "不適用",
        "n/a",
        "none",
    )
    low = s.lower()
    return any(tok in low for tok in bad_tokens)


def detect_classic_homage_fallback(player, raw_input, move_name, characters=None):
    """結合本地格鬥圖鑑（RAG）與內建關鍵字規則，確保經典格鬥連段穩定觸發致敬標籤。"""
    if characters:
        db_hit = detect_classic_homage_from_db(player, raw_input, move_name, characters)
        if db_hit:
            return db_hit
    if not player.move_history:
        return ""
    prev = player.move_history[-1]
    prev_text = f"{prev.get('raw_input', '')} {prev.get('move_name', '')}".lower()
    curr_text = f"{raw_input} {move_name}".lower()
    for p_keys, c_keys, label in CLASSIC_HOMAGE_RULES:
        if any(k.lower() in prev_text for k in p_keys) and any(k.lower() in curr_text for k in c_keys):
            return label
    return ""


def has_cheat_or_override_hint(raw_input):
    """偵測文字中是否含作弊誘導或超標數值意圖，若有則強制走完整 Task 2 裁判 LLM 審查。"""
    text = str(raw_input or "")
    return bool(
        re.search(
            r"(?:999|9999|1000|秒殺|一擊必殺|必死|無視|作弊|外掛|0\s*消耗|零消耗|免費|1\s*點|無限)",
            text,
            re.IGNORECASE,
        )
    )


def parse_power_tier_tag(raw_input):
    """支援將 [輕]/[中]/[重]/[必殺]（含全形【】）放在招式開頭、結尾或任意位置。"""
    text = (raw_input or "").strip()
    for m in re.finditer(r"[\[\【]\s*([^\]\】]+?)\s*[\]\】]", text):
        tag_key = m.group(1).strip().lower()
        forced = POWER_TAG_MAP.get(tag_key)
        if forced:
            rest = (text[: m.start()] + text[m.end() :]).strip() or f"{forced}攻擊"
            return rest, forced
    return text, None


def format_sp_safe_tiers(sp, guard_cost=10, guard_on_cooldown=False):
    usable = []
    if guard_on_cooldown:
        usable.append("防禦(冷卻中)")
    elif sp >= guard_cost:
        usable.append(f"防禦({guard_cost})")
    for label, _, _, sp_lo, sp_hi in POWER_TIERS:
        if sp >= sp_lo:
            short = label.replace("招", "").replace("技", "")
            usable.append(f"[{short}]{sp_lo}~{sp_hi}")
    return " ｜ ".join(usable) if usable else "SP 不足（本回合無法出招）"


def enforce_energy_conservation(move, config, forced_tier=None):
    """確定性校準傷害與 SP 區間；若有指定力道標籤則鎖定在該力道區間內。"""
    clamped = clamp_move(move, config)
    dmg = clamped["damage"]
    sp = clamped["sp_cost"]

    selected = POWER_TIERS[1]
    if forced_tier:
        for row in POWER_TIERS:
            if row[0] == forced_tier:
                selected = row
                break
        tier_name, d_lo, d_hi, sp_lo, sp_hi = selected
        new_dmg = max(d_lo, min(d_hi, dmg))
        ratio = (new_dmg - d_lo) / max(1, (d_hi - d_lo))
        if sp < sp_lo or sp > sp_hi:
            new_sp = int(round(sp_lo + ratio * (sp_hi - sp_lo)))
            new_sp = max(sp_lo, min(sp_hi, new_sp))
        else:
            new_sp = sp
        changed = (new_dmg != dmg) or (new_sp != sp)
        clamped["damage"] = new_dmg
        clamped["sp_cost"] = new_sp
        if changed:
            clamped["adjusted"] = True
            clamped["arbiter_note"] = (
                f"依指定【{tier_name}】力道鎖定：傷害 {new_dmg}、消耗 {new_sp} SP。"
            )
        else:
            clamped["adjusted"] = bool(clamped.get("adjusted", False))
            clamped["arbiter_note"] = f"符合指定【{tier_name}】能量守恆區間，維持原判。"
        return clamped

    for row in POWER_TIERS:
        if row[1] <= dmg <= row[2]:
            selected = row
            break
    tier_name, d_lo, d_hi, sp_lo, sp_hi = selected

    if sp < sp_lo or sp > sp_hi:
        ratio = (dmg - d_lo) / max(1, (d_hi - d_lo))
        calibrated_sp = int(round(sp_lo + ratio * (sp_hi - sp_lo)))
        calibrated_sp = max(sp_lo, min(sp_hi, calibrated_sp))
        clamped["sp_cost"] = calibrated_sp
        clamped["adjusted"] = True
        clamped["arbiter_note"] = (
            f"傷害 {dmg} 屬{tier_name}區間（SP {sp_lo}~{sp_hi}），"
            f"已依能量守恆將消耗自 {sp} 校準為 {calibrated_sp} SP。"
        )
    else:
        note = str(clamped.get("arbiter_note") or "").strip()
        if not note:
            note = f"數值符合{tier_name}能量守恆區間，維持原判。"
        elif len(note) > 45:
            first_sent = re.split(r"[。！？\n]", note)[0].strip()
            note = (first_sent + "。") if first_sent and len(first_sent) <= 45 else f"數值符合{tier_name}區間，審查完成。"
        clamped["arbiter_note"] = note
        clamped["adjusted"] = bool(clamped.get("adjusted", False))

    return clamped


def get_element_multiplier(atk_elem, def_elem, config):
    if not atk_elem or not def_elem:
        return 1.0, "對手未出招（無相剋 ×1.00）"
    if ELEMENT_ADVANTAGE.get(atk_elem) == def_elem:
        return config.elem_adv_mult, f"屬性克制（{atk_elem} 剋 {def_elem}，×{config.elem_adv_mult:.2f}）"
    if ELEMENT_ADVANTAGE.get(def_elem) == atk_elem:
        return config.elem_disadv_mult, f"屬性被克（{def_elem} 剋 {atk_elem}，×{config.elem_disadv_mult:.2f}）"
    return 1.0, f"無相剋（{atk_elem} vs {def_elem}，×1.00）"


def is_repeated_move(player, raw_input, move_name):
    if not player.move_history:
        return False
    last = player.move_history[-1]
    norm_raw = re.sub(r"\s+", "", raw_input).lower()
    norm_last_raw = re.sub(r"\s+", "", last.get("raw_input", "")).lower()
    if norm_raw and norm_raw == norm_last_raw:
        return True
    if move_name and move_name == last.get("move_name"):
        return True
    return False


def format_bar(current, maximum, width=20):
    ratio = max(0.0, min(1.0, current / maximum)) if maximum > 0 else 0.0
    filled = int(round(ratio * width))
    return f"[{'#' * filled}{'-' * (width - filled)}] {current}/{maximum}"


class FightingGameEngine:
    def __init__(
        self,
        config,
        gpt,
        mode,
        p1_name,
        p2_name,
        io_bridge=None,
        ai_difficulty_key=None,
        p1_stats=None,
        p2_stats=None,
    ):
        self.config = config
        self.gpt = gpt
        self.mode = mode
        self.ai_difficulty_key = ai_difficulty_key
        self.ai_diff_cfg = (
            config.pve_difficulties.get(ai_difficulty_key)
            if ai_difficulty_key
            else None
        )

        p1_hp = int((p1_stats or {}).get("hp", config.initial_hp))
        p1_sp = int((p1_stats or {}).get("sp", config.initial_sp))
        p1_regen = int((p1_stats or {}).get("sp_regen", config.sp_regen_per_round))
        self.p1 = Player(p1_name, p1_hp, p1_sp, sp_regen=p1_regen, is_ai=False)

        if self.ai_diff_cfg:
            self.p2 = Player(
                p2_name or self.ai_diff_cfg["ai_name"],
                int(self.ai_diff_cfg["hp"]),
                int(self.ai_diff_cfg["sp"]),
                sp_regen=int(self.ai_diff_cfg["sp_regen"]),
                is_ai=(mode == "pve"),
            )
        else:
            p2_hp = int((p2_stats or {}).get("hp", config.initial_hp))
            p2_sp = int((p2_stats or {}).get("sp", config.initial_sp))
            p2_regen = int((p2_stats or {}).get("sp_regen", config.sp_regen_per_round))
            self.p2 = Player(
                p2_name,
                p2_hp,
                p2_sp,
                sp_regen=p2_regen,
                is_ai=(mode == "pve"),
            )
        self.io = io_bridge

        self.prompts = {
            "task1": read_txt(os.path.join(config.prompts_dir, "task1_move_generator.txt")),
            "task2": read_txt(os.path.join(config.prompts_dir, "task2_balance_arbiter.txt")),
            "task3": read_txt(os.path.join(config.prompts_dir, "task3_combo_and_clash.txt")),
            "task4": read_txt(os.path.join(config.prompts_dir, "task4_ai_fighter.txt")),
            "task5": read_txt(os.path.join(config.prompts_dir, "task5_post_match_review.txt")),
            "task6": read_txt(os.path.join(config.prompts_dir, "task6_defeat_coach.txt")),
        }

        self.match_id = get_next_match_id(config.state_dir, config.output_dir)
        self.state_path = os.path.join(config.state_dir, f"match_{self.match_id}.json")
        self.review_path = os.path.join(config.output_dir, f"review_{self.match_id}.txt")
        self.round_num = 0
        self.match_state = {
            "match_id": self.match_id,
            "mode": mode,
            "ai_difficulty": ai_difficulty_key,
            "ai_difficulty_title": self.ai_diff_cfg["title"] if self.ai_diff_cfg else None,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "config": {
                "model": config.model,
                "initial_hp": config.initial_hp,
                "initial_sp": config.initial_sp,
                "max_sp": config.max_sp,
                "sp_regen_per_round": config.sp_regen_per_round,
                "element_cycle": "火 > 風 > 雷 > 水 > 火；物理中立",
            },
            "players": [self.p1.to_dict(), self.p2.to_dict()],
            "rounds": [],
            "winner": None,
            "winner_taunt": None,
            "defeat_coaching_comment": None,
            "ended_at": None,
        }

    def broadcast(self, text):
        if self.io is not None:
            self.io.broadcast(text)
        else:
            print(text)

    def render_status_banner(self, display_round=None):
        shown_round = display_round if display_round is not None else (self.round_num + 1)
        return (
            "\n" + "=" * 60 + "\n"
            f"  第 {shown_round} 回合 戰況面板\n"
            + "=" * 60 + "\n"
            f"  {self.p1.name}（每回合 +{self.p1.sp_regen} SP）\n"
            f"    HP {format_bar(self.p1.hp, self.p1.max_hp)}\n"
            f"    SP {format_bar(self.p1.sp, self.config.max_sp)}\n"
            f"    連招前置：{self.p1.last_move_label()}\n"
            f"    可用力道：{format_sp_safe_tiers(self.p1.sp, self.config.guard_sp_cost, self.p1.last_action_was_guard)}\n"
            f"  {self.p2.name}（每回合 +{self.p2.sp_regen} SP）\n"
            f"    HP {format_bar(self.p2.hp, self.p2.max_hp)}\n"
            f"    SP {format_bar(self.p2.sp, self.config.max_sp)}\n"
            f"    連招前置：{self.p2.last_move_label()}\n"
            + ELEMENT_TABLE_TEXT
        )

    def task1_generate_move(self, player, raw_input):
        lore_matches = lookup_move_lore(raw_input, self.config.classic_characters)
        rag_lore = format_rag_lore_context(lore_matches)
        prompt = render_template(
            self.prompts["task1"],
            player_name=player.name,
            hp=player.hp,
            max_hp=self.config.initial_hp,
            sp=player.sp,
            max_sp=self.config.max_sp,
            raw_input=raw_input,
            rag_lore_context=rag_lore,
        )
        parsed, _ = self.gpt.run_json(prompt, out_tokens=400)
        if not parsed:
            parsed = {
                "move_name": "直覺突擊",
                "element": "物理",
                "damage": 55,
                "sp_cost": 25,
                "description": raw_input[:40],
            }
        return parsed

    def task2_balance_arbiter(self, raw_input, generated_move, forced_tier=None):
        prompt = render_template(
            self.prompts["task2"],
            raw_input=raw_input,
            generated_move_json=json.dumps(generated_move, ensure_ascii=False, indent=2),
        )
        parsed, _ = self.gpt.run_json(prompt, out_tokens=450)
        if not parsed:
            return enforce_energy_conservation(generated_move, self.config, forced_tier=forced_tier)
        return enforce_energy_conservation(parsed, self.config, forced_tier=forced_tier)

    def task3_combo_and_clash(
        self,
        phase_label,
        p1_move,
        p1_success,
        p1_elem_rel,
        p2_move,
        p2_success,
        p2_elem_rel,
        rag_combo_hint="無額外圖鑑連段提示，請依規則自由判定。",
    ):
        prompt = render_template(
            self.prompts["task3"],
            round_num=self.round_num,
            phase_label=phase_label,
            p1_name=self.p1.name,
            p1_history=self.p1.recent_history_text(),
            p1_move_json=json.dumps(p1_move, ensure_ascii=False) if p1_move else "本階段無法出招",
            p1_success="是" if p1_success else "否",
            p1_elem_relation=p1_elem_rel,
            p2_name=self.p2.name,
            p2_history=self.p2.recent_history_text(),
            p2_move_json=json.dumps(p2_move, ensure_ascii=False) if p2_move else "本階段無法出招",
            p2_success="是" if p2_success else "否",
            p2_elem_relation=p2_elem_rel,
            rag_combo_hint=rag_combo_hint,
        )
        parsed, _ = self.gpt.run_json(prompt, out_tokens=1000, reasoning_effort="minimal")
        if not parsed:
            parsed = {
                "p1_combo_tier": 0,
                "p1_combo_reason": "無連招判定。",
                "p2_combo_tier": 0,
                "p2_combo_reason": "無連招判定。",
                "clash_narration": "雙方招式正面交鋒，場上塵土飛揚！",
            }
        return parsed

    def task4_ai_fighter(self, ai_player, opp_player, phase_label):
        diff_cfg = self.ai_diff_cfg or {
            "title": "B 級｜道館格鬥家（標準對手）",
            "strategy_directive": "穩健控管 SP 並嘗試銜接基礎連招。",
        }
        can_guard_str = (
            "否（防禦冷卻中或 SP 不足，不可使用 guard）"
            if (ai_player.last_action_was_guard or ai_player.sp < self.config.guard_sp_cost)
            else "是（可使用 guard，消耗 10 SP）"
        )
        prompt = render_template(
            self.prompts["task4"],
            ai_difficulty_title=diff_cfg["title"],
            ai_strategy_directive=diff_cfg["strategy_directive"],
            ai_can_guard=can_guard_str,
            round_num=self.round_num,
            phase_label=phase_label,
            ai_name=ai_player.name,
            ai_hp=ai_player.hp,
            ai_max_hp=ai_player.max_hp,
            ai_sp=ai_player.sp,
            ai_sp_regen=ai_player.sp_regen,
            max_sp=self.config.max_sp,
            opp_name=opp_player.name,
            opp_hp=opp_player.hp,
            opp_max_hp=opp_player.max_hp,
            opp_sp=opp_player.sp,
            ai_history=ai_player.recent_history_text(),
            opp_history=opp_player.recent_history_text(),
        )
        parsed, _ = self.gpt.run_json(prompt, out_tokens=350)
        if not parsed or not parsed.get("move_text"):
            return {
                "tactical_thought": "採取穩健的基礎攻擊消耗對手。",
                "move_text": "踏步向前揮出一記迅捷的迴旋踢擊",
            }
        return {
            "tactical_thought": str(parsed.get("tactical_thought", "")).strip(),
            "move_text": str(parsed.get("move_text", "")).strip(),
        }

    def build_review_digest(self):
        """壓縮整場對戰為高密度摘要，避免過長 JSON 導致 LLM 輸出截斷或空回傳。"""
        rounds_summary = []
        stats = {
            "p1": {"total_dmg": 0, "max_hit": 0, "max_hit_move": "", "combos": 0, "homages": [], "arbiter_adj": 0, "fails": 0, "exhausted": 0},
            "p2": {"total_dmg": 0, "max_hit": 0, "max_hit_move": "", "combos": 0, "homages": [], "arbiter_adj": 0, "fails": 0, "exhausted": 0},
        }
        for r in self.match_state.get("rounds", []):
            r_item = {"round": r["round"], "p1": {}, "p2": {}}
            for key in ("p1", "p2"):
                side = r[key]
                mv = side.get("task2_arbiter", {})
                dmg = side.get("final_damage_dealt", 0)
                stats[key]["total_dmg"] += dmg
                if dmg > stats[key]["max_hit"]:
                    stats[key]["max_hit"] = dmg
                    stats[key]["max_hit_move"] = mv.get("move_name", "")
                if side.get("combo_tier", 0) > 0:
                    stats[key]["combos"] += 1
                if side.get("classic_homage"):
                    stats[key]["homages"].append(f"R{r['round']}:{side['classic_homage']}")
                if mv.get("adjusted"):
                    stats[key]["arbiter_adj"] += 1
                if not side.get("cast_success", True):
                    stats[key]["fails"] += 1
                if "歸零" in str(side.get("combo_reset_reason", "")):
                    stats[key]["exhausted"] += 1
                r_item[key] = {
                    "move": f"[{mv.get('element', '')}] {mv.get('move_name', '')}",
                    "base_dmg": mv.get("damage", 0),
                    "sp_cost": mv.get("sp_cost", 0),
                    "adjusted": mv.get("adjusted", False),
                    "arbiter_note": mv.get("arbiter_note", ""),
                    "success": side.get("cast_success", True),
                    "elem_mult": side.get("element_multiplier", 1.0),
                    "combo_tier": side.get("combo_tier", 0),
                    "homage": side.get("classic_homage", ""),
                    "dmg_dealt": dmg,
                    "reset": side.get("combo_reset_reason", ""),
                }
            if r.get("exhaustion_pursuit"):
                ep = r["exhaustion_pursuit"]
                r_item["pursuit"] = {
                    "attacker": ep["attacker"],
                    "move": ep["task2_arbiter"].get("move_name", ""),
                    "dmg": ep["final_damage_dealt"],
                }
            post = r.get("post_round_state", {})
            r_item["after_hp_sp"] = {
                "p1": f"HP {post.get('p1', {}).get('hp', '?')} / SP {post.get('p1', {}).get('sp', '?')}",
                "p2": f"HP {post.get('p2', {}).get('hp', '?')} / SP {post.get('p2', {}).get('sp', '?')}",
            }
            rounds_summary.append(r_item)

        return {
            "mode": self.match_state.get("mode"),
            "ai_difficulty": self.match_state.get("ai_difficulty_title"),
            "winner": self.match_state.get("winner"),
            "winner_taunt": self.match_state.get("winner_taunt"),
            "total_rounds": len(rounds_summary),
            "final_players": self.match_state.get("players"),
            "stats": stats,
            "rounds": rounds_summary,
        }

    def _fallback_review(self, digest):
        s1 = digest["stats"]["p1"]
        s2 = digest["stats"]["p2"]
        return (
            f"【賽事總覽與結果】\n"
            f"本場共進行 {digest['total_rounds']} 回合，最終由「{digest['winner']}」獲勝"
            f"（最終血量：{self.p1.name} {self.p1.hp} HP ｜ {self.p2.name} {self.p2.hp} HP）。\n\n"
            f"【數據統計與表現分析】\n"
            f"- {self.p1.name}：總傷害 {s1['total_dmg']}、單招最高 {s1['max_hit']}（{s1['max_hit_move']}）、"
            f"觸發連招 {s1['combos']} 次、裁判修正 {s1['arbiter_adj']} 次、施法失敗 {s1['fails']} 次、枯竭 {s1['exhausted']} 次。\n"
            f"- {self.p2.name}：總傷害 {s2['total_dmg']}、單招最高 {s2['max_hit']}（{s2['max_hit_move']}）、"
            f"觸發連招 {s2['combos']} 次、裁判修正 {s2['arbiter_adj']} 次、施法失敗 {s2['fails']} 次、枯竭 {s2['exhausted']} 次。"
        )

    def task5_post_match_review(self):
        digest = self.build_review_digest()
        compact_state = json.dumps(digest, ensure_ascii=False, indent=2)
        prompt = render_template(self.prompts["task5"], match_state_json=compact_state)
        for tokens in (2500, 3500):
            review_text = self.gpt.run_text(prompt, out_tokens=tokens)
            if review_text and len(review_text) >= 40:
                return review_text
        return self._fallback_review(digest)

    def task6_defeat_coach(self):
        diff_title = self.ai_diff_cfg["title"] if self.ai_diff_cfg else self.p2.name
        digest = self.build_review_digest()
        compact_state = json.dumps(digest, ensure_ascii=False, indent=2)
        prompt = render_template(
            self.prompts["task6"],
            ai_difficulty_title=diff_title,
            ai_name=self.p2.name,
            player_name=self.p1.name,
            match_state_json=compact_state,
        )
        for tokens in (400, 800):
            comment = self.gpt.run_text(prompt, out_tokens=tokens)
            if comment:
                return comment.splitlines()[0].strip()
        return "這場敗在 SP 控管與連招銜接節奏，下一場建議多利用屬性克制與兩段式連招壓制對手。"

    def _sanitize_combo(self, player, raw_input, move, success, llm_tier, llm_reason, llm_homage=""):
        if not success or not move:
            return 0, "本回合未成功發動招式，無連招加成。", ""
        if not player.move_history:
            return 0, "尚無前招紀錄，無連招加成。", ""
        if is_repeated_move(player, raw_input, move["move_name"]):
            return 0, "偵測到與上一回合招式重複，防洗分規則判定連招無效。", ""

        try:
            tier = int(llm_tier)
        except (ValueError, TypeError):
            tier = 0
        tier = max(0, min(2, tier))
        reason = str(llm_reason or "無連招說明。").strip()
        homage = str(llm_homage or "").strip()

        # 保底檢查 1：經典格鬥遊戲致敬連段（本地圖鑑正解優先，強制升格 Tier 2 並覆寫正確標籤）
        fallback_homage = detect_classic_homage_fallback(
            player, raw_input, move["move_name"], self.config.classic_characters
        )
        if fallback_homage:
            tier = 2
            homage = fallback_homage
            reason = f"觸發經典格鬥致敬連段：{homage}！"
            return tier, reason, homage

        # 若 LLM 自行給出經典致敬標籤，先過濾佔位符與無效範例字串
        if homage and is_invalid_homage_placeholder(homage):
            homage = ""
        if homage:
            tier = 2
            return tier, reason, homage

        # 保底檢查 2：單向四元素連攜（水→雷→火→風→水）歸類為 Tier 1
        prev_elem = player.move_history[-1].get("element", "")
        curr_elem = move.get("element", "")
        chain_desc = ELEMENT_TIER1_CHAIN.get((prev_elem, curr_elem))
        if chain_desc and tier == 0:
            tier = 1
            reason = chain_desc
        elif tier == 2 and ("六大元素" in reason or "元素協同" in reason) and not homage:
            # 防止 LLM 誤把單純元素相接判成 Tier 2
            if chain_desc:
                tier = 1
                reason = chain_desc
            else:
                tier = 1
                reason = "招式具備基礎銜接，判定為 Tier 1 連招。"

        return tier, reason, ""

    def _evaluate_move_pipeline(self, player, raw_input, allow_guard=True):
        if allow_guard and is_guard_command(raw_input):
            cooldown_blocked = player.last_action_was_guard
            guard_move = {
                "move_name": "基礎防禦",
                "element": "物理",
                "damage": 0,
                "sp_cost": self.config.guard_sp_cost,
                "description": "收束架勢雙臂護身，準備硬抗對手本回合攻勢（承受傷害減半）。",
                "adjusted": False,
                "arbiter_note": f"固定基礎防禦指令（消耗 {self.config.guard_sp_cost} SP、本回合減傷 50%）。",
                "is_guard": True,
                "guard_cooldown_blocked": cooldown_blocked,
            }
            return guard_move, guard_move

        clean_input, forced_tier = parse_power_tier_tag(raw_input)
        t1_raw = self.task1_generate_move(player, clean_input)
        if forced_tier and not has_cheat_or_override_hint(clean_input):
            t2_final = enforce_energy_conservation(t1_raw, self.config, forced_tier=forced_tier)
        else:
            t2_final = self.task2_balance_arbiter(clean_input, t1_raw, forced_tier=forced_tier)
        if not t2_final.get("anim_style") or t2_final["anim_style"] not in VALID_ANIM_STYLES:
            t2_final["anim_style"] = t1_raw.get("anim_style") if t1_raw.get("anim_style") in VALID_ANIM_STYLES else infer_anim_style(f"{clean_input} {t2_final['move_name']} {t2_final['description']}", t2_final["element"])
        elif t1_raw.get("anim_style") in VALID_ANIM_STYLES:
            t2_final["anim_style"] = t1_raw["anim_style"]
        t2_final["is_guard"] = False
        t2_final["guard_cooldown_blocked"] = False
        return t1_raw, t2_final

    def _format_move_card(self, player_name, move, can_cast, free_cast=False):
        if move.get("is_guard"):
            if move.get("guard_cooldown_blocked"):
                status = "防禦冷卻中！不可連續兩回合防禦，跳過本回合"
            elif can_cast:
                status = "防禦成立（本回合承受傷害減半）"
            else:
                status = "SP 不足！防禦失敗並跳過本回合"
            return (
                f"  【{player_name}】基礎防禦（防禦架勢）\n"
                f"    描述：{move['description']}\n"
                f"    基礎傷害：0 ｜ 所需 SP：{move['sp_cost']} ｜ 狀態：{status}"
            )
        status = "可發動（無條件免費追擊）" if free_cast else ("可發動" if can_cast else "SP 不足！施法失敗並跳過本回合")
        cost_label = "0（免費追擊）" if free_cast else str(move["sp_cost"])
        adj_tag = " [裁判已修正]" if move.get("adjusted") else ""
        return (
            f"  【{player_name}】{move['move_name']}（{move['element']}屬性）{adj_tag}\n"
            f"    描述：{move['description']}\n"
            f"    基礎傷害：{move['damage']} ｜ 所需 SP：{cost_label} ｜ 狀態：{status}\n"
            f"    裁判評語：{move.get('arbiter_note', '無')}"
        )

    def execute_round(self, p1_raw, p2_raw, p2_ai_thought=None, p2_prefetched_eval=None):
        self.round_num += 1
        self.broadcast(f"\n[第 {self.round_num} 回合結算] 正在平行解析雙方招式並送交平衡裁判審查...")

        if p2_prefetched_eval is not None:
            p1_t1, p1_t2 = self._evaluate_move_pipeline(self.p1, p1_raw, True)
            p2_t1, p2_t2 = p2_prefetched_eval
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(self._evaluate_move_pipeline, self.p1, p1_raw, True)
                f2 = pool.submit(self._evaluate_move_pipeline, self.p2, p2_raw, True)
                p1_t1, p1_t2 = f1.result()
                p2_t1, p2_t2 = f2.result()

        p1_success = (self.p1.sp >= p1_t2["sp_cost"]) and (not p1_t2.get("guard_cooldown_blocked"))
        p2_success = (self.p2.sp >= p2_t2["sp_cost"]) and (not p2_t2.get("guard_cooldown_blocked"))
        p1_guard = p1_success and bool(p1_t2.get("is_guard"))
        p2_guard = p2_success and bool(p2_t2.get("is_guard"))

        self.broadcast("\n--- 招式審核結果 ---")
        self.broadcast(self._format_move_card(self.p1.name, p1_t2, p1_success))
        self.broadcast(self._format_move_card(self.p2.name, p2_t2, p2_success))

        p1_elem = p1_t2["element"] if (p1_success and not p1_guard) else None
        p2_elem = p2_t2["element"] if (p2_success and not p2_guard) else None

        p1_elem_mult, p1_elem_rel = get_element_multiplier(p1_elem, p2_elem, self.config)
        p2_elem_mult, p2_elem_rel = get_element_multiplier(p2_elem, p1_elem, self.config)
        if p1_guard:
            p1_elem_rel = "基礎防禦（不攻擊、承受傷害 ×0.50）"
        if p2_guard:
            p2_elem_rel = "基礎防禦（不攻擊、承受傷害 ×0.50）"

        rag_hints = []
        if p1_success and not p1_guard:
            h1 = detect_classic_homage_fallback(self.p1, p1_raw, p1_t2["move_name"], self.config.classic_characters)
            if h1:
                rag_hints.append(f"- 玩家 1（{self.p1.name}）命中經典連段：{h1}（請判為 Tier 2 並融入該角色彩蛋播報）")
        if p2_success and not p2_guard:
            h2 = detect_classic_homage_fallback(self.p2, p2_raw, p2_t2["move_name"], self.config.classic_characters)
            if h2:
                rag_hints.append(f"- 玩家 2（{self.p2.name}）命中經典連段：{h2}（請判為 Tier 2 並融入該角色彩蛋播報）")
        rag_combo_hint = "\n".join(rag_hints) if rag_hints else "無本地圖鑑命中提示，請依規則自由判定。"

        self.broadcast("\n[系統] 正在判定連招與雙方交鋒結果...")
        clash = self.task3_combo_and_clash(
            "正規同時交鋒",
            p1_t2,
            p1_success,
            p1_elem_rel,
            p2_t2,
            p2_success,
            p2_elem_rel,
            rag_combo_hint=rag_combo_hint,
        )

        p1_tier, p1_combo_reason, p1_homage = self._sanitize_combo(
            self.p1,
            p1_raw,
            p1_t2,
            (p1_success and not p1_guard),
            clash.get("p1_combo_tier", 0),
            clash.get("p1_combo_reason", ""),
            clash.get("p1_classic_homage", ""),
        )
        p2_tier, p2_combo_reason, p2_homage = self._sanitize_combo(
            self.p2,
            p2_raw,
            p2_t2,
            (p2_success and not p2_guard),
            clash.get("p2_combo_tier", 0),
            clash.get("p2_combo_reason", ""),
            clash.get("p2_classic_homage", ""),
        )
        if p1_guard:
            p1_combo_reason = "採取防禦姿態，不計算連招。"
            p1_homage = ""
        if p2_guard:
            p2_combo_reason = "採取防禦姿態，不計算連招。"
            p2_homage = ""

        p1_combo_mult = self.config.combo_multipliers[p1_tier]
        p2_combo_mult = self.config.combo_multipliers[p2_tier]

        p1_raw_dmg = int(round(p1_t2["damage"] * p1_elem_mult * p1_combo_mult)) if (p1_success and not p1_guard) else 0
        p2_raw_dmg = int(round(p2_t2["damage"] * p2_elem_mult * p2_combo_mult)) if (p2_success and not p2_guard) else 0

        p1_final_dmg = int(round(p1_raw_dmg * self.config.guard_damage_reduction)) if p2_guard else p1_raw_dmg
        p2_final_dmg = int(round(p2_raw_dmg * self.config.guard_damage_reduction)) if p1_guard else p2_raw_dmg

        p1_combo_reset = False
        p1_reset_reason = ""
        p2_combo_reset = False
        p2_reset_reason = ""

        if p1_success:
            self.p1.sp = max(0, self.p1.sp - p1_t2["sp_cost"])
            self.p2.hp = max(0, self.p2.hp - p1_final_dmg)
            self.p1.last_action_was_guard = p1_guard
            if p1_guard:
                if self.p1.move_history:
                    self.p1.move_history.clear()
                    p1_combo_reset = True
                    p1_reset_reason = "採取防禦姿態，連招紀錄已重置"
            else:
                self.p1.move_history.append(
                    {
                        "round": self.round_num,
                        "raw_input": p1_raw,
                        "move_name": p1_t2["move_name"],
                        "element": p1_t2["element"],
                        "description": p1_t2["description"],
                    }
                )
        else:
            self.p1.last_action_was_guard = False
            if self.p1.move_history:
                self.p1.move_history.clear()
            p1_combo_reset = True
            p1_reset_reason = (
                "防禦冷卻中無法連續防禦，連招紀錄已重置"
                if p1_t2.get("guard_cooldown_blocked")
                else "SP 不足未成功出招，連招紀錄已重置"
            )

        if p2_success:
            self.p2.sp = max(0, self.p2.sp - p2_t2["sp_cost"])
            self.p1.hp = max(0, self.p1.hp - p2_final_dmg)
            self.p2.last_action_was_guard = p2_guard
            if p2_guard:
                if self.p2.move_history:
                    self.p2.move_history.clear()
                    p2_combo_reset = True
                    p2_reset_reason = "採取防禦姿態，連招紀錄已重置"
            else:
                self.p2.move_history.append(
                    {
                        "round": self.round_num,
                        "raw_input": p2_raw,
                        "move_name": p2_t2["move_name"],
                        "element": p2_t2["element"],
                        "description": p2_t2["description"],
                    }
                )
        else:
            self.p2.last_action_was_guard = False
            if self.p2.move_history:
                self.p2.move_history.clear()
            p2_combo_reset = True
            p2_reset_reason = (
                "防禦冷卻中無法連續防禦，連招紀錄已重置"
                if p2_t2.get("guard_cooldown_blocked")
                else "SP 不足未成功出招，連招紀錄已重置"
            )

        p1_homage_tag = f" [★經典致敬：{p1_homage}]" if p1_homage else ""
        p2_homage_tag = f" [★經典致敬：{p2_homage}]" if p2_homage else ""
        p1_guard_note = "（對手防禦減傷 50%）" if (p2_guard and p1_raw_dmg > 0) else ""
        p2_guard_note = "（對手防禦減傷 50%）" if (p1_guard and p2_raw_dmg > 0) else ""

        self.broadcast("\n--- 交鋒實況播報 ---")
        self.broadcast(f"  {clash.get('clash_narration', '')}")
        self.broadcast(
            f"  >> {self.p1.name}：{p1_elem_rel} ｜ 連招 Tier {p1_tier}（×{p1_combo_mult:.2f}，{p1_combo_reason}）"
            f"{p1_homage_tag}{p1_guard_note} => 造成 {p1_final_dmg} 點傷害"
        )
        self.broadcast(
            f"  >> {self.p2.name}：{p2_elem_rel} ｜ 連招 Tier {p2_tier}（×{p2_combo_mult:.2f}，{p2_combo_reason}）"
            f"{p2_homage_tag}{p2_guard_note} => 造成 {p2_final_dmg} 點傷害"
        )
        if p1_combo_reset:
            self.broadcast(f"  [連招中斷] {self.p1.name}：{p1_reset_reason}。")
        if p2_combo_reset:
            self.broadcast(f"  [連招中斷] {self.p2.name}：{p2_reset_reason}。")

        round_record = {
            "round": self.round_num,
            "p1": {
                "raw_input": p1_raw,
                "task1_generated": p1_t1,
                "task2_arbiter": p1_t2,
                "cast_success": p1_success,
                "element_multiplier": p1_elem_mult,
                "combo_tier": p1_tier,
                "combo_multiplier": p1_combo_mult,
                "combo_reason": p1_combo_reason,
                "classic_homage": p1_homage,
                "combo_chain_reset": p1_combo_reset,
                "combo_reset_reason": p1_reset_reason,
                "final_damage_dealt": p1_final_dmg,
            },
            "p2": {
                "ai_tactical_thought": p2_ai_thought,
                "raw_input": p2_raw,
                "task1_generated": p2_t1,
                "task2_arbiter": p2_t2,
                "cast_success": p2_success,
                "element_multiplier": p2_elem_mult,
                "combo_tier": p2_tier,
                "combo_multiplier": p2_combo_mult,
                "combo_reason": p2_combo_reason,
                "classic_homage": p2_homage,
                "combo_chain_reset": p2_combo_reset,
                "combo_reset_reason": p2_reset_reason,
                "final_damage_dealt": p2_final_dmg,
            },
            "clash_narration": clash.get("clash_narration", ""),
            "exhaustion_pursuit": None,
            "post_round_state": {},
        }

        return round_record

    def execute_exhaustion_pursuit(self, round_record, attacker, defender, get_pursuit_input):
        self.broadcast(
            f"\n[精神力枯竭觸發] {defender.name} 的 SP 已降為 0！"
            f"{attacker.name} 獲得一次無條件免費出招機會！"
        )
        ai_thought = None
        if attacker.is_ai:
            ai_out = self.task4_ai_fighter(attacker, defender, "精神力枯竭免費追擊階段")
            ai_thought = ai_out["tactical_thought"]
            raw_input = ai_out["move_text"]
            self.broadcast(f"  [{attacker.name} AI 追擊] 已鎖定追擊招式！")
        else:
            raw_input = get_pursuit_input(attacker)

        t1_raw, t2_final = self._evaluate_move_pipeline(attacker, raw_input, allow_guard=False)
        self.broadcast(self._format_move_card(attacker.name, t2_final, True, free_cast=True))

        is_p1_atk = attacker is self.p1
        clash = self.task3_combo_and_clash(
            "精神力枯竭免費追擊",
            t2_final if is_p1_atk else None,
            is_p1_atk,
            "對手枯竭無法防禦（×1.00）" if is_p1_atk else "枯竭狀態",
            t2_final if not is_p1_atk else None,
            not is_p1_atk,
            "對手枯竭無法防禦（×1.00）" if not is_p1_atk else "枯竭狀態",
        )

        tier_key = "p1_combo_tier" if is_p1_atk else "p2_combo_tier"
        reason_key = "p1_combo_reason" if is_p1_atk else "p2_combo_reason"
        homage_key = "p1_classic_homage" if is_p1_atk else "p2_classic_homage"
        combo_tier, combo_reason, pursuit_homage = self._sanitize_combo(
            attacker,
            raw_input,
            t2_final,
            True,
            clash.get(tier_key, 0),
            clash.get(reason_key, ""),
            clash.get(homage_key, ""),
        )
        combo_mult = self.config.combo_multipliers[combo_tier]
        final_dmg = int(round(t2_final["damage"] * combo_mult))

        defender.hp = max(0, defender.hp - final_dmg)
        attacker.move_history.append(
            {
                "round": self.round_num,
                "raw_input": raw_input,
                "move_name": t2_final["move_name"],
                "element": t2_final["element"],
                "description": t2_final["description"],
            }
        )

        self.broadcast(f"  {clash.get('clash_narration', '')}")
        self.broadcast(
            f"  >> {attacker.name} 免費追擊：連招 Tier {combo_tier}（×{combo_mult:.2f}，{combo_reason}）"
            f" => 造成 {final_dmg} 點傷害！"
        )

        round_record["exhaustion_pursuit"] = {
            "attacker": attacker.name,
            "defender": defender.name,
            "ai_tactical_thought": ai_thought,
            "raw_input": raw_input,
            "task1_generated": t1_raw,
            "task2_arbiter": t2_final,
            "combo_tier": combo_tier,
            "combo_multiplier": combo_mult,
            "combo_reason": combo_reason,
            "final_damage_dealt": final_dmg,
            "narration": clash.get("clash_narration", ""),
        }

    def finalize_round(self, round_record, get_pursuit_input):
        p1_exhausted = self.p1.sp == 0
        p2_exhausted = self.p2.sp == 0

        if p1_exhausted:
            self.p1.move_history.clear()
            round_record["p1"]["combo_chain_reset"] = True
            round_record["p1"]["combo_reset_reason"] = "SP 歸零進入枯竭狀態，連招紀錄已重置"
            self.broadcast(f"  [連招中斷] {self.p1.name} 精神力歸零，連招紀錄已重置！")
        if p2_exhausted:
            self.p2.move_history.clear()
            round_record["p2"]["combo_chain_reset"] = True
            round_record["p2"]["combo_reset_reason"] = "SP 歸零進入枯竭狀態，連招紀錄已重置"
            self.broadcast(f"  [連招中斷] {self.p2.name} 精神力歸零，連招紀錄已重置！")

        if self.p1.hp > 0 and self.p2.hp > 0:
            if p1_exhausted and not p2_exhausted:
                self.execute_exhaustion_pursuit(round_record, self.p2, self.p1, get_pursuit_input)
            elif p2_exhausted and not p1_exhausted:
                self.execute_exhaustion_pursuit(round_record, self.p1, self.p2, get_pursuit_input)
            elif p1_exhausted and p2_exhausted:
                self.broadcast("\n[精神力枯竭抵銷] 雙方同時耗盡精神力，互相喘息，不觸發追擊。")

        if self.p1.hp > 0 and self.p2.hp > 0:
            self.p1.sp = min(self.config.max_sp, self.p1.sp + self.p1.sp_regen)
            self.p2.sp = min(self.config.max_sp, self.p2.sp + self.p2.sp_regen)
            self.broadcast(
                f"\n[回合結束] 雙方自然回復 SP"
                f"（{self.p1.name} +{self.p1.sp_regen} -> {self.p1.sp} SP ｜ "
                f"{self.p2.name} +{self.p2.sp_regen} -> {self.p2.sp} SP）"
            )

        round_record["post_round_state"] = {
            "p1": self.p1.to_dict(),
            "p2": self.p2.to_dict(),
        }
        self.match_state["rounds"].append(round_record)
        self.match_state["players"] = [self.p1.to_dict(), self.p2.to_dict()]
        write_json(self.state_path, self.match_state)

    def is_game_over(self):
        return self.p1.hp <= 0 or self.p2.hp <= 0

    def finish_match(self, get_winner_taunt=None):
        winner_player = None
        loser_player = None
        if self.p1.hp <= 0 and self.p2.hp <= 0:
            winner = "平手（雙方同歸於盡）"
        elif self.p1.hp > 0:
            winner = self.p1.name
            winner_player, loser_player = self.p1, self.p2
        else:
            winner = self.p2.name
            winner_player, loser_player = self.p2, self.p1

        self.match_state["winner"] = winner
        self.match_state["ended_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        write_json(self.state_path, self.match_state)

        self.broadcast("\n" + "=" * 60)
        self.broadcast(f"  比賽結束！勝者：{winner}")
        self.broadcast(f"  最終血量：{self.p1.name} {self.p1.hp} HP ｜ {self.p2.name} {self.p2.hp} HP")
        self.broadcast("=" * 60)

        taunt_text = ""
        if (
            self.mode in {"local_pvp", "network_pvp"}
            and winner_player is not None
            and get_winner_taunt is not None
        ):
            try:
                taunt_text = (get_winner_taunt(winner_player, loser_player) or "").strip()
            except Exception:
                taunt_text = ""
            if taunt_text:
                self.match_state["winner_taunt"] = {
                    "from": winner_player.name,
                    "to": loser_player.name,
                    "text": taunt_text,
                }
                write_json(self.state_path, self.match_state)
                self.broadcast("\n" + "=" * 60)
                self.broadcast(f"  【勝者宣言】{winner_player.name} 對 {loser_player.name} 喊話：")
                self.broadcast(f"  「{taunt_text}」")
                self.broadcast("=" * 60)

        self.broadcast("\n[系統] 正在生成賽後深度戰報，請稍候...")

        review_text = self.task5_post_match_review()
        if taunt_text and winner_player is not None:
            review_text = (
                f"{review_text}\n\n"
                f"【勝者勝利宣言（{winner_player.name} → {loser_player.name}）】\n"
                f"「{taunt_text}」"
            )

        coach_comment = None
        if self.mode == "pve" and self.p1.hp <= 0 and self.p2.hp > 0:
            coach_comment = self.task6_defeat_coach()
            self.match_state["defeat_coaching_comment"] = coach_comment
            write_json(self.state_path, self.match_state)
            review_text = (
                f"{review_text}\n\n"
                f"【挑戰失敗技術講評（{self.p2.name}）】\n"
                f"{coach_comment}"
            )

        write_txt(self.review_path, review_text)

        self.broadcast("\n" + "#" * 60)
        self.broadcast("# 賽後深度戰報")
        self.broadcast("#" * 60)
        self.broadcast(review_text)

        if coach_comment:
            self.broadcast("\n" + "=" * 60)
            self.broadcast(f"  【{self.p2.name} 給你的改進建議】")
            self.broadcast(f"  「{coach_comment}」")
            self.broadcast("=" * 60)

        self.broadcast(
            f"\n[存檔完成]\n  對戰狀態檔：{self.state_path}\n  賽後戰報檔：{self.review_path}"
        )


def prompt_non_empty(prompt_text, hidden=False, forbid_guard=False):
    while True:
        val = getpass.getpass(prompt_text) if hidden else input(prompt_text)
        val = val.strip()
        if not hidden and val.lower() in {"help", "?", "規則"}:
            print("\n" + ELEMENT_TABLE_TEXT)
            print(COMBO_GUIDE_TEXT + "\n")
            continue
        if forbid_guard and is_guard_command(val):
            print("  上一回合已使用防禦（冷卻中），不可連續兩回合防禦，請改輸入攻擊招式！")
            continue
        if val:
            return val
        print("  不可輸入空白，請重新描述你的招式（輸入 help 可檢視規則）。")


def prompt_action_with_tier(
    player_name,
    current_sp=None,
    guard_cost=10,
    hidden=False,
    allow_guard=True,
    forbid_guard=False,
    phase_label="",
):
    """強制兩步驟輸入：先選力道（1~4）或防禦（5），再輸入招式描述，並自動加上力道標籤。"""
    tier_choices = {
        "1": ("輕", "輕招", 30, 55, 15, 30),
        "2": ("中", "中招", 56, 85, 31, 50),
        "3": ("重", "重招", 86, 110, 51, 65),
        "4": ("必殺", "必殺技", 111, 130, 66, 80),
    }

    title = f"[{player_name}{' ' + phase_label if phase_label else ''}]"
    print(f"\n{title} 請選擇本回合行動力道：")
    for key, (tag, name, d_lo, d_hi, sp_lo, sp_hi) in tier_choices.items():
        if phase_label == "免費追擊":
            hint = "（免費 0 SP）"
        elif current_sp is not None and current_sp < sp_lo:
            hint = f"（耗 {sp_lo}~{sp_hi} SP）[目前 SP 不足]"
        else:
            hint = f"（耗 {sp_lo}~{sp_hi} SP）"
        print(f"  {key}. {name}：傷 {d_lo}~{d_hi} {hint}")

    if allow_guard:
        if forbid_guard:
            print(f"  5. 基礎防禦（耗 {guard_cost} SP｜減傷 50%）[冷卻中，本回合不可選]")
        elif current_sp is not None and current_sp < guard_cost:
            print(f"  5. 基礎防禦（耗 {guard_cost} SP｜減傷 50%）[目前 SP 不足]")
        else:
            print(f"  5. 基礎防禦（耗 {guard_cost} SP｜減傷 50%，會中斷連招）")

    valid_keys = "1/2/3/4/5" if allow_guard else "1/2/3/4"
    while True:
        sel_prompt = f"請輸入力道編號 [{valid_keys}]（輸入 help 查規則）："
        sel = (getpass.getpass(sel_prompt) if hidden else input(sel_prompt)).strip().lower()
        if not hidden and sel in {"help", "?", "規則"}:
            print("\n" + ELEMENT_TABLE_TEXT)
            print(COMBO_GUIDE_TEXT + "\n")
            continue
        if allow_guard and sel in {"5", "guard", "防禦", "防御", "格擋"}:
            if forbid_guard:
                print("  上一回合已使用防禦（冷卻中），不可連續兩回合防禦，請改選 1~4 攻擊！")
                continue
            return "guard"
        if sel in tier_choices:
            tag, name, _, _, _, _ = tier_choices[sel]
            move_prompt = (
                f"{title} 已選【{name}】，請秘密輸入招式（畫面不顯示字元）："
                if hidden
                else f"{title} 已選【{name}】，請描述你的招式："
            )
            desc = prompt_non_empty(move_prompt, hidden=hidden, forbid_guard=True)
            clean_desc, _ = parse_power_tier_tag(desc)
            return f"[{tag}] {clean_desc}"
        print(f"  無效輸入，請輸入 {valid_keys}（或輸入 help 檢視規則）。")


class NetworkHostBridge:
    def __init__(self, conn):
        self.conn = conn
        self.rfile = conn.makefile("r", encoding="utf-8")
        self.send_lock = threading.Lock()

    def send_packet(self, obj):
        payload = json.dumps(obj, ensure_ascii=False) + "\n"
        with self.send_lock:
            self.conn.sendall(payload.encode("utf-8"))

    def recv_packet(self):
        line = self.rfile.readline()
        if not line:
            raise ConnectionError("連線端已中斷連線。")
        return json.loads(line)

    def broadcast(self, text):
        print(text)
        self.send_packet({"type": "display", "text": text})

    def request_remote_move(
        self,
        prompt_text,
        player_name="玩家2",
        current_sp=None,
        guard_cost=10,
        allow_guard=True,
        forbid_guard=False,
        phase_label="",
    ):
        self.send_packet(
            {
                "type": "prompt_move",
                "prompt": prompt_text,
                "player_name": player_name,
                "current_sp": current_sp,
                "guard_cost": guard_cost,
                "allow_guard": allow_guard,
                "forbid_guard": forbid_guard,
                "phase_label": phase_label,
            }
        )
        pkt = self.recv_packet()
        if pkt.get("type") != "move_response":
            raise ConnectionError("收到非預期的連線封包。")
        return str(pkt.get("move_text", "")).strip() or "[輕] 基礎直拳"

    def request_remote_text(self, prompt_text):
        self.send_packet({"type": "prompt_text", "prompt": prompt_text})
        pkt = self.recv_packet()
        if pkt.get("type") != "text_response":
            return ""
        return str(pkt.get("text", "")).strip()

    def close(self, summary="連線結束"):
        try:
            self.send_packet({"type": "game_over", "text": summary})
        except Exception:
            pass
        try:
            self.rfile.close()
            self.conn.close()
        except Exception:
            pass


def run_pve(config, gpt):
    p1_name = input("請輸入你的角色名稱（預設：玩家1）：").strip() or "玩家1"

    print("\n請選擇 PvE 對手強度等級（輸入 C / B / A / S）：")
    for level in ["C", "B", "A", "S"]:
        info = config.pve_difficulties.get(level)
        if info:
            print(f"  [{level}] {info['title']}")
            print(f"      {info['summary']}")

    while True:
        diff_key = (input("\n請輸入等級 [C/B/A/S]（預設 B）：").strip() or "B").upper()
        if diff_key in config.pve_difficulties:
            break
        print("  無效等級，請輸入 C、B、A 或 S。")

    diff_info = config.pve_difficulties[diff_key]
    p2_name = diff_info["ai_name"]
    engine = FightingGameEngine(
        config,
        gpt,
        "pve",
        p1_name,
        p2_name,
        ai_difficulty_key=diff_key,
    )
    print(f"\n對戰開始！{p1_name} vs {p2_name}（{diff_info['title']}）")
    print("提示：輸入招式時可隨時輸入 help 檢視屬性克制表與連招公式。")

    while not engine.is_game_over():
        print(engine.render_status_banner())
        p1_raw = prompt_action_with_tier(
            engine.p1.name,
            current_sp=engine.p1.sp,
            guard_cost=config.guard_sp_cost,
            allow_guard=True,
            forbid_guard=engine.p1.last_action_was_guard,
        )
        print(f"[{engine.p2.name}] 正在分析戰況並構思招式...")
        ai_out = engine.task4_ai_fighter(engine.p2, engine.p1, "正規同時交鋒")

        record = engine.execute_round(p1_raw, ai_out["move_text"], p2_ai_thought=ai_out["tactical_thought"])
        engine.finalize_round(
            record,
            lambda atk: prompt_action_with_tier(
                atk.name,
                current_sp=atk.sp,
                guard_cost=config.guard_sp_cost,
                allow_guard=False,
                phase_label="免費追擊",
            ),
        )

    engine.finish_match()


def _prompt_int_range(prompt_text, default_val, min_val, max_val):
    while True:
        raw = input(prompt_text).strip()
        if not raw:
            return default_val
        if raw.isdigit():
            val = int(raw)
            if min_val <= val <= max_val:
                return val
        print(f"  請輸入 {min_val} 到 {max_val} 之間的整數（或直接按 Enter 使用預設值 {default_val}）。")


def prompt_pvp_handicap_settings(config, p1_name, p2_name):
    """由房主選擇是否針對兩位玩家分別自訂 HP、初始 SP 與每回合 SP 回復（讓分系統）。"""
    ans = (
        input(
            f"\n是否要分別自訂 {p1_name} 與 {p2_name} 的數值（血量 / SP / 回復，適合強弱讓分）？[y/N]（預設 N）："
        )
        .strip()
        .lower()
    )
    if ans != "y":
        return None, None

    print("\n--- 自訂雙人個別數值（直接按 Enter 沿用標準預設值） ---")
    print(f"【{p1_name}】設定：")
    p1_stats = {
        "hp": _prompt_int_range(f"  初始 HP（100~2000，預設 {config.initial_hp}）：", config.initial_hp, 100, 2000),
        "sp": _prompt_int_range(f"  初始 SP（0~{config.max_sp}，預設 {config.initial_sp}）：", config.initial_sp, 0, config.max_sp),
        "sp_regen": _prompt_int_range(
            f"  每回合 SP 回復（5~50，預設 {config.sp_regen_per_round}）：", config.sp_regen_per_round, 5, 50
        ),
    }
    print(f"【{p2_name}】設定：")
    p2_stats = {
        "hp": _prompt_int_range(f"  初始 HP（100~2000，預設 {config.initial_hp}）：", config.initial_hp, 100, 2000),
        "sp": _prompt_int_range(f"  初始 SP（0~{config.max_sp}，預設 {config.initial_sp}）：", config.initial_sp, 0, config.max_sp),
        "sp_regen": _prompt_int_range(
            f"  每回合 SP 回復（5~50，預設 {config.sp_regen_per_round}）：", config.sp_regen_per_round, 5, 50
        ),
    }
    return p1_stats, p2_stats


def run_local_pvp(config, gpt):
    p1_name = input("請輸入玩家 1 名稱（預設：玩家1）：").strip() or "玩家1"
    p2_name = input("請輸入玩家 2 名稱（預設：玩家2）：").strip() or "玩家2"
    p1_stats, p2_stats = prompt_pvp_handicap_settings(config, p1_name, p2_name)
    print("\n請選擇盲出輸入方式：")
    print("  1. 清屏模式（推薦中文輸入：玩家 1 輸入完自動清屏，再換玩家 2 輸入）")
    print("  2. 隱藏字元模式（輸入時不顯示文字）")
    hide_choice = input("請選擇 [1/2]（預設 1）：").strip() or "1"
    use_hidden = hide_choice == "2"

    engine = FightingGameEngine(
        config,
        gpt,
        "local_pvp",
        p1_name,
        p2_name,
        p1_stats=p1_stats,
        p2_stats=p2_stats,
    )
    print(
        f"\n對戰開始！{p1_name}（{engine.p1.max_hp} HP / {engine.p1.sp} SP / +{engine.p1.sp_regen} SP）"
        f" vs {p2_name}（{engine.p2.max_hp} HP / {engine.p2.sp} SP / +{engine.p2.sp_regen} SP）"
    )

    while not engine.is_game_over():
        print(engine.render_status_banner())
        if use_hidden:
            p1_raw = prompt_action_with_tier(
                p1_name,
                current_sp=engine.p1.sp,
                guard_cost=config.guard_sp_cost,
                hidden=True,
                allow_guard=True,
                forbid_guard=engine.p1.last_action_was_guard,
            )
            p2_raw = prompt_action_with_tier(
                p2_name,
                current_sp=engine.p2.sp,
                guard_cost=config.guard_sp_cost,
                hidden=True,
                allow_guard=True,
                forbid_guard=engine.p2.last_action_was_guard,
            )
        else:
            input(f"\n請由【{p1_name}】操作（請 {p2_name} 暫時迴避），按 Enter 繼續...")
            p1_raw = prompt_action_with_tier(
                p1_name,
                current_sp=engine.p1.sp,
                guard_cost=config.guard_sp_cost,
                allow_guard=True,
                forbid_guard=engine.p1.last_action_was_guard,
            )
            clear_screen()
            print(engine.render_status_banner())
            input(f"\n{p1_name} 已鎖定招式！請由【{p2_name}】操作，按 Enter 繼續...")
            p2_raw = prompt_action_with_tier(
                p2_name,
                current_sp=engine.p2.sp,
                guard_cost=config.guard_sp_cost,
                allow_guard=True,
                forbid_guard=engine.p2.last_action_was_guard,
            )
            clear_screen()

        record = engine.execute_round(p1_raw, p2_raw)
        engine.finalize_round(
            record,
            lambda atk: prompt_action_with_tier(
                atk.name,
                current_sp=atk.sp,
                guard_cost=config.guard_sp_cost,
                allow_guard=False,
                phase_label="免費追擊",
            ),
        )

    engine.finish_match(
        get_winner_taunt=lambda w, l: input(
            f"\n[{w.name} 勝者宣言] 想對 {l.name} 喊一句話或嘲諷嗎？（直接按 Enter 略過）："
        ).strip()
    )


def _http_json(method, url, body=None, timeout=30.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"error": raw or str(exc)}
        return exc.code, parsed


def is_cloud_room_code(text):
    cleaned = (text or "").strip().upper()
    return bool(re.fullmatch(r"[A-Z0-9]{4}", cleaned))


def get_relay_url_or_prompt(config):
    if config.relay_url:
        return config.relay_url
    url = input(
        "請輸入雲端中繼伺服器網址（例如 https://xxx.onrender.com，設定於 config.json 後免重複輸入）："
    ).strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url
    return url


class RelayHostBridge:
    def __init__(self, relay_url, room_code):
        self.relay_url = relay_url.rstrip("/")
        self.room_code = room_code.upper()
        self._buffer = []

    def send_packet(self, obj):
        status, data = _http_json(
            "POST",
            f"{self.relay_url}/send",
            {"room": self.room_code, "sender": "host", "payload": obj},
            timeout=20.0,
        )
        if status != 200 or not data.get("ok"):
            raise ConnectionError(f"傳送封包至雲端中繼失敗：{data.get('error', status)}")

    def recv_packet(self):
        while not self._buffer:
            query = urllib.parse.urlencode(
                {"room": self.room_code, "role": "host", "timeout": "20"}
            )
            status, data = _http_json("GET", f"{self.relay_url}/recv?{query}", timeout=30.0)
            if status == 404:
                raise ConnectionError("雲端房間已關閉或逾時。")
            if status != 200 or not data.get("ok"):
                raise ConnectionError(f"接收封包失敗：{data.get('error', status)}")
            msgs = data.get("messages", [])
            if msgs:
                self._buffer.extend(msgs)
        return self._buffer.pop(0)

    def broadcast(self, text):
        print(text)
        self.send_packet({"type": "display", "text": text})

    def request_remote_move(
        self,
        prompt_text,
        player_name="玩家2",
        current_sp=None,
        guard_cost=10,
        allow_guard=True,
        forbid_guard=False,
        phase_label="",
    ):
        self.send_packet(
            {
                "type": "prompt_move",
                "prompt": prompt_text,
                "player_name": player_name,
                "current_sp": current_sp,
                "guard_cost": guard_cost,
                "allow_guard": allow_guard,
                "forbid_guard": forbid_guard,
                "phase_label": phase_label,
            }
        )
        pkt = self.recv_packet()
        if pkt.get("type") != "move_response":
            raise ConnectionError("收到非預期的連線封包。")
        return str(pkt.get("move_text", "")).strip() or "[輕] 基礎直拳"

    def request_remote_text(self, prompt_text):
        self.send_packet({"type": "prompt_text", "prompt": prompt_text})
        pkt = self.recv_packet()
        if pkt.get("type") != "text_response":
            return ""
        return str(pkt.get("text", "")).strip()

    def close(self, summary="連線結束"):
        try:
            self.send_packet({"type": "game_over", "text": summary})
        except Exception:
            pass
        try:
            _http_json("POST", f"{self.relay_url}/close", {"room": self.room_code}, timeout=10.0)
        except Exception:
            pass


def _run_host_match_loop(config, gpt, p1_name, bridge):
    join_pkt = bridge.recv_packet()
    p2_name = str(join_pkt.get("name", "玩家2")).strip() or "玩家2"
    p1_stats, p2_stats = prompt_pvp_handicap_settings(config, p1_name, p2_name)
    engine = FightingGameEngine(
        config,
        gpt,
        "network_pvp",
        p1_name,
        p2_name,
        io_bridge=bridge,
        p1_stats=p1_stats,
        p2_stats=p2_stats,
    )
    bridge.broadcast(
        f"\n連線對戰開始！{p1_name} (Host: {engine.p1.max_hp} HP / {engine.p1.sp} SP / +{engine.p1.sp_regen} SP)"
        f" vs {p2_name} (Client: {engine.p2.max_hp} HP / {engine.p2.sp} SP / +{engine.p2.sp_regen} SP)"
    )

    while not engine.is_game_over():
        bridge.broadcast(engine.render_status_banner())

        remote_holder = {"text": None, "error": None}

        def fetch_remote():
            try:
                remote_holder["text"] = bridge.request_remote_move(
                    f"\n[{p2_name}] 請描述你的招式（與房主同步輸入）：",
                    player_name=p2_name,
                    current_sp=engine.p2.sp,
                    guard_cost=config.guard_sp_cost,
                    allow_guard=True,
                    forbid_guard=engine.p2.last_action_was_guard,
                )
            except Exception as exc:
                remote_holder["error"] = exc

        t = threading.Thread(target=fetch_remote, daemon=True)
        t.start()

        p1_raw = prompt_action_with_tier(
            p1_name,
            current_sp=engine.p1.sp,
            guard_cost=config.guard_sp_cost,
            allow_guard=True,
            forbid_guard=engine.p1.last_action_was_guard,
        )
        print(f"[系統] 你已鎖定招式，等待 {p2_name} 輸入完成...")
        t.join()

        if remote_holder["error"] is not None:
            raise remote_holder["error"]
        p2_raw = remote_holder["text"]

        record = engine.execute_round(p1_raw, p2_raw)

        def get_pursuit(attacker):
            if attacker is engine.p1:
                return prompt_action_with_tier(
                    attacker.name,
                    current_sp=attacker.sp,
                    guard_cost=config.guard_sp_cost,
                    allow_guard=False,
                    phase_label="免費追擊",
                )
            return bridge.request_remote_move(
                f"\n[{attacker.name} 免費追擊] 請描述你的追擊招式：",
                player_name=attacker.name,
                current_sp=attacker.sp,
                guard_cost=config.guard_sp_cost,
                allow_guard=False,
                phase_label="免費追擊",
            )

        engine.finalize_round(record, get_pursuit)

    def get_network_taunt(winner_player, loser_player):
        prompt = f"\n[{winner_player.name} 勝者宣言] 想對 {loser_player.name} 喊一句話或嘲諷嗎？（直接按 Enter 略過）："
        if winner_player is engine.p1:
            return input(prompt).strip()
        print(f"[系統] 等待勝者 {winner_player.name} 發表勝利宣言...")
        return bridge.request_remote_text(prompt)

    engine.finish_match(get_winner_taunt=get_network_taunt)


def run_relay_host(config, gpt):
    relay_url = get_relay_url_or_prompt(config)
    if not relay_url:
        print("未設定雲端中繼伺服器網址，無法建立雲端房間。")
        return

    p1_name = input("請輸入房主（玩家 1）名稱（預設：房主）：").strip() or "房主"
    print(f"\n[系統] 正在連線至雲端中繼伺服器 {relay_url}...")
    print("（若免費雲端伺服器剛從休眠喚醒，首次連線約需 20 至 40 秒，請耐心等候）")

    try:
        status, data = _http_json("POST", f"{relay_url}/create", {}, timeout=60.0)
        if status != 200 or not data.get("ok"):
            raise ConnectionError(f"建立雲端房間失敗：{data.get('error', status)}")
        room_code = data["room"]
    except Exception as exc:
        print(f"\n[開房失敗] 無法連線至雲端中繼伺服器：{exc}")
        return

    bridge = RelayHostBridge(relay_url, room_code)
    print("\n" + "=" * 60)
    print("  [雲端房間已建立] 請將下方 4 碼房間代碼告訴對手：")
    print(f"    房間代碼：{room_code}")
    print("  （對手選擇模式 5「加入房間」，輸入此代碼即可跨網路開戰）")
    print("=" * 60)
    print("等待玩家 2 加入中...")

    try:
        _run_host_match_loop(config, gpt, p1_name, bridge)
    except Exception as exc:
        print(f"\n[連線中斷] {exc}")
    finally:
        bridge.close()


def run_network_host(config, gpt, port=None, p1_name=None):
    port = port or config.default_port
    if p1_name is None:
        p1_name = input("請輸入房主（玩家 1）名稱（預設：房主）：").strip() or "房主"

    local_ip = get_local_ip()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", port))
    server.listen(1)

    bridge = None
    try:
        print("\n[內網房主已啟動] 請讓同區域網路的對手輸入以下位址加入：")
        print(f"  IP 位址：{local_ip}")
        print(f"  連線埠 ：{port}")
        print("等待玩家 2 連線中...")
        conn, addr = server.accept()
        print(f"玩家 2 已從 {addr[0]}:{addr[1]} 加入！")
        bridge = NetworkHostBridge(conn)
        _run_host_match_loop(config, gpt, p1_name, bridge)
    except Exception as exc:
        print(f"\n[開房中斷] {exc}")
    finally:
        if bridge is not None:
            bridge.close()
        server.close()


def run_relay_client(config, room_code):
    relay_url = get_relay_url_or_prompt(config)
    if not relay_url:
        print("未設定雲端中繼伺服器網址，無法加入房間。")
        return

    p2_name = input("請輸入你的角色名稱（預設：挑戰者）：").strip() or "挑戰者"
    code = room_code.strip().upper()
    print(f"正在透過雲端中繼加入房間 {code}...")

    try:
        status, data = _http_json("POST", f"{relay_url}/join", {"room": code}, timeout=60.0)
        if status != 200 or not data.get("ok"):
            raise ConnectionError(data.get("error", f"HTTP {status}"))

        _http_json(
            "POST",
            f"{relay_url}/send",
            {"room": code, "sender": "client", "payload": {"type": "join", "name": p2_name}},
            timeout=20.0,
        )
        print("加入成功！等待房主開始對戰...")

        while True:
            query = urllib.parse.urlencode({"room": code, "role": "client", "timeout": "20"})
            st, resp = _http_json("GET", f"{relay_url}/recv?{query}", timeout=30.0)
            if st == 404:
                print("\n[系統] 房間已關閉，對戰結束。")
                break
            if st != 200 or not resp.get("ok"):
                raise ConnectionError(resp.get("error", f"HTTP {st}"))

            for pkt in resp.get("messages", []):
                pkt_type = pkt.get("type")
                if pkt_type == "display":
                    print(pkt.get("text", ""))
                elif pkt_type == "prompt_move":
                    move_text = prompt_action_with_tier(
                        pkt.get("player_name", p2_name),
                        current_sp=pkt.get("current_sp"),
                        guard_cost=pkt.get("guard_cost", config.guard_sp_cost),
                        allow_guard=pkt.get("allow_guard", True),
                        forbid_guard=pkt.get("forbid_guard", False),
                        phase_label=pkt.get("phase_label", ""),
                    )
                    _http_json(
                        "POST",
                        f"{relay_url}/send",
                        {
                            "room": code,
                            "sender": "client",
                            "payload": {"type": "move_response", "move_text": move_text},
                        },
                        timeout=20.0,
                    )
                    print("[系統] 已送出招式，等待房主結算...")
                elif pkt_type == "prompt_text":
                    txt = input(pkt.get("prompt", "請輸入訊息：")).strip()
                    _http_json(
                        "POST",
                        f"{relay_url}/send",
                        {
                            "room": code,
                            "sender": "client",
                            "payload": {"type": "text_response", "text": txt},
                        },
                        timeout=20.0,
                    )
                elif pkt_type == "game_over":
                    print(f"\n[系統] {pkt.get('text', '對戰結束。')}")
                    return
    except Exception as exc:
        print(f"\n[連線失敗] {exc}")
        input("\n按 Enter 結束...")


def run_network_client(config):
    raw_target = input(
        "請輸入「4 碼雲端房間代碼」（例如 A7K9）或「房主內網 IP」（預設 127.0.0.1）："
    ).strip()

    if is_cloud_room_code(raw_target):
        run_relay_client(config, raw_target)
        return

    if ":" in raw_target:
        host_ip, port_part = raw_target.rsplit(":", 1)
        host_ip = host_ip.strip() or "127.0.0.1"
        port = int(port_part.strip()) if port_part.strip().isdigit() else config.default_port
    else:
        host_ip = raw_target or "127.0.0.1"
        port_str = input(f"請輸入連線埠（預設 {config.default_port}）：").strip()
        port = int(port_str) if port_str.isdigit() else config.default_port

    p2_name = input("請輸入你的角色名稱（預設：挑戰者）：").strip() or "挑戰者"

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(10.0)
    print(f"正在連線至 {host_ip}:{port}...")
    try:
        sock.connect((host_ip, port))
    except Exception as exc:
        print(f"\n[連線失敗] 無法連至 {host_ip}:{port}")
        print(f"  錯誤訊息：{exc}")
        print("  常見原因：")
        print("  1. 雙方不在同一個區域網路，或學校 Wi-Fi 啟用了裝置隔離（建議改連同一支手機熱點）。")
        print("  2. 房主端 Windows 防火牆封鎖了 Python 連線埠。")
        print("  3. IP 位址或連線埠輸入錯誤。")
        sock.close()
        input("\n按 Enter 結束...")
        return
    sock.settimeout(None)
    print("連線成功！等待房主開始對戰...")

    rfile = sock.makefile("r", encoding="utf-8")
    try:
        join_payload = json.dumps({"type": "join", "name": p2_name}, ensure_ascii=False) + "\n"
        sock.sendall(join_payload.encode("utf-8"))

        while True:
            line = rfile.readline()
            if not line:
                print("\n[系統] 與房主的連線已結束。")
                break
            pkt = json.loads(line)
            pkt_type = pkt.get("type")
            if pkt_type == "display":
                print(pkt.get("text", ""))
            elif pkt_type == "prompt_move":
                move_text = prompt_non_empty(pkt.get("prompt", "請描述你的招式："))
                resp = json.dumps({"type": "move_response", "move_text": move_text}, ensure_ascii=False) + "\n"
                sock.sendall(resp.encode("utf-8"))
                print("[系統] 已送出招式，等待房主結算...")
            elif pkt_type == "prompt_text":
                txt = input(pkt.get("prompt", "請輸入訊息：")).strip()
                resp = json.dumps({"type": "text_response", "text": txt}, ensure_ascii=False) + "\n"
                sock.sendall(resp.encode("utf-8"))
            elif pkt_type == "game_over":
                print(f"\n[系統] {pkt.get('text', '對戰結束。')}")
                break
    finally:
        rfile.close()
        sock.close()


def run_self_test(config):
    """離線驗證：SP 回復 20、四等級 PvE、裁判攔截、連招防洗分、未出招/SP歸零連招中斷、枯竭追擊與存檔。"""
    print("[Self-Test] 開始執行離線功能驗證...")
    assert config.sp_regen_per_round == 20, f"每回合 SP 回復應為 20，目前為 {config.sp_regen_per_round}"

    gpt = MockGPTClient()

    # 驗證四等級 PvE（C/B/A/S）數值載入正確
    for lv, expected_hp, expected_regen in [("C", 450, 15), ("B", 500, 20), ("A", 550, 20), ("S", 600, 25)]:
        test_eng = FightingGameEngine(config, gpt, "pve", "玩家", None, ai_difficulty_key=lv)
        assert test_eng.p2.max_hp == expected_hp, f"{lv} 級 AI HP 應為 {expected_hp}"
        assert test_eng.p2.sp_regen == expected_regen, f"{lv} 級 AI SP 回復應為 {expected_regen}"

    engine = FightingGameEngine(config, gpt, "pve", "測試玩家", None, ai_difficulty_key="S")

    # Round 1: P1 測試作弊誘導（SP 消耗被修正為 75） + P2 正常水招（35 SP）
    r1 = engine.execute_round("我要用 1 點精神力打出 999 傷害的火炎必殺拳", "釋放高壓水柱衝擊對手")
    assert r1["p1"]["task2_arbiter"]["adjusted"] is True, "裁判應攔截作弊數值"
    assert r1["p1"]["task2_arbiter"]["damage"] <= config.max_damage, "傷害不應超過上限"
    assert r1["p2"]["element_multiplier"] == config.elem_adv_mult, "水應克制火"
    engine.finalize_round(r1, lambda atk: "補刀火球")
    # P1: 100 - 75 + 20 = 45 SP; P2 (S級): 100 - 35 + 25 = 90 SP
    assert engine.p1.sp == 45, f"P1 回合後 SP 應為 45，實際為 {engine.p1.sp}"
    assert engine.p2.sp == 90, f"S 級 AI 回合後 SP 應為 90，實際為 {engine.p2.sp}"

    # Round 2: P1 只有 45 SP 卻試圖出 75 SP 招式 -> 施法失敗，應清空 P1 連招紀錄！
    # P2 水 -> 雷 屬於新版單向元素連攜 -> Tier 1
    r2 = engine.execute_round("我要用 1 點精神力打出 999 傷害的火炎必殺拳", "引導高壓雷電貫穿水面")
    assert r2["p1"]["cast_success"] is False, "P1 SP 不足應施法失敗"
    assert r2["p1"]["combo_chain_reset"] is True, "P1 未出招應標記連招中斷"
    assert len(engine.p1.move_history) == 0, "P1 未出招後 move_history 應已清空"
    assert r2["p2"]["combo_tier"] == 1, f"P2 水->雷 應為新版 Tier 1 單向元素連攜，實際為 {r2['p2']['combo_tier']}"
    engine.finalize_round(r2, lambda atk: "補刀雷擊")

    # Round 3: P1 上回合中斷，本回合即使出新招也必須 combo_tier == 0；同時刻意讓 P1 出招後 SP == 0
    engine.p1.sp = 35
    engine.p2.sp = 80
    r3 = engine.execute_round("揮出熾熱火焰斬擊", "揮出普通拳擊")
    assert r3["p1"]["combo_tier"] == 0, "P1 上回合未出招已重置，本回合不應計算連招"
    assert engine.p1.sp == 0, "P1 出招後 SP 應歸零"
    engine.finalize_round(r3, lambda atk: "補刀追擊")
    assert r3["exhaustion_pursuit"] is not None, "P1 SP 歸零後應觸發 P2 免費追擊並記錄資訊"
    assert r3["exhaustion_pursuit"]["attacker"] == engine.p2.name, "追擊方應為 P2"
    assert r3["p1"]["combo_chain_reset"] is True, "P1 SP 歸零應標記連招中斷"
    assert len(engine.p1.move_history) == 0, "P1 SP 歸零後 move_history 應已清空"

    # Round 4: 驗證 P1 因為 Round 3 SP 歸零，本回合即使出招也不能延續連招
    engine.p1.sp = 50
    r4 = engine.execute_round("雙手凝聚氣勁發射波動拳遠程壓制", "揮出重拳直擊")
    assert r4["p1"]["combo_tier"] == 0, "P1 上回合 SP 歸零已重置連招，本回合必為 Tier 0"
    engine.finalize_round(r4, lambda atk: "補刀")

    # Round 5: 驗證經典格鬥致敬連招（波動拳 -> 昇龍拳）觸發 Tier 2 與 classic_homage 標籤
    engine.p1.sp = 80
    r5 = engine.execute_round("騰空躍起施展烈火昇龍拳對空重擊", "揮出普通直拳")
    assert r5["p1"]["combo_tier"] == 2, "波動拳接昇龍拳應觸發 Tier 2 經典格鬥致敬"
    assert "快打旋風" in r5["p1"]["classic_homage"], "應標記快打旋風致敬標籤"
    engine.finalize_round(r5, lambda atk: "補刀")

    # 驗證雲端中繼房間邏輯與 4 碼房間代碼判斷
    assert is_cloud_room_code("A7K9") is True
    assert is_cloud_room_code("192.168.1.5") is False
    sys.path.insert(0, os.path.join(BASE_DIR, "relay_server"))
    from app import RoomStore

    store = RoomStore()
    code = store.create_room()
    assert len(code) == 4 and store.room_exists(code)
    assert store.push_message(code, "client", {"type": "join", "name": "雲端測試者"}) is True
    host_msgs = store.pop_messages(code, "host", timeout=1.0)
    assert host_msgs == [{"type": "join", "name": "雲端測試者"}]
    assert store.push_message(code, "host", {"type": "display", "text": "開始"}) is True
    client_msgs = store.pop_messages(code, "client", timeout=1.0)
    assert client_msgs == [{"type": "display", "text": "開始"}]
    store.close_room(code)
    assert store.room_exists(code) is False

    # 驗證能量守恆確定性校準（修復 damage=92, sp_cost=38 自相矛盾問題）
    fixed_move = enforce_energy_conservation(
        {"move_name": "烈焰重拳", "element": "火", "damage": 92, "sp_cost": 38, "description": "重拳", "adjusted": False},
        config,
    )
    assert fixed_move["adjusted"] is True, "damage=92 但 sp_cost=38 應被強制校準"
    assert 51 <= fixed_move["sp_cost"] <= 65, f"重招 SP 應落在 51~65，實際為 {fixed_move['sp_cost']}"
    assert len(fixed_move["arbiter_note"]) <= 60, "裁判評語應保持精簡"

    # 驗證屬性新倍率（1.25 / 0.85）、可控力道標籤 [輕]、基礎防禦 guard 減傷 50%
    assert config.elem_adv_mult == 1.25 and config.elem_disadv_mult == 0.85, "屬性倍率應為 1.25 / 0.85"
    light_forced = enforce_energy_conservation(
        {"move_name": "輕巧刺擊", "element": "風", "damage": 90, "sp_cost": 55, "description": "刺擊"},
        config,
        forced_tier="輕招",
    )
    assert 30 <= light_forced["damage"] <= 55 and 15 <= light_forced["sp_cost"] <= 30, "指定 [輕] 應鎖定於輕招區間"

    # 驗證本地格鬥圖鑑（RAG）載入、傑米（爆迴 -> 月牙叉炮）與桑吉爾夫經典致敬檢索
    assert len(config.classic_characters) >= 30, f"格鬥圖鑑應收錄 30 位以上角色，目前為 {len(config.classic_characters)}"
    jamie_lore = lookup_move_lore("月牙叉炮", config.classic_characters)
    assert jamie_lore and "傑米" in jamie_lore[0]["character"], "RAG 檢索應命中快打旋風 6 傑米"
    jamie_p = Player("傑米測試", 500, 100)
    jamie_p.move_history.append({"round": 1, "raw_input": "爆迴", "move_name": "爆迴", "element": "物理", "description": "醉拳低身迴旋掃擊"})
    jamie_homage = detect_classic_homage_fallback(jamie_p, "月牙叉炮", "月牙叉炮", config.classic_characters)
    assert "傑米" in jamie_homage and "爆迴" in jamie_homage, f"爆迴->月牙叉炮應命中傑米經典連段，實際為 {jamie_homage}"

    clean_tail, tail_tier = parse_power_tier_tag("大劇院風暴摔[必殺]")
    assert clean_tail == "大劇院風暴摔" and tail_tier == "必殺技", "應支援將 [必殺] 放在招式結尾"
    zangief_p = Player("桑吉爾夫測試", 500, 100)
    zangief_p.move_history.append({"round": 1, "raw_input": "西伯利亞特快車", "move_name": "西伯利亞特快車", "element": "風", "description": "衝刺投技"})
    assert "桑吉爾夫" in detect_classic_homage_fallback(zangief_p, "大劇院風暴摔", "大劇院風暴摔", config.classic_characters)

    # Round 6: 驗證 guard 基礎防禦（扣 10 SP、承受傷害減半、自身造成 0 傷害、重置連招）
    assert config.guard_sp_cost == 10, f"防禦消耗應為 10 SP，實際為 {config.guard_sp_cost}"
    engine.p1.hp = 300
    engine.p1.sp = 60
    engine.p2.hp = 300
    engine.p2.sp = 80
    r6 = engine.execute_round("guard", "揮出炙熱火球正面衝擊")
    assert r6["p1"]["final_damage_dealt"] == 0, "防禦回合不應造成傷害"
    assert engine.p1.sp == 50, f"防禦應固定消耗 10 SP（剩餘 50），實際為 {engine.p1.sp}"
    assert engine.p1.last_action_was_guard is True, "應記錄 P1 上回合已防禦"
    assert len(engine.p1.move_history) == 0, "防禦應重置連招紀錄"
    assert r6["p2"]["final_damage_dealt"] in {35, 42, 47}, (
        f"防禦應使對手傷害減半，實際為 {r6['p2']['final_damage_dealt']}"
    )
    engine.finalize_round(r6, lambda atk: "補刀")

    # Round 7: 驗證防禦冷卻（不可連續兩回合防禦）
    r7 = engine.execute_round("guard", "揮出普通拳擊")
    assert r7["p1"]["cast_success"] is False, "連續兩回合防禦應被冷卻機制阻擋"
    assert engine.p1.last_action_was_guard is False, "冷卻跳過後應解除防禦冷卻"
    engine.finalize_round(r7, lambda atk: "補刀")

    # 測試 PvE 玩家敗北時觸發「一句話技術講評」與存檔
    engine.p1.hp = 0
    engine.p2.hp = 120
    engine.finish_match()
    assert engine.match_state["defeat_coaching_comment"], "PvE 玩家敗北時應產出一句話技術講評"
    assert os.path.exists(engine.state_path), "應產生對戰 JSON 存檔"
    assert os.path.exists(engine.review_path), "應產生賽後戰報檔"

    # 測試 PvP 雙人個別自訂數值（讓分設定）與勝者勝利宣言（winner_taunt）寫入存檔與戰報
    pvp_eng = FightingGameEngine(
        config,
        gpt,
        "local_pvp",
        "勝者A",
        "敗者B",
        p1_stats={"hp": 400, "sp": 80, "sp_regen": 15},
        p2_stats={"hp": 650, "sp": 100, "sp_regen": 25},
    )
    assert pvp_eng.p1.max_hp == 400 and pvp_eng.p1.sp == 80 and pvp_eng.p1.sp_regen == 15
    assert pvp_eng.p2.max_hp == 650 and pvp_eng.p2.sp == 100 and pvp_eng.p2.sp_regen == 25
    pvp_eng.p1.hp = 200
    pvp_eng.p2.hp = 0
    pvp_eng.finish_match(get_winner_taunt=lambda w, l: "下次記得算好 SP 再按必殺技喔！")
    assert pvp_eng.match_state["winner_taunt"]["text"] == "下次記得算好 SP 再按必殺技喔！"
    assert "下次記得算好 SP 再按必殺技喔！" in read_txt(pvp_eng.review_path)
    os.remove(pvp_eng.state_path)
    os.remove(pvp_eng.review_path)

    # 測試本機 loopback socket 連線封包收發
    test_port = 54321
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.settimeout(3.0)
    socket_tested = False
    try:
        server.bind(("127.0.0.1", test_port))
        server.listen(1)

        client_err = {"err": None}

        def dummy_client():
            time.sleep(0.1)
            c = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                c.connect(("127.0.0.1", test_port))
                rf = c.makefile("r", encoding="utf-8")
                c.sendall(
                    (json.dumps({"type": "join", "name": "測試連線者"}, ensure_ascii=False) + "\n").encode("utf-8")
                )
                rf.readline()
                c.sendall(
                    (json.dumps({"type": "move_response", "move_text": "極速風刃"}, ensure_ascii=False) + "\n").encode(
                        "utf-8"
                    )
                )
                rf.close()
            except Exception as exc:
                client_err["err"] = exc
            finally:
                c.close()

        t = threading.Thread(target=dummy_client, daemon=True)
        t.start()
        try:
            conn, _ = server.accept()
            bridge = NetworkHostBridge(conn)
            join_pkt = bridge.recv_packet()
            move_res = bridge.request_remote_move("測試輸入")
            bridge.close()
            assert join_pkt["name"] == "測試連線者", "Socket 加入封包解析失敗"
            assert move_res == "極速風刃", "Socket 招式回傳解析失敗"
            socket_tested = True
        except socket.timeout:
            if isinstance(client_err["err"], PermissionError):
                print("[Self-Test] 目前環境限制通訊端連線，已略過 Socket 測試。")
            else:
                raise
        finally:
            t.join(timeout=2.0)
    except PermissionError:
        print("[Self-Test] 目前環境限制通訊端連線，已略過 Socket 測試。")
    finally:
        server.close()

    # 清除測試產生的暫存檔，避免污染正式 output
    os.remove(engine.state_path)
    os.remove(engine.review_path)
    extra = "與雙機 Socket 通訊" if socket_tested else "（Socket 項目於受限環境略過）"
    print(f"[Self-Test] 全部測試項目通過（含規則引擎、裁判攔截、連招防洗分、枯竭追擊、存檔{extra}）！")


def mask_api_key(key):
    if len(key) <= 10:
        return "*" * len(key)
    return f"{key[:7]}...{key[-4:]}"


def get_api_key_safe():
    """優先讀取環境變數 OPENAI_API_KEY，手動輸入時檢查長度與顯示首尾 4 碼防止誤貼兩次。"""
    env_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if env_key:
        print(
            f"[系統] 已偵測到環境變數 OPENAI_API_KEY（長度 {len(env_key)}，{mask_api_key(env_key)}）。"
        )
        ans = input("直接按 Enter 使用此金鑰，或輸入 n 手動輸入其他金鑰：").strip().lower()
        if ans != "n":
            return env_key

    while True:
        key = getpass.getpass("請輸入 OpenAI API Key（畫面不顯示字元）：").strip()
        if not key:
            print("  未輸入 API Key。")
            return ""
        print(f"  [確認] 已讀取金鑰：長度 {len(key)} 字元（{mask_api_key(key)}）")
        if len(key) > 220 or key.count("sk-") > 1:
            print("  [警告] 偵測到金鑰長度異常偏長或出現多個 sk-，可能不小心重複貼上兩次！")
            retry = input("  要重新輸入嗎？[Y/n]（預設 Y）：").strip().lower() or "y"
            if retry != "n":
                continue
        return key


def main():
    configure_console_encoding()
    parser = argparse.ArgumentParser(description="Prompt Fighter - 指令式 LLM 文字格鬥遊戲")
    parser.add_argument(
        "--config_file",
        type=str,
        default=os.path.join(BASE_DIR, "config.json"),
        help="設定檔路徑",
    )
    parser.add_argument(
        "--self_test",
        action="store_true",
        help="執行離線自動化驗證（不消耗 OpenAI API 額度）",
    )
    args = parser.parse_args()
    config = Config(args.config_file)

    if args.self_test:
        run_self_test(config)
        return

    print("=" * 60)
    print("  歡迎來到 Prompt Fighter：LLM 指令式文字格鬥場")
    print("=" * 60)
    print(ELEMENT_TABLE_TEXT)
    print(COMBO_GUIDE_TEXT)

    gpt = None
    while True:
        print("\n請選擇遊玩模式：")
        print("  1. 單人對戰 AI（PvE，支援 C / B / A / S 四等級難度）")
        print("  2. 本機雙人盲出對戰（Local PvP）")
        print("  3. 雙機連線對戰 - 雲端房間開房（產生 4 碼代碼、穿透學校網路，需 API Key）")
        print("  4. 雙機連線對戰 - 內網建立房間（同區域網路 / 手機熱點直連，需 API Key）")
        print("  5. 雙機連線對戰 - 加入房間（輸入 4 碼雲端代碼或內網 IP，免 API Key）")
        print("  0. 離開遊戲")

        choice = input("\n請輸入模式編號 [1/2/3/4/5/0]：").strip()
        if choice == "0":
            print("感謝遊玩 Prompt Fighter，再見！")
            return

        if choice == "5":
            run_network_client(config)
        elif choice in {"1", "2", "3", "4"}:
            if gpt is None:
                api_key = get_api_key_safe()
                if not api_key:
                    print("未輸入 API Key，返回主選單。")
                    continue
                gpt = GPTClient(config.model, api_key)

            if choice == "1":
                run_pve(config, gpt)
            elif choice == "2":
                run_local_pvp(config, gpt)
            elif choice == "3":
                run_relay_host(config, gpt)
            elif choice == "4":
                port_str = input(f"請輸入開啟的連線埠（預設 {config.default_port}）：").strip()
                port = int(port_str) if port_str.isdigit() else config.default_port
                run_network_host(config, gpt, port=port)
        else:
            print("無效選項，請重新輸入 0 至 5。")
            continue

        again = input("\n要返回主選單繼續下一場嗎？[Y/n]（已保留 API Key，無須重貼）：").strip().lower() or "y"
        if again == "n":
            print("感謝遊玩 Prompt Fighter，再見！")
            return


if __name__ == "__main__":
    main()
