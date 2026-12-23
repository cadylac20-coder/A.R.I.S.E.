// Browser-client tests: loads the REAL page from a running server into jsdom and drives it
// through its own DOM (clicks, inputs). Needs:  npm install jsdom   and a server on :8765
const { JSDOM } = require("jsdom");
const BASE = process.env.BASE || "http://127.0.0.1:8765";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let n = 0;
const check = (c, label) => { if (!c) throw new Error("FAILED: " + label); n++; console.log("  ✓ " + label); };
async function until(fn, what, ms = 8000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { try { if (fn()) return; } catch (e) {} await sleep(30); }
  throw new Error("TIMEOUT: " + what);
}
const windows = [];
async function open(path = "/") {
  const dom = await JSDOM.fromURL(BASE + path, { runScripts: "dangerously", resources: "usable", pretendToBeVisual: true });
  await until(() => dom.window.document.readyState === "complete" && dom.window.__arise, "page load");
  dom.window.prompt = () => null;           // jsdom has no prompt(); the copy-link fallback uses it
  windows.push(dom); return dom.window;
}
const $ = (w, id) => w.document.getElementById(id);
const sq = (w, name) => w.document.querySelector(`[data-sq="${name}"]`);
const glyph = (w, name) => sq(w, name).querySelector(".pc").textContent.replace("\uFE0E", "");
const st = (w) => w.__arise.state;
const click = (w, name) => sq(w, name).click();
async function move(w, a, b, other, label) {
  click(w, a); click(w, b);
  const ply = st(other).ply + 1;
  await until(() => st(other).ply >= ply && st(w).ply >= ply, label || `${a}${b} reaches both players`);
  await sleep(40);
}

(async () => {
  console.log("== the page is served at / and starts on the lobby ==");
  const A = await open("/");
  check(A.document.title.includes("A.R.I.S.E."), "GET / returns the game page");
  check($(A, "game").hidden && !$(A, "lobby").hidden, "lobby shown first, game hidden");

  console.log("== create a room (with a hostile name) ==");
  $(A, "name").value = '<img src=x onerror="window.__xss=1">Alice';
  $(A, "color").value = "white"; $(A, "clock").value = "fischer:5:3";
  $(A, "btn-create").click();
  await until(() => !$(A, "game").hidden && st(A), "A enters the room");
  const code = st(A).code;
  check(/^[A-Z2-9]{4}$/.test(code) && $(A, "room-code").textContent === code, `room ${code} created, code shown`);
  check(A.document.querySelectorAll("img").length === 0 && A.__xss === undefined, "HTML in a player name is NOT executed or injected");
  check($(A, "me-name").textContent.startsWith('<img src=x onerror="') , "…it's displayed as plain text instead");
  check(st(A).status === "waiting" && $(A, "status").textContent.includes("Waiting for an opponent"), "status: waiting for opponent");

  console.log("== invite link: /?room=CODE prefills the join form ==");
  const B = await open("/?room=" + code);
  check($(B, "code").value === code && !$(B, "pane-join").hidden, "invite link opens the Join tab with the code filled in");
  $(B, "name").value = "Bob"; $(B, "btn-join").click();
  await until(() => !$(B, "game").hidden && st(B) && st(B).status === "ready", "B joins");
  check(st(B).you === "black" && st(A).players.black.name === "Bob", "B is black; A sees Bob");
  check(B.document.querySelector("#board").firstChild.dataset.sq === "h1", "black's board is flipped (h1 at top-left)");
  check(A.document.querySelector("#board").firstChild.dataset.sq === "a8", "white's board is not flipped");

  console.log("== ready gate ==");
  check(!$(A, "btn-ready").hidden && !$(B, "btn-ready").hidden, "both see the Ready button");
  $(A, "btn-ready").click();
  await until(() => $(A, "btn-ready").hidden, "A's Ready button hides");
  check(st(A).status === "ready" && $(A, "status").textContent.includes("Bob"), "one Ready doesn't start the game");
  $(B, "btn-ready").click();
  await until(() => st(A).status === "playing" && st(B).status === "playing", "game starts");
  check($(A, "status").textContent === "Your move." && $(B, "status").textContent.startsWith("Waiting for"), "status lines say whose move it is");
  check(!$(A, "btn-resign").hidden && !$(A, "btn-draw").hidden, "Resign / Offer draw appear");

  console.log("== moves by clicking squares ==");
  click(A, "e2");
  check(sq(A, "e2").classList.contains("sel") && sq(A, "e4").classList.contains("dest") && sq(A, "e3").classList.contains("dest"), "selecting e2 highlights e3 and e4");
  check(!sq(A, "d4").classList.contains("dest"), "…and nothing illegal");
  click(A, "e5");                                   // not a legal target → just deselects/does nothing
  check(st(A).ply === 0, "clicking an illegal square sends nothing");
  await move(A, "e2", "e4", B);
  check(glyph(B, "e4") === "\u265F" && sq(B, "e4").querySelector(".pc").classList.contains("w"), "B's board shows the white pawn on e4");
  check(sq(B, "e4").classList.contains("last") && sq(B, "e2").classList.contains("last"), "last move highlighted");
  check(sq(B, "e4").classList.contains("landed"), "opponent's piece gets the landing animation class");
  check(st(B).moves_san.join() === "e4" && $(B, "moves").textContent.includes("1. e4"), "move list updated");
  click(A, "d2");
  check(!sq(A, "d2").classList.contains("sel"), "A can't select pieces on black's turn");
  await move(B, "e7", "e5", A);
  check(glyph(A, "e5") === "\u265F" && sq(A, "e5").querySelector(".pc").classList.contains("b"), "A sees black's e5");
  await move(A, "g1", "f3", B); await move(B, "b8", "c6", A);
  check($(A, "moves").textContent.includes("2. Nf3") && $(A, "moves").textContent.includes("Nc6"), "SAN list correct: 2. Nf3 Nc6");

  console.log("== clocks ==");
  check(/^\d+:\d\d(\.\d)?$/.test($(A, "me-clock").textContent), `clock text formatted (${$(A, "me-clock").textContent})`);
  check($(A, "me-clock").classList.contains("active") && $(B, "opp-clock").classList.contains("active"), "the side to move has the active clock, on both screens");

  console.log("== draw offer / decline ==");
  $(A, "btn-draw").click();
  await until(() => !$(B, "btn-accept").hidden, "B gets Accept/Decline");
  check($(B, "status").textContent.includes("offers a draw") && $(B, "btn-draw").hidden, "B told; Offer button replaced");
  $(B, "btn-decline").click();
  await until(() => $(B, "btn-accept").hidden && st(A).draw_offer_from === null, "offer cleared");
  check($(A, "status").textContent.includes("declined"), "A is told it was declined");

  console.log("== reconnect: the socket dies, the page resumes its seat ==");
  const oldWs = A.__arise.ws;
  oldWs.close();
  await until(() => !$(A, "banner").hidden, "banner appears", 3000);
  check($(A, "banner").textContent.includes("reconnecting"), "A shows a reconnecting banner");
  await until(() => $(A, "banner").hidden && A.__arise.ws && A.__arise.ws !== oldWs && A.__arise.ws.readyState === 1, "A reconnects", 10000);
  await until(() => st(A) && st(A).players.white.connected, "state refreshed");
  check(st(A).you === "white" && st(A).ply === 4, "same seat, game intact after reconnect");
  await move(A, "f1", "c4", B, "moves flow again after the reconnect");

  console.log("== resign needs a second click ==");
  $(A, "btn-resign").click();
  check($(A, "btn-resign").textContent === "Confirm resign?" && st(A).status === "playing", "first click only arms it");
  $(A, "btn-resign").click();
  await until(() => st(A).status === "over" && st(B).status === "over", "game over");
  check($(A, "status").textContent.startsWith("You lose") && $(B, "status").textContent.startsWith("You win"), "result shown to both");
  check(!$(A, "btn-rematch").hidden && $(A, "btn-resign").hidden, "Rematch appears, Resign disappears");
  click(A, "g1"); check(!sq(A, "g1").classList.contains("sel"), "board is dead after game over");

  console.log("== rematch swaps colours and flips the boards ==");
  $(A, "btn-rematch").click();
  await until(() => $(B, "btn-rematch").textContent === "Accept rematch", "B sees the request");
  $(B, "btn-rematch").click();
  await until(() => st(A).status === "ready" && st(A).you === "black", "new game, swapped");
  check(A.document.querySelector("#board").firstChild.dataset.sq === "h1" && B.document.querySelector("#board").firstChild.dataset.sq === "a8", "boards re-oriented");
  check(st(A).moves_san.length === 0 && glyph(A, "e2") === "\u265F", "fresh starting position");

  console.log("== UI states that are hard to reach in a real game (crafted server states) ==");
  const sent = []; A.__arise.ws.send = (d) => sent.push(JSON.parse(d));
  const fake = (over) => ({ ...JSON.parse(JSON.stringify(st(A))), ...over });
  const push = (s) => A.__arise.ws.onmessage({ data: JSON.stringify(s) });
  // promotion
  push(fake({ status: "playing", turn: "black", you: "black", fen: "4k3/8/8/8/8/8/p7/4K3 b - - 0 1", ply: 20,
              legal: ["a2a1q", "a2a1r", "a2a1b", "a2a1n", "e8e7"], last_move: "e1e2", last_move_by: "white", in_check: false }));
  click(A, "a2"); click(A, "a1");
  check(!$(A, "promo").hidden && A.document.querySelectorAll("#promo-pick button").length === 4, "reaching the last rank opens a 4-piece promotion chooser");
  A.document.querySelector('#promo-pick button[data-promo="n"]').click();
  check(sent.some((m) => m.type === "move" && m.uci === "a2a1n") && $(A, "promo").hidden, "choosing a knight sends a2a1n");
  // check highlight
  push(fake({ status: "playing", turn: "white", you: "white", fen: "4k3/8/8/8/8/8/4r3/4K3 w - - 0 1", legal: ["e1e2"], in_check: true, ply: 21 }));
  check(sq(A, "e1").classList.contains("check") && $(A, "status").textContent.startsWith("Check!"), "king in check is highlighted and announced");
  // hazards
  const hz = { ...st(A).hazards, earthquake_enabled: true, black_hole_enabled: true, ice_enabled: true, earthquake_timer: 2, ice_timer: 1, black_hole: { square: 27, remaining: 1 }, ice_squares: [[18, 1], [19, 2]], log: ["EARTHQUAKE! The e-file shifted up."] };
  push(fake({ hazards: hz, ply: 22 }));
  check(sq(A, "d4").classList.contains("hole") && sq(A, "d4").querySelector(".hn").textContent === "1", "black hole drawn on d4 with its remaining-turns counter");
  check(sq(A, "c3").classList.contains("ice") && !sq(A, "c3").classList.contains("ice2") && sq(A, "d3").classList.contains("ice2"), "ice squares drawn; longer-occupied ice is darker");
  check(!$(A, "chaos").hidden && $(A, "chaos-st").textContent.includes("Earthquake in 3 ply") && $(A, "chaos-st").textContent.includes("closes in 1") && $(A, "chaos-log").textContent.includes("EARTHQUAKE"), "Chaos panel shows the three independent countdowns + log");
  // Bronstein clock: the first `increment` seconds don't tick
  push(fake({ hazards: { ...hz, earthquake_enabled: false, black_hole_enabled: false, ice_enabled: false }, ply: 23,
              clock: { enabled: true, mode: "bronstein", increment: 5, initial_seconds: 60, white: 60, black: 60, active: "white", running: true, elapsed: 3 } }));
  A.__arise.state; await sleep(150);
  check($(A, "me-clock").textContent === "1:00", `Bronstein: 3s into the turn the clock still reads 1:00 (${$(A, "me-clock").textContent})`);
  push(fake({ ply: 24, clock: { enabled: true, mode: "fischer", increment: 5, initial_seconds: 60, white: 60, black: 60, active: "white", running: true, elapsed: 8 } }));
  await sleep(150);
  check(["0:51", "0:52"].includes($(A, "me-clock").textContent), `Fischer: 8s elapsed counts down normally (${$(A, "me-clock").textContent})`);
  push(fake({ ply: 25, clock: { enabled: true, mode: "fischer", increment: 0, initial_seconds: 60, white: 4.2, black: 60, active: "black", running: false, elapsed: 0 } }));
  check($(A, "me-clock").textContent === "0:04.2" && $(A, "me-clock").classList.contains("low"), "under 10s shows tenths and turns red");
  push(fake({ ply: 26, clock: { enabled: false, mode: null, increment: 0, initial_seconds: 0, white: 0, black: 0, active: "white", running: false, elapsed: 0 } }));
  check($(A, "me-clock").textContent === "--:--", "no-clock room shows --:--");

  console.log("== lobby errors, theme, leave ==");
  const E = await open("/");
  $(E, "tab-join").click(); $(E, "code").value = "zz9z"; $(E, "code").dispatchEvent(new E.Event("input"));
  check($(E, "code").value === "ZZ9Z", "room code input is upper-cased and filtered");
  $(E, "btn-join").click();
  await until(() => $(E, "lobby-status").textContent.includes("No room"), "unknown room error shown");
  check(!$(E, "lobby").hidden, "stays in the lobby after a failed join");
  $(E, "code").value = ""; $(E, "btn-join").click();
  check($(E, "lobby-status").textContent.includes("Type the room code"), "empty code is caught client-side");
  const t0 = A.document.body.dataset.theme; $(A, "btn-theme").click();
  check(A.document.body.dataset.theme !== t0, "theme button cycles the board theme");
  A.__arise.ws.send = WebSocket_send_restore(A);
  $(B, "btn-leave").click();
  check(!$(B, "lobby").hidden && $(B, "game").hidden, "Leave room returns to the lobby");

  console.log("== chaos room: both browsers see the identical server-rolled board ==");
  const C = await open("/"); $(C, "name").value = "Cara"; $(C, "color").value = "white"; $(C, "clock").value = "none";
  $(C, "hz-quake").checked = true; $(C, "hz-hole").checked = true; $(C, "hz-ice").checked = true; $(C, "btn-create").click();
  await until(() => st(C), "C in room");
  const D = await open("/?room=" + st(C).code); $(D, "name").value = "Dan"; $(D, "btn-join").click();
  await until(() => st(D) && st(D).status === "ready", "D joined");
  $(C, "btn-ready").click(); $(D, "btn-ready").click();
  await until(() => st(C).status === "playing" && st(D).status === "playing", "chaos game on");
  check(!$(D, "chaos").hidden, "joiner sees the Chaos panel (room settings, not their own)");
  await move(C, "e2", "e4", D); await move(D, "e7", "e5", C); await move(C, "g1", "f3", D); await move(D, "b8", "c6", C); await move(C, "f1", "c4", D);
  const boardOf = (w) => [...w.document.querySelectorAll(".sq")].map((e) => e.dataset.sq + ":" + e.querySelector(".pc").textContent).sort().join("|");
  check(boardOf(C) === boardOf(D), "all 64 squares identical on both browsers after hazards fired");
  check(C.document.querySelectorAll(".sq.hole").length === 1 && D.document.querySelectorAll(".sq.hole").length === 1 && C.document.querySelector(".sq.hole").dataset.sq === D.document.querySelector(".sq.hole").dataset.sq, "same black hole on both");
  check(C.document.querySelectorAll(".sq.ice").length === D.document.querySelectorAll(".sq.ice").length && C.document.querySelectorAll(".sq.ice").length >= 1, "same ice squares on both");
  check($(C, "chaos-log").textContent.includes("BLACK HOLE") && $(C, "chaos-log").textContent === $(D, "chaos-log").textContent, "identical hazard log");

  console.log(`\nALL ${n} BROWSER-CLIENT CHECKS PASSED`);
  windows.forEach((d) => d.window.close());
  process.exit(0);
})().catch((e) => { console.error("\n" + e.message); windows.forEach((d) => { try { d.window.close(); } catch (x) {} }); process.exit(1); });

function WebSocket_send_restore(w) { return w.WebSocket.prototype.send.bind(w.__arise.ws); }
