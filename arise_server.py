"""
arise_server.py — A.R.I.S.E. multiplayer server (FastAPI + WebSockets)

The SERVER is authoritative for everything that must not diverge between the
two players: move legality, both clocks, the Chaos hazards (their dice rolls
happen here once, then the result is broadcast), game-over detection, draws
and resignations. Clients only render what they are told and send intents.

Run locally:
    pip install -r requirements-server.txt
    uvicorn arise_server:app --reload --port 8000        # ws://localhost:8000/ws

Deploy on Render (Web Service):
    Build command : pip install -r requirements-server.txt
    Start command : uvicorn arise_server:app --host 0.0.0.0 --port $PORT
    Health check  : /health
    (arise_core.py must sit next to this file in the repo.)

Wire protocol: JSON text frames over one WebSocket at /ws.

  client -> server
    {"type":"create","name":..,"color":"white|black|random",
        "clock":{"mode":"fischer|bronstein|null","minutes":10,"increment":5},
        "hazards":{"earthquake":bool,"black_hole":bool,"ice":bool}}
    {"type":"join","code":"ABCD","name":..}
    {"type":"rejoin","code":..,"token":..}
    {"type":"ready"} {"type":"move","uci":"e2e4"} {"type":"resign"}
    {"type":"draw_offer"} {"type":"draw_accept"} {"type":"draw_decline"}
    {"type":"rematch"} {"type":"leave"} {"type":"ping"}

  server -> client
    {"type":"created"|"joined","code":..,"token":..,"you":"white|black"}
    {"type":"state", ...full snapshot, see build_state()...}
    {"type":"error","code":..,"message":..}
    {"type":"opponent_joined"|"opponent_left"|"opponent_reconnected","name":..}
    {"type":"draw_offered"|"draw_declined"} {"type":"pong"}
"""

import asyncio
import collections
import json
import os
import random
import re
import secrets
import time
from contextlib import asynccontextmanager
from typing import Optional

import chess
from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse

from arise_core import ChessClock, ChaosHazards

PROTOCOL_VERSION = 1
MAX_ROOMS         = 300
MAX_MSG_CHARS     = 2048
ROOM_IDLE_TTL     = 60 * 60     # drop rooms nobody has touched for an hour
EMPTY_ROOM_TTL    = 10 * 60     # drop rooms with no connected player after 10 min
ABANDON_AFTER     = 180         # a player gone this long mid-game forfeits
RATE_LIMIT_MSGS   = 20          # per connection, per second
CODE_ALPHABET     = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I lookalikes


def color_name(c: bool) -> str:
    return "white" if c == chess.WHITE else "black"


def clean_name(raw) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(raw or "")).strip()[:20]
    return name or "Player"


# ══════════════════════════════════════════════════════════════════════════
# MODEL
# ══════════════════════════════════════════════════════════════════════════

class Player:
    def __init__(self, name: str, color: bool):
        self.name = name
        self.color = color
        self.token = secrets.token_urlsafe(16)
        self.ws: Optional[WebSocket] = None
        self.ready = False
        self.disconnected_at: Optional[float] = None

    @property
    def connected(self) -> bool:
        return self.ws is not None


class Room:
    def __init__(self, code: str, clock_cfg: dict, hazard_cfg: dict):
        self.code = code
        self.players = {chess.WHITE: None, chess.BLACK: None}
        self.clock_cfg = clock_cfg
        self.hazard_cfg = hazard_cfg
        self.touched = time.time()
        self.reset_game()

    def reset_game(self):
        c = self.clock_cfg
        self.board = chess.Board()
        self.clock = ChessClock(c["minutes"], c["increment"], c["mode"])
        self.hazards = ChaosHazards()
        self.hazards.earthquake_enabled = self.hazard_cfg["earthquake"]
        self.hazards.black_hole_enabled = self.hazard_cfg["black_hole"]
        self.hazards.ice_enabled        = self.hazard_cfg["ice"]
        self.status = "ready" if all(self.players.values()) else "waiting"
        self.moves_uci: list = []
        self.moves_san: list = []
        self.last_move: Optional[str] = None
        self.last_move_by: Optional[str] = None
        self.result: Optional[str] = None
        self.reason: Optional[str] = None
        self.draw_offer_from: Optional[bool] = None
        self.rematch: set = set()
        for p in self.players.values():
            if p:
                p.ready = False

    def opponent_of(self, player: Player) -> Optional[Player]:
        return self.players[not player.color]

    def seated(self):
        return [p for p in self.players.values() if p]

    def any_connected(self) -> bool:
        return any(p.connected for p in self.seated())


rooms: dict = {}


class Conn:
    """Per-WebSocket context."""
    def __init__(self):
        self.room: Optional[Room] = None
        self.player: Optional[Player] = None
        self.msg_times = collections.deque(maxlen=RATE_LIMIT_MSGS)


# ══════════════════════════════════════════════════════════════════════════
# SENDING
# ══════════════════════════════════════════════════════════════════════════

async def send(ws: WebSocket, obj: dict):
    try:
        await ws.send_text(json.dumps(obj, separators=(",", ":")))
    except Exception:
        pass   # the receive loop notices dead sockets and cleans up


async def send_error(ws: WebSocket, code: str, message: str):
    await send(ws, {"type": "error", "code": code, "message": message})


def build_state(room: Room, viewer: Optional[Player]) -> dict:
    def pinfo(color):
        p = room.players[color]
        if p is None:
            return None
        return {"name": p.name, "connected": p.connected, "ready": p.ready}

    legal = []
    if viewer is not None and room.status == "playing" and room.board.turn == viewer.color:
        legal = [m.uci() for m in room.board.legal_moves]
    try:
        in_check = room.board.is_check()
    except Exception:
        in_check = False

    return {
        "type": "state",
        "protocol": PROTOCOL_VERSION,
        "code": room.code,
        "you": color_name(viewer.color) if viewer else None,
        "status": room.status,                       # waiting | ready | playing | over
        "fen": room.board.fen(),
        "legal": legal,                              # UCI moves available to YOU right now
        "in_check": in_check,
        "turn": color_name(room.board.turn),
        "ply": len(room.moves_uci),
        "moves_san": room.moves_san,
        "moves_uci": room.moves_uci,
        "last_move": room.last_move,
        "last_move_by": room.last_move_by,
        "clock": room.clock.to_dict(),
        "hazards": room.hazards.to_dict(),
        "players": {"white": pinfo(chess.WHITE), "black": pinfo(chess.BLACK)},
        "result": room.result,
        "reason": room.reason,
        "draw_offer_from": None if room.draw_offer_from is None else color_name(room.draw_offer_from),
        "rematch": {"white": chess.WHITE in room.rematch, "black": chess.BLACK in room.rematch},
    }


async def broadcast_state(room: Room):
    for p in room.seated():
        if p.ws is not None:
            await send(p.ws, build_state(room, p))


async def notify_opponent(room: Room, player: Player, obj: dict):
    opp = room.opponent_of(player)
    if opp and opp.ws is not None:
        await send(opp.ws, obj)


# ══════════════════════════════════════════════════════════════════════════
# GAME RULES
# ══════════════════════════════════════════════════════════════════════════

def finish(room: Room, result: str, reason: str):
    room.clock.freeze()
    room.status = "over"
    room.result = result
    room.reason = reason
    room.draw_offer_from = None
    room.rematch.clear()


def win_for(color: bool) -> str:
    return "1-0" if color == chess.WHITE else "0-1"


def check_game_end(room: Room):
    """Set room.status to 'over' if the game just ended."""
    # A king eaten by a hazard is an authoritative loss — python-chess's own
    # checkmate logic has no concept of "your king fell into a black hole".
    if room.hazards.king_lost_color is not None:
        finish(room, win_for(not room.hazards.king_lost_color), "king_lost")
        return
    b = room.board
    if b.is_checkmate():
        finish(room, win_for(not b.turn), "checkmate")
    elif b.is_stalemate():
        finish(room, "1/2-1/2", "stalemate")
    elif b.is_insufficient_material():
        finish(room, "1/2-1/2", "insufficient_material")
    elif not room.hazards.any_enabled:
        # Repetition/75-move rules assume the position evolved only by legal
        # moves, which isn't true once hazards are rearranging the board.
        if b.is_fivefold_repetition():
            finish(room, "1/2-1/2", "repetition")
        elif b.is_seventyfive_moves():
            finish(room, "1/2-1/2", "seventyfive_moves")


async def apply_move(room: Room, player: Player, move: chess.Move):
    board = room.board
    san = board.san(move)
    board.push(move)
    room.moves_uci.append(move.uci())
    room.moves_san.append(san)
    room.last_move = move.uci()
    room.last_move_by = color_name(player.color)
    room.draw_offer_from = None          # an offer lapses once a move is played

    room.clock.complete_move()           # Fischer increment / Bronstein refund
    room.hazards.on_move_played(board)   # the one-and-only hazard dice roll
    check_game_end(room)
    if room.status == "playing":
        room.clock.start_turn(board.turn)
    await broadcast_state(room)


def free_color(room: Room) -> Optional[bool]:
    for color, p in room.players.items():
        if p is None:
            return color
    return None


def parse_clock(cfg) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    mode = cfg.get("mode")
    if mode not in ("fischer", "bronstein"):
        return {"mode": None, "minutes": 0, "increment": 0}
    try:
        minutes = max(1, min(180, int(cfg.get("minutes", 10))))
        increment = max(0, min(60, int(cfg.get("increment", 5))))
    except (TypeError, ValueError):
        minutes, increment = 10, 5
    return {"mode": mode, "minutes": minutes, "increment": increment}


def parse_hazards(cfg) -> dict:
    cfg = cfg if isinstance(cfg, dict) else {}
    return {k: bool(cfg.get(k, False)) for k in ("earthquake", "black_hole", "ice")}


def new_code() -> str:
    for _ in range(50):
        code = "".join(random.choice(CODE_ALPHABET) for _ in range(4))
        if code not in rooms:
            return code
    return "".join(random.choice(CODE_ALPHABET) for _ in range(6))


# ══════════════════════════════════════════════════════════════════════════
# MESSAGE HANDLERS
# ══════════════════════════════════════════════════════════════════════════

async def attach(ws: WebSocket, ctx: Conn, room: Room, player: Player):
    player.ws = ws
    player.disconnected_at = None
    ctx.room, ctx.player = room, player
    room.touched = time.time()


async def h_create(ws, ctx, msg):
    if ctx.room:
        return await send_error(ws, "already_in_room", "Leave your current room first.")
    if len(rooms) >= MAX_ROOMS:
        return await send_error(ws, "server_full", "The server is full — try again later.")
    pref = msg.get("color", "random")
    color = (chess.WHITE if pref == "white" else chess.BLACK if pref == "black"
             else random.choice([chess.WHITE, chess.BLACK]))
    room = Room(new_code(), parse_clock(msg.get("clock")), parse_hazards(msg.get("hazards")))
    player = Player(clean_name(msg.get("name")), color)
    room.players[color] = player
    room.reset_game()
    rooms[room.code] = room
    await attach(ws, ctx, room, player)
    await send(ws, {"type": "created", "code": room.code, "token": player.token,
                    "you": color_name(color), "protocol": PROTOCOL_VERSION})
    await broadcast_state(room)


async def h_join(ws, ctx, msg):
    if ctx.room:
        return await send_error(ws, "already_in_room", "Leave your current room first.")
    code = str(msg.get("code", "")).strip().upper()
    room = rooms.get(code)
    if room is None:
        return await send_error(ws, "room_not_found", f"No room with code '{code}'.")
    color = free_color(room)
    if color is None:
        return await send_error(ws, "room_full", "That room already has two players.")
    player = Player(clean_name(msg.get("name")), color)
    room.players[color] = player
    room.reset_game()    # a fresh pairing starts a fresh game (status -> ready)
    await attach(ws, ctx, room, player)
    await send(ws, {"type": "joined", "code": room.code, "token": player.token,
                    "you": color_name(color), "protocol": PROTOCOL_VERSION})
    await notify_opponent(room, player, {"type": "opponent_joined", "name": player.name})
    await broadcast_state(room)


async def h_rejoin(ws, ctx, msg):
    room = rooms.get(str(msg.get("code", "")).strip().upper())
    token = str(msg.get("token", ""))
    player = next((p for p in room.seated() if secrets.compare_digest(p.token, token)), None) if room else None
    if room is None or player is None:
        return await send_error(ws, "room_not_found", "That room no longer exists.")
    old = player.ws
    await attach(ws, ctx, room, player)
    if old is not None and old is not ws:
        try:
            await old.close()
        except Exception:
            pass
    await send(ws, {"type": "joined", "code": room.code, "token": player.token,
                    "you": color_name(player.color), "protocol": PROTOCOL_VERSION,
                    "rejoined": True})
    await notify_opponent(room, player, {"type": "opponent_reconnected", "name": player.name})
    await broadcast_state(room)


async def h_ready(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status == "waiting":
        return await send_error(ws, "no_opponent", "Waiting for an opponent to join.")
    if room.status != "ready":
        return await send_error(ws, "bad_state", "The game has already started.")
    player.ready = True
    if all(p.ready for p in room.seated()) and len(room.seated()) == 2:
        room.status = "playing"
        room.hazards.reset()
        room.clock.start_turn(chess.WHITE)
    await broadcast_state(room)


async def h_move(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status != "playing":
        return await send_error(ws, "game_not_active", "The game isn't in progress.")
    if room.board.turn != player.color:
        await send_error(ws, "not_your_turn", "It's not your turn.")
        return await send(ws, build_state(room, player))
    try:
        move = chess.Move.from_uci(str(msg.get("uci", "")))
    except ValueError:
        return await send_error(ws, "bad_move", "Couldn't read that move.")
    if move not in room.board.legal_moves:
        await send_error(ws, "illegal_move", "Illegal move.")
        return await send(ws, build_state(room, player))     # resync the client
    # The mover may have flagged between watcher ticks — settle that first.
    if room.clock.enabled and room.clock.is_flagged(player.color):
        finish(room, win_for(not player.color), "timeout")
        return await broadcast_state(room)
    await apply_move(room, player, move)


async def h_resign(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status != "playing":
        return await send_error(ws, "game_not_active", "The game isn't in progress.")
    finish(room, win_for(not player.color), "resignation")
    await broadcast_state(room)


async def h_draw_offer(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status != "playing":
        return await send_error(ws, "game_not_active", "The game isn't in progress.")
    if room.draw_offer_from == (not player.color):      # they already offered: that's an acceptance
        finish(room, "1/2-1/2", "draw_agreed")
    else:
        room.draw_offer_from = player.color
        await notify_opponent(room, player, {"type": "draw_offered", "by": color_name(player.color)})
    await broadcast_state(room)


async def h_draw_accept(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status != "playing" or room.draw_offer_from != (not player.color):
        return await send_error(ws, "no_offer", "There's no draw offer to accept.")
    finish(room, "1/2-1/2", "draw_agreed")
    await broadcast_state(room)


async def h_draw_decline(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status != "playing" or room.draw_offer_from != (not player.color):
        return await send_error(ws, "no_offer", "There's no draw offer to decline.")
    room.draw_offer_from = None
    await notify_opponent(room, player, {"type": "draw_declined"})
    await broadcast_state(room)


async def h_rematch(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status != "over":
        return await send_error(ws, "bad_state", "Rematch is only available after a game ends.")
    room.rematch.add(player.color)
    if len(room.seated()) == 2 and room.rematch == {chess.WHITE, chess.BLACK}:
        # Swap colours for the rematch
        w, b = room.players[chess.WHITE], room.players[chess.BLACK]
        w.color, b.color = chess.BLACK, chess.WHITE
        room.players = {chess.WHITE: b, chess.BLACK: w}
        room.reset_game()
    await broadcast_state(room)


async def h_leave(ws, ctx, msg):
    room, player = ctx.room, ctx.player
    if room.status == "playing":
        finish(room, win_for(not player.color), "resignation")
    await detach_player(room, player)
    ctx.room = ctx.player = None
    await send(ws, {"type": "left"})


HANDLERS = {
    "create": h_create, "join": h_join, "rejoin": h_rejoin,
    "ready": h_ready, "move": h_move, "resign": h_resign,
    "draw_offer": h_draw_offer, "draw_accept": h_draw_accept,
    "draw_decline": h_draw_decline, "rematch": h_rematch, "leave": h_leave,
}
NEEDS_ROOM = set(HANDLERS) - {"create", "join", "rejoin"}


async def detach_player(room: Room, player: Player):
    """Remove a player from the room entirely (they chose to leave)."""
    opponent = room.opponent_of(player)
    room.players[player.color] = None
    player.ws = None
    if not room.seated():
        rooms.pop(room.code, None)
        return
    if room.status != "over":
        room.reset_game()               # remaining player waits for a new opponent
    else:
        room.rematch.clear()
    if opponent:
        await send(opponent.ws, {"type": "opponent_left", "name": player.name}) if opponent.ws else None
    await broadcast_state(room)


async def dispatch(ws: WebSocket, ctx: Conn, msg: dict):
    t = msg.get("type")
    if t == "ping":
        return await send(ws, {"type": "pong"})
    handler = HANDLERS.get(t)
    if handler is None:
        return await send_error(ws, "unknown_type", f"Unknown message type '{t}'.")
    if t in NEEDS_ROOM and ctx.room is None:
        return await send_error(ws, "not_in_room", "Join or create a room first.")
    if ctx.room:
        ctx.room.touched = time.time()
    await handler(ws, ctx, msg)


async def on_disconnect(ws: WebSocket, ctx: Conn):
    room, player = ctx.room, ctx.player
    if room is None or player is None or player.ws is not ws:
        return     # already left, or replaced by a newer connection (rejoin)
    player.ws = None
    player.disconnected_at = time.time()
    room.touched = time.time()
    await notify_opponent(room, player, {"type": "opponent_left", "name": player.name})
    await broadcast_state(room)


# ══════════════════════════════════════════════════════════════════════════
# BACKGROUND WATCHER — flag falls, abandonment, stale-room cleanup
# ══════════════════════════════════════════════════════════════════════════

async def watcher():
    last_cleanup = 0.0
    while True:
        await asyncio.sleep(0.25)
        now = time.time()
        for room in list(rooms.values()):
            if room.status != "playing":
                continue
            clock = room.clock
            if clock.enabled and clock.running and clock.is_flagged(clock.active_color):
                flagged = clock.active_color
                clock.remaining[flagged] = 0.0
                finish(room, win_for(not flagged), "timeout")
                await broadcast_state(room)
                continue
            for p in room.seated():
                if not p.connected and p.disconnected_at and now - p.disconnected_at > ABANDON_AFTER:
                    finish(room, win_for(not p.color), "abandonment")
                    await broadcast_state(room)
                    break
        if now - last_cleanup > 30:
            last_cleanup = now
            for code, room in list(rooms.items()):
                idle = now - room.touched
                if idle > ROOM_IDLE_TTL or (not room.any_connected() and idle > EMPTY_ROOM_TTL):
                    rooms.pop(code, None)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(watcher())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="A.R.I.S.E. multiplayer", lifespan=lifespan)


_HERE = os.path.dirname(os.path.abspath(__file__))


def find_web_page():
    """index.html may live in a web/ folder OR right next to this file —
    whichever is easier for you to commit."""
    for candidate in (os.path.join(_HERE, "web", "index.html"), os.path.join(_HERE, "index.html")):
        if os.path.exists(candidate):
            return candidate
    return None


@app.get("/")
def index():
    """The browser client — so your Render URL *is* the game link."""
    page = find_web_page()
    if page:
        return FileResponse(page, media_type="text/html", headers={"Cache-Control": "no-cache"})
    return info()


@app.get("/info")
def info():
    return {"service": "A.R.I.S.E. multiplayer", "protocol": PROTOCOL_VERSION,
            "rooms": len(rooms), "websocket": "/ws"}


@app.get("/health")
def health():
    return {"ok": True}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    ctx = Conn()
    try:
        while True:
            raw = await ws.receive_text()
            now = time.time()
            ctx.msg_times.append(now)
            if len(ctx.msg_times) == RATE_LIMIT_MSGS and now - ctx.msg_times[0] < 1.0:
                await send_error(ws, "rate_limited", "Slow down.")
                continue
            if len(raw) > MAX_MSG_CHARS:
                await send_error(ws, "message_too_large", "Message too large.")
                continue
            try:
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    raise ValueError
            except ValueError:
                await send_error(ws, "bad_json", "Messages must be JSON objects.")
                continue
            try:
                await dispatch(ws, ctx, msg)
            except Exception as exc:   # never let one bad message kill the socket
                await send_error(ws, "server_error", f"Internal error: {type(exc).__name__}")
    except Exception:
        pass   # WebSocketDisconnect and friends
    finally:
        await on_disconnect(ws, ctx)
