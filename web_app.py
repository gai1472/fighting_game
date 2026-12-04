import argparse
import concurrent.futures
import json
import os
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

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
        self.turn_timer_sec = 0  # PvP 回合輸入倒數（0 表示不限時）

        # PvE 背景預先思考 AI 招式（趁玩家打字空檔先跑完 Task 4 + Task 1/2）
        self.ai_prefetch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.ai_prefetch_future = None
        self.ai_prefetch_meta = None  # (engine_id, target_round)

        # Online Web PvP state (via Render HTTP Long-Polling Relay)
        self.online_active = False
        self.online_role = None  # "host" | "client"
        self.online_room_code = None
        self.online_relay_url = None
        self.online_stop_event = None
        self.events_lock = threading.Lock()
        self.online_events = []
        self.online_host_move = None
        self.online_client_move = None
        self.online_resolving = False
        self.online_host_cfg = None
        self.online_client_name = None
        self.online_state_snapshot = None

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
            return self.online_state_snapshot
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
            "online_role": self.online_role,
            "room_code": self.online_room_code,
            "turn_timer_sec": self.turn_timer_sec,
        }

    def _clear_ai_prefetch_locked(self):
        self.ai_prefetch_future = None
        self.ai_prefetch_meta = None

    def _schedule_ai_prefetch_locked(self):
        self._clear_ai_prefetch_locked()
        eng = self.engine
        if not eng or eng.mode != "pve" or eng.is_game_over() or self.pending_pursuit_attacker:
            return
        target_round = eng.round_num + 1
        eng_id = id(eng)

        def _worker():
            ai_out = eng.task4_ai_fighter(eng.p2, eng.p1, "正規同時交鋒")
            p2_raw = ai_out["move_text"]
            p2_eval = eng._evaluate_move_pipeline(eng.p2, p2_raw, True)
            return {
                "p2_raw": p2_raw,
                "p2_ai_thought": ai_out["tactical_thought"],
                "p2_eval": p2_eval,
            }

        self.ai_prefetch_meta = (eng_id, target_round)
        self.ai_prefetch_future = self.ai_prefetch_pool.submit(_worker)

    def _stop_online_locked(self):
        if self.online_stop_event is not None:
            self.online_stop_event.set()
        if self.online_active and self.online_relay_url and self.online_room_code:
            try:
                fg._http_json(
                    "POST",
                    f"{self.online_relay_url}/send",
                    {
                        "room": self.online_room_code,
                        "sender": self.online_role or "host",
                        "payload": {"type": "web_peer_left", "message": "對手已離開房間，連線對戰結束。"},
                    },
                    timeout=3.0,
                )
            except Exception:
                pass
            if self.online_role == "host":
                try:
                    fg._http_json(
                        "POST",
                        f"{self.online_relay_url}/close",
                        {"room": self.online_room_code},
                        timeout=3.0,
                    )
                except Exception:
                    pass
        self.online_active = False
        self.online_role = None
        self.online_room_code = None
        self.online_relay_url = None
        self.online_stop_event = None
        with self.events_lock:
            self.online_events = []
        self.online_host_move = None
        self.online_client_move = None
        self.online_resolving = False
        self.online_host_cfg = None
        self.online_client_name = None
        self.online_state_snapshot = None

    def _push_local_event_locked(self, evt):
        with self.events_lock:
            self.online_events.append(evt)

    def _relay_send(self, relay_url, room_code, sender, payload):
        status, data = fg._http_json(
            "POST",
            f"{relay_url}/send",
            {"room": room_code, "sender": sender, "payload": payload},
            timeout=20.0,
        )
        if status != 200 or not data.get("ok"):
            raise ConnectionError(f"雲端傳訊失敗：{data.get('error', status)}")

    def _emit_both(self, evt):
        with self.lock:
            self._push_local_event_locked(evt)
            relay_url = self.online_relay_url
            room_code = self.online_room_code
            active = self.online_active
        if active and relay_url and room_code:
            self._relay_send(relay_url, room_code, "host", evt)

    def start_match(self, payload):
        with self.lock:
            self._stop_online_locked()
            mode = str(payload.get("mode", "pve")).strip()
            if mode not in {"pve", "local_pvp"}:
                raise ValueError("本機啟動模式請選擇 pve 或 local_pvp")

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
            if mode == "local_pvp":
                try:
                    self.turn_timer_sec = max(0, min(180, int(payload.get("turn_timer_sec", 30))))
                except (ValueError, TypeError):
                    self.turn_timer_sec = 30
            else:
                self.turn_timer_sec = 0
            self._schedule_ai_prefetch_locked()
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
        self._schedule_ai_prefetch_locked()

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
            p2_prefetched_eval = None
            if eng.mode == "pve":
                fut = None
                if self.ai_prefetch_future is not None and self.ai_prefetch_meta == (id(eng), eng.round_num + 1):
                    fut = self.ai_prefetch_future
                self._clear_ai_prefetch_locked()
                if fut is not None:
                    try:
                        pre = fut.result()
                        p2_raw = pre["p2_raw"]
                        p2_ai_thought = pre["p2_ai_thought"]
                        p2_prefetched_eval = pre["p2_eval"]
                    except Exception:
                        ai_out = eng.task4_ai_fighter(eng.p2, eng.p1, "正規同時交鋒")
                        p2_raw = ai_out["move_text"]
                        p2_ai_thought = ai_out["tactical_thought"]
                else:
                    ai_out = eng.task4_ai_fighter(eng.p2, eng.p1, "正規同時交鋒")
                    p2_raw = ai_out["move_text"]
                    p2_ai_thought = ai_out["tactical_thought"]
            else:
                p2_raw = str(payload.get("p2_move", "")).strip()
                if not p2_raw:
                    raise ValueError("玩家 2 招式不可空白")

            record, exhaustion_event = self._run_round_core_locked(
                p1_raw, p2_raw, p2_ai_thought, p2_prefetched_eval=p2_prefetched_eval
            )
            return {
                "ok": True,
                "round_record": record,
                "exhaustion_event": exhaustion_event,
                "state": self._snapshot(),
            }

    def _run_round_core_locked(self, p1_raw, p2_raw, p2_ai_thought=None, p2_prefetched_eval=None):
        eng = self.engine
        record = eng.execute_round(
            p1_raw,
            p2_raw,
            p2_ai_thought=p2_ai_thought,
            p2_prefetched_eval=p2_prefetched_eval,
        )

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

        return record, exhaustion_event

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

    # ---------------- Online Cloud PvP Methods ----------------

    def online_host_create(self, payload):
        relay_url = str(payload.get("relay_url") or self.config.relay_url or "").strip().rstrip("/")
        if not relay_url:
            raise ValueError("請在 config.json 設定 relay_url，或於畫面輸入雲端中繼網址")

        use_mock = bool(payload.get("use_mock", False))
        api_key = str(payload.get("api_key", "")).strip()
        if api_key:
            self.cached_api_key = api_key
        if not use_mock and not self.cached_api_key:
            raise ValueError("雲端開房需要房主輸入 OpenAI API Key（或勾選離線試玩）")

        status, data = fg._http_json("POST", f"{relay_url}/create", {}, timeout=60.0)
        if status != 200 or not data.get("ok"):
            raise ConnectionError(f"建立雲端房間失敗：{data.get('error', status)}")
        room_code = str(data["room"]).upper()

        with self.lock:
            self._stop_online_locked()
            self._clear_ai_prefetch_locked()
            self.engine = None
            self.pending_round_record = None
            self.pending_pursuit_attacker = None
            self.match_finished = False
            try:
                self.turn_timer_sec = max(0, min(180, int(payload.get("turn_timer_sec", 30))))
            except (ValueError, TypeError):
                self.turn_timer_sec = 30
            self.online_active = True
            self.online_role = "host"
            self.online_room_code = room_code
            self.online_relay_url = relay_url
            self.online_stop_event = threading.Event()
            self.online_host_cfg = {
                "p1_name": str(payload.get("p1_name", "")).strip() or "房主",
                "p1_stats": payload.get("p1_stats"),
                "p2_stats": payload.get("p2_stats"),
                "use_mock": use_mock,
                "api_key": self.cached_api_key,
                "turn_timer_sec": self.turn_timer_sec,
            }
            stop_ev = self.online_stop_event

        threading.Thread(
            target=self._online_poll_loop,
            args=(relay_url, room_code, "host", stop_ev),
            daemon=True,
        ).start()

        return {"ok": True, "room_code": room_code, "role": "host", "relay_url": relay_url}

    def online_client_join(self, payload):
        relay_url = str(payload.get("relay_url") or self.config.relay_url or "").strip().rstrip("/")
        if not relay_url:
            raise ValueError("請在 config.json 設定 relay_url，或於畫面輸入雲端中繼網址")
        room_code = str(payload.get("room_code", "")).strip().upper()
        if not fg.is_cloud_room_code(room_code):
            raise ValueError("請輸入正確的 4 碼雲端房間代碼（例如 A7K9）")
        p2_name = str(payload.get("p2_name", "")).strip() or "挑戰者"

        status, data = fg._http_json("POST", f"{relay_url}/join", {"room": room_code}, timeout=60.0)
        if status != 200 or not data.get("ok"):
            raise ConnectionError(data.get("error", f"加入房間失敗（HTTP {status}）"))

        with self.lock:
            self._stop_online_locked()
            self.engine = None
            self.pending_round_record = None
            self.pending_pursuit_attacker = None
            self.match_finished = False
            self.online_active = True
            self.online_role = "client"
            self.online_room_code = room_code
            self.online_relay_url = relay_url
            self.online_client_name = p2_name
            self.online_stop_event = threading.Event()
            stop_ev = self.online_stop_event

        self._relay_send(relay_url, room_code, "client", {"type": "web_join", "name": p2_name})
        threading.Thread(
            target=self._online_poll_loop,
            args=(relay_url, room_code, "client", stop_ev),
            daemon=True,
        ).start()

        return {"ok": True, "room_code": room_code, "role": "client", "relay_url": relay_url}

    def _online_poll_loop(self, relay_url, room_code, role, stop_ev):
        peer_offline_notified = False
        while not stop_ev.is_set():
            try:
                query = urllib.parse.urlencode({"room": room_code, "role": role, "timeout": "10"})
                st, resp = fg._http_json("GET", f"{relay_url}/recv?{query}", timeout=20.0)
                if stop_ev.is_set():
                    break
                if st == 404:
                    with self.lock:
                        self._push_local_event_locked({"type": "web_closed", "message": "雲端房間已關閉或連線結束。"})
                    break
                if st == 200 and resp.get("ok"):
                    if resp.get("peer_offline") and not peer_offline_notified:
                        peer_offline_notified = True
                        with self.lock:
                            self._push_local_event_locked(
                                {
                                    "type": "web_peer_offline",
                                    "message": "偵測到對手已斷線（超過 25 秒無回應），可返回主選單重新配對。",
                                }
                            )
                    for msg in resp.get("messages", []):
                        self._handle_relay_message(role, msg)
            except Exception:
                time.sleep(1.0)

    def _handle_relay_message(self, role, msg):
        mtype = msg.get("type")
        if role == "client":
            with self.lock:
                if "state" in msg and isinstance(msg["state"], dict):
                    st = dict(msg["state"])
                    st["online_role"] = "client"
                    st["room_code"] = self.online_room_code
                    self.online_state_snapshot = st
                self._push_local_event_locked(msg)
            return

        # Host handles incoming messages from Client
        if mtype == "web_join":
            p2_name = str(msg.get("name", "挑戰者")).strip() or "挑戰者"
            with self.lock:
                cfg = self.online_host_cfg
                if not cfg or self.engine is not None:
                    return
                gpt = fg.MockGPTClient() if cfg["use_mock"] else fg.GPTClient(self.config.model, cfg["api_key"])
                self.engine = fg.FightingGameEngine(
                    self.config,
                    gpt,
                    "network_pvp",
                    cfg["p1_name"],
                    p2_name,
                    p1_stats=cfg.get("p1_stats"),
                    p2_stats=cfg.get("p2_stats"),
                )
                snap = self._snapshot()
            self._emit_both({"type": "web_match_start", "state": snap})
        elif mtype == "web_move":
            move = str(msg.get("move", "")).strip()
            with self.lock:
                self.online_client_move = move
                self._push_local_event_locked({"type": "web_opponent_ready", "who": "p2"})
            self._try_trigger_online_round()
        elif mtype == "web_pursuit":
            move = str(msg.get("move", "")).strip()
            threading.Thread(target=self._resolve_online_pursuit, args=("p2", move), daemon=True).start()
        elif mtype == "web_peer_left":
            with self.lock:
                self._push_local_event_locked(msg)
        elif mtype == "web_taunt":
            taunt = str(msg.get("taunt", "")).strip()
            threading.Thread(target=self._resolve_online_finish, args=(taunt,), daemon=True).start()

    def _try_trigger_online_round(self):
        with self.lock:
            if (
                not self.engine
                or self.online_resolving
                or self.pending_pursuit_attacker
                or not self.online_host_move
                or not self.online_client_move
            ):
                return
            p1_raw = self.online_host_move
            p2_raw = self.online_client_move
            self.online_host_move = None
            self.online_client_move = None
            self.online_resolving = True

        def worker():
            try:
                with self.lock:
                    record, exhaustion_event = self._run_round_core_locked(p1_raw, p2_raw)
                    snap = self._snapshot()
                    self.online_resolving = False
                self._emit_both(
                    {
                        "type": "web_round_result",
                        "round_record": record,
                        "exhaustion_event": exhaustion_event,
                        "state": snap,
                    }
                )
                if snap["is_game_over"] and snap["p1"]["hp"] <= 0 and snap["p2"]["hp"] <= 0:
                    self._resolve_online_finish("")
            except Exception as exc:
                with self.lock:
                    self.online_resolving = False
                self._emit_both({"type": "web_error", "error": str(exc)})

        threading.Thread(target=worker, daemon=True).start()

    def _resolve_online_pursuit(self, who, move):
        try:
            with self.lock:
                if not self.engine or self.pending_pursuit_attacker != who or not self.pending_round_record:
                    return
                eng = self.engine
                record = self.pending_round_record
                attacker = eng.p1 if who == "p1" else eng.p2
                defender = eng.p2 if attacker is eng.p1 else eng.p1
                eng.execute_exhaustion_pursuit(record, attacker, defender, lambda atk: move)
                self._finish_round_tail(record)
                pursuit_data = record.get("exhaustion_pursuit")
                snap = self._snapshot()
            self._emit_both({"type": "web_pursuit_result", "pursuit": pursuit_data, "state": snap})
        except Exception as exc:
            self._emit_both({"type": "web_error", "error": str(exc)})

    def _resolve_online_finish(self, taunt):
        try:
            with self.lock:
                if not self.engine or self.match_finished:
                    return
                eng = self.engine
                eng.finish_match(get_winner_taunt=(lambda w, l: taunt) if taunt else None)
                self.match_finished = True
                review_text = fg.read_txt(eng.review_path) if os.path.exists(eng.review_path) else ""
                evt = {
                    "type": "web_match_over",
                    "winner": eng.match_state.get("winner"),
                    "winner_taunt": eng.match_state.get("winner_taunt"),
                    "review_text": review_text,
                    "state_path": eng.state_path,
                    "review_path": eng.review_path,
                    "state": self._snapshot(),
                }
            self._emit_both(evt)
        except Exception as exc:
            self._emit_both({"type": "web_error", "error": str(exc)})

    def online_submit_action(self, payload):
        action = str(payload.get("action", "move")).strip()
        move = str(payload.get("move", "")).strip()
        taunt = str(payload.get("winner_taunt", "")).strip()

        with self.lock:
            if not self.online_active:
                raise ValueError("目前未在雲端連線對戰中")
            role = self.online_role
            relay_url = self.online_relay_url
            room_code = self.online_room_code

        if role == "client":
            if action == "move":
                if not move:
                    raise ValueError("招式不可空白")
                self._relay_send(relay_url, room_code, "client", {"type": "web_move", "move": move})
            elif action == "pursuit":
                if not move:
                    raise ValueError("追擊招式不可空白")
                self._relay_send(relay_url, room_code, "client", {"type": "web_pursuit", "move": move})
            elif action == "taunt":
                self._relay_send(relay_url, room_code, "client", {"type": "web_taunt", "taunt": taunt})
            return {"ok": True}

        # Host submitting own action
        if action == "move":
            if not move:
                raise ValueError("招式不可空白")
            with self.lock:
                self.online_host_move = move
            self._relay_send(relay_url, room_code, "host", {"type": "web_opponent_ready", "who": "p1"})
            self._try_trigger_online_round()
        elif action == "pursuit":
            if not move:
                raise ValueError("追擊招式不可空白")
            threading.Thread(target=self._resolve_online_pursuit, args=("p1", move), daemon=True).start()
        elif action == "taunt":
            threading.Thread(target=self._resolve_online_finish, args=(taunt,), daemon=True).start()
        return {"ok": True}

    def online_poll_events(self, since_idx):
        with self.events_lock:
            idx = max(0, int(since_idx))
            events = list(self.online_events[idx:])
            next_idx = len(self.online_events)
        return {
            "ok": True,
            "events": events,
            "next_idx": next_idx,
            "online_active": self.online_active,
            "role": self.online_role,
            "room_code": self.online_room_code,
        }

    def online_ping_relay(self):
        relay_url = str(self.config.relay_url or "").strip().rstrip("/")
        if not relay_url:
            return {"ok": False, "awake": False, "error": "未設定 relay_url"}
        t0 = time.time()
        try:
            st, data = fg._http_json("GET", f"{relay_url}/health", timeout=6.0)
            ms = int((time.time() - t0) * 1000)
            return {"ok": True, "awake": (st == 200 and bool(data.get("ok"))), "latency_ms": ms}
        except Exception:
            return {"ok": True, "awake": False, "latency_ms": int((time.time() - t0) * 1000)}

    def online_leave(self):
        with self.lock:
            self._stop_online_locked()
        return {"ok": True}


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
            parsed = urlparse(self.path)
            path = parsed.path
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
                        "relay_url": config.relay_url,
                        "has_cached_key": bool(session_mgr.cached_api_key),
                    },
                )
                return

            if path == "/api/online/poll":
                qs = parse_qs(parsed.query)
                since = int(qs.get("since", ["0"])[0] or "0")
                self._send_json(200, session_mgr.online_poll_events(since))
                return

            if path == "/api/online/ping":
                self._send_json(200, session_mgr.online_ping_relay())
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            payload = self._read_json()
            try:
                if path == "/api/start":
                    self._send_json(200, session_mgr.start_match(payload))
                    return
                if path == "/api/round":
                    self._send_json(200, session_mgr.play_round(payload))
                    return
                if path == "/api/pursuit":
                    self._send_json(200, session_mgr.play_pursuit(payload))
                    return
                if path == "/api/finish":
                    self._send_json(200, session_mgr.finish_match(payload))
                    return
                if path == "/api/online/host":
                    self._send_json(200, session_mgr.online_host_create(payload))
                    return
                if path == "/api/online/join":
                    self._send_json(200, session_mgr.online_client_join(payload))
                    return
                if path == "/api/online/action":
                    self._send_json(200, session_mgr.online_submit_action(payload))
                    return
                if path == "/api/online/leave":
                    self._send_json(200, session_mgr.online_leave())
                    return
                self._send_json(404, {"ok": False, "error": "Unknown endpoint"})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})

    return FightingWebHandler


def run_web_self_test(config):
    print("[Web Self-Test] 開始驗證網頁版後端 API、RAG 致敬與雲端雙機對戰狀態機...")
    mgr = WebSessionManager(config)

    # 1. 測試離線 Mock 模式啟動 PvE S 級
    start_res = mgr.start_match(
        {"mode": "pve", "use_mock": True, "p1_name": "網頁玩家", "ai_difficulty": "S"}
    )
    assert start_res["ok"] and start_res["state"]["p2"]["max_hp"] == 600

    # 2. 測試第 1 回合 [輕] 爆迴 -> 第 2 回合 [必殺] 月牙叉炮（傑米經典致敬）
    r1 = mgr.play_round({"p1_move": "[輕] 爆迴"})
    assert r1["ok"] and r1["round_record"]["p1"]["cast_success"] is True
    r2 = mgr.play_round({"p1_move": "[必殺] 月牙叉炮"})
    assert r2["ok"] and r2["round_record"]["p1"]["combo_tier"] == 2
    assert "傑米" in r2["round_record"]["p1"]["classic_homage"]

    # 3. 測試防禦與結束戰報
    r3 = mgr.play_round({"p1_move": "guard"})
    assert r3["ok"] and r3["round_record"]["p1"]["final_damage_dealt"] == 0

    mgr.engine.p1.hp = 0
    mgr.engine.p2.hp = 100
    fin = mgr.finish_match({})
    assert fin["ok"] and fin["defeat_coaching_comment"] and fin["review_text"]
    os.remove(fin["state_path"])
    os.remove(fin["review_path"])

    # 4. 測試雲端雙機對戰狀態機（透過 in-process RoomStore 模擬 Relay 伺服器：Host <-> Client）
    sys.path.insert(0, os.path.join(BASE_DIR, "relay_server"))
    import app as relay_app

    store = relay_app.RoomStore()
    orig_http_json = fg._http_json

    def fake_http_json(method, url, body=None, timeout=30.0):
        parsed = urlparse(url)
        if parsed.path == "/health":
            return 200, {"ok": True, "service": "prompt-fighter-relay"}
        if parsed.path == "/create":
            return 200, {"ok": True, "room": store.create_room()}
        if parsed.path == "/join":
            code = str((body or {}).get("room", "")).upper()
            return (200, {"ok": True, "room": code}) if store.join_room(code) else (404, {"ok": False})
        if parsed.path == "/send":
            b = body or {}
            ok = store.push_message(str(b["room"]).upper(), b["sender"], b["payload"])
            return (200, {"ok": True}) if ok else (404, {"ok": False})
        if parsed.path == "/recv":
            qs = parse_qs(parsed.query)
            code = qs.get("room", [""])[0].upper()
            role = qs.get("role", [""])[0]
            msgs = store.pop_messages(code, role, timeout=0.5)
            return (
                200,
                {"ok": True, "messages": msgs, "peer_offline": store.is_peer_offline(code, role)},
            ) if msgs is not None else (404, {"ok": False})
        if parsed.path == "/close":
            store.close_room(str((body or {}).get("room", "")).upper())
            return 200, {"ok": True}
        return 404, {"ok": False}

    fg._http_json = fake_http_json
    relay_url = "http://mock-relay.local"
    host_mgr = WebSessionManager(config)
    client_mgr = WebSessionManager(config)
    try:
        h_res = host_mgr.online_host_create(
            {"relay_url": relay_url, "use_mock": True, "p1_name": "網頁房主"}
        )
        code = h_res["room_code"]
        c_res = client_mgr.online_client_join(
            {"relay_url": relay_url, "room_code": code, "p2_name": "網頁挑戰者"}
        )
        assert c_res["ok"] and c_res["room_code"] == code

        deadline = time.time() + 5.0
        while time.time() < deadline:
            he = host_mgr.online_poll_events(0)["events"]
            ce = client_mgr.online_poll_events(0)["events"]
            if any(e.get("type") == "web_match_start" for e in he) and any(
                e.get("type") == "web_match_start" for e in ce
            ):
                break
            time.sleep(0.05)
        assert host_mgr.engine is not None, "房主端應已建立連線對戰引擎"

        host_mgr.online_submit_action({"action": "move", "move": "[輕] 爆迴"})
        client_mgr.online_submit_action({"action": "move", "move": "[中] 波動拳"})

        deadline = time.time() + 5.0
        while time.time() < deadline:
            ce = client_mgr.online_poll_events(0)["events"]
            if any(e.get("type") == "web_round_result" for e in ce):
                break
            time.sleep(0.05)
        ce = client_mgr.online_poll_events(0)["events"]
        assert any(e.get("type") == "web_round_result" for e in ce), "連線端應收到回合結算結果"

        if host_mgr.engine and os.path.exists(host_mgr.engine.state_path):
            os.remove(host_mgr.engine.state_path)
    finally:
        host_mgr.online_leave()
        client_mgr.online_leave()
        fg._http_json = orig_http_json

    html_path = os.path.join(WEB_DIR, "index.html")
    assert os.path.isfile(html_path) and os.path.getsize(html_path) > 5000
    print("[Web Self-Test] 網頁版 PvE、Local PvP 與雙機雲端連線（Host <-> Client）驗證全部通過！")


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
    print("  （支援 PvE、本機 PvP 與雙機雲端 4 碼跨網對戰；按 Ctrl+C 關閉）")
    print("=" * 60)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[系統] 伺服器已關閉。")
    finally:
        mgr.online_leave()
        server.server_close()


if __name__ == "__main__":
    main()
