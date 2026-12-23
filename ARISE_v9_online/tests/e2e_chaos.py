import os, sys, time, random
os.environ["SDL_VIDEODRIVER"] = "dummy"; os.environ["SDL_AUDIODRIVER"] = "dummy"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import chess, pygame
import A_R_I_S_E_v9 as arise
arise.save_online_config = lambda cfg: None

def pump(apps, secs=0.3):
    end = time.time() + secs
    while time.time() < end:
        for a in apps: a._poll_network(); a._update_animation()
        time.sleep(0.01)
def until(cond, apps, what, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        pump(apps, 0.05)
        if cond(): return
    raise AssertionError("TIMEOUT: " + what)
n = 0
def check(c, label):
    global n; assert c, "FAILED: " + label; n += 1; print("  ✓", label, flush=True)
def mk(name):
    a = arise.AriseApp(); a.lobby_inputs["server"].text = "localhost:8765"; a.lobby_inputs["name"].text = name; return a

A, B = mk("Alice"), mk("Bob"); apps = [A, B]

print("== creator's settings become the room's settings ==")
for act in ("toggle_earthquake", "toggle_black_hole", "toggle_ice"): A.handle_button(act)
while arise.CLOCK_PRESETS[A.clock_preset_index][0] != "Bronstein 5+3":
    A.handle_button("cycle_clock")
check(not B.hazards.any_enabled, "B starts with every hazard OFF locally")
A.lobby_color = "white"; A._lobby_submit("create"); until(lambda: A.online, apps, "A in room")
B.lobby_inputs["code"].text = A.online["code"]; B._lobby_submit("join"); until(lambda: B.online, apps, "B in room")
A.handle_button("net_ready"); B.handle_button("net_ready"); until(lambda: A.match_started and B.match_started, apps, "start")
check(B.hazards.earthquake_enabled and B.hazards.black_hole_enabled and B.hazards.ice_enabled, "B adopts the room's hazard settings")
check(B.game_clock.mode == "bronstein" and B.game_clock.initial_seconds == 300 and B.game_clock.increment == 3, "B adopts the room's clock (Bronstein 5+3)")
check(not any(b.action.startswith("toggle_") and "earth" in b.action for b in B.buttons), "hazard toggles are hidden online")

print("== 12 plies of random legal moves: boards, hazards and logs stay identical ==")
random.seed(3)
plies = 0
while plies < 12:
    mover = A if A.engine.board.turn == A.human_color else B
    if A.hazards.king_lost_color is not None or A.online["status"] == "over": break
    mv = random.choice(list(mover.engine.board.legal_moves))
    before = len(A.engine.san_history)
    if not mover.attempt_move(mv.from_square, mv.to_square, animate=False): break
    until(lambda: len(A.engine.san_history) == before + 1 == len(B.engine.san_history) and not A._net_awaiting_ack and not B._net_awaiting_ack, apps, f"ply {plies+1} synced")
    pump(apps, 0.3)         # let slide animations finish
    plies += 1
    assert A.engine.board.fen() == B.engine.board.fen(), f"board diverged at ply {plies}"
    assert A.hazards.log == B.hazards.log, "hazard log diverged"
print(f"  ({plies} plies played)")
check(A.engine.board.fen() == B.engine.board.fen(), "final boards identical on both clients")
check(A.hazards.log == B.hazards.log and len(A.hazards.log) > 0, f"identical hazard logs ({len(A.hazards.log)} entries): {A.hazards.log[-1][:50]}")
check(A.hazards.black_hole == B.hazards.black_hole and A.hazards.ice_squares.keys() == B.hazards.ice_squares.keys(), "same black hole + ice squares")
check(A.hazards.earthquake_timer == B.hazards.earthquake_timer, "hazard countdowns match")
check(abs(A.game_clock.get_display_time(chess.WHITE) - B.game_clock.get_display_time(chess.WHITE)) < 1.0, "clocks agree within a second")
for app in apps: app._render()
check(True, "hazard overlays + chaos log render on both")

print("== a hazard that kills a king ends the game for both ==")
over = A.online["status"] == "over"
if not over:
    for _ in range(60):          # keep playing until the board eats a king (it usually does)
        if A.online["status"] == "over": break
        mover = A if A.engine.board.turn == A.human_color else B
        legal = list(mover.engine.board.legal_moves)
        if not legal: break
        mv = random.choice(legal); before = len(A.engine.san_history)
        if not mover.attempt_move(mv.from_square, mv.to_square, animate=False): break
        until(lambda: (len(A.engine.san_history) > before and len(B.engine.san_history) > before) or A.online["status"] == "over", apps, "sync", 6)
        until(lambda: A.animation is None and B.animation is None, apps, "slides finished", 3)
pump(apps, 0.5)
check(A.online["status"] == B.online["status"] == "over", f"both clients show game over ({A.online['reason']})")
check(A.status_message.split()[0] in ("You",) and B.status_message.split()[0] in ("You",), f"result lines: {A.status_message!r} / {B.status_message!r}")
A.handle_mouse_down((100, 100), 1); check(A.selected_square is None, "board frozen")

print("== leaving restores the creator's offline settings ==")
A.handle_button("net_leave")
check(A.hazards.earthquake_enabled and A.hazards.black_hole_enabled and A.hazards.ice_enabled, "A's offline hazard toggles restored")
check(A.btn_quake.label == "Quake: ON" and A.btn_hole.label == "Hole: ON" and A.btn_ice.label == "Ice: ON", "toggle buttons show ON again")
check(A.game_clock.mode == "bronstein" and not A.game_clock.running, "A's clock preset restored and stopped")
B.handle_button("net_leave")
check(not B.hazards.any_enabled, "B's hazards go back to OFF (what B had before)")
print(f"\nALL {n} CHAOS-ROOM CHECKS PASSED")
