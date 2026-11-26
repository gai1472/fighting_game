import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


ROOM_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ROOM_TTL_SECONDS = 3600


class RoomStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.rooms = {}

    def _cleanup_expired_locked(self):
        now = time.time()
        expired = [
            code
            for code, room in self.rooms.items()
            if now - room["updated_at"] > ROOM_TTL_SECONDS
        ]
        for code in expired:
            del self.rooms[code]

    def create_room(self):
        with self.lock:
            self._cleanup_expired_locked()
            for _ in range(100):
                code = "".join(random.choice(ROOM_CHARS) for _ in range(4))
                if code not in self.rooms:
                    cond = threading.Condition(self.lock)
                    self.rooms[code] = {
                        "created_at": time.time(),
                        "updated_at": time.time(),
                        "cond": cond,
                        "host_inbox": [],
                        "client_inbox": [],
                        "closed": False,
                    }
                    return code
        raise RuntimeError("無法產生新的房間代碼")

    def room_exists(self, code):
        with self.lock:
            self._cleanup_expired_locked()
            return code in self.rooms and not self.rooms[code]["closed"]

    def push_message(self, code, sender, payload):
        with self.lock:
            room = self.rooms.get(code)
            if not room or room["closed"]:
                return False
            room["updated_at"] = time.time()
            target_box = "client_inbox" if sender == "host" else "host_inbox"
            room[target_box].append(payload)
            room["cond"].notify_all()
            return True

    def pop_messages(self, code, role, timeout=20.0):
        inbox_key = "host_inbox" if role == "host" else "client_inbox"
        deadline = time.time() + max(0.0, min(25.0, timeout))
        with self.lock:
            room = self.rooms.get(code)
            if not room:
                return None
            while not room[inbox_key] and not room["closed"]:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                room["cond"].wait(timeout=remaining)
            room["updated_at"] = time.time()
            msgs = list(room[inbox_key])
            room[inbox_key].clear()
            return msgs

    def close_room(self, code):
        with self.lock:
            room = self.rooms.get(code)
            if room:
                room["closed"] = True
                room["cond"].notify_all()


STORE = RoomStore()


class RelayHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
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
        if parsed.path in {"/", "/health"}:
            self._send_json(200, {"ok": True, "service": "prompt-fighter-relay"})
            return

        if parsed.path == "/recv":
            qs = parse_qs(parsed.query)
            code = (qs.get("room", [""])[0]).strip().upper()
            role = (qs.get("role", [""])[0]).strip().lower()
            try:
                timeout = float(qs.get("timeout", ["20"])[0])
            except ValueError:
                timeout = 20.0
            if role not in {"host", "client"} or not code:
                self._send_json(400, {"ok": False, "error": "invalid parameters"})
                return
            msgs = STORE.pop_messages(code, role, timeout=timeout)
            if msgs is None:
                self._send_json(404, {"ok": False, "error": "room not found"})
                return
            self._send_json(200, {"ok": True, "messages": msgs})
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        body = self._read_json()

        if parsed.path == "/create":
            code = STORE.create_room()
            self._send_json(200, {"ok": True, "room": code})
            return

        if parsed.path == "/join":
            code = str(body.get("room", "")).strip().upper()
            if not STORE.room_exists(code):
                self._send_json(404, {"ok": False, "error": "找不到該房間代碼或房間已關閉"})
                return
            self._send_json(200, {"ok": True, "room": code})
            return

        if parsed.path == "/send":
            code = str(body.get("room", "")).strip().upper()
            sender = str(body.get("sender", "")).strip().lower()
            payload = body.get("payload")
            if sender not in {"host", "client"} or payload is None:
                self._send_json(400, {"ok": False, "error": "invalid payload"})
                return
            ok = STORE.push_message(code, sender, payload)
            if not ok:
                self._send_json(404, {"ok": False, "error": "room not found"})
                return
            self._send_json(200, {"ok": True})
            return

        if parsed.path == "/close":
            code = str(body.get("room", "")).strip().upper()
            STORE.close_room(code)
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"ok": False, "error": "not found"})


def main():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), RelayHandler)
    print(f"Prompt Fighter Relay Server listening on 0.0.0.0:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
