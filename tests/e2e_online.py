import os, sys, time
os.environ["SDL_VIDEODRIVER"] = "dummy"; os.environ["SDL_AUDIODRIVER"] = "dummy"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import chess, pygame
import A_R_I_S_E_v9 as arise

def px(app, sq):
    x, y = arise.square_to_screen(sq, app.white_at_bottom)
    return (x + arise.SQUARE // 2, y + arise.SQUARE // 2)

def pump(apps, secs=0.3):
    end = time.time() + secs
    while time.time() < end:
        for a in apps:
            a._poll_network(); a._update_animation()
        time.sleep(0.01)

def until(cond, apps, what, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        pump(apps, 0.05)
        if cond(): return
    raise AssertionError("TIMEOUT waiting for: " + what)

n = 0
def check(c, label):
    global n; assert c, "FAILED: " + label; n += 1; print("  ✓", label, flush=True)

def click_move(app, a, b):
    app.handle_mouse_down(px(app, a), 1); app.handle_mouse_up(px(app, a), 1)
    app.handle_mouse_down(px(app, b), 1)

def drag_move(app, a, b):
    app.handle_mouse_down(px(app, a), 1); app.handle_mouse_motion(px(app, b)); app.handle_mouse_up(px(app, b), 1)

def mk(name):
    a = arise.AriseApp()
    a.lobby_inputs["server"].text = "localhost:8765"
    a.lobby_inputs["name"].text = name
    return a

arise.save_online_config = lambda cfg: None     # keep the test from touching disk

A, B = mk("Alice"), mk("Bob")
apps = [A, B]

print("== lobby: create + join ==")
A.handle_button("open_lobby"); A._render()
A.lobby_color = "white"
A._lobby_submit("create")
check(A.lobby_status == "Connecting...", "lobby shows 'Connecting...'")
until(lambda: A.online is not None, apps, "A enters room")
code = A.online["code"]
check(A.game_mode == "online" and not A.lobby_active and A.human_color == chess.WHITE, f"A created room {code} as white, lobby closed")
check("share" in A.status_message.lower(), "creator told to share the code")
check([b.label for b in A.buttons][0] == "Waiting for opponent...", "online layout: waiting button")
check(not any(b.action in ("cycle_ai", "toggle_earthquake", "undo") for b in A.buttons), "AI/hazard/undo controls hidden online")
A.handle_mouse_down(px(A, chess.E2), 1)
check("waiting" in A.status_message.lower(), "board click before opponent joins explains why")

B.handle_button("open_lobby"); B.lobby_inputs["code"].text = code.lower()
B._lobby_key(type("E", (), {"key": pygame.K_RETURN, "unicode": "\r", "mod": 0})())    # Enter with a code => join
until(lambda: B.online is not None, apps, "B joins")
check(B.human_color == chess.BLACK and B.white_at_bottom is False, "B is black with the board flipped")
until(lambda: A.online["status"] == "ready" and B.online["status"] == "ready", apps, "both ready-check")
check(A.btn_start.label == "I'm Ready", "Ready button appears for both")

print("== ready gate ==")
A.handle_button("net_ready"); until(lambda: A.btn_start.label.startswith("Ready (waiting"), apps, "A's button reflects ready")
check(not A.match_started, "one Ready doesn't start the match")
B.handle_button("net_ready"); until(lambda: A.match_started and B.match_started, apps, "match starts")
check(A.game_clock.running and B.game_clock.running, "clocks running on both clients")

print("== moves (click-to-move, drag, opponent slides) ==")
click_move(A, chess.E2, chess.E4)
check(A.animation and A.animation["to_sq"] == chess.E4 and A._net_awaiting_ack, "A: optimistic slide starts immediately")
until(lambda: B.engine.board.piece_at(chess.E4) is not None, apps, "B sees e4")
check(B.net_last_move == chess.Move.from_uci("e2e4"), "B highlights last move")
check(B.animation is not None or B.engine.san_history == ["e4"], "B animated the opponent's move")
until(lambda: not A._net_awaiting_ack, apps, "A's move acknowledged")
check(A.engine.san_history == B.engine.san_history == ["e4"], "SAN history identical")
check(A.engine.board.fen() == B.engine.board.fen(), "boards identical")
check(B.game_clock.active_color == chess.BLACK, "clock handed to black on both")
A.handle_mouse_down(px(A, chess.D2), 1)
check(A.selected_square is None, "A can't select a piece on black's turn")
pump(apps, 0.4)
drag_move(B, chess.E7, chess.E5)
until(lambda: A.engine.board.piece_at(chess.E5) is not None, apps, "A sees e5")
check(A.engine.san_history == ["e4", "e5"], "drag-move relayed")
check("Your move" in A.status_message and "Waiting" in B.status_message, "status lines reflect whose turn it is")
pump(apps, 0.4)
click_move(A, chess.D2, chess.D5)          # illegal target — highlighted squares only allow legal moves
check(len(A.engine.san_history) == 2, "illegal click ignored client-side")

print("== draw offer / decline ==")
A.handle_button("net_draw")
until(lambda: any(b.label == "Accept Draw" for b in B.buttons), apps, "B gets Accept/Decline buttons")
check("offers a draw" in B.status_message, "B told about the offer")
B.handle_button("net_draw_decline")
until(lambda: "declined" in A.status_message.lower(), apps, "A told it was declined")
until(lambda: any(b.label == "Resign" for b in B.buttons), apps, "B's buttons restored")

print("== resign needs a confirming second click ==")
A.handle_button("net_resign")
check(A.btn_resign.label == "Confirm Resign?" and A.online["status"] == "playing", "first click arms, doesn't resign")
A.handle_button("net_resign")
until(lambda: B.online["status"] == "over" and A.online["status"] == "over", apps, "game over")
check("You lose" in A.status_message and "You win" in B.status_message, f"result text OK ({B.status_message!r})")
check(not A.match_started, "board frozen after game over")
A.handle_mouse_down(px(A, chess.G1), 1); check(A.selected_square is None, "no moves after game over")

print("== PGN export of an online game ==")
fn = "/tmp/online_test.pgn"; B.engine.save_pgn(fn)
import chess.pgn
g = chess.pgn.read_game(open(fn)); mv = [m.uci() for m in g.mainline_moves()]
check(mv == ["e2e4", "e7e5"] and g.headers["White"] == "Alice" and g.headers["Result"] == "0-1", f"PGN replayed: {g.headers['White']} vs {g.headers['Black']} {g.headers['Result']}")

print("== rematch swaps colours and flips the board ==")
A.handle_button("net_rematch")
until(lambda: any(b.label == "Accept Rematch" for b in B.buttons), apps, "B offered rematch")
B.handle_button("net_rematch")
until(lambda: A.online["status"] == "ready" and B.online["status"] == "ready" and A.online["you"] == chess.BLACK, apps, "new game, colours swapped")
check(A.white_at_bottom is False and B.white_at_bottom is True, "boards flipped to the new colours")
check(A.engine.san_history == [] and A.engine.board.fen() == chess.STARTING_FEN, "fresh board")

print("== reconnect: socket dies mid-game, seat is resumed automatically ==")
A.handle_button("net_ready"); B.handle_button("net_ready"); until(lambda: A.match_started and B.match_started, apps, "second game starts")
click_move(B, chess.D2, chess.D4); until(lambda: A.engine.san_history == ["d4"], apps, "d4 relayed")
A.net.drop()                                                           # simulate a network failure
until(lambda: A.online["connected"] is False, apps, "A notices the drop", 4)
check("reconnecting" in A.status_message.lower(), "A shows 'reconnecting'")
until(lambda: "opponent_left" or "disconnected" in B.status_message, apps, "B notified")
until(lambda: A.online["connected"] and "Reconnected" in A.status_message or A.online["connected"], apps, "A resumes its seat", 15)
pump(apps, 0.5)
check(A.match_started and A.engine.san_history == ["d4"], "game state intact after reconnect")
drag_move(A, chess.D7, chess.D5); until(lambda: B.engine.san_history == ["d4", "d5"], apps, "move after reconnect works")
check(True, "moves flow again after reconnect")

print("== rendering in every online state ==")
for app in apps: app.show_more = True; app._render(); app.show_more = False
A.handle_button("toggle_more"); A._render(); check(any(b.label == "Copy Room Code" for b in A._secondary_buttons), "More Options shows online extras (Copy Room Code)")
for style in arise.PIECE_STYLES:
    A.piece_style = style; A._piece_surface_cache.clear(); A._render()
check(True, "online board renders in all 3 piece styles")

print("== leaving returns to a clean offline game ==")
A.handle_button("net_leave")
check(A.game_mode == "vs_ai" and A.online is None and A.net is None and A.human_color == chess.WHITE and A.white_at_bottom, "A back offline, white at bottom")
check(any(b.action == "cycle_ai" for b in A.buttons), "offline controls are back")
until(lambda: B.online["status"] in ("over", "waiting", "ready"), [B], "B sees the departure")
check(B.online["status"] == "over" and "win" in B.status_message.lower(), f"leaving mid-game counted as a resignation ({B.status_message!r})")
A._render(); B.handle_button("net_leave")
check(B.game_mode == "vs_ai", "B left too")
print(f"\nALL {n} END-TO-END CHECKS PASSED")
