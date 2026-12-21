"""
arise_core.py — pure-Python game logic shared by the A.R.I.S.E. desktop client
and the multiplayer server. Depends only on python-chess (no pygame), so it can
run on a headless host like Render.

  ChessClock    Fischer increment / Bronstein delay clock (serialisable)
  ChaosHazards  Earthquake / Black hole / Thawing ice (serialisable)
"""

import random
import time

import chess

# ══════════════════════════════════════════════════════════════════════════
# CHESS CLOCK  (Fischer increment + Bronstein delay)
# ══════════════════════════════════════════════════════════════════════════

class ChessClock:
    """
    FISCHER   — after a player completes a move, `increment` seconds are
                ADDED to their remaining time.

    BRONSTEIN — before a move, the player has up to `increment` seconds of
                "free" thinking time that is NOT deducted from their clock.
                Move within that window and the clock is unchanged; move
                slower and only the time beyond the increment is deducted.
    """

    def __init__(self, initial_minutes=10, increment_seconds=5, mode="fischer"):
        self.initial_seconds = initial_minutes * 60
        self.increment = increment_seconds
        self.mode = mode              # "fischer" | "bronstein" | None (disabled)
        self.enabled = mode is not None

        self.remaining = {chess.WHITE: float(self.initial_seconds),
                           chess.BLACK: float(self.initial_seconds)}
        self.active_color = chess.WHITE
        self.running = False
        self._move_start_time = None

    def reset(self, initial_minutes=None, increment_seconds=None, mode="__unset__"):
        if initial_minutes is not None:
            self.initial_seconds = initial_minutes * 60
        if increment_seconds is not None:
            self.increment = increment_seconds
        if mode != "__unset__":
            self.mode = mode
            self.enabled = mode is not None
        self.remaining = {chess.WHITE: float(self.initial_seconds),
                           chess.BLACK: float(self.initial_seconds)}
        self.active_color = chess.WHITE
        self.running = False
        self._move_start_time = None

    def start_turn(self, color):
        if not self.enabled:
            return
        self.active_color = color
        self._move_start_time = time.time()
        self.running = True

    def get_display_time(self, color):
        if not self.enabled:
            return None
        if color == self.active_color and self.running and self._move_start_time:
            elapsed = time.time() - self._move_start_time
            if self.mode == "bronstein":
                # The first `increment` seconds of each turn are free, so the
                # displayed clock must hold still during that window — this
                # also keeps the server from flagging a player too early.
                elapsed = max(0.0, elapsed - self.increment)
            return max(0.0, self.remaining[color] - elapsed)
        return self.remaining[color]

    def complete_move(self):
        """Call right after the active player's move is pushed to the board."""
        if not self.enabled or self._move_start_time is None:
            return
        elapsed = time.time() - self._move_start_time
        color = self.active_color

        if self.mode == "fischer":
            self.remaining[color] = max(0.0, self.remaining[color] - elapsed) + self.increment
        elif self.mode == "bronstein":
            deduction = max(0.0, elapsed - self.increment)
            self.remaining[color] = max(0.0, self.remaining[color] - deduction)

        self.running = False
        self._move_start_time = None

    def freeze(self):
        """Stop the clock at its current displayed value (used when a game ends
        for a reason other than the clock, so the final times stay accurate)."""
        if self.enabled and self.running:
            self.remaining[self.active_color] = self.get_display_time(self.active_color)
        self.running = False
        self._move_start_time = None

    def is_flagged(self, color):
        if not self.enabled:
            return False
        t = self.get_display_time(color)
        return t is not None and t <= 0.0

    # ── Network sync ──────────────────────────────────────────────────────
    def to_dict(self):
        """Snapshot for the wire. Sends the BASE remaining time plus how long
        the current turn has been running, so the receiver reproduces the
        exact same display (including Bronstein's free window)."""
        elapsed = 0.0
        if self.running and self._move_start_time:
            elapsed = time.time() - self._move_start_time
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "initial_seconds": self.initial_seconds,
            "increment": self.increment,
            "white": self.remaining[chess.WHITE],
            "black": self.remaining[chess.BLACK],
            "active": "white" if self.active_color == chess.WHITE else "black",
            "running": bool(self.running),
            "elapsed": elapsed,
        }

    def load_dict(self, d):
        """Adopt a snapshot produced by to_dict() (used by the online client)."""
        self.enabled = bool(d.get("enabled"))
        self.mode = d.get("mode")
        self.initial_seconds = d.get("initial_seconds", self.initial_seconds)
        self.increment = d.get("increment", self.increment)
        self.remaining[chess.WHITE] = float(d.get("white", self.initial_seconds))
        self.remaining[chess.BLACK] = float(d.get("black", self.initial_seconds))
        self.active_color = chess.WHITE if d.get("active", "white") == "white" else chess.BLACK
        self.running = bool(d.get("running")) and self.enabled
        self._move_start_time = (time.time() - float(d.get("elapsed", 0.0))) if self.running else None

    @staticmethod
    def format_time(seconds):
        if seconds is None:
            return "--:--"
        seconds = max(0, int(seconds))
        m, s = divmod(seconds, 60)
        return f"{m:02d}:{s:02d}"


CLOCK_PRESETS = [
    ("Fischer 10+5",   10, 5, "fischer"),
    ("Fischer 5+3",     5, 3, "fischer"),
    ("Bronstein 10+5", 10, 5, "bronstein"),
    ("Bronstein 5+3",   5, 3, "bronstein"),
    ("No Clock",        0, 0, None),
]



# ══════════════════════════════════════════════════════════════════════════
# CHAOS MODE — "what if the board itself is an enemy?"
# ══════════════════════════════════════════════════════════════════════════

class ChaosHazards:
    """
    The three hazards are INDEPENDENT — each runs on its own schedule and
    can be active at the same time as the others (not a single dice-roll
    that picks just one):

      EARTHQUAKE  — fires every EARTHQUAKE_INTERVAL plies. An entire file
                    shifts up or down by one square; anything pushed off
                    the edge is destroyed. Instantaneous, then resets its
                    own timer and waits for the next interval.

      BLACK HOLE  — NOT permanent. Fires every BLACK_HOLE_INTERVAL plies
                    (when one isn't already active/cooling down). Once it
                    opens, it pulls nearby pieces for exactly
                    BLACK_HOLE_ACTIVE_DURATION plies, then closes and goes
                    on a BLACK_HOLE_COOLDOWN-ply cooldown before it's
                    eligible to open again.

      THAWING ICE — fires every ICE_INTERVAL plies, adding a few new ice
                    squares. Independently of that spawn schedule, any
                    piece that stands on the SAME ice square for more than
                    two consecutive plies falls through and is lost; that
                    square then melts.

    If a king is destroyed by any hazard, `king_lost_color` is set —
    the app treats this as an immediate, authoritative game-over and
    does not rely on python-chess's normal checkmate detection (which
    doesn't have a "your king was eaten by a black hole" concept).

    Note: hazard state is NOT restored by Undo — only the chess position
    and move list are. This is a deliberate simplification given how much
    extra state true environmental rewind would require.
    """
    EARTHQUAKE_INTERVAL       = 5    # plies between each earthquake
    ICE_INTERVAL              = 5    # plies between each new batch of ice squares
    BLACK_HOLE_INTERVAL       = 5    # plies of "readiness" before a black hole opens
    BLACK_HOLE_ACTIVE_DURATION = 2   # plies the black hole stays open and pulls
    BLACK_HOLE_COOLDOWN       = 10   # plies it must wait after closing before reopening
    BLACK_HOLE_RADIUS         = 2
    ICE_SQUARES_PER_EVENT     = 3
    MAX_ICE_SQUARES           = 10

    def __init__(self):
        # Each hazard is its own independent feature with its own on/off switch —
        # NOT one master switch that turns all three on together.
        self.earthquake_enabled = False
        self.black_hole_enabled = False
        self.ice_enabled        = False

        self.ply_counter = 0   # total plies since chaos mode was (re)started — for the log/UI only

        # Independent per-hazard timers
        self.earthquake_timer = 0
        self.ice_timer         = 0

        # Black hole state machine: at most one active at a time.
        # `black_hole_wait` is a SINGLE countdown reused for both purposes:
        # it starts at BLACK_HOLE_INTERVAL for the very first spawn, and is
        # reset to exactly BLACK_HOLE_COOLDOWN the moment one closes — the
        # cooldown IS the full wait before it can reopen, no extra gating.
        self.black_hole      = None   # {"square": int, "remaining": int} or None
        self.black_hole_wait = self.BLACK_HOLE_INTERVAL

        self.ice_squares = {}     # square -> {"occupant_key": str|None, "turns": int}
        self.log         = []     # human-readable event log, most recent last
        self.king_lost_color = None

    @property
    def any_enabled(self) -> bool:
        """True if at least one of the three independent hazards is switched on."""
        return self.earthquake_enabled or self.black_hole_enabled or self.ice_enabled

    # ── Network sync ──────────────────────────────────────────────────────
    def to_dict(self):
        return {
            "earthquake_enabled": self.earthquake_enabled,
            "black_hole_enabled": self.black_hole_enabled,
            "ice_enabled": self.ice_enabled,
            "ply_counter": self.ply_counter,
            "earthquake_timer": self.earthquake_timer,
            "ice_timer": self.ice_timer,
            "black_hole": dict(self.black_hole) if self.black_hole else None,
            "black_hole_wait": self.black_hole_wait,
            # JSON object keys must be strings, so ship ice as a list of pairs
            "ice_squares": [[sq, info["turns"]] for sq, info in self.ice_squares.items()],
            "log": list(self.log),
            "king_lost_color": (None if self.king_lost_color is None
                                else ("white" if self.king_lost_color == chess.WHITE else "black")),
        }

    def load_dict(self, d):
        """Adopt a snapshot produced by to_dict() (display-only on the client)."""
        self.earthquake_enabled = bool(d.get("earthquake_enabled"))
        self.black_hole_enabled = bool(d.get("black_hole_enabled"))
        self.ice_enabled        = bool(d.get("ice_enabled"))
        self.ply_counter        = int(d.get("ply_counter", 0))
        self.earthquake_timer   = int(d.get("earthquake_timer", 0))
        self.ice_timer          = int(d.get("ice_timer", 0))
        bh = d.get("black_hole")
        self.black_hole = {"square": int(bh["square"]), "remaining": int(bh["remaining"])} if bh else None
        self.black_hole_wait    = int(d.get("black_hole_wait", self.BLACK_HOLE_INTERVAL))
        self.ice_squares = {int(sq): {"occupant_key": None, "turns": int(turns)}
                            for sq, turns in d.get("ice_squares", [])}
        self.log = list(d.get("log", []))
        k = d.get("king_lost_color")
        self.king_lost_color = None if k is None else (chess.WHITE if k == "white" else chess.BLACK)

    def reset(self):
        """Clears accumulated state/timers but leaves each hazard's on/off
        switch untouched — New Game shouldn't silently turn hazards off."""
        self.ply_counter = 0
        self.earthquake_timer = 0
        self.ice_timer = 0
        self.black_hole = None
        self.black_hole_wait = self.BLACK_HOLE_INTERVAL
        self.ice_squares.clear()
        self.log.clear()
        self.king_lost_color = None

    def _log_event(self, msg):
        self.log.append(msg)
        self.log[:] = self.log[-6:]   # keep the side panel readable

    def _occupant_key(self, board, square):
        piece = board.piece_at(square)
        return None if piece is None else piece.symbol()

    def _destroy_piece(self, board, square, reason):
        piece = board.piece_at(square)
        if piece is None:
            return
        if piece.piece_type == chess.KING:
            self.king_lost_color = piece.color
            colour_word = "White" if piece.color == chess.WHITE else "Black"
            self._log_event(f"The {colour_word} king was destroyed! ({reason})")
        else:
            self._log_event(f"{chess.piece_name(piece.piece_type).capitalize()} lost — {reason}.")
        board.remove_piece_at(square)

    # ── Called once after EVERY ply. Each hazard only acts if ITS OWN
    # switch is on — they are fully independent of one another. ──────────
    def on_move_played(self, board: chess.Board):
        if not self.any_enabled:
            return
        self.ply_counter += 1

        if self.ice_enabled:
            self._tick_ice(board)
        if self.black_hole_enabled:
            self._tick_black_hole(board)

        if self.earthquake_enabled:
            self.earthquake_timer += 1
            if self.earthquake_timer >= self.EARTHQUAKE_INTERVAL:
                self.earthquake_timer = 0
                self._earthquake(board)

        if self.ice_enabled:
            self.ice_timer += 1
            if self.ice_timer >= self.ICE_INTERVAL:
                self.ice_timer = 0
                self._spawn_ice(board)

    # ── EARTHQUAKE ──────────────────────────────────────────────────────────
    def _earthquake(self, board: chess.Board):
        file_idx  = random.randint(0, 7)
        direction = random.choice([-1, 1])

        column_pieces = {}
        for rank in range(8):
            piece = board.piece_at(chess.square(file_idx, rank))
            if piece:
                column_pieces[rank] = piece
        for rank in range(8):
            board.remove_piece_at(chess.square(file_idx, rank))

        destroyed = []
        for rank, piece in column_pieces.items():
            new_rank = rank + direction
            if 0 <= new_rank <= 7:
                board.set_piece_at(chess.square(file_idx, new_rank), piece)
            else:
                if piece.piece_type == chess.KING:
                    self.king_lost_color = piece.color
                destroyed.append(piece)

        file_letter = chess.FILE_NAMES[file_idx]
        dir_word = "up" if direction == 1 else "down"
        msg = f"EARTHQUAKE! The {file_letter}-file shifted {dir_word}."
        if destroyed:
            names = ", ".join(chess.piece_name(p.piece_type) for p in destroyed)
            msg += f" Lost off the edge: {names}."
            if any(p.piece_type == chess.KING for p in destroyed):
                colour_word = "White" if self.king_lost_color == chess.WHITE else "Black"
                msg += f" The {colour_word} king fell off the board!"
        self._log_event(msg)

    # ── BLACK HOLE ────────────────────────────────────────────────────────
    def _spawn_black_hole(self, board: chess.Board):
        empty_squares = [sq for sq in chess.SQUARES if board.piece_at(sq) is None]
        centre = random.choice(empty_squares) if empty_squares else random.choice(list(chess.SQUARES))
        if board.piece_at(centre) is not None:
            self._destroy_piece(board, centre, "swallowed by a new black hole")
        self.black_hole = {"square": centre, "remaining": self.BLACK_HOLE_ACTIVE_DURATION}
        self._log_event(
            f"A BLACK HOLE opened at {chess.square_name(centre)}! "
            f"(active for {self.BLACK_HOLE_ACTIVE_DURATION} turns)"
        )

    def _tick_black_hole(self, board: chess.Board):
        if self.black_hole is not None:
            self._pull_toward(board, self.black_hole["square"])
            self.black_hole["remaining"] -= 1
            if self.black_hole["remaining"] <= 0:
                closed_square = self.black_hole["square"]
                self.black_hole = None
                self.black_hole_wait = self.BLACK_HOLE_COOLDOWN   # exactly 10 plies, no extra gate
                self._log_event(
                    f"The black hole at {chess.square_name(closed_square)} has closed. "
                    f"({self.BLACK_HOLE_COOLDOWN}-turn cooldown before another can open.)"
                )
        else:
            self.black_hole_wait -= 1
            if self.black_hole_wait <= 0:
                self._spawn_black_hole(board)

    def _pull_toward(self, board: chess.Board, centre: int):
        cf, cr = chess.square_file(centre), chess.square_rank(centre)

        pulls = []
        for sq in chess.SQUARES:
            if sq == centre:
                continue
            piece = board.piece_at(sq)
            if not piece:
                continue
            f, r = chess.square_file(sq), chess.square_rank(sq)
            dist = max(abs(f - cf), abs(r - cr))   # Chebyshev distance
            if 1 <= dist <= self.BLACK_HOLE_RADIUS:
                step_f = f + (1 if cf > f else (-1 if cf < f else 0))
                step_r = r + (1 if cr > r else (-1 if cr < r else 0))
                pulls.append((sq, chess.square(step_f, step_r), piece))

        claimed = set()
        for src, dst, piece in pulls:
            if dst in claimed:
                continue
            if board.piece_at(src) != piece:
                continue   # already moved/consumed earlier in this tick
            board.remove_piece_at(src)
            if dst == centre:
                if piece.piece_type == chess.KING:
                    self.king_lost_color = piece.color
                    colour_word = "White" if piece.color == chess.WHITE else "Black"
                    self._log_event(f"The {colour_word} king was pulled into the void!")
                else:
                    self._log_event(f"{chess.piece_name(piece.piece_type).capitalize()} was pulled into the black hole.")
            else:
                existing = board.piece_at(dst)
                if existing is not None:
                    if existing.piece_type == chess.KING:
                        self.king_lost_color = existing.color
                    board.remove_piece_at(dst)
                board.set_piece_at(dst, piece)
            claimed.add(dst)

    # ── THAWING ICE ───────────────────────────────────────────────────────
    def _spawn_ice(self, board: chess.Board):
        candidates = [sq for sq in chess.SQUARES if sq not in self.ice_squares]
        random.shuffle(candidates)
        chosen = candidates[:self.ICE_SQUARES_PER_EVENT]
        for sq in chosen:
            self.ice_squares[sq] = {
                "occupant_key": self._occupant_key(board, sq),
                "turns": 1 if board.piece_at(sq) else 0,
            }
        if len(self.ice_squares) > self.MAX_ICE_SQUARES:
            oldest_keys = list(self.ice_squares.keys())[: len(self.ice_squares) - self.MAX_ICE_SQUARES]
            for k in oldest_keys:
                del self.ice_squares[k]
        names = ", ".join(chess.square_name(s) for s in chosen)
        self._log_event(f"THAWING ICE has formed on {names}.")

    def _tick_ice(self, board: chess.Board):
        melted = []
        for sq, info in self.ice_squares.items():
            key = self._occupant_key(board, sq)
            if key is None:
                info["occupant_key"] = None
                info["turns"] = 0
                continue
            if key == info["occupant_key"]:
                info["turns"] += 1
            else:
                info["occupant_key"] = key
                info["turns"] = 1
            if info["turns"] > 2:
                self._destroy_piece(board, sq, "fell through the thawing ice")
                melted.append(sq)
        for sq in melted:
            del self.ice_squares[sq]   # the ice melts away after claiming a piece


