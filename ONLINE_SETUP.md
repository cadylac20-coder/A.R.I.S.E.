# A.R.I.S.E. — Online Multiplayer Setup

## What's in the box

| File | Runs on | Purpose |
|---|---|---|
| `A_R_I_S_E_v9.py` | your PC | the game (adds **Play Online**) |
| `arise_net.py` | your PC | background WebSocket client + auto-reconnect |
| `arise_core.py` | **both** | `ChessClock` + `ChaosHazards` (no pygame, shared with the server) |
| `arise_server.py` | Render | FastAPI WebSocket server (also serves the web page) |
| `index.html` | Render | **the browser version of the game** — your Render URL is the link |
| `requirements-server.txt` / `requirements-client.txt` | | dependencies |
| `tests/` | dev | 157 automated checks (`bash tests/run_all_tests.sh`; the browser suite needs `npm install jsdom`) |

The game needs `arise_core.py` and `arise_net.py` **in the same folder** as `A_R_I_S_E_v9.py`.

## Play in the browser (no install)

Once the server is deployed, **your Render URL is the game link**: open `https://<your-service>.onrender.com/` on any phone or computer, enter a name, create a room or join one. After creating a room, press **Copy invite link** and send it to a friend — it looks like `https://<your-service>.onrender.com/?room=ABCD` and opens straight on the Join screen. Browser players and desktop (pygame) players can share a room.

The page is one self-contained file, `index.html`. Put it next to `arise_server.py` (or inside a `web/` folder — the server looks in both) and commit it with the rest.

The browser version has: create/join, Fischer/Bronstein clocks, all three Chaos hazards, draw / resign (two-click) / rematch, auto-reconnect and 3 board themes. It does **not** have the desktop extras: the AI opponent, Stockfish, sandbox, FEN import, piece styles or Vision Mode.

## 1. Try it locally (2 minutes)

```bash
pip install -r requirements-server.txt
uvicorn arise_server:app --port 8000          # terminal 1  → also open http://localhost:8000 in a browser
```
```bash
pip install -r requirements-client.txt
python A_R_I_S_E_v9.py                        # terminal 2 and 3 → two game windows
```
In window 1: **Play Online** → server `localhost:8000` → **Create Room** → a 4-letter code appears.
In window 2: **Play Online** → same server → type the code → **Join Room**.
Both press **I'm Ready**.

## 2. Deploy to Render

1. Put `arise_server.py`, `arise_core.py`, `requirements-server.txt` in a Git repo (the server needs nothing else — no pygame).
2. Render → **New → Web Service** → pick the repo.

   | Setting | Value |
   |---|---|
   | Runtime | Python 3 |
   | Build command | `pip install -r requirements-server.txt` |
   | Start command | `uvicorn arise_server:app --host 0.0.0.0 --port $PORT` |
   | Health check path | `/health` |
   | Instances | **1** (rooms live in memory — see below) |

3. Copy your service URL (e.g. `arise-chess.onrender.com`) and paste it into the **Server address** box in the game lobby. `https://…`, bare hostnames and `localhost:8000` are all accepted; it's remembered in `arise_online.json`.
   (Or set the `ARISE_SERVER_URL` environment variable for a default.)

## How a game works

* **Create Room** uses your current **Clock** preset and **Quake / Hole / Ice** toggles as the room's settings; the joiner automatically gets the same ones.
* The **server** validates every move, runs both clocks (Fischer / Bronstein), rolls the Chaos hazards once and broadcasts the result — so both boards can never disagree. The client only sends intents and renders state.
* **Ready gate:** the clock starts only when both players press *I'm Ready*.
* **Resign** (click twice), **Offer / Accept / Decline Draw**, **Rematch** (colours swap), **Leave Room**.
* If your connection drops, the game reconnects and resumes your seat automatically. A player gone for more than 3 minutes forfeits. Clocks keep running while disconnected, as on any chess site.
* Illegal moves, wrong-turn moves and flagging are all settled server-side.

## Known limitations

* **No takeback / undo online** (hazards can't be rewound), and **no sandbox / FEN import** during an online game.
* **Rooms are in memory.** A server restart or redeploy ends active games (clients get "That room no longer exists"). Idle rooms are purged after an hour.
* **Free-tier Render sleeps** after ~15 min idle; the first connection can take up to a minute while it wakes. The lobby keeps retrying on its own.
* **Run one instance / one worker** — two processes would have separate room lists.
* The browser page keeps your seat in the tab (`sessionStorage`): a reload resumes the game, but closing the tab gives the seat up.
* Moves in the browser are click-to-click (no drag), which also makes it work on phones; promotion offers a piece chooser.
* No accounts, ratings, chat or spectators. Anyone with the 4-letter code can take the empty seat.
* Pawn promotion is always to a queen (same as offline).

## Wire protocol (for the curious)

JSON text frames on `wss://<host>/ws`. Client → server: `create`, `join`, `rejoin`, `ready`, `move {uci}`, `resign`, `draw_offer|accept|decline`, `rematch`, `leave`, `ping`. Server → client: `created`/`joined {code, token, you}`, `state {fen, moves, clock, hazards, players, status, result…}`, `error {code, message}`, plus `opponent_joined/left/reconnected`, `draw_offered/declined`. Full details are in the docstring at the top of `arise_server.py`.
