"""
A.R.I.S.E. Chess — v2
A feature-rich local chess GUI built with pygame + python-chess.

Install:
    pip install pygame chess

    Optional (for one-click FEN copy to clipboard):
    pip install pyperclip

Run:
    python A_R_I_S_E_v2.py

CONTROLS
--------
  Left click a piece            → select it, legal destinations light up
  Click a highlighted square     → move there
  Drag a piece                   → also works, drop it on a legal square
  Right side panel buttons       → New Game, Undo, Redo, Sandbox, Themes,
                                    FEN Import/Export, Save PGN, Clock, AI,
                                    Vision Mode (webcam board detection)

WHAT WAS FIXED FROM v1
-----------------------
The reported bug — "the AI moves a knight once then just keeps moving its
rook" — was actually correct random behaviour, it just LOOKED broken
because the old AI was `random.choice(legal_moves)` with zero evaluation.
A rook is a legal move on almost every turn (it usually has open lines),
so pure randomness picks it disproportionately often and it *feels* like
a loop. The new `ChessAI` class scores every candidate move with a
material + mobility evaluation function (2-ply negamax with alpha-beta
pruning), so it plays sensible chess instead of shuffling pieces at
random. A "Random (Easy)" mode is still available if you want the old
unpredictable behaviour back.

The old file also created a throwaway module-level `board` (with e2e4
already pushed) that was completely disconnected from the actual game
board used by `SimpleChessAI`. That dead code has been removed — there
is now exactly one source of truth for board state, `GameEngine.board`.
"""

import sys
import os
import time
import shutil
import random
import queue
import datetime

import pygame
import chess
import chess.pgn
import chess.polyglot   # Zobrist hashing for the transposition table

try:
    import chess.engine   # used by the optional "master" (Stockfish) difficulty
    HAS_ENGINE_MODULE = True
except ImportError:
    HAS_ENGINE_MODULE = False

try:
    import pyperclip
    HAS_CLIPBOARD = True
except ImportError:
    HAS_CLIPBOARD = False

try:
    import cv2
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

# Shared, pygame-free game logic (also used by the multiplayer server)
from arise_core import ChessClock, ChaosHazards, CLOCK_PRESETS
# Online play. Needs `pip install websocket-client`; the app still runs offline without it.
from arise_net import (NetClient, HAS_WEBSOCKET, normalize_server_url,
                       load_online_config, save_online_config, DEFAULT_SERVER_URL)


def get_clipboard_text() -> str:
    """Best-effort paste: pyperclip if installed, otherwise tkinter (ships with Python)."""
    if HAS_CLIPBOARD:
        try:
            return pyperclip.paste() or ""
        except Exception:
            pass
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        try:
            return root.clipboard_get()
        finally:
            root.destroy()
    except Exception:
        return ""


def set_clipboard_text(text: str) -> bool:
    if HAS_CLIPBOARD:
        try:
            pyperclip.copy(text)
            return True
        except Exception:
            pass
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()          # keeps the text on the clipboard after we destroy the window
        root.destroy()
        return True
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════════════════
# THEMES
# ══════════════════════════════════════════════════════════════════════════

THEMES = {
    "wood": {
        "light":      (240, 217, 181),
        "dark":       (181, 136, 99),
        "background": (54, 42, 30),
        "panel":      (74, 58, 42),
        "panel_btn":  (96, 76, 55),
        "text":       (240, 230, 210),
        "highlight":  (246, 216, 105),
        "last_move":  (205, 180, 90),
        "legal_dot":  (30, 30, 30),
        "check":      (220, 60, 60),
        "border":     (30, 22, 15),
    },
    "tournament_green": {
        "light":      (238, 238, 210),
        "dark":       (118, 150, 86),
        "background": (35, 35, 35),
        "panel":      (48, 48, 48),
        "panel_btn":  (66, 66, 66),
        "text":       (230, 230, 230),
        "highlight":  (246, 246, 130),
        "last_move":  (186, 202, 68),
        "legal_dot":  (20, 20, 20),
        "check":      (220, 60, 60),
        "border":     (20, 20, 20),
    },
    "dark_mode": {
        "light":      (100, 104, 112),
        "dark":       (46, 49, 55),
        "background": (18, 18, 22),
        "panel":      (26, 26, 32),
        "panel_btn":  (40, 40, 48),
        "text":       (220, 220, 230),
        "highlight":  (90, 170, 230),
        "last_move":  (60, 110, 170),
        "legal_dot":  (90, 200, 255),
        "check":      (230, 70, 70),
        "border":     (8, 8, 10),
    },
}
THEME_ORDER = ["wood", "tournament_green", "dark_mode"]

UNICODE_PIECES = {
    'P': '\u2659', 'N': '\u2658', 'B': '\u2657', 'R': '\u2656', 'Q': '\u2655', 'K': '\u2654',
    'p': '\u265F', 'n': '\u265E', 'b': '\u265D', 'r': '\u265C', 'q': '\u265B', 'k': '\u265A',
}

# ── Piece visual styles ───────────────────────────────────────────────────
# Three genuinely different rendering approaches, all self-contained
# (no external image assets needed, so they work on any machine):
#
#   classic_unicode    — traditional Unicode chess glyphs (♔♕♖...)
#   minimalist_vector  — flat geometric icons drawn with pygame primitives
#   letter_notation    — bold letter (K/Q/R/B/N/P) inside a coloured disc
PIECE_STYLES = ["classic_unicode", "minimalist_vector", "letter_notation"]
PIECE_STYLE_LABELS = {
    "classic_unicode":   "Classic",
    "minimalist_vector": "Minimalist",
    "letter_notation":   "Letters",
}


# ══════════════════════════════════════════════════════════════════════════
# GAME ENGINE — wraps python-chess with undo/redo, PGN, FEN, sandbox editing
# ══════════════════════════════════════════════════════════════════════════

class GameEngine:
    def __init__(self):
        self.board = chess.Board()
        self.redo_stack = []          # moves popped by undo, available for redo
        self.san_history = []         # SAN notation for each played move
        self.game_start_time = datetime.datetime.now()
        self.event_name = "A.R.I.S.E. Casual Game"
        self.white_name = "Player"
        self.black_name = "A.R.I.S.E. AI"
        # Online games: the server owns the move list; hazards can rearrange the
        # board so board.move_stack isn't a reliable record. These carry the
        # server's list and result for PGN export.
        self.net_moves_uci = None
        self.net_result = None

    # ── Moves ─────────────────────────────────────────────────────────────
    def push_move(self, move: chess.Move) -> bool:
        if move not in self.board.legal_moves:
            return False
        san = self.board.san(move)
        self.board.push(move)
        self.san_history.append(san)
        self.redo_stack.clear()       # a new move invalidates redo history
        return True

    def undo(self) -> bool:
        if not self.board.move_stack:
            return False
        move = self.board.pop()
        self.redo_stack.append(move)
        if self.san_history:
            self.san_history.pop()
        return True

    def redo(self) -> bool:
        if not self.redo_stack:
            return False
        move = self.redo_stack.pop()
        san = self.board.san(move)
        self.board.push(move)
        self.san_history.append(san)
        return True

    def legal_destinations(self, from_square: int) -> list:
        return [m.to_square for m in self.board.legal_moves if m.from_square == from_square]

    def last_move(self):
        return self.board.move_stack[-1] if self.board.move_stack else None

    def new_game(self):
        self.board = chess.Board()
        self.redo_stack.clear()
        self.san_history.clear()
        self.game_start_time = datetime.datetime.now()
        self.net_moves_uci = None
        self.net_result = None

    # ── FEN ───────────────────────────────────────────────────────────────
    def export_fen(self) -> str:
        return self.board.fen()

    def import_fen(self, fen_string: str) -> bool:
        try:
            new_board = chess.Board(fen_string.strip())
            self.board = new_board
            self.redo_stack.clear()
            self.san_history.clear()   # importing a position discards prior move history
            return True
        except Exception:
            return False

    # ── PGN ───────────────────────────────────────────────────────────────
    def export_pgn(self) -> str:
        game = chess.pgn.Game()
        game.headers["Event"]  = self.event_name
        game.headers["Date"]   = self.game_start_time.strftime("%Y.%m.%d")
        game.headers["White"]  = self.white_name
        game.headers["Black"]  = self.black_name
        game.headers["Result"] = self.board.result()

        node = game
        if self.net_moves_uci is not None:
            # Online game: replay the server's move list from the start position.
            game.headers["Result"] = self.net_result or "*"
            replay = chess.Board()
            for uci in self.net_moves_uci:
                try:
                    mv = chess.Move.from_uci(uci)
                except ValueError:
                    break
                if mv not in replay.legal_moves:
                    # A Chaos hazard rearranged the board, so later moves can't
                    # be replayed from the standard start position.
                    game.headers["Termination"] = "Chaos hazards altered the board; later moves omitted"
                    break
                replay.push(mv)
                node = node.add_variation(mv)
            return str(game)

        for move in self.board.move_stack:
            node = node.add_variation(move)

        return str(game)

    def save_pgn(self, filepath: str) -> bool:
        try:
            with open(filepath, "w") as f:
                f.write(self.export_pgn())
            return True
        except Exception:
            return False

    # ── Sandbox / Board Editor ───────────────────────────────────────────
    def clear_board_for_editing(self):
        self.board = chess.Board(None)   # completely empty board, no pieces
        self.board.turn = chess.WHITE
        self.redo_stack.clear()
        self.san_history.clear()

    def set_piece(self, square: int, piece):
        self.board.set_piece_at(square, piece)

    def remove_piece(self, square: int):
        self.board.remove_piece_at(square)

    def finalize_sandbox(self, turn=chess.WHITE) -> bool:
        """Validates the manually-built position and returns True if playable."""
        self.board.turn = turn
        try:
            self.board.clean_castling_rights()
        except Exception:
            pass
        white_kings = len(self.board.pieces(chess.KING, chess.WHITE))
        black_kings = len(self.board.pieces(chess.KING, chess.BLACK))
        return white_kings == 1 and black_kings == 1


# ══════════════════════════════════════════════════════════════════════════
# AI OPPONENT
# ══════════════════════════════════════════════════════════════════════════

PIECE_VALUES = {
    chess.PAWN: 100, chess.KNIGHT: 320, chess.BISHOP: 330,
    chess.ROOK: 500, chess.QUEEN: 900, chess.KING: 0,
}


# ══════════════════════════════════════════════════════════════════════════
# EVALUATION HELPERS — used by the "hard", "greedy" and "reserved" styles
# ══════════════════════════════════════════════════════════════════════════

def _piece_square_bonus(piece_type, square, color) -> float:
    """
    Lightweight positional heuristic (no hardcoded tables to mis-copy —
    computed directly from file/rank so it's easy to reason about and test).
    Rewards central knights/bishops, advancing/central pawns, rooks on the
    7th rank, and a king that stays tucked on the back rank.
    """
    rank = chess.square_rank(square)          # 0..7, 0 = rank 1
    file = chess.square_file(square)          # 0..7, 0 = file a
    if color == chess.BLACK:
        rank = 7 - rank                       # mirror so "advancing" means the same thing for both colours

    centre_file_bonus = 4 - abs(file - 3.5)   # peaks at the d/e files

    if piece_type == chess.PAWN:
        return rank * 4 + centre_file_bonus * 2
    elif piece_type == chess.KNIGHT:
        edge_penalty = abs(file - 3.5) + abs(rank - 3.5)
        return (7 - edge_penalty) * 6
    elif piece_type == chess.BISHOP:
        edge_penalty = abs(file - 3.5) + abs(rank - 3.5)
        return (7 - edge_penalty) * 4
    elif piece_type == chess.ROOK:
        return 15 if rank == 6 else 0         # bonus for the 7th rank
    elif piece_type == chess.QUEEN:
        return centre_file_bonus * 2
    elif piece_type == chess.KING:
        return (7 - rank) * 3                 # rewards staying on the back rank
    return 0


def _attacked_value(board: chess.Board, attacker_color: bool) -> int:
    """Total value of the OPPONENT's pieces currently attacked by attacker_color."""
    defender_color = not attacker_color
    total = 0
    for sq in chess.SQUARES:
        piece = board.piece_at(sq)
        if piece and piece.color == defender_color and board.is_attacked_by(attacker_color, sq):
            total += PIECE_VALUES[piece.piece_type]
    return total


def _hanging_value(board: chess.Board, side_color: bool) -> int:
    """Value of side_color's own pieces that are attacked more times than they're defended."""
    opponent = not side_color
    total = 0
    for sq in chess.SQUARES:
        piece = board.piece_at(sq)
        if piece and piece.color == side_color and piece.piece_type != chess.KING:
            attackers = len(board.attackers(opponent, sq))
            if attackers > 0 and attackers > len(board.attackers(side_color, sq)):
                total += PIECE_VALUES[piece.piece_type]
    return total


def _king_safety(board: chess.Board, color: bool) -> int:
    """Counts the squares around color's king that the opponent does NOT attack (0-8, higher = safer)."""
    king_sq = board.king(color)
    if king_sq is None:
        return 0
    opponent = not color
    kf, kr = chess.square_file(king_sq), chess.square_rank(king_sq)
    safe = 0
    for df in (-1, 0, 1):
        for dr in (-1, 0, 1):
            if df == 0 and dr == 0:
                continue
            f, r = kf + df, kr + dr
            if 0 <= f <= 7 and 0 <= r <= 7:
                if not board.is_attacked_by(opponent, chess.square(f, r)):
                    safe += 1
    return safe


def evaluate_board(board: chess.Board, style: str = "normal") -> float:
    """
    Positive = good for White, negative = good for Black.
    `style` layers extra scoring on top of the shared material+mobility base:

      easy      — base score only; weakness comes from shallow search + noise
      normal    — base score only (material + mobility), 2-ply search
      hard      — base score + positional piece-square bonuses, 3-ply search
      greedy    — base score + a heavy bonus for attacking the opponent's
                  pieces and delivering check — relentlessly aggressive
      reserved  — base score + a heavy bonus for keeping your own pieces
                  defended and your king safe — relentlessly defensive
    """
    if board.is_checkmate():
        return -99999 if board.turn == chess.WHITE else 99999
    if board.is_stalemate() or board.is_insufficient_material():
        return 0

    score = 0
    for piece_type, value in PIECE_VALUES.items():
        score += value * len(board.pieces(piece_type, chess.WHITE))
        score -= value * len(board.pieces(piece_type, chess.BLACK))

    # NOTE: a live mobility term (legal/pseudo-legal move counting) used to
    # live here, but profiling showed it was the single most expensive line
    # in the engine's hottest path (this function runs at every search leaf)
    # for a comparatively minor scoring contribution (±2 per move) next to
    # material (100-900) and the style-specific bonuses below (weighted
    # 3-6x). Dropping it lets iterative deepening reach meaningfully greater
    # depth in the same time budget.

    if style == "hard":
        for sq in chess.SQUARES:
            piece = board.piece_at(sq)
            if piece:
                bonus = _piece_square_bonus(piece.piece_type, sq, piece.color)
                score += bonus if piece.color == chess.WHITE else -bonus

    elif style == "greedy":
        # Relentlessly attacking: heavily reward pressure on enemy pieces and checks
        attack_term = _attacked_value(board, chess.WHITE) - _attacked_value(board, chess.BLACK)
        score += 3 * attack_term
        if board.is_check():
            score += -400 if board.turn == chess.WHITE else 400

    elif style == "reserved":
        # Relentlessly defensive: heavily reward not hanging pieces and king safety
        defense_term = _hanging_value(board, chess.BLACK) - _hanging_value(board, chess.WHITE)
        score += 3 * defense_term
        safety_term = _king_safety(board, chess.WHITE) - _king_safety(board, chess.BLACK)
        score += 6 * safety_term

    # "easy" and "normal" fall through with just the base material+mobility score
    return score


# ══════════════════════════════════════════════════════════════════════════
# SEARCH INFRASTRUCTURE — transposition table, move ordering, quiescence
# ══════════════════════════════════════════════════════════════════════════

# TT entry flags (standard alpha-beta bounds bookkeeping)
_TT_EXACT      = 0
_TT_LOWERBOUND = 1
_TT_UPPERBOUND = 2


class TranspositionTable:
    """
    Caches previously-searched positions keyed by Zobrist hash, so the same
    position reached via a different move order isn't re-searched from
    scratch. This is what lets iterative deepening go noticeably deeper in
    the same time budget compared to plain negamax.
    """
    def __init__(self, max_entries: int = 400_000):
        self.table = {}
        self.max_entries = max_entries

    def get(self, key):
        return self.table.get(key)

    def store(self, key, depth, flag, score, best_move):
        if len(self.table) >= self.max_entries:
            self.table.clear()   # simple full-clear eviction; keeps memory bounded
        self.table[key] = (depth, flag, score, best_move)


def _order_moves(board: chess.Board, moves, tt_move=None):
    """
    MVV-LVA move ordering (Most Valuable Victim, Least Valuable Attacker),
    plus the transposition table's remembered best move first, plus
    promotions ranked above quiet moves. Good ordering is what makes
    alpha-beta pruning actually cut branches instead of exploring everyone.

    Deliberately does NOT call board.gives_check() here — profiling showed
    it costs a full push/pop per candidate move and eats a large slice of
    the search budget for a comparatively small ordering benefit once
    captures and promotions are already prioritised.
    """
    def score_move(m):
        if tt_move is not None and m == tt_move:
            return 1_000_000
        s = 0
        if board.is_capture(m):
            victim = board.piece_at(m.to_square)
            attacker = board.piece_at(m.from_square)
            victim_val = PIECE_VALUES.get(victim.piece_type, 100) if victim else 100  # en passant
            attacker_val = PIECE_VALUES.get(attacker.piece_type, 0) if attacker else 0
            s += 100_000 + victim_val * 10 - attacker_val
        if m.promotion:
            s += 80_000
        return s
    return sorted(moves, key=score_move, reverse=True)


def _quiescence(board: chess.Board, alpha: float, beta: float, style: str, depth_limit: int = 4) -> float:
    """
    Extends the search at 'noisy' leaf positions (ones with captures still
    available) instead of stopping abruptly mid-exchange. Without this, a
    fixed-depth search can badly misjudge a position where a capture chain
    is left unresolved right at the depth cutoff (the 'horizon effect').
    """
    stand_pat = evaluate_board(board, style)
    stand_pat = stand_pat if board.turn == chess.WHITE else -stand_pat
    if depth_limit == 0 or board.is_game_over():
        return stand_pat
    if stand_pat >= beta:
        return beta
    alpha = max(alpha, stand_pat)

    captures = _order_moves(board, [m for m in board.legal_moves if board.is_capture(m)])
    for move in captures:
        board.push(move)
        score = -_quiescence(board, -beta, -alpha, style, depth_limit - 1)
        board.pop()
        if score >= beta:
            return beta
        alpha = max(alpha, score)
    return alpha


def _negamax(board: chess.Board, depth: int, alpha: float, beta: float, style: str,
             tt: TranspositionTable, deadline: float) -> float:
    alpha_orig = alpha
    key = chess.polyglot.zobrist_hash(board)
    entry = tt.get(key)
    if entry is not None and entry[0] >= depth:
        e_depth, e_flag, e_score, e_move = entry
        if e_flag == _TT_EXACT:
            return e_score
        elif e_flag == _TT_LOWERBOUND:
            alpha = max(alpha, e_score)
        elif e_flag == _TT_UPPERBOUND:
            beta = min(beta, e_score)
        if alpha >= beta:
            return e_score

    if depth == 0 or board.is_game_over():
        return _quiescence(board, alpha, beta, style)

    if time.time() > deadline:
        val = evaluate_board(board, style)
        return val if board.turn == chess.WHITE else -val

    tt_move = entry[3] if entry else None
    moves = _order_moves(board, list(board.legal_moves), tt_move)

    best = -float('inf')
    best_move = None
    for move in moves:
        board.push(move)
        score = -_negamax(board, depth - 1, -beta, -alpha, style, tt, deadline)
        board.pop()
        if score > best:
            best = score
            best_move = move
        alpha = max(alpha, score)
        if alpha >= beta:
            break

    flag = _TT_EXACT
    if best <= alpha_orig:
        flag = _TT_UPPERBOUND
    elif best >= beta:
        flag = _TT_LOWERBOUND
    tt.store(key, depth, flag, best, best_move)
    return best


# ══════════════════════════════════════════════════════════════════════════
# OPTIONAL STOCKFISH SUPPORT — a genuinely strong 6th difficulty tier
# ══════════════════════════════════════════════════════════════════════════

def _find_stockfish_path():
    """
    Looks for a Stockfish UCI binary, in order:
      1. STOCKFISH_PATH environment variable
      2. Anywhere on PATH (shutil.which)
      3. Common install locations — including /usr/games, which holds Debian/
         Ubuntu's apt-installed game binaries and is NOT always on PATH
    Returns the path string, or None if nothing was found.
    """
    env_path = os.environ.get("STOCKFISH_PATH")
    if env_path and os.path.exists(env_path):
        return env_path

    which_path = shutil.which("stockfish")
    if which_path:
        return which_path

    common_paths = [
        "/usr/games/stockfish",       # Debian/Ubuntu apt install — often missing from PATH
        "/usr/local/bin/stockfish",
        "/usr/bin/stockfish",
        "/opt/homebrew/bin/stockfish",  # Apple Silicon Homebrew
        "/usr/local/opt/stockfish/bin/stockfish",
        "C:\\Program Files\\Stockfish\\stockfish.exe",
        "C:\\Program Files (x86)\\Stockfish\\stockfish.exe",
        "stockfish.exe",
        "stockfish",
    ]
    for p in common_paths:
        if os.path.exists(p):
            return p
    return None


class ChessAI:
    """
    Six difficulty modes. Five are the classical search engine (with a
    transposition table, MVV-LVA move ordering, quiescence search, and
    iterative deepening within a per-difficulty time budget); the sixth,
    "master", hands the position to a real Stockfish process over UCI if
    one is available on the machine, falling back to "hard" if not.

    See evaluate_board()'s docstring for what each style (easy/normal/
    hard/greedy/reserved) actually rewards — that behaviour is unchanged
    from before; only the SEARCH that applies it got faster and deeper.
    """
    DIFFICULTIES = ["easy", "normal", "hard", "greedy", "reserved", "master"]

    # time_limit = wall-clock budget per move (search stops and returns the
    #              best move found so far once this is exceeded)
    # max_depth  = safety cap so a very quiet position doesn't search forever
    # noise      = random jitter added to final move scores (weakens play)
    # randomize_top = pick uniformly among the top N scored moves instead of
    #                 always the single best (adds human-like inconsistency)
    DIFFICULTY_CONFIG = {
        "easy":     {"time_limit": 0.15, "max_depth": 2, "noise": 80, "randomize_top": 3},
        "normal":   {"time_limit": 0.6,  "max_depth": 4, "noise": 0,  "randomize_top": 1},
        "hard":     {"time_limit": 2.0,  "max_depth": 6, "noise": 0,  "randomize_top": 1},
        "greedy":   {"time_limit": 0.6,  "max_depth": 4, "noise": 0,  "randomize_top": 1},
        "reserved": {"time_limit": 0.6,  "max_depth": 4, "noise": 0,  "randomize_top": 1},
    }
    STOCKFISH_THINK_TIME = 1.0   # seconds Stockfish gets per move

    def __init__(self, difficulty="normal"):
        self.difficulty = difficulty
        self._stockfish_engine = None
        self._stockfish_path = None
        self._stockfish_unavailable_reason = None

    # ── Stockfish lifecycle ──────────────────────────────────────────────
    def ensure_stockfish(self) -> bool:
        """Lazily launches the Stockfish subprocess. Returns True if ready."""
        if self._stockfish_engine is not None:
            return True
        if self._stockfish_unavailable_reason is not None:
            return False   # already tried and failed — don't retry every single move
        if not HAS_ENGINE_MODULE:
            self._stockfish_unavailable_reason = "python-chess engine module unavailable."
            return False
        path = _find_stockfish_path()
        if path is None:
            self._stockfish_unavailable_reason = (
                "Stockfish not found. Install it and either add it to PATH, or "
                "set the STOCKFISH_PATH environment variable to its location. "
                "Download: https://stockfishchess.org/download/"
            )
            return False
        try:
            self._stockfish_engine = chess.engine.SimpleEngine.popen_uci(path)
            self._stockfish_path = path
            return True
        except Exception as e:
            self._stockfish_unavailable_reason = f"Failed to launch Stockfish: {e}"
            return False

    def close(self):
        """Call on app shutdown to avoid leaving an orphaned engine process."""
        if self._stockfish_engine is not None:
            try:
                self._stockfish_engine.quit()
            except Exception:
                pass
            self._stockfish_engine = None

    # ── Move selection ───────────────────────────────────────────────────
    def choose_move(self, board: chess.Board):
        legal = list(board.legal_moves)
        if not legal:
            return None
        if self.difficulty == "master":
            return self._choose_move_stockfish(board)
        return self._choose_move_search(board, self.difficulty)

    def _choose_move_stockfish(self, board: chess.Board):
        if not self.ensure_stockfish():
            return self._choose_move_search(board, "hard")   # graceful fallback
        try:
            result = self._stockfish_engine.play(board, chess.engine.Limit(time=self.STOCKFISH_THINK_TIME))
            if result.move is not None:
                return result.move
        except Exception:
            pass
        # Engine crashed or returned nothing usable mid-game — recover, don't crash the app
        self._stockfish_engine = None
        self._stockfish_unavailable_reason = None   # allow a retry next time
        return self._choose_move_search(board, "hard")

    def _choose_move_search(self, board: chess.Board, style: str):
        """Iterative deepening: search depth 1, then 2, then 3... reusing the
        transposition table each pass, until the time budget or max_depth is
        hit. Returns the best move found at the last FULLY completed depth."""
        legal = list(board.legal_moves)
        cfg = self.DIFFICULTY_CONFIG[style]
        deadline = time.time() + cfg["time_limit"]
        tt = TranspositionTable()

        last_complete_scores = None
        depth = 1
        while depth <= cfg["max_depth"] and time.time() < deadline:
            ordered = _order_moves(board, legal)
            scores = []
            aborted = False
            for move in ordered:
                if time.time() >= deadline:
                    aborted = True
                    break
                board.push(move)
                score = -_negamax(board, depth - 1, -float('inf'), float('inf'), style, tt, deadline)
                board.pop()
                scores.append((score, move))
            if aborted:
                break
            last_complete_scores = scores
            depth += 1

        if last_complete_scores is None:
            # Ran out of time even mid-way through depth 1 — fall back to a plain 1-ply eval
            mover_color = board.turn
            last_complete_scores = []
            for move in legal:
                board.push(move)
                val = evaluate_board(board, style)
                last_complete_scores.append((val if mover_color == chess.WHITE else -val, move))
                board.pop()

        if cfg["noise"]:
            last_complete_scores = [(s + random.uniform(-cfg["noise"], cfg["noise"]), m)
                                     for s, m in last_complete_scores]

        last_complete_scores.sort(key=lambda x: x[0], reverse=True)
        top_n = last_complete_scores[:cfg["randomize_top"]]
        return random.choice(top_n)[1]


# ══════════════════════════════════════════════════════════════════════════
# VISION MODE — webcam chessboard detection (from original A.R.I.S.E.)
# ══════════════════════════════════════════════════════════════════════════

def detect_chessboard():
    """
    Opens a webcam window and looks for a physical chessboard pattern.
    Must be called from the main thread — cv2.imshow requires it on Windows.
    Blocks until 'q' is pressed, then returns control to the caller.
    """
    if not HAS_CV2:
        print("[A.R.I.S.E.] OpenCV is not installed — vision mode unavailable.")
        return

    cap = None
    for idx in range(4):
        c = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
        if c.isOpened():
            ret, _ = c.read()
            if ret:
                cap = c
                break
            c.release()
    if cap is None:
        for idx in range(4):
            c = cv2.VideoCapture(idx)
            if c.isOpened():
                ret, _ = c.read()
                if ret:
                    cap = c
                    break
                c.release()

    if cap is None:
        print("[A.R.I.S.E.] No working camera found.")
        return

    print("[A.R.I.S.E.] Vision mode active — press Q to close and return to the board.")
    while True:
        ret, frame = cap.read()
        if not ret:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        board_size = (7, 7)
        found, corners = cv2.findChessboardCorners(gray, board_size, None)
        if found:
            cv2.drawChessboardCorners(frame, board_size, corners, found)
            cv2.putText(frame, "Chessboard detected", (50, 50),
                        cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
        cv2.imshow('A.R.I.S.E. Vision', frame)
        if cv2.waitKey(1) & 0xFF == ord('q'):
            break
    cap.release()
    cv2.destroyAllWindows()


# ══════════════════════════════════════════════════════════════════════════
# UI HELPERS
# ══════════════════════════════════════════════════════════════════════════

BOARD_PIXELS = 720
SQUARE       = BOARD_PIXELS // 8
PANEL_WIDTH  = 340
WINDOW_W     = BOARD_PIXELS + PANEL_WIDTH
WINDOW_H     = BOARD_PIXELS + 40   # small footer strip for status text


def square_to_screen(square: int, white_at_bottom: bool):
    """python-chess square (0=a1..63=h8) → top-left pixel coords."""
    file = chess.square_file(square)
    rank = chess.square_rank(square)
    if white_at_bottom:
        col = file
        row = 7 - rank
    else:
        col = 7 - file
        row = rank
    return col * SQUARE, row * SQUARE


def screen_to_square(pos, white_at_bottom: bool):
    x, y = pos
    if not (0 <= x < BOARD_PIXELS and 0 <= y < BOARD_PIXELS):
        return None
    col = x // SQUARE
    row = y // SQUARE
    if white_at_bottom:
        file = col
        rank = 7 - row
    else:
        file = 7 - col
        rank = row
    return chess.square(file, rank)


def _cn(color: bool) -> str:
    """chess colour -> the wire name used by the multiplayer protocol."""
    return "white" if color == chess.WHITE else "black"


LOBBY_RECT = pygame.Rect(60, 100, 600, 480)


class TextInputBox:
    """Single-line text box (FEN import, lobby fields). Supports Ctrl+V paste,
    a placeholder, a focus highlight and scrolls to keep the caret visible."""
    def __init__(self, rect, font, placeholder="", max_len=256):
        self.rect = pygame.Rect(rect)
        self.font = font
        self.text = ""
        self.active = False
        self.placeholder = placeholder
        self.max_len = max_len

    def handle_key(self, event):
        if not self.active:
            return None
        if event.key == pygame.K_RETURN:
            return "submit"
        elif event.key == pygame.K_ESCAPE:
            return "cancel"
        elif event.key == pygame.K_BACKSPACE:
            self.text = self.text[:-1]
        elif event.key == pygame.K_v and (getattr(event, "mod", 0) & (pygame.KMOD_CTRL | pygame.KMOD_META)):
            clip = get_clipboard_text().replace("\r", "").replace("\n", " ").strip()
            self.text = (self.text + clip)[:self.max_len]
        else:
            if event.unicode and event.unicode.isprintable() and len(self.text) < self.max_len:
                self.text += event.unicode
        return None

    def draw(self, surface, font_color=(0, 0, 0)):
        pygame.draw.rect(surface, (255, 255, 255), self.rect, border_radius=4)
        border = (40, 110, 220) if self.active else (90, 90, 90)
        pygame.draw.rect(surface, border, self.rect, 3 if self.active else 2, border_radius=4)
        max_w = self.rect.width - 14
        if self.text:
            shown = self.text
            while shown and self.font.size(shown)[0] > max_w:
                shown = shown[1:]                    # show the tail so the caret stays in view
            txt = self.font.render(shown, True, font_color)
        else:
            txt = self.font.render(self.placeholder, True, (150, 150, 150))
            shown = ""
        surface.blit(txt, (self.rect.x + 7, self.rect.y + (self.rect.height - txt.get_height()) // 2))
        if self.active and (pygame.time.get_ticks() // 500) % 2 == 0:
            cx = self.rect.x + 7 + (self.font.size(shown)[0] if shown else 0)
            pygame.draw.line(surface, font_color, (cx + 1, self.rect.y + 6),
                             (cx + 1, self.rect.bottom - 6), 2)


class Button:
    """
    A panel button with two animated states:
      hover — lightens when the mouse is over it (checked every frame via draw())
      press — briefly scales down + flashes when clicked, decaying over PRESS_MS
    """
    PRESS_MS = 160

    def __init__(self, rect, label, action):
        self.rect = pygame.Rect(rect)
        self.label = label
        self.action = action
        self._press_start = None   # ms timestamp of last click, or None

    def trigger_press(self):
        self._press_start = pygame.time.get_ticks()

    def draw(self, surface, font, theme, mouse_pos=None):
        now = pygame.time.get_ticks()
        press_t = 0.0
        if self._press_start is not None:
            elapsed = now - self._press_start
            if elapsed >= self.PRESS_MS:
                self._press_start = None
            else:
                press_t = 1.0 - (elapsed / self.PRESS_MS)   # 1 -> 0 over PRESS_MS

        hovered = mouse_pos is not None and self.rect.collidepoint(mouse_pos)

        # Press animation: shrink the button slightly and pop back out (ease-out)
        scale = 1.0 - 0.06 * press_t
        w = int(self.rect.width * scale)
        h = int(self.rect.height * scale)
        draw_rect = pygame.Rect(0, 0, w, h)
        draw_rect.center = self.rect.center

        base = theme["panel_btn"]
        if press_t > 0:
            # Flash toward the theme highlight colour on press, fading out
            bg = tuple(int(base[i] + (theme["highlight"][i] - base[i]) * press_t * 0.6) for i in range(3))
        elif hovered:
            bg = tuple(min(255, c + 22) for c in base)
        else:
            bg = base

        pygame.draw.rect(surface, bg, draw_rect, border_radius=6)
        border_colour = theme["highlight"] if hovered else theme["border"]
        pygame.draw.rect(surface, border_colour, draw_rect, 2, border_radius=6)
        txt = font.render(self.label, True, theme["text"])
        surface.blit(txt, txt.get_rect(center=draw_rect.center))

    def is_clicked(self, pos):
        return self.rect.collidepoint(pos)


# ══════════════════════════════════════════════════════════════════════════
# MAIN APPLICATION
# ══════════════════════════════════════════════════════════════════════════

class AriseApp:
    def __init__(self):
        pygame.init()
        pygame.display.set_caption("A.R.I.S.E. Chess")
        self.screen = pygame.display.set_mode((WINDOW_W, WINDOW_H))
        self.clock_tick = pygame.time.Clock()

        self.font        = pygame.font.SysFont("arial", 18)
        self.font_small  = pygame.font.SysFont("arial", 14)
        self.font_big    = pygame.font.SysFont("arial", 28, bold=True)

        self.engine = GameEngine()
        self.ai     = ChessAI(difficulty="normal")
        self.human_color = chess.WHITE   # human always plays White in this build

        self.theme_index = 0
        self.theme = THEMES[THEME_ORDER[self.theme_index]]

        self.clock_preset_index = 0
        preset = CLOCK_PRESETS[self.clock_preset_index]
        self.game_clock = ChessClock(preset[1], preset[2], preset[3])
        # NOTE: clock does NOT auto-start any more — it only begins once the
        # player clicks "Start Match" (see match_started below).

        self.white_at_bottom = True

        # Piece visual style — cycled via the "Pieces:" panel button
        self.piece_style = "classic_unicode"
        self._piece_surface_cache = {}   # (style, symbol, size) -> pygame.Surface
        self._font_cache = {}            # (kind, size) -> pygame.font.Font

        # Selection / drag state
        self.selected_square = None
        self.legal_targets   = []
        self.dragging        = False
        self.drag_square     = None
        self.drag_pos        = (0, 0)

        # Match gating — the clock and move input stay frozen until Start Match is clicked
        self.match_started = False

        # Piece-slide animation state — set by attempt_move()/maybe_ai_move(),
        # advanced each frame by _update_animation(), cleared on completion
        self.ANIMATION_DURATION_MS = 220
        self.animation = None
        self._anim_trigger_ai_next = False

        # Panel layout — secondary (less-used) buttons are tucked behind "More Options"
        self.show_more = False

        # App mode: "play" or "sandbox"
        self.app_mode = "play"
        self.sandbox_selected_piece = None   # (piece_type, color) chosen from palette

        # FEN dialog state
        self.fen_dialog_active = False
        self.fen_input = TextInputBox((40, WINDOW_H // 2 - 20, BOARD_PIXELS - 80, 36), self.font)

        self.status_message = ""
        self.game_over_shown = False

        self.hazards = ChaosHazards()

        # ── Online multiplayer state ──────────────────────────────────────
        self.game_mode = "vs_ai"       # "vs_ai" | "online"
        self.net = None                # NetClient, created when the lobby connects
        self.online = None             # session dict while in a room, else None
        self.net_last_move = None      # last move to highlight (online boards have no move_stack)
        self._net_pending = None       # message to send the moment the socket opens
        self._net_awaiting_ack = False # we pushed a move locally; waiting for the server's state
        self._net_expected_ply = 0
        self._online_btn_sig = None
        self._resign_armed_until = 0
        self._net_notice_text = ""     # transient message ("opponent left", "draw declined"...)
        self._net_notice_until = 0.0   # ...kept visible for a few seconds despite state refreshes
        self._last_status_line = ""
        self._snapshot_key = (None, 0)   # (status, ply) of the last state we applied
        self._notice_key = (None, 0)     # the snapshot a notice belongs to
        self._saved_hazard_flags = None
        self.lobby_active = False
        self.lobby_status = ""
        self.lobby_color = "random"
        self._build_lobby()

        self._build_buttons()
        self._build_sandbox_palette()

    # ── Layout ────────────────────────────────────────────────────────────

    def _build_buttons(self):
        """
        (Re)builds the panel for the current mode.

        Offline: Start Match, then a 2-column grid of the controls you touch
        during a game, with rarely-used ones behind "More Options".
        Online: the server owns the clock, hazards and rules, so the panel
        swaps AI/clock/hazard/undo controls for Ready / Resign / Draw / Rematch.
        """
        x0     = BOARD_PIXELS + 16
        full_w = PANEL_WIDTH - 32
        half_w = (full_w - 8) // 2
        h      = 32
        gap    = 6
        y      = 14

        self.buttons = []             # primary — always visible
        self._secondary_buttons = []  # behind "More Options"

        def add_full(label, action, attr_name=None, target=None):
            nonlocal y
            btn = Button((x0, y, full_w, h), label, action)
            (target if target is not None else self.buttons).append(btn)
            if attr_name:
                setattr(self, attr_name, btn)
            y += h + gap

        def add_pair(left, right, target=None):
            nonlocal y
            l_label, l_action, l_attr = left
            r_label, r_action, r_attr = right
            lb = Button((x0, y, half_w, h), l_label, l_action)
            rb = Button((x0 + half_w + 8, y, half_w, h), r_label, r_action)
            lst = target if target is not None else self.buttons
            lst.append(lb)
            lst.append(rb)
            if l_attr:
                setattr(self, l_attr, lb)
            if r_attr:
                setattr(self, r_attr, rb)
            y += h + gap

        def add_triple(a, b, c, target=None):
            nonlocal y
            third_w = (full_w - 12) // 3
            specs = [a, b, c]
            xs = [x0, x0 + third_w + 6, x0 + 2 * (third_w + 6)]
            lst = target if target is not None else self.buttons
            for (label, action, attr), bx in zip(specs, xs):
                btn = Button((bx, y, third_w, h), label, action)
                lst.append(btn)
                if attr:
                    setattr(self, attr, btn)
            y += h + gap

        onoff = lambda flag: "ON" if flag else "OFF"
        more_label = "\u22ef  Less Options" if self.show_more else "\u22ef  More Options"
        theme_btn  = (f"Theme: {THEME_ORDER[self.theme_index]}", "cycle_theme", "btn_theme")
        pieces_btn = (f"Pieces: {PIECE_STYLE_LABELS[self.piece_style]}", "cycle_piece_style", "btn_piece_style")

        if self.game_mode == "online":
            o = self.online or {}
            me = o.get("you", chess.WHITE)
            players = o.get("players") or {}
            my_ready = bool((players.get(_cn(me)) or {}).get("ready"))
            status = o.get("status", "waiting")
            if status == "waiting":
                add_full("Waiting for opponent...", "noop", "btn_start")
            elif status == "ready":
                if my_ready:
                    add_full("Ready (waiting...)", "noop", "btn_start")
                else:
                    add_full("I'm Ready", "net_ready", "btn_start")
            elif status == "playing":
                add_full("Match in Progress", "noop", "btn_start")
            else:
                add_full("Game Over", "noop", "btn_start")

            if o.get("draw_offer_from") == _cn(not me):
                add_pair(("Accept Draw", "net_draw_accept", None),
                         ("Decline Draw", "net_draw_decline", None))
            else:
                add_pair(("Resign", "net_resign", "btn_resign"),
                         ("Offer Draw", "net_draw", None))

            rm = o.get("rematch") or {}
            mine, theirs = rm.get(_cn(me)), rm.get(_cn(not me))
            rematch_label = "Accept Rematch" if (theirs and not mine) else ("Rematch (sent)" if mine else "Rematch")
            add_pair((rematch_label, "net_rematch", None), ("Leave Room", "net_leave", None))
            add_pair(theme_btn, pieces_btn)
            add_full(more_label, "toggle_more", "btn_more")
            self._primary_bottom_y = y

            add_pair(("Export FEN", "export_fen", None),
                     ("Save PGN", "save_pgn", None), target=self._secondary_buttons)
            add_pair(("Flip Board", "flip_board", None),
                     ("Copy Room Code", "net_copy_code", None), target=self._secondary_buttons)
        else:
            start_label = "Match in Progress" if self.match_started else "\u25b6  Start Match"
            add_full(start_label, "start_match", "btn_start")
            add_pair(("New Game", "new_game", None),
                     ("Play Online", "open_lobby", None))
            add_pair(("Undo", "undo", None),
                     ("Redo", "redo", None))
            add_pair(theme_btn, pieces_btn)
            add_pair((f"Difficulty: {self.ai.difficulty}", "cycle_ai", "btn_ai"),
                     (f"Clock: {CLOCK_PRESETS[self.clock_preset_index][0]}", "cycle_clock", "btn_clock"))
            add_full(more_label, "toggle_more", "btn_more")

            # Chaos hazards — 3 SEPARATE, independently toggleable features
            add_triple((f"Quake: {onoff(self.hazards.earthquake_enabled)}", "toggle_earthquake", "btn_quake"),
                       (f"Hole: {onoff(self.hazards.black_hole_enabled)}", "toggle_black_hole", "btn_hole"),
                       (f"Ice: {onoff(self.hazards.ice_enabled)}", "toggle_ice", "btn_ice"))
            self._primary_bottom_y = y

            add_pair(("Import FEN", "import_fen", None),
                     ("Export FEN", "export_fen", None), target=self._secondary_buttons)
            add_pair(("Save PGN", "save_pgn", None),
                     ("Toggle Sandbox", "toggle_sandbox", None), target=self._secondary_buttons)
            if HAS_CV2:
                add_pair(("Flip Board", "flip_board", None),
                          ("Vision Mode", "vision_mode", None), target=self._secondary_buttons)
            else:
                add_full("Flip Board", "flip_board", target=self._secondary_buttons)

        self._secondary_bottom_y = y
        # _panel_y_after_buttons is recomputed every frame in _render_panel()
        # since it depends on whether "More Options" is currently expanded.
        self._panel_y_after_buttons = self._primary_bottom_y + 10

    def _build_sandbox_palette(self):
        """12 piece swatches (6 white, 6 black) + an eraser, shown only in sandbox mode."""
        x0 = BOARD_PIXELS + 16
        size = 40
        gap = 6
        y = self._panel_y_after_buttons + 30
        self.palette_buttons = []
        order = [chess.KING, chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT, chess.PAWN]
        col = 0
        for color in (chess.WHITE, chess.BLACK):
            for pt in order:
                rect = pygame.Rect(x0 + col * (size + gap), y, size, size)
                symbol = chess.Piece(pt, color).symbol()
                self.palette_buttons.append({"rect": rect, "piece_type": pt,
                                              "color": color, "symbol": symbol})
                col += 1
                if col >= 6:
                    col = 0
                    y += size + gap
        # Eraser
        self.eraser_rect = pygame.Rect(x0, y + size + gap, size * 2, size)
        self._sandbox_panel_bottom = y + size + gap + size + 20

    # ── Game flow helpers ─────────────────────────────────────────────────

    def attempt_move(self, from_sq, to_sq, animate=True):
        if self.game_mode == "online":
            return self._attempt_online_move(from_sq, to_sq, animate)
        if not self.match_started:
            self.status_message = "Click \u25b6 Start Match to begin!"
            return False
        if self.hazards.king_lost_color is not None:
            return False   # a king has already been destroyed — game is over
        if self.animation is not None:
            return False   # ignore input while a piece is still sliding

        move = chess.Move(from_sq, to_sq)
        # Auto-queen promotions for simplicity
        piece = self.engine.board.piece_at(from_sq)
        if piece and piece.piece_type == chess.PAWN:
            to_rank = chess.square_rank(to_sq)
            if (piece.color == chess.WHITE and to_rank == 7) or \
               (piece.color == chess.BLACK and to_rank == 0):
                move = chess.Move(from_sq, to_sq, promotion=chess.QUEEN)

        if self.engine.push_move(move):
            self.selected_square = None
            self.legal_targets = []
            if animate:
                # Slide the piece from -> to over ANIMATION_DURATION_MS; the
                # rest of move bookkeeping (hazards/clock/game-over/AI reply)
                # runs once the slide finishes, via _update_animation().
                self._start_animation(piece, from_sq, to_sq, trigger_ai_next=True)
            else:
                # Drag-and-drop already animated the move visually — finish immediately.
                self._finish_move_postprocessing(trigger_ai_next=True)
            return True
        return False

    def _start_animation(self, piece, from_sq, to_sq, trigger_ai_next):
        self.animation = {
            "piece": piece,
            "from_sq": from_sq,
            "to_sq": to_sq,
            "start": pygame.time.get_ticks(),
            "duration": self.ANIMATION_DURATION_MS,
        }
        self._anim_trigger_ai_next = trigger_ai_next

    def _update_animation(self):
        """Called once per frame from run(). Advances/finishes the piece slide."""
        if self.animation is None:
            return
        now = pygame.time.get_ticks()
        if now - self.animation["start"] >= self.animation["duration"]:
            trigger_ai_next = self._anim_trigger_ai_next
            self.animation = None
            self._finish_move_postprocessing(trigger_ai_next)

    def _finish_move_postprocessing(self, trigger_ai_next):
        """Runs the bookkeeping that used to happen instantly on every move:
        tick/trigger hazards, apply clock increment/delay, check game-over,
        and — if it was the human's move — let the AI respond."""
        if self.game_mode == "online":
            return   # the server owns clocks, hazards and game-over; we just render its state
        self.hazards.on_move_played(self.engine.board)
        self.game_clock.complete_move()
        self.game_clock.start_turn(self.engine.board.turn)
        self._check_game_over()
        if trigger_ai_next:
            self.maybe_ai_move()

    def _check_game_over(self):
        # Hazard-induced king loss is authoritative and checked FIRST —
        # python-chess's normal checkmate/stalemate logic assumes a king
        # exists for both sides, which is no longer guaranteed in Chaos Mode.
        if self.hazards.king_lost_color is not None:
            winner = "Black" if self.hazards.king_lost_color == chess.WHITE else "White"
            loser_word = "White's" if self.hazards.king_lost_color == chess.WHITE else "Black's"
            self.status_message = f"GAME OVER — {loser_word} king was lost to the board! {winner} wins."
            return

        board = self.engine.board
        if board.is_checkmate():
            winner = "Black" if board.turn == chess.WHITE else "White"
            self.status_message = f"Checkmate — {winner} wins!"
        elif board.is_stalemate():
            self.status_message = "Draw by stalemate."
        elif board.is_insufficient_material():
            self.status_message = "Draw — insufficient material."
        elif board.can_claim_threefold_repetition():
            self.status_message = "Draw available — threefold repetition."
        elif board.can_claim_fifty_moves():
            self.status_message = "Draw available — fifty-move rule."
        elif board.is_check():
            self.status_message = "Check!"
        else:
            self.status_message = ""

    def maybe_ai_move(self):
        if self.game_mode != "vs_ai":
            return
        if self.app_mode != "play":
            return
        if not self.match_started:
            return
        if self.hazards.king_lost_color is not None:
            return   # game already ended via a hazard
        if self.animation is not None:
            return   # wait for the current slide to finish first
        board = self.engine.board
        if board.is_game_over():
            return
        if board.turn == self.human_color:
            return
        self.status_message = "A.R.I.S.E. is thinking..."
        self._render()   # show the "thinking" status before the (blocking) search
        pygame.display.flip()

        move = self.ai.choose_move(board)
        if move is not None:
            piece = board.piece_at(move.from_square)
            self.engine.push_move(move)
            self._start_animation(piece, move.from_square, move.to_square, trigger_ai_next=False)

    def new_game(self):
        self.engine.new_game()
        self.app_mode = "play"
        self.selected_square = None
        self.legal_targets = []
        preset = CLOCK_PRESETS[self.clock_preset_index]
        self.game_clock.reset(preset[1], preset[2], preset[3])
        # Clock stays frozen — require Start Match again for the new game too
        self.match_started = False
        self.btn_start.label = "\u25b6  Start Match"
        self.animation = None
        self.status_message = ""
        self.hazards.reset()   # fresh hazard timer, no leftover ice/black holes

    # ══════════════════════════════════════════════════════════════════════
    # ONLINE MULTIPLAYER
    # ══════════════════════════════════════════════════════════════════════

    def _attempt_online_move(self, from_sq, to_sq, animate):
        """Validate locally, send to the server, and show the move optimistically.
        The server's next state message is authoritative and overwrites ours."""
        if not self.match_started or self.animation is not None or self._net_awaiting_ack:
            return False
        if self.hazards.king_lost_color is not None:
            return False
        board = self.engine.board
        if board.turn != self.human_color:
            return False

        move = chess.Move(from_sq, to_sq)
        piece = board.piece_at(from_sq)
        if piece and piece.piece_type == chess.PAWN:
            to_rank = chess.square_rank(to_sq)
            if (piece.color == chess.WHITE and to_rank == 7) or \
               (piece.color == chess.BLACK and to_rank == 0):
                move = chess.Move(from_sq, to_sq, promotion=chess.QUEEN)   # auto-queen
        if move not in board.legal_moves:
            return False

        # Send FIRST: if the socket is down the move must not appear locally.
        if not (self.net and self.net.send({"type": "move", "uci": move.uci()})):
            self.status_message = "Connection lost - your move was not sent. Reconnecting..."
            return False

        self.engine.push_move(move)
        self._net_awaiting_ack = True
        self._net_expected_ply = len(self.engine.san_history)
        self.net_last_move = move
        self.selected_square = None
        self.legal_targets = []
        if animate:
            self._start_animation(piece, from_sq, to_sq, trigger_ai_next=False)
        return True

    # ── Lobby ─────────────────────────────────────────────────────────────

    def _build_lobby(self):
        cfg = load_online_config()
        r = LOBBY_RECT
        fx, fw, fh = r.x + 24, r.width - 48, 34
        self.lobby_inputs = {
            "server": TextInputBox((fx, r.y + 88,  fw, fh), self.font,
                                   placeholder="your-app.onrender.com  (or localhost:8000)"),
            "name":   TextInputBox((fx, r.y + 160, fw, fh), self.font, placeholder="Your name", max_len=20),
            "code":   TextInputBox((fx, r.y + 232, 200, fh), self.font, placeholder="ABCD", max_len=6),
        }
        self.lobby_inputs["server"].text = cfg.get("server_url", DEFAULT_SERVER_URL)
        self.lobby_inputs["name"].text = cfg.get("name", "")
        self.lobby_focus = "name" if self.lobby_inputs["server"].text else "server"
        self._lobby_set_focus(self.lobby_focus)

        by = r.y + 330
        bw = (fw - 24) // 3
        self._lobby_buttons = [
            Button((fx + 224, r.y + 232, fw - 224, fh), "Color: Random", "lobby_color"),
            Button((fx, by, bw, 38), "Create Room", "lobby_create"),
            Button((fx + bw + 12, by, bw, 38), "Join Room", "lobby_join"),
            Button((fx + 2 * (bw + 12), by, bw, 38), "Cancel", "lobby_close"),
        ]

    def _lobby_set_focus(self, key):
        self.lobby_focus = key
        for k, box in self.lobby_inputs.items():
            box.active = (k == key)

    def _room_settings_summary(self):
        preset = CLOCK_PRESETS[self.clock_preset_index][0]
        hz = [n for n, f in (("Quake", self.hazards.earthquake_enabled),
                             ("Hole", self.hazards.black_hole_enabled),
                             ("Ice", self.hazards.ice_enabled)) if f]
        return f"A new room uses your current settings - clock: {preset}, hazards: {', '.join(hz) or 'none'}"

    def _lobby_action(self, action):
        if action == "lobby_color":
            order = ["random", "white", "black"]
            self.lobby_color = order[(order.index(self.lobby_color) + 1) % 3]
            self._lobby_buttons[0].label = f"Color: {self.lobby_color.capitalize()}"
        elif action == "lobby_create":
            self._lobby_submit("create")
        elif action == "lobby_join":
            self._lobby_submit("join")
        elif action == "lobby_close":
            self._close_lobby()

    def _close_lobby(self):
        self.lobby_active = False
        for box in self.lobby_inputs.values():
            box.active = False
        if self.online is None:      # abandon a half-finished connection attempt
            self._net_pending = None
            if self.net is not None:
                self.net.close()
                self.net = None

    def _lobby_submit(self, kind):
        if not HAS_WEBSOCKET:
            self.lobby_status = "Missing package - run:  pip install websocket-client"
            return
        raw_url = self.lobby_inputs["server"].text.strip()
        url = normalize_server_url(raw_url)
        name = self.lobby_inputs["name"].text.strip() or "Player"
        if not url:
            self.lobby_status = "Enter the server address first."
            self._lobby_set_focus("server")
            return
        if kind == "join":
            code = self.lobby_inputs["code"].text.strip().upper()
            if len(code) < 4:
                self.lobby_status = "Type the room code your opponent shared."
                self._lobby_set_focus("code")
                return
            msg = {"type": "join", "code": code, "name": name}
        else:
            preset = CLOCK_PRESETS[self.clock_preset_index]
            msg = {"type": "create", "name": name, "color": self.lobby_color,
                   "clock": {"mode": preset[3], "minutes": preset[1], "increment": preset[2]},
                   "hazards": {"earthquake": self.hazards.earthquake_enabled,
                               "black_hole": self.hazards.black_hole_enabled,
                               "ice": self.hazards.ice_enabled}}
        save_online_config({"server_url": raw_url, "name": name})
        self.lobby_status = "Connecting..."
        self._net_pending = msg
        if self.net is not None and self.net.connected and self.net.url == url:
            self.net.send(msg)
            self._net_pending = None
        else:
            if self.net is None:
                self.net = NetClient()
            self.net.connect(url)

    def _lobby_click(self, pos):
        for key, box in self.lobby_inputs.items():
            if box.rect.collidepoint(pos):
                self._lobby_set_focus(key)
                return
        for b in self._lobby_buttons:
            if b.is_clicked(pos):
                b.trigger_press()
                self._lobby_action(b.action)
                return

    def _lobby_key(self, event):
        if event.key == pygame.K_ESCAPE:
            self._close_lobby()
        elif event.key == pygame.K_TAB:
            order = ["server", "name", "code"]
            step = -1 if (getattr(event, "mod", 0) & pygame.KMOD_SHIFT) else 1
            self._lobby_set_focus(order[(order.index(self.lobby_focus) + step) % 3])
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._lobby_submit("join" if self.lobby_inputs["code"].text.strip() else "create")
        else:
            box = self.lobby_inputs[self.lobby_focus]
            box.handle_key(event)
            if self.lobby_focus == "code":
                box.text = "".join(ch for ch in box.text.upper() if ch.isalnum())[:6]

    # ── Network events ────────────────────────────────────────────────────

    def _poll_network(self):
        """Drain everything the background thread queued since the last frame."""
        if self.net is None:
            return
        while True:
            try:
                msg = self.net.inbox.get_nowait()
            except queue.Empty:
                break
            self._handle_net_message(msg)
            if self.net is None:       # a handler may have torn the session down
                break

    def _handle_net_message(self, msg):
        t = msg.get("type")
        if t == "_connecting":
            n = msg.get("attempt", 1)
            if self.online:
                self.status_message = "Connection lost - reconnecting..."
            elif self.lobby_active:
                self.lobby_status = ("Connecting..." if n == 1 else
                                     f"Connecting... (attempt {n}) - a sleeping free-tier server can take about a minute")
        elif t == "_connected":
            if self.online and self.online.get("token"):
                self.net.send({"type": "rejoin", "code": self.online["code"], "token": self.online["token"]})
            elif self._net_pending:
                self.net.send(self._net_pending)
                self._net_pending = None
        elif t == "_disconnected":
            if self.online:
                self.online["connected"] = False
                self.status_message = "Connection lost - reconnecting..."
        elif t == "_error":
            if self.lobby_active and self.online is None:
                self.lobby_status = f"Can't reach the server: {str(msg.get('message', ''))[:70]}"
        elif t in ("created", "joined"):
            self._enter_online(msg)
        elif t == "state":
            self._apply_net_state(msg)
        elif t == "error":
            self._net_error(msg)
        elif t == "opponent_joined":
            self._notify(f"{msg.get('name', 'Opponent')} joined the room.")
        elif t == "opponent_left":
            self._notify(f"{msg.get('name', 'Opponent')} disconnected.")
        elif t == "opponent_reconnected":
            self._notify(f"{msg.get('name', 'Opponent')} is back.")
        elif t == "draw_offered":
            self._notify("Your opponent offers a draw - Accept or Decline.")
        elif t == "draw_declined":
            self._notify("Draw offer declined.")

    def _notify(self, text, seconds=5.0):
        """Show a transient notice that the next state refresh won't immediately erase."""
        self._net_notice_text = text
        self._net_notice_until = time.time() + seconds
        self._notice_key = self._snapshot_key     # expires early once the game moves on
        self.status_message = text

    def _net_error(self, msg):
        code, text = msg.get("code"), msg.get("message", "Server error")
        if self.online is None:
            self.lobby_status = text
            return
        if code == "room_not_found":       # our seat vanished (server restarted / room expired)
            self._leave_online(send_leave=False, message="That room no longer exists on the server.")
            return
        if code in ("illegal_move", "not_your_turn"):
            self._net_awaiting_ack = False   # roll back the optimistic move; the next state resyncs us
            self.animation = None
        self.status_message = text

    def _enter_online(self, msg):
        if msg.get("rejoined") and self.online:
            self.online["connected"] = True
            self.status_message = "Reconnected - resuming the game."
            return
        me = chess.WHITE if msg["you"] == "white" else chess.BLACK
        self._saved_hazard_flags = (self.hazards.earthquake_enabled,
                                    self.hazards.black_hole_enabled,
                                    self.hazards.ice_enabled)
        self.online = {"code": msg["code"], "token": msg["token"], "you": me,
                       "status": "waiting", "players": {}, "result": None, "reason": None,
                       "draw_offer_from": None, "rematch": {}, "connected": True}
        self.game_mode = "online"
        self.engine.new_game()
        self.engine.net_moves_uci = []
        self.human_color = me
        self.white_at_bottom = (me == chess.WHITE)
        self.selected_square, self.legal_targets = None, []
        self.dragging = False
        self.animation = None
        self.net_last_move = None
        self._net_awaiting_ack = False
        self.match_started = False
        self.app_mode = "play"
        self.show_more = False
        self.lobby_active = False
        for box in self.lobby_inputs.values():
            box.active = False
        self._online_btn_sig = None
        self._build_buttons()
        if msg["type"] == "created":
            self.status_message = f"Room {msg['code']} created - share this code with your opponent."
        else:
            self.status_message = f"Joined room {msg['code']}."

    def _online_button_sig(self):
        o = self.online or {}
        me = o.get("you", chess.WHITE)
        players = o.get("players") or {}
        rm = o.get("rematch") or {}
        return (o.get("status"), bool((players.get(_cn(me)) or {}).get("ready")),
                o.get("draw_offer_from"), bool(rm.get(_cn(me))), bool(rm.get(_cn(not me))))

    def _result_text(self, st):
        res, reason, me = st["result"], st["reason"], self.online["you"]
        if res == "1/2-1/2":
            why = {"draw_agreed": "agreement", "stalemate": "stalemate",
                   "insufficient_material": "insufficient material", "repetition": "repetition",
                   "seventyfive_moves": "the 75-move rule"}.get(reason, reason or "unknown reason")
            return f"Draw by {why}. Use Rematch to play again."
        i_won = (res == "1-0") == (me == chess.WHITE)
        win_lose = {
            "checkmate":   ("You win by checkmate!",                         "You lose by checkmate."),
            "resignation": ("You win - your opponent resigned!",             "You lose - you resigned."),
            "timeout":     ("You win on time!",                              "You lose on time."),
            "king_lost":   ("You win - your opponent's king was lost to the board!",
                            "You lose - your king was lost to the board."),
            "abandonment": ("You win - your opponent left the game.",        "You lose - you left the game."),
        }.get(reason, ("You win!", "You lose."))
        return win_lose[0 if i_won else 1] + " Rematch?"

    def _online_status_line(self, st):
        me = self.online["you"]
        players = st["players"]
        opp = players.get(_cn(not me))
        opp_name = opp["name"] if opp else "your opponent"
        status = st["status"]
        if status == "waiting":
            return f"Room {st['code']} - waiting for an opponent. Share the code!"
        if status == "ready":
            if (players.get(_cn(me)) or {}).get("ready"):
                return f"Waiting for {opp_name} to press Ready..."
            return "Both players are here - press I'm Ready to start."
        if status == "playing":
            if st["draw_offer_from"] == _cn(not me):
                return f"{opp_name} offers a draw - Accept or Decline."
            if st["draw_offer_from"] == _cn(me):
                return "Draw offer sent."
            check = "Check! " if (self.engine.board.is_check() and self.hazards.king_lost_color is None) else ""
            return check + ("Your move." if st["turn"] == _cn(me) else f"Waiting for {opp_name}...")
        return self._result_text(st)

    def _apply_net_state(self, st):
        """Adopt the server's authoritative snapshot (board, clocks, hazards, status)."""
        o = self.online
        if o is None:
            return
        me = chess.WHITE if st["you"] == "white" else chess.BLACK
        o.update(you=me, status=st["status"], players=st["players"], result=st["result"],
                 reason=st["reason"], draw_offer_from=st["draw_offer_from"],
                 rematch=st["rematch"], connected=True)
        if me != self.human_color:                  # a rematch swapped the colours
            self.human_color = me
            self.white_at_bottom = (me == chess.WHITE)
            self.selected_square, self.legal_targets = None, []

        new_ply = st["ply"]
        old_ply = len(self.engine.san_history)
        stale = self._net_awaiting_ack and new_ply < self._net_expected_ply
        if not stale:
            slide = None
            if st["last_move"] and new_ply == old_ply + 1 and st["last_move_by"] != _cn(me):
                mv = chess.Move.from_uci(st["last_move"])
                moved = self.engine.board.piece_at(mv.from_square)
                if moved:
                    slide = (moved, mv.from_square, mv.to_square)
            self.engine.board = chess.Board(st["fen"])
            self.engine.san_history = list(st["moves_san"])
            self.engine.net_moves_uci = list(st["moves_uci"])
            self.engine.redo_stack.clear()
            self.net_last_move = chess.Move.from_uci(st["last_move"]) if st["last_move"] else None
            if new_ply >= self._net_expected_ply:
                self._net_awaiting_ack = False
            if slide and self.animation is None:
                self._start_animation(slide[0], slide[1], slide[2], trigger_ai_next=False)
            if new_ply == 0:
                self.selected_square, self.legal_targets = None, []

        self.hazards.load_dict(st["hazards"])
        self.game_clock.load_dict(st["clock"])
        self.match_started = (st["status"] == "playing")
        w, b = st["players"].get("white"), st["players"].get("black")
        self.engine.white_name = w["name"] if w else "White"
        self.engine.black_name = b["name"] if b else "Black"
        self.engine.net_result = st["result"]
        self._last_status_line = self._online_status_line(st)
        if (st["status"], st["ply"]) != self._notice_key:
            self._net_notice_until = 0.0          # a move was played / status changed: notice is stale
        self._snapshot_key = (st["status"], st["ply"])
        if st["status"] != "over" and time.time() < self._net_notice_until:
            self.status_message = self._net_notice_text
        else:
            self.status_message = self._last_status_line

        sig = self._online_button_sig()
        if sig != self._online_btn_sig:
            self._online_btn_sig = sig
            self._build_buttons()

    def _leave_online(self, send_leave=True, message="Left the online room."):
        if self.net is not None:
            if send_leave and self.net.connected:
                self.net.send({"type": "leave"})
            self.net.close()
            self.net = None
        self.online = None
        self.game_mode = "vs_ai"
        self.human_color = chess.WHITE
        self.white_at_bottom = True
        self.net_last_move = None
        self._net_pending = None
        self._net_awaiting_ack = False
        self.animation = None
        self.selected_square, self.legal_targets = None, []
        self.engine.new_game()
        if self._saved_hazard_flags is not None:
            (self.hazards.earthquake_enabled,
             self.hazards.black_hole_enabled,
             self.hazards.ice_enabled) = self._saved_hazard_flags
        self.hazards.reset()
        preset = CLOCK_PRESETS[self.clock_preset_index]
        self.game_clock.reset(preset[1], preset[2], preset[3])
        self.match_started = False
        self.show_more = False
        self._build_buttons()
        self.status_message = message

    def _handle_net_button(self, action):
        if self.online is None or self.net is None:
            return
        status = self.online.get("status")
        if action == "net_ready":
            if status == "ready":
                self.net.send({"type": "ready"})
        elif action == "net_resign":
            if status != "playing":
                return
            if time.time() < self._resign_armed_until:          # second click within 3s confirms
                self._resign_armed_until = 0
                self.btn_resign.label = "Resign"
                self.net.send({"type": "resign"})
            else:
                self._resign_armed_until = time.time() + 3
                self.btn_resign.label = "Confirm Resign?"
                self.status_message = "Click Resign again within 3 seconds to confirm."
        elif action == "net_draw":
            if status == "playing":
                self.net.send({"type": "draw_offer"})
                self.status_message = "Draw offer sent."
        elif action == "net_draw_accept":
            self.net.send({"type": "draw_accept"})
        elif action == "net_draw_decline":
            self.net.send({"type": "draw_decline"})
        elif action == "net_rematch":
            if status == "over":
                self.net.send({"type": "rematch"})
        elif action == "net_leave":
            self._leave_online(send_leave=True)
        elif action == "net_copy_code":
            ok = set_clipboard_text(self.online["code"])
            self.status_message = (f"Room code {self.online['code']} copied." if ok
                                   else f"Room code: {self.online['code']}")

    def _tick_online_ui(self):
        """Per-frame housekeeping for online-only UI (notice expiry, Resign confirm timeout)."""
        if self._net_notice_until and time.time() > self._net_notice_until:
            self._net_notice_until = 0.0
            if self.game_mode == "online" and self._last_status_line:
                self.status_message = self._last_status_line
        if self._resign_armed_until and time.time() > self._resign_armed_until:
            self._resign_armed_until = 0
            btn = getattr(self, "btn_resign", None)
            if btn is not None and self.game_mode == "online":
                btn.label = "Resign"

    # ── Button dispatch ───────────────────────────────────────────────────

    def handle_button(self, action):
        if action == "noop":
            return

        # ── Online actions ────────────────────────────────────────────────
        if action == "open_lobby":
            self.lobby_active = True
            self.lobby_status = "" if HAS_WEBSOCKET else "Missing package - run:  pip install websocket-client"
            self._lobby_set_focus(self.lobby_focus)
            return
        if action.startswith("net_"):
            self._handle_net_button(action)
            return

        if action == "new_game":
            self.new_game()

        elif action == "start_match":
            if not self.match_started:
                self.match_started = True
                self.game_clock.start_turn(self.engine.board.turn)
                self.btn_start.label = "Match in Progress"
                self.status_message = "Match started — good luck!"

        elif action == "toggle_more":
            self.show_more = not self.show_more
            self.btn_more.label = "\u22ef  Less Options" if self.show_more else "\u22ef  More Options"

        elif action == "undo":
            self.engine.undo()
            if self.app_mode == "play":
                # also undo the AI reply if it was the AI's move on top, so the
                # human doesn't have to click undo twice for one "blunder"
                if self.engine.board.turn != self.human_color and self.engine.board.move_stack:
                    self.engine.undo()
            self.status_message = ""

        elif action == "redo":
            self.engine.redo()
            # symmetric redo of the AI move if one is queued
            if self.app_mode == "play" and self.engine.board.turn != self.human_color:
                self.engine.redo()

        elif action == "toggle_sandbox":
            if self.app_mode == "play":
                self.app_mode = "sandbox"
                self.show_more = False   # collapse secondary panel — palette needs the space
                self.engine.clear_board_for_editing()
                self.status_message = "Sandbox mode — click palette pieces, then click the board to place them."
            else:
                ok = self.engine.finalize_sandbox(turn=chess.WHITE)
                if ok:
                    self.app_mode = "play"
                    self.status_message = "Position applied — back to play mode."
                    if self.match_started:
                        self.game_clock.start_turn(self.engine.board.turn)
                else:
                    self.status_message = "Invalid position — each side needs exactly one king."

        elif action == "import_fen":
            self.fen_dialog_active = True
            self.fen_input.text = ""
            self.fen_input.active = True

        elif action == "export_fen":
            fen = self.engine.export_fen()
            if HAS_CLIPBOARD:
                try:
                    pyperclip.copy(fen)
                    self.status_message = "FEN copied to clipboard."
                except Exception:
                    self.status_message = f"FEN: {fen}"
            else:
                self.status_message = f"FEN: {fen}"
            print(f"[FEN] {fen}")

        elif action == "save_pgn":
            filename = f"arise_game_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.pgn"
            if self.engine.save_pgn(filename):
                self.status_message = f"Saved {filename}"
            else:
                self.status_message = "Failed to save PGN."

        elif action == "cycle_theme":
            self.theme_index = (self.theme_index + 1) % len(THEME_ORDER)
            self.theme = THEMES[THEME_ORDER[self.theme_index]]
            self.btn_theme.label = f"Theme: {THEME_ORDER[self.theme_index]}"

        elif action == "cycle_clock":
            self.clock_preset_index = (self.clock_preset_index + 1) % len(CLOCK_PRESETS)
            preset = CLOCK_PRESETS[self.clock_preset_index]
            self.game_clock.reset(preset[1], preset[2], preset[3])
            if self.match_started:
                self.game_clock.start_turn(self.engine.board.turn)
            self.btn_clock.label = f"Clock: {preset[0]}"

        elif action == "cycle_ai":
            idx = ChessAI.DIFFICULTIES.index(self.ai.difficulty)
            self.ai.difficulty = ChessAI.DIFFICULTIES[(idx + 1) % len(ChessAI.DIFFICULTIES)]
            self.btn_ai.label = f"Difficulty: {self.ai.difficulty}"
            if self.ai.difficulty == "master":
                if self.ai.ensure_stockfish():
                    self.status_message = f"Master mode: using Stockfish ({self.ai._stockfish_path})"
                else:
                    self.status_message = (
                        self.ai._stockfish_unavailable_reason + " Falling back to Hard difficulty."
                    )

        elif action == "cycle_piece_style":
            idx = PIECE_STYLES.index(self.piece_style)
            self.piece_style = PIECE_STYLES[(idx + 1) % len(PIECE_STYLES)]
            self._piece_surface_cache.clear()   # old style's cached surfaces are stale
            self.btn_piece_style.label = f"Pieces: {PIECE_STYLE_LABELS[self.piece_style]}"

        elif action == "toggle_earthquake":
            self.hazards.earthquake_enabled = not self.hazards.earthquake_enabled
            self.hazards.earthquake_timer = 0   # fresh countdown whichever way it's toggled
            self.btn_quake.label = f"Quake: {'ON' if self.hazards.earthquake_enabled else 'OFF'}"
            self.status_message = ("Earthquakes enabled." if self.hazards.earthquake_enabled
                                    else "Earthquakes disabled.")

        elif action == "toggle_black_hole":
            self.hazards.black_hole_enabled = not self.hazards.black_hole_enabled
            self.hazards.black_hole = None   # any active hole vanishes immediately when turned off
            self.hazards.black_hole_wait = ChaosHazards.BLACK_HOLE_INTERVAL
            self.btn_hole.label = f"Hole: {'ON' if self.hazards.black_hole_enabled else 'OFF'}"
            self.status_message = ("Black holes enabled." if self.hazards.black_hole_enabled
                                    else "Black holes disabled.")

        elif action == "toggle_ice":
            self.hazards.ice_enabled = not self.hazards.ice_enabled
            self.hazards.ice_squares.clear()   # existing ice thaws immediately when turned off
            self.hazards.ice_timer = 0
            self.btn_ice.label = f"Ice: {'ON' if self.hazards.ice_enabled else 'OFF'}"
            self.status_message = ("Thawing ice enabled." if self.hazards.ice_enabled
                                    else "Thawing ice disabled.")

        elif action == "flip_board":
            self.white_at_bottom = not self.white_at_bottom

        elif action == "vision_mode":
            detect_chessboard()   # blocks until user presses Q, then returns here

    # ── Sandbox interactions ──────────────────────────────────────────────

    def handle_sandbox_click(self, pos):
        for entry in self.palette_buttons:
            if entry["rect"].collidepoint(pos):
                self.sandbox_selected_piece = (entry["piece_type"], entry["color"])
                return
        if self.eraser_rect.collidepoint(pos):
            self.sandbox_selected_piece = "erase"
            return

        square = screen_to_square(pos, self.white_at_bottom)
        if square is None:
            return
        if self.sandbox_selected_piece == "erase":
            self.engine.remove_piece(square)
        elif self.sandbox_selected_piece is not None:
            pt, color = self.sandbox_selected_piece
            self.engine.set_piece(square, chess.Piece(pt, color))

    # ── Event handling ────────────────────────────────────────────────────

    def handle_mouse_down(self, pos, button):
        if self.lobby_active:
            if button == 1:
                self._lobby_click(pos)
            return  # modal
        if self.fen_dialog_active:
            return  # modal — ignore board/panel clicks while dialog is open

        if pos[0] >= BOARD_PIXELS:
            for b in self.buttons:
                if b.is_clicked(pos):
                    b.trigger_press()
                    self.handle_button(b.action)
                    return
            if self.show_more:
                for b in self._secondary_buttons:
                    if b.is_clicked(pos):
                        b.trigger_press()
                        self.handle_button(b.action)
                        return
            if self.app_mode == "sandbox":
                self.handle_sandbox_click(pos)
            return

        if self.app_mode == "sandbox":
            self.handle_sandbox_click(pos)
            return

        if self.hazards.king_lost_color is not None:
            return   # game over via hazard — board is frozen, only panel buttons work

        if self.animation is not None:
            return   # a piece is mid-slide — ignore board input until it lands

        if not self.match_started:
            if self.game_mode == "online":
                st = (self.online or {}).get("status")
                self.status_message = {"waiting": "Waiting for an opponent to join...",
                                       "ready": "Press I'm Ready to start the game.",
                                       "over": "This game is over - use Rematch or Leave Room."
                                       }.get(st, self.status_message)
            else:
                self.status_message = "Click \u25b6 Start Match to begin!"
            return

        # ── Play mode board click ────────────────────────────────────────
        square = screen_to_square(pos, self.white_at_bottom)
        if square is None:
            return

        if button == 1:  # left click
            if self.selected_square is not None and square in self.legal_targets:
                # Click-to-move (no drag involved) — slide the piece there.
                self.attempt_move(self.selected_square, square, animate=True)
                return

            piece = self.engine.board.piece_at(square)
            if piece and piece.color == self.engine.board.turn and piece.color == self.human_color:
                self.selected_square = square
                self.legal_targets = self.engine.legal_destinations(square)
                self.dragging = True
                self.drag_square = square
                self.drag_pos = pos
            else:
                self.selected_square = None
                self.legal_targets = []

    def handle_mouse_motion(self, pos):
        if self.dragging:
            self.drag_pos = pos

    def handle_mouse_up(self, pos, button):
        if self.dragging:
            if pos[0] < BOARD_PIXELS:
                target = screen_to_square(pos, self.white_at_bottom)
                if target is not None and target in self.legal_targets:
                    # The drag itself already animated the move visually — finish instantly.
                    self.attempt_move(self.drag_square, target, animate=False)
            self.dragging = False
            self.drag_square = None

    def handle_key(self, event):
        if self.lobby_active:
            self._lobby_key(event)
            return
        if self.fen_dialog_active:
            result = self.fen_input.handle_key(event)
            if result == "submit":
                if self.engine.import_fen(self.fen_input.text):
                    self.status_message = "FEN loaded."
                    self.game_clock.start_turn(self.engine.board.turn)
                else:
                    self.status_message = "Invalid FEN string."
                self.fen_dialog_active = False
                self.fen_input.active = False
            elif result == "cancel":
                self.fen_dialog_active = False
                self.fen_input.active = False

    # ── Rendering ─────────────────────────────────────────────────────────

    def _render_board(self):
        theme = self.theme
        last = self.net_last_move if self.game_mode == "online" else self.engine.last_move()

        for square in chess.SQUARES:
            x, y = square_to_screen(square, self.white_at_bottom)
            is_light = (chess.square_rank(square) + chess.square_file(square)) % 2 == 1
            colour = theme["light"] if is_light else theme["dark"]
            pygame.draw.rect(self.screen, colour, (x, y, SQUARE, SQUARE))

            if last and square in (last.from_square, last.to_square):
                overlay = pygame.Surface((SQUARE, SQUARE), pygame.SRCALPHA)
                overlay.fill((*theme["last_move"], 110))
                self.screen.blit(overlay, (x, y))

            if square == self.selected_square:
                pygame.draw.rect(self.screen, theme["highlight"], (x, y, SQUARE, SQUARE), 4)

        # ── Chaos Mode hazard overlays ────────────────────────────────────
        if self.hazards.any_enabled:
            # Ice squares — pale cyan tint, darker the longer something has stood on it
            for sq, info in self.hazards.ice_squares.items():
                x, y = square_to_screen(sq, self.white_at_bottom)
                alpha = 70 + info["turns"] * 40   # gets more opaque as danger increases
                overlay = pygame.Surface((SQUARE, SQUARE), pygame.SRCALPHA)
                overlay.fill((140, 220, 255, min(alpha, 200)))
                self.screen.blit(overlay, (x, y))
                pygame.draw.rect(self.screen, (200, 240, 255), (x, y, SQUARE, SQUARE), 2)

            # Black hole — dark purple void with concentric rings, shows turns left
            if self.hazards.black_hole is not None:
                hole = self.hazards.black_hole
                x, y = square_to_screen(hole["square"], self.white_at_bottom)
                cx, cy = x + SQUARE // 2, y + SQUARE // 2
                overlay = pygame.Surface((SQUARE, SQUARE), pygame.SRCALPHA)
                overlay.fill((30, 0, 40, 180))
                self.screen.blit(overlay, (x, y))
                pulse = (pygame.time.get_ticks() // 200) % 3
                for ring in range(3):
                    radius = SQUARE // 2 - ring * 10 - pulse * 3
                    if radius > 2:
                        pygame.draw.circle(self.screen, (170, 60, 220), (cx, cy), radius, 2)
                remaining_txt = self.font_small.render(str(hole["remaining"]), True, (240, 200, 255))
                self.screen.blit(remaining_txt, remaining_txt.get_rect(center=(cx, cy)))

        # Check flash on king square
        board = self.engine.board
        if board.is_check():
            king_sq = board.king(board.turn)
            if king_sq is not None:
                blink = (pygame.time.get_ticks() // 300) % 2 == 0
                if blink:
                    x, y = square_to_screen(king_sq, self.white_at_bottom)
                    overlay = pygame.Surface((SQUARE, SQUARE), pygame.SRCALPHA)
                    overlay.fill((*theme["check"], 140))
                    self.screen.blit(overlay, (x, y))

        # Legal destination dots
        for target in self.legal_targets:
            x, y = square_to_screen(target, self.white_at_bottom)
            centre = (x + SQUARE // 2, y + SQUARE // 2)
            is_capture = board.piece_at(target) is not None
            if is_capture:
                pygame.draw.circle(self.screen, theme["legal_dot"], centre, SQUARE // 2 - 4, 5)
            else:
                pygame.draw.circle(self.screen, theme["legal_dot"], centre, SQUARE // 8)

        # Pieces (skip the one currently being dragged, and the one currently
        # sliding via animation — both are drawn separately, on top)
        animating_to_sq = self.animation["to_sq"] if self.animation else None
        for square in chess.SQUARES:
            if self.dragging and square == self.drag_square:
                continue
            if animating_to_sq is not None and square == animating_to_sq:
                continue
            piece = board.piece_at(square)
            if piece:
                x, y = square_to_screen(square, self.white_at_bottom)
                surf = self.get_piece_surface(piece, SQUARE)
                self.screen.blit(surf, (x, y))

        if self.dragging and self.drag_square is not None:
            piece = board.piece_at(self.drag_square)
            if piece:
                px, py = self.drag_pos[0] - SQUARE // 2, self.drag_pos[1] - SQUARE // 2
                surf = self.get_piece_surface(piece, SQUARE)
                self.screen.blit(surf, (px, py))

        if self.animation is not None:
            anim = self.animation
            now = pygame.time.get_ticks()
            progress = min(1.0, (now - anim["start"]) / anim["duration"])
            eased = 1 - (1 - progress) ** 3   # ease-out cubic — fast start, gentle landing
            fx, fy = square_to_screen(anim["from_sq"], self.white_at_bottom)
            tx, ty = square_to_screen(anim["to_sq"], self.white_at_bottom)
            cur_x = fx + (tx - fx) * eased
            cur_y = fy + (ty - fy) * eased
            surf = self.get_piece_surface(anim["piece"], SQUARE)
            self.screen.blit(surf, (cur_x, cur_y))

        # Board border
        pygame.draw.rect(self.screen, theme["border"], (0, 0, BOARD_PIXELS, BOARD_PIXELS), 3)

    # ── Piece rendering — dispatches to one of 3 visual styles, cached ────

    def _get_font(self, kind: str, size: int):
        key = (kind, size)
        if key not in self._font_cache:
            if kind == "unicode":
                self._font_cache[key] = pygame.font.SysFont(
                    "segoeuisymbol,arial,dejavusans", int(size * 0.72))
            elif kind == "letter":
                self._font_cache[key] = pygame.font.SysFont(
                    "arial", int(size * 0.46), bold=True)
        return self._font_cache[key]

    def get_piece_surface(self, piece: chess.Piece, size: int) -> pygame.Surface:
        """Returns a cached, transparent size×size surface with the piece drawn
        in the currently selected visual style. Reused for the board, the
        dragged piece, and the sandbox palette swatches."""
        key = (self.piece_style, piece.symbol(), size)
        cached = self._piece_surface_cache.get(key)
        if cached is not None:
            return cached

        surf = pygame.Surface((size, size), pygame.SRCALPHA)
        if self.piece_style == "minimalist_vector":
            self._draw_vector_onto(surf, piece, size)
        elif self.piece_style == "letter_notation":
            self._draw_letter_onto(surf, piece, size)
        else:
            self._draw_unicode_onto(surf, piece, size)

        self._piece_surface_cache[key] = surf
        return surf

    def _draw_unicode_onto(self, surf: pygame.Surface, piece: chess.Piece, size: int):
        """Style 1 — classic Unicode chess glyphs with a thin outline for legibility."""
        font = self._get_font("unicode", size)
        symbol = UNICODE_PIECES[piece.symbol()]
        colour  = (255, 255, 255) if piece.color == chess.WHITE else (20, 20, 20)
        outline = (20, 20, 20)    if piece.color == chess.WHITE else (230, 230, 230)
        centre = (size // 2, size // 2)
        for dx, dy in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
            o_txt = font.render(symbol, True, outline)
            o_rect = o_txt.get_rect(center=(centre[0] + dx, centre[1] + dy))
            surf.blit(o_txt, o_rect)
        txt = font.render(symbol, True, colour)
        surf.blit(txt, txt.get_rect(center=centre))

    def _draw_letter_onto(self, surf: pygame.Surface, piece: chess.Piece, size: int):
        """Style 2 — bold letter (K/Q/R/B/N/P) inside a coloured disc.
        Colour is conveyed by the disc, not by letter case, so it stays
        readable at small palette sizes too."""
        cx, cy = size // 2, size // 2
        r = size // 2 - max(2, size // 16)
        bg      = (248, 248, 248) if piece.color == chess.WHITE else (32, 32, 32)
        border  = (25, 25, 25)    if piece.color == chess.WHITE else (225, 225, 225)
        lettercol = (25, 25, 25)  if piece.color == chess.WHITE else (245, 245, 245)

        pygame.draw.circle(surf, bg, (cx, cy), r)
        pygame.draw.circle(surf, border, (cx, cy), r, 2)

        letters = {chess.PAWN: "P", chess.KNIGHT: "N", chess.BISHOP: "B",
                   chess.ROOK: "R", chess.QUEEN: "Q", chess.KING: "K"}
        font = self._get_font("letter", size)
        txt = font.render(letters[piece.piece_type], True, lettercol)
        surf.blit(txt, txt.get_rect(center=(cx, cy)))

    def _draw_vector_onto(self, surf: pygame.Surface, piece: chess.Piece, size: int):
        """Style 3 — flat geometric icons built from basic shapes, no font needed."""
        import math
        cx, cy = size // 2, size // 2
        r = size // 2 - max(3, size // 10)
        fg      = (250, 250, 250) if piece.color == chess.WHITE else (25, 25, 25)
        outline = (25, 25, 25)    if piece.color == chess.WHITE else (235, 235, 235)
        pt = piece.piece_type

        if pt == chess.PAWN:
            head_c = (cx, int(cy - r * 0.15))
            pygame.draw.circle(surf, fg, head_c, int(r * 0.55))
            pygame.draw.circle(surf, outline, head_c, int(r * 0.55), 2)
            base = pygame.Rect(0, 0, int(r * 1.3), int(r * 0.5))
            base.center = (cx, int(cy + r * 0.55))
            pygame.draw.rect(surf, fg, base, border_radius=int(r * 0.2))
            pygame.draw.rect(surf, outline, base, 2, border_radius=int(r * 0.2))

        elif pt == chess.KNIGHT:
            pts = [(cx - r * 0.5, cy + r * 0.7), (cx - r * 0.5, cy - r * 0.2),
                   (cx + r * 0.1, cy - r * 0.8), (cx + r * 0.6, cy - r * 0.5),
                   (cx + r * 0.15, cy - r * 0.15), (cx + r * 0.5, cy + r * 0.7)]
            pygame.draw.polygon(surf, fg, pts)
            pygame.draw.polygon(surf, outline, pts, 2)

        elif pt == chess.BISHOP:
            pts = [(cx, cy - r * 0.9), (cx + r * 0.55, cy + r * 0.3),
                   (cx, cy + r * 0.75), (cx - r * 0.55, cy + r * 0.3)]
            pygame.draw.polygon(surf, fg, pts)
            pygame.draw.polygon(surf, outline, pts, 2)
            pygame.draw.circle(surf, outline, (cx, int(cy - r * 0.9)), max(2, int(r * 0.08)))

        elif pt == chess.ROOK:
            body = pygame.Rect(0, 0, int(r * 1.3), int(r * 1.0))
            body.midbottom = (cx, int(cy + r * 0.85))
            pygame.draw.rect(surf, fg, body)
            pygame.draw.rect(surf, outline, body, 2)
            for i in range(3):
                mx = body.left + body.width * (i + 0.5) / 3
                merlon = pygame.Rect(0, 0, int(body.width / 3.4), int(r * 0.35))
                merlon.midbottom = (mx, body.top + 2)
                pygame.draw.rect(surf, fg, merlon)
                pygame.draw.rect(surf, outline, merlon, 2)

        elif pt == chess.QUEEN:
            pygame.draw.circle(surf, fg, (cx, cy), int(r * 0.75))
            pygame.draw.circle(surf, outline, (cx, cy), int(r * 0.75), 2)
            for ang_deg in (-90, -50, -10, -130, -170):
                ang = math.radians(ang_deg)
                tip = (cx + math.cos(ang) * r * 1.05, cy + math.sin(ang) * r * 1.05)
                tip_i = (int(tip[0]), int(tip[1]))
                pygame.draw.circle(surf, fg, tip_i, max(2, int(r * 0.13)))
                pygame.draw.circle(surf, outline, tip_i, max(2, int(r * 0.13)), 1)

        elif pt == chess.KING:
            body_c = (cx, int(cy + r * 0.1))
            pygame.draw.circle(surf, fg, body_c, int(r * 0.7))
            pygame.draw.circle(surf, outline, body_c, int(r * 0.7), 2)
            cross_v = pygame.Rect(0, 0, max(2, int(r * 0.16)), int(r * 0.55))
            cross_v.midbottom = (cx, int(cy - r * 0.35))
            cross_h = pygame.Rect(0, 0, int(r * 0.5), max(2, int(r * 0.16)))
            cross_h.center = (cx, int(cy - r * 0.55))
            pygame.draw.rect(surf, fg, cross_v)
            pygame.draw.rect(surf, outline, cross_v, 1)
            pygame.draw.rect(surf, fg, cross_h)
            pygame.draw.rect(surf, outline, cross_h, 1)

    def _render_panel(self):
        theme = self.theme
        panel_rect = pygame.Rect(BOARD_PIXELS, 0, PANEL_WIDTH, WINDOW_H)
        pygame.draw.rect(self.screen, theme["panel"], panel_rect)

        mouse_pos = pygame.mouse.get_pos()
        for b in self.buttons:
            b.draw(self.screen, self.font_small, theme, mouse_pos)
        if self.show_more:
            for b in self._secondary_buttons:
                b.draw(self.screen, self.font_small, theme, mouse_pos)

        # Content below the buttons starts further down when "More Options" is expanded
        self._panel_y_after_buttons = (
            self._secondary_bottom_y if self.show_more else self._primary_bottom_y
        ) + 10
        if self.game_mode == "online":
            self._render_online_header()
            self._panel_y_after_buttons += 62

        if self.app_mode == "sandbox":
            self._render_sandbox_palette()
        else:
            self._render_move_history()
            if self.hazards.any_enabled:
                self._render_hazard_log()
            self._render_clock()

    def _render_online_header(self):
        """Room code / who's who / connection state, under the online buttons."""
        theme, o = self.theme, self.online or {}
        y = self._panel_y_after_buttons
        me = o.get("you", chess.WHITE)
        players = o.get("players") or {}
        opp = players.get(_cn(not me))
        head = self.font.render(f"Online  -  Room {o.get('code', '')}", True, theme["highlight"])
        self.screen.blit(head, (BOARD_PIXELS + 16, y))
        line = f"You: {_cn(me).capitalize()}   vs   {opp['name'] if opp else '(waiting...)'}"
        self.screen.blit(self.font_small.render(line, True, theme["text"]), (BOARD_PIXELS + 16, y + 24))
        if not o.get("connected", True) or (self.net is not None and not self.net.connected):
            state, colour = "Reconnecting...", theme["check"]
        elif opp and not opp.get("connected", True):
            state, colour = f"{opp['name']} is disconnected", theme["check"]
        else:
            state, colour = "Connected", theme["text"]
        self.screen.blit(self.font_small.render(state, True, colour), (BOARD_PIXELS + 16, y + 42))

    def _render_sandbox_palette(self):
        theme = self.theme
        y = self._panel_y_after_buttons
        label = self.font.render("Sandbox Palette", True, theme["text"])
        self.screen.blit(label, (BOARD_PIXELS + 16, y))

        for entry in self.palette_buttons:
            selected = self.sandbox_selected_piece == (entry["piece_type"], entry["color"])
            bg = theme["highlight"] if selected else theme["panel_btn"]
            pygame.draw.rect(self.screen, bg, entry["rect"], border_radius=4)
            pygame.draw.rect(self.screen, theme["border"], entry["rect"], 2, border_radius=4)

            piece_obj = chess.Piece(entry["piece_type"], entry["color"])
            swatch_size = entry["rect"].width - 4
            surf = self.get_piece_surface(piece_obj, swatch_size)
            self.screen.blit(surf, surf.get_rect(center=entry["rect"].center))

        eraser_selected = self.sandbox_selected_piece == "erase"
        bg = theme["highlight"] if eraser_selected else theme["panel_btn"]
        pygame.draw.rect(self.screen, bg, self.eraser_rect, border_radius=4)
        pygame.draw.rect(self.screen, theme["border"], self.eraser_rect, 2, border_radius=4)
        etxt = self.font_small.render("Erase", True, theme["text"])
        self.screen.blit(etxt, etxt.get_rect(center=self.eraser_rect.center))

        hint_y = self._sandbox_panel_bottom
        hint = self.font_small.render("Click 'Toggle Sandbox' again to apply.",
                                       True, theme["text"])
        self.screen.blit(hint, (BOARD_PIXELS + 16, hint_y))

    def _render_move_history(self):
        theme = self.theme
        y = self._panel_y_after_buttons
        label = self.font.render("Move History", True, theme["text"])
        self.screen.blit(label, (BOARD_PIXELS + 16, y))
        y += 28

        history = self.engine.san_history
        row_y = y
        # Leave extra room for the (now larger, 3-status) hazard log panel when Chaos Mode is active
        cutoff = WINDOW_H - 340 if self.hazards.any_enabled else WINDOW_H - 160
        for i in range(0, len(history), 2):
            move_no = i // 2 + 1
            white_move = history[i]
            black_move = history[i + 1] if i + 1 < len(history) else ""
            line = f"{move_no}. {white_move}  {black_move}"
            txt = self.font_small.render(line, True, theme["text"])
            self.screen.blit(txt, (BOARD_PIXELS + 16, row_y))
            row_y += 20
            if row_y > cutoff:
                # stop drawing once we'd overlap other panels; PGN export
                # still has the FULL history even if the panel can't show it
                break

    def _render_hazard_log(self):
        """Chaos Mode status panel — shows only the currently-enabled hazards'
        independent timers, plus recent events. Each hazard is a separate
        feature, so a disabled one doesn't get a countdown line at all."""
        theme = self.theme
        hz = self.hazards
        y = WINDOW_H - 290
        pygame.draw.line(self.screen, theme["border"],
                          (BOARD_PIXELS + 10, y - 8), (WINDOW_W - 10, y - 8), 2)

        header = self.font.render("Chaos Log", True, theme["check"])
        self.screen.blit(header, (BOARD_PIXELS + 16, y))
        y += 22

        status_lines = []
        if hz.earthquake_enabled:
            quake_in = ChaosHazards.EARTHQUAKE_INTERVAL - hz.earthquake_timer
            status_lines.append(f"Earthquake in {quake_in} ply")
        if hz.black_hole_enabled:
            if hz.black_hole is not None:
                status_lines.append(f"Black Hole: active, closes in {hz.black_hole['remaining']}")
            else:
                status_lines.append(f"Black Hole: opens in {hz.black_hole_wait}")
        if hz.ice_enabled:
            ice_in = ChaosHazards.ICE_INTERVAL - hz.ice_timer
            status_lines.append(f"Ice in {ice_in} ply")

        for line in status_lines:
            txt = self.font_small.render(line, True, theme["text"])
            self.screen.blit(txt, (BOARD_PIXELS + 16, y))
            y += 18

        y += 4
        for entry in hz.log[-4:]:
            text = entry if len(entry) <= 44 else entry[:43] + "…"
            txt = self.font_small.render(text, True, theme["text"])
            self.screen.blit(txt, (BOARD_PIXELS + 16, y))
            y += 18

    def _render_clock(self):
        theme = self.theme
        y = WINDOW_H - 110
        pygame.draw.line(self.screen, theme["border"],
                          (BOARD_PIXELS + 10, y - 10), (WINDOW_W - 10, y - 10), 2)

        w_time = ChessClock.format_time(self.game_clock.get_display_time(chess.WHITE))
        b_time = ChessClock.format_time(self.game_clock.get_display_time(chess.BLACK))

        w_colour = theme["check"] if self.game_clock.is_flagged(chess.WHITE) else theme["text"]
        b_colour = theme["check"] if self.game_clock.is_flagged(chess.BLACK) else theme["text"]

        w_name = b_name = None
        if self.game_mode == "online":
            pl = (self.online or {}).get("players") or {}
            w_name = (pl.get("white") or {}).get("name")
            b_name = (pl.get("black") or {}).get("name")
        w_label = self.font.render(f"{(w_name or 'White')[:12]}: {w_time}", True, w_colour)
        b_label = self.font.render(f"{(b_name or 'Black')[:12]}: {b_time}", True, b_colour)
        self.screen.blit(w_label, (BOARD_PIXELS + 16, y))
        self.screen.blit(b_label, (BOARD_PIXELS + 16, y + 28))

    def _render_status_bar(self):
        theme = self.theme
        rect = pygame.Rect(0, BOARD_PIXELS, BOARD_PIXELS, WINDOW_H - BOARD_PIXELS)
        pygame.draw.rect(self.screen, theme["background"], rect)
        if self.status_message:
            txt = self.font.render(self.status_message, True, theme["text"])
            self.screen.blit(txt, (10, BOARD_PIXELS + 8))

    def _render_fen_dialog(self):
        overlay = pygame.Surface((WINDOW_W, WINDOW_H), pygame.SRCALPHA)
        overlay.fill((0, 0, 0, 160))
        self.screen.blit(overlay, (0, 0))

        box_rect = pygame.Rect(30, WINDOW_H // 2 - 60, BOARD_PIXELS - 60, 130)
        pygame.draw.rect(self.screen, (240, 240, 240), box_rect, border_radius=8)
        pygame.draw.rect(self.screen, (20, 20, 20), box_rect, 3, border_radius=8)

        title = self.font_big.render("Import FEN", True, (20, 20, 20))
        self.screen.blit(title, (box_rect.x + 16, box_rect.y + 10))

        hint = self.font_small.render("Paste/type a FEN string, press Enter to load, Esc to cancel.",
                                       True, (60, 60, 60))
        self.screen.blit(hint, (box_rect.x + 16, box_rect.y + 46))

        self.fen_input.rect.x = box_rect.x + 16
        self.fen_input.rect.y = box_rect.y + 74
        self.fen_input.rect.width = box_rect.width - 32
        self.fen_input.draw(self.screen)

    def _render_lobby_dialog(self):
        theme, r = self.theme, LOBBY_RECT
        overlay = pygame.Surface((WINDOW_W, WINDOW_H), pygame.SRCALPHA)
        overlay.fill((0, 0, 0, 170))
        self.screen.blit(overlay, (0, 0))
        pygame.draw.rect(self.screen, theme["panel"], r, border_radius=10)
        pygame.draw.rect(self.screen, theme["highlight"], r, 3, border_radius=10)

        self.screen.blit(self.font_big.render("Play Online", True, theme["text"]), (r.x + 24, r.y + 16))
        self.screen.blit(self.font_small.render(
            "Create a room and share the code, or join your opponent's room.",
            True, theme["text"]), (r.x + 24, r.y + 54))

        def label(text, box):
            self.screen.blit(self.font_small.render(text, True, theme["text"]), (box.rect.x, box.rect.y - 20))

        label("Server address (from your Render dashboard)", self.lobby_inputs["server"])
        label("Your name", self.lobby_inputs["name"])
        label("Room code (to join)", self.lobby_inputs["code"])
        for box in self.lobby_inputs.values():
            box.draw(self.screen)
        self.screen.blit(self.font_small.render("Your colour when creating", True, theme["text"]),
                         (self._lobby_buttons[0].rect.x, self.lobby_inputs["code"].rect.y - 20))

        mouse = pygame.mouse.get_pos()
        for b in self._lobby_buttons:
            b.draw(self.screen, self.font_small, theme, mouse)

        self.screen.blit(self.font_small.render(self._room_settings_summary(), True, theme["text"]),
                         (r.x + 24, r.y + 384))
        if self.lobby_status:
            bad = any(w in self.lobby_status.lower() for w in ("can't", "missing", "no room", "full", "enter", "type"))
            colour = theme["check"] if bad else theme["highlight"]
            words, line, y = self.lobby_status.split(), "", r.y + 412
            for w in words:                                   # simple 2-line wrap
                if self.font_small.size(line + " " + w)[0] > r.width - 48 and line:
                    self.screen.blit(self.font_small.render(line, True, colour), (r.x + 24, y))
                    line, y = w, y + 18
                else:
                    line = (line + " " + w).strip()
            self.screen.blit(self.font_small.render(line, True, colour), (r.x + 24, y))

    def _render(self):
        self.screen.fill(self.theme["background"])
        self._render_board()
        self._render_panel()
        self._render_status_bar()
        if self.fen_dialog_active:
            self._render_fen_dialog()
        if self.lobby_active:
            self._render_lobby_dialog()

    # ── Main loop ─────────────────────────────────────────────────────────

    def run(self):
        running = True
        while running:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.MOUSEBUTTONDOWN:
                    self.handle_mouse_down(event.pos, event.button)
                elif event.type == pygame.MOUSEMOTION:
                    self.handle_mouse_motion(event.pos)
                elif event.type == pygame.MOUSEBUTTONUP:
                    self.handle_mouse_up(event.pos, event.button)
                elif event.type == pygame.KEYDOWN:
                    self.handle_key(event)

            self._poll_network()       # apply anything the server sent since last frame
            self._tick_online_ui()
            self._update_animation()   # advance/finish any in-flight piece slide

            # Flag check (out of time) — vs-AI only; online, the server decides
            if (self.game_mode == "vs_ai" and self.match_started and self.app_mode == "play"
                    and not self.engine.board.is_game_over()):
                if self.game_clock.is_flagged(chess.WHITE):
                    self.status_message = "White flagged — Black wins on time."
                elif self.game_clock.is_flagged(chess.BLACK):
                    self.status_message = "Black flagged — White wins on time."

            self._render()
            pygame.display.flip()
            self.clock_tick.tick(60)

        self.ai.close()   # terminate the Stockfish subprocess, if one was launched
        if self.net is not None:
            self.net.close()

        pygame.quit()


if __name__ == "__main__":
    app = AriseApp()
    app.run()
