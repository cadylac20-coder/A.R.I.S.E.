import os
import sys, time, json, asyncio
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import chess
exec(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'test_server.py')).read().split('print("== create / join / ready ==")')[0])   # reuse TC/check helpers

print("== disconnect + rejoin keeps the seat ==")
a, b, code, tok = new_game()
start(a, b)
a.send(type="move", uci="d2d4"); b.state(lambda s: s["ply"] == 1)
a.close()                                                    # white drops
check(b.wait("opponent_left")["name"] == "Alice", "opponent notified of the drop")
check(b.state(lambda s: s["players"]["white"]["connected"] is False) is not None, "state shows white disconnected")
a2 = TC(); a2.send(type="rejoin", code=code, token=tok)
j = a2.wait("joined")
check(j.get("rejoined") and j["you"] == "white", "rejoin with token restores the seat")
st = a2.state(lambda s: s["ply"] == 1)
check(st["moves_san"] == ["d4"] and st["status"] == "playing", "full game state restored")
check(b.wait("opponent_reconnected") is not None, "opponent told white is back")
a3 = TC(); a3.send(type="rejoin", code=code, token="wrong")
check(a3.wait("error")["code"] == "room_not_found", "wrong token refused")
a3.close()
# a second connection stealing the seat with the right token kicks the first
a4 = TC(); a4.send(type="rejoin", code=code, token=tok); a4.wait("joined")
time.sleep(0.3)
check(a2.dead, "stealing the seat with the token closes the old socket")
for c in (a2, a4, b): c.close()

print("== hazard room: server rolls the dice, both clients get the same board ==")
a, b, code, _ = new_game(hazards={"earthquake": True, "black_hole": True, "ice": True})
start(a, b)
moves = ["g1f3","g8f6","b1c3","b8c6","e2e3"]     # 5 plies -> all three hazards fire on ply 5
for i, uci in enumerate(moves):
    (a if i % 2 == 0 else b).send(type="move", uci=uci); a.state(lambda s, n=i+1: s["ply"] == n)
sa = a.state(lambda s: s["ply"] == 5, timeout=1) if False else None
time.sleep(0.2)
latest = lambda c: [m for m in c.msgs if m["type"] == "state"][-1]
la, lb = latest(a), latest(b)
check(la["fen"] == lb["fen"], "both players receive the identical hazard-altered board")
check(la["hazards"]["log"] == lb["hazards"]["log"] and len(la["hazards"]["log"]) >= 3, "hazard events logged (>=3 fired on ply 5)")
check(any("EARTHQUAKE" in l for l in la["hazards"]["log"]) and any("BLACK HOLE" in l for l in la["hazards"]["log"]) and any("ICE" in l for l in la["hazards"]["log"]), "earthquake + black hole + ice all fired independently")
a.close(); b.close()

print("== hazard room: only enabled hazards fire ==")
a, b, code, _ = new_game(hazards={"earthquake": False, "black_hole": False, "ice": True})
start(a, b)
for i, uci in enumerate(moves):
    (a if i % 2 == 0 else b).send(type="move", uci=uci); a.state(lambda s, n=i+1: s["ply"] == n)
time.sleep(0.2)
log = latest(a)["hazards"]["log"]
check(len(log) == 1 and "ICE" in log[0], "ice-only room produced only an ice event")
a.close(); b.close()

print("== leave mid-game = resignation; seat frees for a new opponent ==")
a, b, code, _ = new_game()
start(a, b)
a.send(type="leave"); a.wait("left")
sb = b.state(lambda s: s["status"] == "over")
check(sb["reason"] == "resignation" and sb["result"] == "0-1", "leaving mid-game counts as a resignation")
c = TC(); c.send(type="join", code=code, name="Carol")
check(c.wait("joined")["you"] == "white", "freed seat can be taken by a new player")
for x in (a, b, c): x.close()

print("== validation / abuse ==")
w = TC()
w.raw("not json");                         check(w.wait("error")["code"] == "bad_json", "bad JSON handled")
w.send(type="move", uci="e2e4");           check(w.wait("error")["code"] == "not_in_room", "move without a room refused")
w.send(type="nope");                       check(w.wait("error")["code"] == "unknown_type", "unknown message type refused")
w.send(type="join", code="ZZZZ", name="x");check(w.wait("error")["code"] == "room_not_found", "unknown room refused")
w.raw("x" * 5000);                         check(w.wait("error")["code"] == "message_too_large", "oversized message refused")
w.send(type="create", name="  \x00Eve\n ", clock={"mode":"fischer","minutes":9999,"increment":-4}, hazards="junk")
c = w.wait("created"); st = w.state()
check(st["players"][c["you"]]["name"] == "Eve", "name sanitised")
check(st["clock"]["initial_seconds"] == 180 * 60 and st["clock"]["increment"] == 0, "clock values clamped")
check(st["hazards"]["ice_enabled"] is False, "junk hazard config ignored")
w.send(type="join", code="AAAA", name="x"); check(w.wait("error")["code"] == "already_in_room", "can't join while already seated")
for _ in range(30): w.send(type="ping")
check(any(m.get("code") == "rate_limited" for m in (time.sleep(0.3) or w.msgs)), "message flood rate-limited")
w.close()
print(f"\nALL {ok} CHECKS PASSED (live-server part 2)")
