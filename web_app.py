import argparse
import json
import os
import sys
import threading
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import fighting_game as fg


WEB_DIR = os.path.join(BASE_DIR, "web")


class WebSessionManager:
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.cached_api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        self.engine = None
        self.pending_round_record = None
        self.pending_pursuit_attacker = None  # "p1" | "p2" | None
        self.match_finished = False

    def _serialize_player(self, p):
        return {
            "name": p.name,
            "hp": p.hp,
            "max_hp": p.max_hp,
            "sp": p.sp,
            "max_sp": self.config.max_sp,
            "sp_regen": p.sp_regen,
            "is_ai": p.is_ai,
            "last_move": p.last_move_label(),
            "last_action_was_guard": p.last_action_was_guard,
        }

    def _snapshot(self):
        if not self.engine:
            return None
        return {
            "mode": self.engine.mode,
            "ai_difficulty": self.engine.ai_difficulty_key,
            "ai_difficulty_title": self.engine.ai_diff_cfg["title"] if self.engine.ai_diff_cfg else None,
            "round_num": self.engine.round_num,
            "p1": self._serialize_player(self.engine.p1),
            "p2": self._serialize_player(self.engine.p2),
            "is_game_over": self.engine.is_game_over(),
            "pending_pursuit": self.pending_pursuit_attacker,
            "match_finished": self.match_finished,
        }

    def start_match(self, payload):
        with self.lock:
            mode = str(payload.get("mode", "pve")).strip()
            if mode not in {"pve", "local_pvp"}:
                raise ValueError("網頁版目前支援 pve 與 local_pvp 模式")

            use_mock = bool(payload.get("use_mock", False))
            api_key = str(payload.get("api_key", "")).strip()
            if api_key:
                self.cached_api_key = api_key

            if use_mock:
                gpt = fg.MockGPTClient()
            else:
                key_to_use = self.cached_api_key
                if not key_to_use:
                    raise ValueError("請輸入 OpenAI API Key（或勾選離線試玩模式）")
                gpt = fg.GPTClient(self.config.model, key_to_use)

            p1_name = str(payload.get("p1_name", "")).strip() or "玩家1"
            p2_name = str(payload.get("p2_name", "")).strip() or "玩家2"
            ai_diff = str(payload.get("ai_difficulty", "B")).strip().upper()
            if mode == "pve" and ai_diff not in self.config.pve_difficulties:
                ai_diff = "B"

            p1_stats = payload.get("p1_stats") if mode == "local_pvp" else None
            p2_stats = payload.get("p2_stats") if mode == "local_pvp" else None

            self.engine = fg.FightingGameEngine(
                self.config,
                gpt,
                mode,
                p1_name,
                None if mode == "pve" else p2_name,
                ai_difficulty_key=ai_diff if mode == "pve" else None,
                p1_stats=p1_stats,
                p2_stats=p2_stats,
            )
            self.pending_round_record = None
            self.pending_pursuit_attacker = None
            self.match_finished = False
            return {"ok": True, "state": self._snapshot()}

    def _finish_round_tail(self, record):
        eng = self.engine
        if eng.p1.hp > 0 and eng.p2.hp > 0:
            eng.p1.sp = min(self.config.max_sp, eng.p1.sp + eng.p1.sp_regen)
            eng.p2.sp = min(self.config.max_sp, eng.p2.sp + eng.p2.sp_regen)

        record["post_round_state"] = {
            "p1": eng.p1.to_dict(),
            "p2": eng.p2.to_dict(),
        }
        eng.match_state["rounds"].append(record)
        eng.match_state["players"] = [eng.p1.to_dict(), eng.p2.to_dict()]
        fg.write_json(eng.state_path, eng.match_state)
        self.pending_round_record = None
        self.pending_pursuit_attacker = None

    def play_round(self, payload):
        with self.lock:
            if not self.engine:
                raise ValueError("尚未開始對戰")
            if self.engine.is_game_over():
                raise ValueError("對戰已結束")
            if self.pending_pursuit_attacker:
                raise ValueError("目前正等待精神力枯竭免費追擊")

            eng = self.engine
            p1_raw = str(payload.get("p1_move", "")).strip()
            if not p1_raw:
                raise ValueError("玩家 1 招式不可空白")

            p2_ai_thought = None
            if eng.mode == "pve":
                ai_out = eng.task4_ai_fighter(eng.p2, eng.p1, "正規同時交鋒")
                p2_raw = ai_out["move_text"]
                p2_ai_thought = ai_out["tactical_thought"]
            else:
                p2_raw = str(payload.get("p2_move", "")).strip()
                if not p2_raw:
                    raise ValueError("玩家 2 招式不可空白")

            record = eng.execute_round(p1_raw, p2_raw, p2_ai_thought=p2_ai_thought)

            # 檢查 SP 歸零枯竭重置與免費追擊
            p1_exhausted = eng.p1.sp == 0
            p2_exhausted = eng.p2.sp == 0
            exhaustion_event = None

            if p1_exhausted:
                eng.p1.move_history.clear()
                record["p1"]["combo_chain_reset"] = True
                record["p1"]["combo_reset_reason"] = "SP 歸零進入枯竭狀態，連招紀錄已重置"
            if p2_exhausted:
                eng.p2.move_history.clear()
                record["p2"]["combo_chain_reset"] = True
                record["p2"]["combo_reset_reason"] = "SP 歸零進入枯竭狀態，連招紀錄已重置"

            if eng.p1.hp > 0 and eng.p2.hp > 0:
                if p1_exhausted and not p2_exhausted:
                    if eng.p2.is_ai:
                        eng.execute_exhaustion_pursuit(record, eng.p2, eng.p1, lambda atk: "[重] 追擊")
                        exhaustion_event = "ai_pursuit"
                        self._finish_round_tail(record)
                    else:
                        self.pending_round_record = record
                        self.pending_pursuit_attacker = "p2"
                        exhaustion_event = "need_p2_pursuit"
                elif p2_exhausted and not p1_exhausted:
                    self.pending_round_record = record
                    self.pending_pursuit_attacker = "p1"
                    exhaustion_event = "need_p1_pursuit"
                else:
                    if p1_exhausted and p2_exhausted:
                        exhaustion_event = "both_cancelled"
                    self._finish_round_tail(record)
            else:
                self._finish_round_tail(record)

            return {
                "ok": True,
                "round_record": record,
                "exhaustion_event": exhaustion_event,
                "state": self._snapshot(),
            }

    def play_pursuit(self, payload):
        with self.lock:
            if not self.engine or not self.pending_pursuit_attacker or not self.pending_round_record:
                raise ValueError("目前沒有待處理的免費追擊")

            move_text = str(payload.get("move", "")).strip()
            if not move_text:
                raise ValueError("追擊招式不可空白")

            eng = self.engine
            record = self.pending_round_record
            attacker = eng.p1 if self.pending_pursuit_attacker == "p1" else eng.p2
            defender = eng.p2 if attacker is eng.p1 else eng.p1

            eng.execute_exhaustion_pursuit(record, attacker, defender, lambda atk: move_text)
            self._finish_round_tail(record)

            return {
                "ok": True,
                "pursuit": record.get("exhaustion_pursuit"),
                "state": self._snapshot(),
            }

    def finish_match(self, payload):
        with self.lock:
            if not self.engine:
                raise ValueError("尚未開始對戰")
            eng = self.engine
            if not eng.is_game_over():
                raise ValueError("對戰尚未結束")

            taunt = str(payload.get("winner_taunt", "")).strip()
            eng.finish_match(get_winner_taunt=(lambda w, l: taunt) if taunt else None)
            self.match_finished = True

            review_text = fg.read_txt(eng.review_path) if os.path.exists(eng.review_path) else ""
            return {
                "ok": True,
                "winner": eng.match_state.get("winner"),
                "winner_taunt": eng.match_state.get("winner_taunt"),
                "defeat_coaching_comment": eng.match_state.get("defeat_coaching_comment"),
                "review_text": review_text,
                "state_path": eng.state_path,
                "review_path": eng.review_path,
                "state": self._snapshot(),
            }


def make_handler(session_mgr, config):
    class FightingWebHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, status, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return {}

        def do_GET(self):
            path = urlparse(self.path).path
            if path in {"/", "/index.html"}:
                html_path = os.path.join(WEB_DIR, "index.html")
                if not os.path.isfile(html_path):
                    self._send_json(404, {"ok": False, "error": "找不到 web/index.html"})
                    return
                with open(html_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/init":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "model": config.model,
                        "initial_hp": config.initial_hp,
                        "initial_sp": config.initial_sp,
                        "max_sp": config.max_sp,
                        "sp_regen_per_round": config.sp_regen_per_round,
                        "guard_sp_cost": config.guard_sp_cost,
                        "elem_adv_mult": config.elem_adv_mult,
                        "elem_disadv_mult": config.elem_disadv_mult,
                        "pve_difficulties": config.pve_difficulties,
                        "classic_characters": config.classic_characters,
                        "has_cached_key": bool(session_mgr.cached_api_key),
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            payload = self._read_json()
            try:
                if path == "/api/start":
                    res = session_mgr.start_match(payload)
                    self._send_json(200, res)
                    return
                if path == "/api/round":
                    res = session_mgr.play_round(payload)
                    self._send_json(200, res)
                    return
                if path == "/api/pursuit":
                    res = session_mgr.play_pursuit(payload)
                    self._send_json(200, res)
                    return
                if path == "/api/finish":
                    res = session_mgr.finish_match(payload)
                    self._send_json(200, res)
                    return
                self._send_json(404, {"ok": False, "error": "Unknown endpoint"})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})

    return FightingWebHandler


def run_web_self_test(config):
    print("[Web Self-Test] 開始驗證網頁版後端 API 與 Session 狀態機...")
    mgr = WebSessionManager(config)

    # 1. 測試離線 Mock 模式啟動 PvE S 級
    start_res = mgr.start_match(
        {"mode": "pve", "use_mock": True, "p1_name": "網頁玩家", "ai_difficulty": "S"}
    )
    assert start_res["ok"] and start_res["state"]["p2"]["max_hp"] == 600

    # 2. 測試第 1 回合 [輕] 爆迴
    r1 = mgr.play_round({"p1_move": "[輕] 爆迴"})
    assert r1["ok"] and r1["round_record"]["p1"]["cast_success"] is True

    # 3. 測試第 2 回合 [必殺] 月牙叉炮 -> 應觸發傑米經典致敬 Tier 2
    r2 = mgr.play_round({"p1_move": "[必殺] 月牙叉炮"})
    assert r2["ok"] and r2["round_record"]["p1"]["combo_tier"] == 2
    assert "傑米" in r2["round_record"]["p1"]["classic_homage"]

    # 4. 測試防禦與結束戰報
    r3 = mgr.play_round({"p1_move": "guard"})
    assert r3["ok"] and r3["round_record"]["p1"]["final_damage_dealt"] == 0

    mgr.engine.p1.hp = 0
    mgr.engine.p2.hp = 100
    fin = mgr.finish_match({})
    assert fin["ok"] and fin["defeat_coaching_comment"] and fin["review_text"]
    os.remove(fin["state_path"])
    os.remove(fin["review_path"])

    # 5. 確認前端 HTML 檔存在且非空
    html_path = os.path.join(WEB_DIR, "index.html")
    assert os.path.isfile(html_path) and os.path.getsize(html_path) > 5000

    print("[Web Self-Test] 網頁版後端 API、RAG 傑米致敬、防禦與前端介面檢查全部通過！")


def main():
    fg.configure_console_encoding()
    parser = argparse.ArgumentParser(description="Prompt Fighter - 街機網頁版伺服器")
    parser.add_argument("--config_file", type=str, default=os.path.join(BASE_DIR, "config.json"))
    parser.add_argument("--port", type=int, default=8000, help="本機網頁伺服器埠號（預設 8000）")
    parser.add_argument("--no_browser", action="store_true", help="啟動時不自動開啟瀏覽器")
    parser.add_argument("--self_test", action="store_true", help="執行離線自動化驗證")
    args = parser.parse_args()

    config = fg.Config(args.config_file)
    if args.self_test:
        run_web_self_test(config)
        return

    mgr = WebSessionManager(config)
    handler_cls = make_handler(mgr, config)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_cls)
    url = f"http://127.0.0.1:{args.port}"
    print("=" * 60)
    print("  Prompt Fighter 街機網頁版已啟動！")
    print(f"  請在瀏覽器開啟：{url}")
    print("  （按 Ctrl+C 關閉伺服器）")
    print("=" * 60)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[系統] 伺服器已關閉。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
