"""
arise_net.py — client-side networking for A.R.I.S.E. online play.

The pygame main loop must never block on the network, so the WebSocket lives
on a background thread and talks to the UI through a thread-safe queue:

    net = NetClient()
    net.connect("wss://my-app.onrender.com/ws")
    net.send({"type": "create", ...})
    while running:                         # once per frame
        while not net.inbox.empty():
            handle(net.inbox.get_nowait())

Besides the server's own JSON messages, the thread posts a few local events:
    {"type": "_connecting", "attempt": n}   about to try (again)
    {"type": "_connected"}                  handshake finished
    {"type": "_disconnected"}               socket dropped (it will retry)
    {"type": "_error", "message": str}      a connection attempt failed

It keeps retrying with a gentle backoff until close() — which is also what
rides out a free-tier Render service waking up from sleep.

Requires:  pip install websocket-client
"""

import json
import os
import queue
import socket
import threading

try:
    import websocket            # the 'websocket-client' package
    HAS_WEBSOCKET = True
except ImportError:             # the app still runs offline without it
    websocket = None
    HAS_WEBSOCKET = False

CONFIG_FILE = "arise_online.json"
DEFAULT_SERVER_URL = os.environ.get("ARISE_SERVER_URL", "ws://localhost:8000/ws")


def normalize_server_url(text) -> str:
    """Accepts whatever a human pastes and returns a proper ws(s):// URL.

        my-app.onrender.com            -> wss://my-app.onrender.com/ws
        https://my-app.onrender.com    -> wss://my-app.onrender.com/ws
        localhost:8000                 -> ws://localhost:8000/ws
        ws://host:9000/custom          -> unchanged
    """
    t = (text or "").strip()
    if not t:
        return ""
    low = t.lower()
    if low.startswith("https://"):
        t = "wss://" + t[8:]
    elif low.startswith("http://"):
        t = "ws://" + t[7:]
    elif not (low.startswith("ws://") or low.startswith("wss://")):
        local = low.startswith(("localhost", "127.", "0.0.0.0", "192.168.", "10."))
        t = ("ws://" if local else "wss://") + t
    scheme, rest = t.split("://", 1)
    host, _, path = rest.partition("/")
    path = path.strip("/") or "ws"
    return f"{scheme.lower()}://{host}/{path}"


def load_online_config() -> dict:
    """Remembered lobby fields (server URL, player name)."""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_online_config(cfg: dict) -> None:
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


class NetClient:
    def __init__(self):
        self.inbox: "queue.Queue[dict]" = queue.Queue()
        self.url = ""
        self.connected = False
        self._ws = None
        self._thread = None
        self._stop = threading.Event()
        self._attempt = 0

    # ── public API ───────────────────────────────────────────────────────
    def connect(self, url: str) -> None:
        if not HAS_WEBSOCKET:
            self.inbox.put({"type": "_error",
                            "message": "Missing dependency — run: pip install websocket-client"})
            return
        self.close()
        self.url = url
        self._stop.clear()
        self._attempt = 0
        self._thread = threading.Thread(target=self._run, name="arise-net", daemon=True)
        self._thread.start()

    def send(self, obj: dict) -> bool:
        ws = self._ws
        if ws is None or not self.connected:
            return False
        try:
            ws.send(json.dumps(obj, separators=(",", ":")))
            return True
        except Exception:
            return False

    def drop(self) -> None:
        """Kill the current TCP connection WITHOUT stopping the retry loop —
        exactly what a network failure looks like (the thread reconnects).

        Plain WebSocketApp.close() isn't enough from another thread: it flips
        flags but the reader thread sits in select() until the ping timeout.
        shutdown() on the raw socket wakes it immediately, and we then leave
        the teardown to the reader thread itself — also calling ws.close()
        here would null the socket out from under it mid-teardown."""
        ws = self._ws
        if ws is None:
            return
        try:
            raw = ws.sock.sock if ws.sock else None
            if raw is not None:
                raw.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass

    def close(self) -> None:
        self._stop.set()
        self.drop()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)
        self._thread = None
        self._ws = None
        self.connected = False

    # ── background thread ────────────────────────────────────────────────
    def _run(self) -> None:
        while not self._stop.is_set():
            self._attempt += 1
            self.inbox.put({"type": "_connecting", "attempt": self._attempt})

            def on_open(ws):
                if self._stop.is_set():          # close() raced with the handshake
                    ws.close()
                    return
                self.connected = True
                self._attempt = 0
                self.inbox.put({"type": "_connected"})

            def on_message(ws, message):
                try:
                    obj = json.loads(message)
                except (TypeError, ValueError):
                    return
                if isinstance(obj, dict):
                    self.inbox.put(obj)

            def on_error(ws, err):
                if not self._stop.is_set():
                    self.inbox.put({"type": "_error", "message": str(err) or err.__class__.__name__})

            def on_close(ws, code, reason):
                self.connected = False

            self._ws = websocket.WebSocketApp(
                self.url, on_open=on_open, on_message=on_message,
                on_error=on_error, on_close=on_close)
            try:
                # Pings keep idle proxies (like Render's) from dropping the socket.
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                self.inbox.put({"type": "_error", "message": str(exc)})

            was_connected = self.connected
            self.connected = False
            if self._stop.is_set():
                break
            if was_connected or self._attempt == 0:
                self.inbox.put({"type": "_disconnected"})
            # backoff: 1s, 3s, 5s ... capped at 8s
            self._stop.wait(min(8, 1 + 2 * max(0, self._attempt - 1)))
