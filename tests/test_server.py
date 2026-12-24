import os
import sys, time, json, threading
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import chess, websocket

URL = "ws://127.0.0.1:8765/ws"

class TC:
    """Tiny threaded test client: reads frames in the background, wait() has a timeout."""
    def __init__(self):
        self.ws = websocket.create_connection(URL, timeout=5)
        self.msgs, self.pos, self.lock, self.alive, self.dead = [], 0, threading.Lock(), True, False
        threading.Thread(target=self._read, daemon=True).start()
    def _read(self):
        self.ws.settimeout(0.5)
        while self.alive:
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                self.dead = True
                break
            if raw:
                with self.lock: self.msgs.append(json.loads(raw))
    def send(self, **kw): self.ws.send(json.dumps(kw))
    def raw(self, text): self.ws.send(text)
    def wait(self, typ=None, where=None, timeout=3):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                for i in range(self.pos, len(self.msgs)):
                    m = self.msgs[i]
                    if (typ is None or m["type"] == typ) and (where is None or where(m)):
                        self.pos = i + 1
                        return m
            time.sleep(0.01)
        raise TimeoutError(f"timed out waiting for type={typ}")
    def state(self, where=None, timeout=3): return self.wait("state", where, timeout)
    def close(self):
        self.alive = False
        try: self.ws.close()
        except Exception: pass

ok = 0
def check(cond, label):
    global ok
    assert cond, "FAILED: " + label
    ok += 1
    print("  ✓", label, flush=True)

def new_game(clock=None, hazards=None, color="white"):
    a, b = TC(), TC()
    a.send(type="create", name="Alice", color=color, **({"clock": clock} if clock else {}), **({"hazards": hazards} if hazards else {}))
    c = a.wait("created"); code = c["code"]
    b.send(type="join", code=code, name="Bob"); b.wait("joined")
    a.wait("opponent_joined")
    return a, b, code, c["token"]

def start(a, b):
    a.send(type="ready"); b.send(type="ready")
    a.state(lambda s: s["status"] == "playing"); b.state(lambda s: s["status"] == "playing")

print("== create / join / ready ==")
a, b = TC(), TC()
a.send(type="create", name="Alice", color="white", clock={"mode":"fischer","minutes":5,"increment":3})
created = a.wait("created"); code = created["code"]
check(created["you"] == "white" and len(code) == 4, f"room created ({code}) as white")
check(a.state()["status"] == "waiting", "status 'waiting' before an opponent joins")
b.send(type="join", code=code.lower(), name="Bob")
check(b.wait("joined")["you"] == "black", "joiner takes the other colour (lower-case code accepted)")
check(a.wait("opponent_joined")["name"] == "Bob", "creator notified")
sa = a.state(lambda s: s["status"] == "ready")
check(sa["players"]["black"]["name"] == "Bob" and sa["clock"]["initial_seconds"] == 300, "ready: names + clock config")
a.send(type="ready")
sa = a.state(lambda s: s["players"]["white"]["ready"])
check(sa["status"] == "ready", "one ready is not enough")
b.send(type="ready")
sa = a.state(lambda s: s["status"] == "playing"); b.state(lambda s: s["status"] == "playing")
check(sa["clock"]["running"] and sa["clock"]["active"] == "white", "both ready -> playing, white's clock running")

print("== moves ==")
b.send(type="move", uci="e7e5")
check(b.wait("error")["code"] == "not_your_turn", "black can't move first")
a.send(type="move", uci="e2e5")
check(a.wait("error")["code"] == "illegal_move", "illegal move rejected")
a.send(type="move", uci="e2e4")
sa = a.state(lambda s: s["ply"] == 1); sb = b.state(lambda s: s["ply"] == 1)
check(sa["moves_san"] == ["e4"] and sb["last_move"] == "e2e4" and sb["last_move_by"] == "white", "legal move reaches both players")
check(sa["turn"] == "black" and sa["clock"]["active"] == "black", "turn + clock passed to black")
check(sa["clock"]["white"] > 300, "Fischer increment credited to white")
check(chess.Board(sa["fen"]).piece_at(chess.E4) is not None, "FEN reflects the move")

print("== draw offer / decline / accept ==")
b.send(type="draw_offer")
check(a.wait("draw_offered")["by"] == "black", "offer delivered")
check(a.state(lambda s: s["draw_offer_from"] == "black") is not None, "offer visible in state")
a.send(type="draw_decline")
check(b.wait("draw_declined") is not None, "decline delivered")
b.send(type="draw_offer"); a.wait("draw_offered")
a.send(type="draw_accept")
sa = a.state(lambda s: s["status"] == "over")
check(sa["result"] == "1/2-1/2" and sa["reason"] == "draw_agreed", "accepted draw ends the game")
check(sa["clock"]["running"] is False, "clock frozen at game end")

print("== rematch swaps colours ==")
a.send(type="rematch")
check(a.state(lambda s: s["rematch"]["white"])["status"] == "over", "single rematch request waits")
b.send(type="rematch")
sa = a.state(lambda s: s["status"] == "ready"); sb = b.state(lambda s: s["status"] == "ready")
check(sa["you"] == "black" and sb["you"] == "white", "colours swapped")
check(sa["moves_san"] == [] and sa["fen"] == chess.STARTING_FEN, "board reset")

print("== resignation ==")
start(a, b)
a.send(type="resign")        # a is black now
sb = b.state(lambda s: s["status"] == "over")
check(sb["result"] == "1-0" and sb["reason"] == "resignation", "resign -> opponent wins")
a.close(); b.close()

print("== checkmate (fool's mate) ==")
a, b, code, _ = new_game()
start(a, b)
for who, uci in ((a, "f2f3"), (b, "e7e5"), (a, "g2g4"), (b, "d8h4")):
    who.send(type="move", uci=uci); time.sleep(0.08)
end = a.state(lambda s: s["status"] == "over")
check(end["result"] == "0-1" and end["reason"] == "checkmate", "checkmate detected, black wins")
check(end["clock"]["enabled"] is False, "no-clock room reports clock disabled")
a.close(); b.close()

print("== timeout via watcher ==")
a, b, code, _ = new_game(clock={"mode":"fischer","minutes":1,"increment":0})
start(a, b)
