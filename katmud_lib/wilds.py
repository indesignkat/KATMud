"""katmud_lib.wilds - 3s Shaman Wilds navigation (pure logic, no Tk).

Every wilds room reports one room id (60591), the mud sends no map feed
for shamans, and Room.Info is only re-sent when the name/exits change - so
the client keeps its own position on the 25x25 `shmap` grid by dead
reckoning. Established on a 2026-12-05 session log (~230 steps):

  * Position = the hall cell, then one cell per move whose ROOM LINE
    arrives ('Forested hills (e,w,n,s) [60591]'; river rooms print no
    [60591]). 'You cannot go <dir>.' = the move did not happen.
  * Lake '=' cells and the grid edge are the only walls (all 9 missing
    exits seen point into a lake); river '~' is walkable.
  * Guild.Leyline here_label '(bx,by)' is the 5x5 block you stand in:
    (x // 5, y // 5) matched all 25 samples - used as a sanity check.
  * shgather starts a 3-hour cooldown per cell even when it finds nothing.
"""
import re
from collections import deque

SIZE = 25
BLOCK = 5
DIRS = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0)}
_LONG = {"north": "n", "south": "s", "east": "e", "west": "w"}
HALL_NAME = "The Shaman Guild Hall"
WILDS_AREA = "Shaman Wilds"
WILDS_VNUM = 60591
TERRAIN = {"f": "forest", "h": "hills", "^": "mountains", ".": "icy plain",
           "~": "river", "=": "lake", "H": "hall"}
_TERRAIN_WORDS = {"forest": "f", "hills": "h", "hill": "h",
                  "mountains": "^", "mountain": "^", "plain": ".",
                  "plains": ".", "ice": ".", "river": "~"}

_ROW_RE = re.compile(r"^(?:>\s*)?((?:[.fh^=~HX] ){24}[.fh^=~HX])\s*$")
_SEED_RE = re.compile(r"\bSeed (\d+)\.")
ROOM_RE = re.compile(
    r"^(?:>\s*)?([A-Z][A-Za-z ,']*?) "
    r"\(((?:hall|[nsew])(?:,(?:hall|[nsew]))*)\)"
    r"(?: \[%d\])?(?:\s|$)" % WILDS_VNUM)
REFUSED_RE = re.compile(r"^(?:>\s*)?You cannot go (north|south|east|west)\.")
POUCH_FULL_RE = re.compile(r"Your herb pouch is full")
LABEL_RE = re.compile(r"\((\d+),\s*(\d+)\)")


def move_dir(cmd):
    """'n' / 'north' -> 'n'; anything else -> None."""
    c = (cmd or "").strip().lower()
    c = _LONG.get(c, c)
    return c if c in DIRS else None


def terrain_code(word):
    """'forest' / 'f' -> 'f'; None if not a walkable terrain."""
    w = (word or "").strip().lower()
    if w in _TERRAIN_WORDS:
        return _TERRAIN_WORDS[w]
    return w if w in ("f", "h", "^", ".", "~") else None


def step(pos, d):
    dx, dy = DIRS[d]
    return (pos[0] + dx, pos[1] + dy)


def block(pos):
    return (pos[0] // BLOCK, pos[1] // BLOCK)


def at(grid, pos):
    return grid[pos[1]][pos[0]]


def passable(grid, pos):
    x, y = pos
    return 0 <= x < SIZE and 0 <= y < SIZE and grid[y][x] != "="


def hall(grid):
    for y, row in enumerate(grid):
        if "H" in row:
            return (row.index("H"), y)
    return None


def _bfs(grid, start):
    """Yield (cell, path) in order of distance from start."""
    prev = {start: None}
    q = deque([start])
    while q:
        cur = q.popleft()
        path, c = [], cur
        while prev[c] is not None:
            c, d = prev[c]
            path.append(d)
        yield cur, path[::-1]
        for d in "nsew":
            nxt = step(cur, d)
            if nxt not in prev and passable(grid, nxt):
                prev[nxt] = (cur, d)
                q.append(nxt)


def path(grid, start, goal):
    """List of moves from start to goal, or None if unreachable."""
    for cell, p in _bfs(grid, start):
        if cell == goal:
            return p
    return None


def nearest(grid, start, ok):
    """(cell, moves) of the closest cell where ok(cell), or None."""
    for cell, p in _bfs(grid, start):
        if ok(cell):
            return cell, p
    return None


def find_hit(items, want):
    """First mob or item name in a Room.Contents item list containing
    `want` (case-insensitive), or None. Players never match."""
    want = (want or "").lower()
    if not want or not isinstance(items, list):
        return None
    for it in items:
        if isinstance(it, dict) and it.get("type") in ("monster", "item"):
            name = str(it.get("name") or "").strip()
            if want in name.lower():
                return name
    return None


class ShmapReader:
    """Feed it text lines; it returns (grid, you, seed) once a complete
    `shmap` (25 grid rows, then the 'Seed N.' line) has gone past. `you` is
    the X cell or None (X is not shown inside the hall)."""

    def __init__(self):
        self.rows = []

    def feed(self, line):
        m = _ROW_RE.match(line)
        if m:
            if len(self.rows) >= SIZE:
                self.rows = []
            self.rows.append(m.group(1).split(" "))
            return None
        s = _SEED_RE.search(line)
        if s and len(self.rows) == SIZE:
            rows, self.rows = self.rows, []
            you = None
            for y, row in enumerate(rows):
                if "X" in row:
                    you = (row.index("X"), y)
            return ["".join(r) for r in rows], you, int(s.group(1))
        if len(self.rows) < SIZE and line.strip():
            self.rows = []       # a broken run, not a map
        return None


def merge_shmap(cached, rows, you, seed):
    """New grid from a shmap read: the X cell keeps the cached terrain when
    the seed is unchanged (X hides it); otherwise it is assumed walkable."""
    grid = [list(r) for r in rows]
    if you is not None:
        old = None
        if cached and cached.get("seed") == seed:
            old = at(cached["grid"], you)
        grid[you[1]][you[0]] = old if old and old != "X" else "?"
    return {"seed": seed, "grid": ["".join(r) for r in grid]}
