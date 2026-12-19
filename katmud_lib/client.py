"""katmud_lib.client - the KatMUD client window.

One process per character (spawned detached by the picker, or directly
via `katmud.pyw <profile-id>`). Ported from pymud v6 and rebuilt on
the v7 config cascade:

  * all triggers/aliases/keys/gags/MIP handlers come from the merged
    cascade (global -> mud -> guild -> character)
  * passwords come from the OS credential store, prompting and storing
    on first connect, re-prompting on rejection (spec 3)
  * keybindings are cascade data keyed by keysym (spec 4.1)
  * MIP handler registry is built once at startup from the cascade
    (spec 5); guild change = relaunch
  * map loads with cascade graph patches applied (spec 6.2); mapping
    mode creates rooms from MIP data + rating capture (6.3/6.5) with
    [House] rooms scoped to the character (6.2.1)
"""

import json
import os
import queue
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from collections import deque, namedtuple
from tkinter import font as tkfont
from tkinter import simpledialog

from . import (angel, bard, blade, changeling, config, craft, credentials,
               cube,
               cyborg, dialogs, druid,
               elemental, fremen, gentech, juggernaut, killlog, killwin, knight, mage,
               mapdata,
               mapparse,
               mapsql, mapsync, mapsyncwin, mobdb, monk,
               necro, paths,
               picker, profiles, satchel, scrollview, shaman, viking,
               vocab, warder, wilds)
from .protocol import (ANSI_COLORS, MudConnection, highlight_spans,
                       parse_composite, strip_mip_colors, tag_to_style)
from .widgets import MONO, MapPane, VitalsBar

# ------------------------------------------------------- live code reload
# `#hotswap` reloads katmud_lib under a RUNNING client so a bot mid-explore
# doesn't have to start over. It works here because of three properties of
# this client, checked before it was written:
#   - the reader thread only pushes onto a queue; it holds no bound method
#     of MudClient, so no stale callback survives the swap,
#   - MIP dispatch is getattr(self, "mip_" + tag) at call time, and every
#     other entry point is self.<method>(), so rebinding __class__ takes
#     the new code live,
#   - every timer loop reschedules itself from inside (root.after(ms,
#     self._bot_tick)), so it re-binds to the new class on its next tick.
# picker/hub run before the client exists and dialogs may have a window
# open, so they are not reloaded.
HOTSWAP_SKIP = ("picker", "hub", "dialogs")


def hotswap_targets(skip=HOTSWAP_SKIP):
    """The katmud_lib modules `#hotswap` reloads, dependency order: the
    helpers first, then client itself (which re-imports them)."""
    me = sys.modules[__name__]
    mods = [m for name, m in sorted(sys.modules.items())
            if name.startswith("katmud_lib.")
            and name.rsplit(".", 1)[-1] not in skip
            and getattr(m, "__file__", None)]
    return [m for m in mods if m is not me] + [me]


def hotswap_syntax_errors(mods):
    """['viking.py:412: invalid syntax', ...] for every target that won't
    compile. importlib.reload re-executes into the module's EXISTING dict,
    so a failure part-way through cannot be rolled back - this check is
    what keeps the common case (a typo in the edit you just made) from
    half-loading itself into a live session."""
    out = []
    for m in mods:
        path = m.__file__
        try:
            with open(path, encoding="utf-8") as fh:
                compile(fh.read(), path, "exec")
        except SyntaxError as e:
            out.append(f"{os.path.basename(path)}:{e.lineno}: {e.msg}")
        except OSError as e:
            out.append(f"{os.path.basename(path)}: {e}")
    return out


def hotswap_init_attrs(path):
    """The `self.<name> =` targets assigned at the TOP LEVEL of
    MudClient.__init__, read from source. A swapped-in class may expect
    attributes the live instance never got; this can't invent their
    values, but it can name them so the user knows a relaunch is needed
    instead of meeting an AttributeError inside a bot tick.

    Top level only, deliberately: __init__ also assigns inside branches
    that a given session never took, and reporting those would cry wolf
    on every swap. A new attribute added the ordinary way - one more
    line among the others - is caught."""
    import ast
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), path)
    names = set()
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != "MudClient":
            continue
        for fn in cls.body:
            if not isinstance(fn, ast.FunctionDef) or fn.name != "__init__":
                continue
            for node in fn.body:
                if not isinstance(node, ast.Assign):
                    continue
                for t in node.targets:
                    subs = list(t.elts) if isinstance(t, ast.Tuple) else [t]
                    for sub in subs:
                        if isinstance(sub, ast.Attribute) and                                 isinstance(sub.value, ast.Name) and                                 sub.value.id == "self":
                            names.add(sub.attr)
    return names


try:
    import winsound
except ImportError:
    winsound = None


def play_sound(path):
    """'beep', 'off'/'' (silent), or a .wav file path."""
    if not path or path == "off":
        return
    if winsound:
        try:
            if path == "beep":
                winsound.MessageBeep()
            else:
                winsound.PlaySound(path, winsound.SND_FILENAME |
                                   winsound.SND_ASYNC |
                                   winsound.SND_NODEFAULT)
        except RuntimeError:
            pass
    elif sys.platform == "darwin":
        # macOS has no winsound; afplay ships with the OS. Popen, not run,
        # so the sound plays without blocking the client (SND_ASYNC's job).
        if path == "beep":
            path = "/System/Library/Sounds/Ping.aiff"
        try:
            subprocess.Popen(["afplay", path], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError:
            pass


# `(powers` CooldR durations: 43m, 13.4h, 2.4D. RDY, `2.0xB`
# (uses-per-reboot) and `--` are deliberately NOT durations.
POWER_DUR_RE = re.compile(r"^([\d.]+)([DhmsS])$")

DAMAGE_RE = re.compile(
    r"^You hit (.+?) (\d+) times? for ([\d,]+) damage\.")
# Any guild's hpbar: 'H[909/909]', 'HP:5684/5684', 'H:1861/2224 |',
# 'HP [4326/4326]', 'H: 1514/1514[0]'. Prints once a combat round. The
# merc's '[Eris] HP[...]' starts with '[' and is not matched.
HPBAR_RE = re.compile(r"^HP?\s*[:\[]\s*\d+")
MISSION_FULFILL_RE = re.compile(r"^\s*vmission\s+fulfill\s+(\d+)",
                                re.IGNORECASE)
NEWBIE_ACCEPT_RE = re.compile(
    r"^\s*vmission\s+newbie\s+accept\s+(\d+)", re.IGNORECASE)
DEFAULT_KILL_PATTERNS = [r"(\S+) dealt the killing blow to (.+?)\.\s*$"]
_DIR_OPPOSITE = {
    "n": "s", "s": "n", "e": "w", "w": "e", "u": "d", "d": "u",
    "ne": "sw", "sw": "ne", "nw": "se", "se": "nw",
}
# 3k shows a multiplicity tag like "A Spiral Gun {2}." when more than one of
# the same mob/item is in the room - strip it before matching a bot whitelist
# entry, or an exact-match Run bot never recognizes the mob at all.
# A Run mob entry's `if` gate: "blur_n>=3".
RUN_GATE_RE = re.compile(r"^\s*(\w+)\s*(>=|<=|==|>|<)\s*(-?\d+)\s*$")
RUN_COUNT_TAG_RE = re.compile(r"\s*\{\d+\}\s*$")
# Kayos Wars appends a status tag to each mob's room line - 'A small imp
# [freezing alerting]' - carrying the damage type (randomised per event)
# and state words like furious/alerting/fleeing. Enumerating every
# combination in a bot's mob list is hopeless, so the tag is stripped
# before the name match. UNIQUE TO THAT AREA, hence opt-in per bot
# ("strip_tags": true): elsewhere a bracketed suffix may be part of the
# real name.
# A trailing tag on a mob line, dropped before matching when a bot sets
# `strip_tags`. Kayos has random `[freezing berserking]` states; the
# Celestial Zodiacs put one tagged mob on each floor, e.g. "Desecrator of
# Ptah (psychic)." - which silently hid the last mob of a level, since
# the matcher compares the whole line. Whether that tag is always the
# same, or on the same mob, is unknown and does not matter: it goes
# either way.
# Braces too: 3k's "2.0" areas are their 1.0 twins with bigger mobs and
# better loot, and some tag mob names - Angels 2.0 adds "{glowing}", others
# a different tag or none (GAME FACT, user 2026-10-03) - so the 1.0 bot plus
# strip_tags runs either version.
RUN_STATUS_TAG_RE = re.compile(
    r"\s*(?:\[[^\]]*\]|\([^)]*\)|\{[^}]*\})\s*$")
# Leading stack count on an inventory line: '3  An intricate digital key.'
RUN_INV_COUNT_RE = re.compile(r"^\s*(\d+)\s+")
# 'The skinless, slightly moldy corpse of Abomination.' - a corpse on the
# floor proves something died here even when the killing-blow line never
# matched kill_patterns (a merc or hirdmadr landing the blow, or wording
# the patterns don't cover). Overridable per mud via `corpse_line`.
CORPSE_LINE_RE = re.compile(r"\bcorpse of\b", re.IGNORECASE)
# A room-entry mob line already mid-attack, e.g. 'Flesh Golem attacking
# you!.' or 'Steel Golem [scratched] attacking you!.' - the mud's
# auto-combat already has these on you regardless of whether they're on
# the bot's kill list, which _run_scan_mob's exact-name match never sees
# (the suffix breaks the match). Caught separately so Run holds movement
# instead of reading the room as clear and walking off mid-fight.
RUN_ATTACKING_RE = re.compile(
    r"^(.+?)(?:\s+\[[^\]]*\])?\s+attacking you!\.?\s*$", re.IGNORECASE)
# 3k ascended mode (guild powers off): its hpbar is the only one with a space
# after the colon, 'HP: 3400/3400 SP: 23876/17228 CD: G2N:15%'. Every mortal
# 3k guild bar seen in the logs is 'HP:N/N' (blade, changeling-style) or
# 'HP[N' (necro) - either one means we've descended.
ASCENDED_BAR_RE = re.compile(r"^HP: \d+/\d+ SP: \d+/\d+")
MORTAL_BAR_RE = re.compile(r"^\[?HP(?::\d|\[)")
# Max times one trigger may fire in a row (same pattern, no other trigger or
# manual command in between) before we suppress it as a runaway loop.
TRIGGER_RECURSION_LIMIT = 10
# Dead-reckoned moves still waiting for their arrival packet. 3k's
# room packets are slow and sparse, so a move that never yields one
# is ORDINARY - without this the credit count would only ever climb
# and start swallowing real relocations. A wrong zero costs one
# relocation, never the position: dead reckoning already moved us.
TIN_PENDING_MAX_S = 5.0

DEFAULT_VITALS = [
    {"label": "HP", "cur": "hp", "max": "hpmax", "color": "#2a7d2a",
     "width": 190, "warn": [[0.25, "#cc3333"], [0.5, "#cc9933"]]},
    {"label": "SP", "cur": "sp", "max": "spmax", "color": "#3366cc",
     "width": 190},
    {"label": "GP1", "cur": "gp1", "max": "gp1max", "color": "#aa8833",
     "width": 190},
    {"label": "GP2", "cur": "gp2", "max": "gp2max", "color": "#8833aa",
     "width": 190},
    {"label": "Enemy", "enemy": True, "color": "#aa3333", "width": 260},
]

RAW_VITALS = ("hp", "sp", "gp1", "gp2")
_THRESH_RE = re.compile(r"^(\d+(?:\.\d+)?)(%?)$")


def vital_names(vitals_cfg):
    """Every word a vital can be typed as -> its bar spec: the raw hp/sp/
    gp1/gp2 keys, then each guild bar's label and cur key ('seid', 'will',
    'consecration'). A guild bar wins over the raw default, so its own max
    key is used (Fremen Cycling is gp2 over gp1max)."""
    names = {raw: {"label": raw, "cur": raw, "max": raw + "max"}
             for raw in RAW_VITALS}
    for bar in vitals_cfg or ():
        if bar.get("enemy") or not bar.get("cur"):
            continue
        names[bar["cur"].lower()] = bar
        names[str(bar.get("label") or bar["cur"]).lower()] = bar
    return names


def rule_label(rule, name=None):
    """'hp <99%' - the vital and threshold, as typed to remove it."""
    return "%s %s%g%s" % (name or rule["vital"], rule["op"], rule["value"],
                          "%" if rule["pct"] else "")


def upkeep_cmds(rule):
    """'unwrap/(salute corpse)/g' -> ['unwrap', 'salute corpse', 'g']."""
    out = []
    for part in rule["cmd"].split("/"):
        part = part.strip()
        if part[:1] == "(" and part[-1:] == ")":
            part = part[1:-1].strip()
        out.append(part)
    return out


def _parse_threshold(arg, names):
    """'<vital> [<|>]<n>[%] rest...' -> (rule dict without cmd, rest words).
    No sign means below. The vital may be any word in `names`; the rule
    keeps the bar's cur key."""
    words = arg.split()
    if not words or words[0].lower() not in names:
        raise ValueError("vital must be one of " + "/".join(
            sorted(set(names))))
    vital, rest = names[words[0].lower()]["cur"].lower(), words[1:]
    op = "<"
    if rest and rest[0] in ("<", ">"):
        op, rest = rest[0], rest[1:]
    elif rest and rest[0][:1] in ("<", ">"):
        op, rest = rest[0][0], [rest[0][1:]] + rest[1:]
    m = _THRESH_RE.match(rest[0]) if rest else None
    if not m:
        raise ValueError("threshold must be a number, e.g. 99% or 300")
    return (dict(vital=vital, op=op, value=float(m.group(1)),
                 pct=bool(m.group(2))), rest[1:])


def parse_upkeep(arg, names=None):
    """'hp 99% rejuvenate' / 'gp1 >80% meditate' / 'sp < 300 ritual' /
    'gp2 <1000 unwrap/(salute corpse)/g combat' -> a rule dict. A trailing
    'always' (the default) or 'combat' says when. Raises ValueError with
    the reason."""
    rule, rest = _parse_threshold(arg, names or vital_names(()))
    when = "always"
    if rest and rest[-1].lower() in ("always", "combat"):
        when, rest = rest[-1].lower(), rest[:-1]
    if not rest:
        raise ValueError("no command to send")
    rule.update(cmd=" ".join(rest), when=when)
    if not all(upkeep_cmds(rule)):
        raise ValueError("empty command between the /s")
    return rule


def parse_trigger(arg, names=None):
    """A Panic trigger: 'sp 300' / 'consecration >90%' - a threshold with
    no command (the one escape command is set apart)."""
    rule, rest = _parse_threshold(arg, names or vital_names(()))
    if rest:
        raise ValueError("a Panic trigger takes no command (set the escape "
                         "with Panic <command>, or use Upkeep for a "
                         "per-vital command)")
    return rule


def upkeep_due(rule, vitals, vitals_max, max_key=None):
    """True when the rule's vital is past its threshold. An unknown value
    (or an unknown max for a % rule) is never due."""
    cur = vitals.get(rule["vital"])
    if cur is None:
        return False
    if rule["pct"]:
        top = (vitals.get(max_key or rule["vital"] + "max")
               or vitals_max.get(rule["vital"]))
        if not top:
            return False
        cur = 100.0 * cur / top
    return cur < rule["value"] if rule["op"] == "<" else cur > rule["value"]

# A typed long direction ('north') is the same move as the listed 'n'.
SHORT_DIRS = {"north": "n", "south": "s", "east": "e", "west": "w",
              "northeast": "ne", "northwest": "nw", "southeast": "se",
              "southwest": "sw", "up": "u", "down": "d"}

# Panic reverse's fallback: the compass reverse of the exit just taken.
REVERSE_EXITS = dict(mapsql.REVERSE_DIRS, north="south", south="north",
                     east="west", west="east", northeast="southwest",
                     southwest="northeast", northwest="southeast",
                     southeast="northwest", up="down", down="up")

# Windows VK_NUMPAD keycodes (NumLock ON) -> canonical KP keysym.
WIN_NUMPAD_KEYCODES = {
    96: "KP_0", 97: "KP_1", 98: "KP_2", 99: "KP_3", 100: "KP_4",
    101: "KP_5", 102: "KP_6", 103: "KP_7", 104: "KP_8", 105: "KP_9",
    107: "KP_Add", 109: "KP_Subtract", 106: "KP_Multiply",
    111: "KP_Divide", 110: "KP_Decimal",
}
KP_KEYSYMS = {
    "KP_0", "KP_1", "KP_2", "KP_3", "KP_4", "KP_5", "KP_6", "KP_7",
    "KP_8", "KP_9", "KP_Add", "KP_Subtract", "KP_Multiply",
    "KP_Divide", "KP_Decimal", "KP_Insert", "KP_End", "KP_Down",
    "KP_Next", "KP_Left", "KP_Begin", "KP_Right", "KP_Home", "KP_Up",
    "KP_Prior", "KP_Delete",
}

# Rating-response swallow patterns (spec 6.5), confirmed against live
# 3s output 2026-06-12. The response burst is:
#   AREA NAME: <name> [<coder>]          (absent in overland rooms!)
#   AREA RATING -> <volatile text>        (always; discard - stale)
#   Monster class range since inception: ...   (optional)
#   Monster class range for this boot  : ...   (optional)
# Only these patterns are eaten while a client-initiated rating is
# pending; anything else flows through (conservative). Extra patterns
# via settings.rating_swallow_patterns.
DEFAULT_RATING_SWALLOW = [
    r"^Monster class range",
]
# Leading [\s>]* tolerates a prompt stuck to the front of the line: 3s
# doesn't always GA-terminate the prompt before the rating reply, so the
# line can arrive as "> AREA NAME: ..." - the old ^AREA anchor missed those,
# which is why some rooms got an area and others stayed NULL.
AREA_LINE_RE = re.compile(r"^[\s>]*AREA NAME:\s*(.+?)\s*$")
RATING_LINE_RE = re.compile(r"^[\s>]*AREA RATING\s*->")
# The THIRD reply shape. An area that EXISTS but was never rated answers
# with this and NO 'AREA NAME:' line at all - wire-captured 2026-08-30 in
# room 49639 (Street Fighter II Arcade). It used to match nothing, so the
# rating stalled for the full RATING_TIMEOUT before resolving exactly like
# overland. Two causes per the player: a new area whose wiz has not written
# a .rating yet, and 25-year-old areas nobody visits so nobody ever asked
# for one (on 3k a new wiz MUST build a small area before they can do
# anything else, so there is a long tail of abandoned starter areas).
# GMCP cannot rescue these either - Room.Info reports "area": "Unknown".
NO_RATING_RE = re.compile(r"^[\s>]*This area has no rating\.", re.I)
RATING_TIMEOUT = 5.0

REVERSE_DIR = {"n": "s", "s": "n", "e": "w", "w": "e",
               "ne": "sw", "sw": "ne", "nw": "se", "se": "nw",
               "u": "d", "d": "u", "up": "down", "down": "up"}

class MudClient:
    def __init__(self, root, entry, profiles_data):
        self.root = root
        self.profiles_data = profiles_data
        self.entry_data = entry
        self.profile_id = entry["id"]
        self.display_name = entry.get("display_name") or entry["id"]
        self.character = entry["character"]
        self.mud = entry["mud"]
        self.guild = entry.get("guild", "none") or "none"

        self.cascade = config.Cascade(self.mud, self.guild,
                                      self.character)
        conn_cfg = self.cascade.get("connection", {}) or {}
        self.host = conn_cfg.get("host", "3scapes.org")
        self.port = entry.get("port_override") or conn_cfg.get("port",
                                                               3200)
        self.mip_enabled = conn_cfg.get("mip", True)

        self.conn = None
        self.queue = queue.Queue()
        self.echo_on = True
        self.log_file = None
        self.history, self.history_pos = [], None
        # Prefix anchored when Up-arrow history navigation starts: Up/Down
        # then cycle only history entries that start with it (empty = all).
        self.history_prefix = None
        self.hooks = None
        self._known_tags = set()
        self.mip_pin = random.randint(10000, 99999)
        self.mip_sent = False
        self.password_sent = False
        self._pending_store_pw = None
        self._logged_in = False

        # top-bar state
        self.uptime = "?"
        self.mudlag = "?"
        self.reboot_eta = "?"
        self.room = "?"
        self.exits = []
        self.rounds = 0
        # The count the last fight ENDED on, held for the killing-blow line
        # that arrives after the fight-over packet - see _stash_rounds.
        self._rounds_at_end = 0
        # Rounds of fights you walked away from, by lowercased mob name,
        # until that mob dies - see _carry_rounds.
        self._round_carry = {}
        self._stash_enemy, self._stash_at = "", 0.0
        self.in_combat = False
        self._last_damage_t = 0.0       # heartbeat for _combat_stale_check
        self._dmg_line_seen = False     # has the paid `numbers` perk
        self._gmcp_rounds = False       # Char.Combat sent rounds: it owns them
        self._merc_line_held = ""       # a wrapped merc status line's head
        self._glance_due = None         # when a glance went out (see
                                        # _glance_scan_line)
        self._mapfind_due = None        # no-arg Mapfind's glance (see
                                        # _mapfind_scan_line)
        self._gmcp_room_items = set()   # GMCP-confirmed scenery, not mobs
        self._gmcp_room_monsters = {}   # lowername -> count, entry-only
        self._gmcp_room_mob_names = {}  # lowername -> original spelling
        self._gmcp_room_seen = False    # a Contents packet arrived here
        self._gmcp_room_player = False  # Contents listed a non-party player
        self._gmcp_room_num = None      # Room.Info num awaiting its Contents
        self._gmcp_here = None          # last Room.Info num (Room.Death's room)
        self._last_kill_name = ""       # for _is_post_mortem
        self._last_kill_at = 0.0
        # Combat: baseline per-fight routine (start list/if list), see
        # cmd_combat. Fired-once state reset at every fight-start edge AND
        # every fight-over signal (Char.Combat empty snapshot, FFF
        # enemy-empty, kill-text) - see _try_evoke_age's note on back-to-back
        # fights for why in_combat alone can't be trusted to always cycle.
        self._combat_start_fired = False
        self._combat_if_fired = set()      # {(round, hp), ...} fired this fight
        # Rooms left in a manual ';' speedwalk not yet DDD-confirmed. A
        # non-zero count means "still mid-sprint" - Combat's triggers are
        # suppressed then (unless a bot/walker is driving) so an aggro mob
        # you're running PAST doesn't get a routine meant for the mob
        # you're running TO. See sql_follow_ddd / process_input.
        self._speedwalk_remaining = 0
        # tin backend: how many moves tin_advance_position has already
        # walked on the map that are still waiting for their arrival
        # packet, so those packets confirm rather than re-derive. A COUNT,
        # not a flag: at speed several moves are in flight at once, and a
        # flag credited only the first packet - every later one fell
        # through to name matching, which on 3k's repeated room names is
        # ambiguous and dropped us off the map (the faster you moved, the
        # more often). See map_locate / tin_advance_position.
        self._tin_moves_pending = 0
        self._tin_moves_at = 0.0
        # A BAB packet held until the plain line that follows says whether
        # it was a tell or an emote - see mip_tell / _bab_resolve.
        self._bab_queue = []
        # Section Z pause: armed by `unpause game`, spent by the arrival
        # packet - see _sz_hook.
        self._sz_restore = None
        self._sz_restore_at = 0.0
        self._sz_noted_at = None
        self.last_sent = time.time()
        self.last_manual = time.time()
        self.deadman_tripped = False
        # 3s Bard: the FFF I/J text fields, parsed (see katmud_lib/bard.py).
        # bard_effects is REBUILT from every I packet, never updated in place -
        # the I payload is replace-not-merge, so a lapsed buff vanishes from it
        # rather than reading 0, and merging would pin dead buffs forever.
        self.bard_effects = {}
        self.bard_status = {}
        self._bard_last_cast = {}       # action key -> time.time() of last send
        # Cross-character reminders: shared reminders.json polled each tick.
        # Cache the parsed list and only re-read when the file's mtime moves
        # (another client/character may add or fire one at any time).
        self._reminders_cache = []
        self._reminders_mtime = None
        # "Missed while every client was closed" needs to know when a client
        # was last alive. last_seen lives in reminders.json and is refreshed
        # periodically (NOT every tick - that would rewrite a shared file
        # once a second). _reminders_first_poll makes the missed block a
        # once-per-session event.
        self._reminders_first_poll = True
        self._last_seen_at_start = None
        self._last_seen_written = 0.0
        # Phone/web dashboard (spec: docs/superpowers/specs/
        # 2026-06-21-web-dashboard-design.md): ring buffers snapshotted to
        # webstate/<profile_id>.json every tick. Bounded so the file stays
        # small - this is scrollback for a glance, not a session log.
        self._web_output = deque(maxlen=200)
        self._web_chats = deque(maxlen=50)
        self._web_tells = deque(maxlen=50)
        self.connected_at = None
        self.vitals = {}
        self.frozen = False
        self.status_text = "disconnected"
        self.enc = None                 # Char.Vitals encumbrance %
        self.gmcpraw = False            # #gmcpraw echo, mirrors #mipraw
        # Blur/portal recharge % from GMCP Guild.State - exact (2/27 per
        # round), unlike the integer percent in the hpbar text. None until a
        # packet arrives, and on MIP-only the hpbar value is used as before.
        self.blur_reset_pct = None
        self.portal_reset_pct = None
        # From Room.Info; captured but not yet consumed (stage 1).
        self.gmcp_room_area = None
        self.gmcp_exit_dests = {}
        self._gmcp_superseded = set()   # MIP tags GMCP has taken over
        # Vitals whose MAXIMUM GMCP has stated outright. FFF never sends
        # maxima, so vitals_max is a high-water guess there - and some
        # things take you OVER max (an elemental's 'evoke corpse drain'
        # routinely does, sp 747 against a real max of 526), which
        # ratchets that guess up and never comes back down. marten's
        # stored seen_max sp was 1491 against 526, so the bar read ~35%
        # at full. A stated max wins; the guess only fills the gap.
        self._gmcp_max_keys = set()
        self._elem_negation = None      # last NEG: coverage seen
        self.elem_extra = {}            # merged GMCP Guild.Extra
        self.elem_defs = {}             # merged GMCP Guild.State.defs
        self.elem_info = {}             # merged GMCP Guild.Info
        self.elem_score = {}            # scraped `guild score` / `skills`
        self.elem_win = None            # detached Elemental Status panel
        self.angel_transfigs = None     # shown transfigs (GMCP), None=unseen
        self.angel_gxp = None           # % to next station, 2dp (GMCP)
        self.angel_soul = None          # Soul Charge %, caps at 100 (GMCP)
        self.angel_consecrating = False  # GMCP Guild.State specroom != "None"
        self._consec_sent = False       # auto `consecrate` sent this dip
        self._cease_sent = False        # `cease` sent, awaiting specroom None
        self._cease_sent_at = 0.0
        self._angel_line = ""           # last rendered status line
        self.gentech = {}               # merged GMCP + hpbar status fields
        self._gentech_line = ""         # last rendered status line
        self._gentech_bar = ""          # last rendered under-the-bars line
        self.cyborg = {}                # merged GMCP + prompt cyborg fields
        self._cyborg_line = ""          # last rendered status line
        self.fremen = {}                # merged GMCP + prompt fremen fields
        self._fremen_line = ""          # last rendered status line
        self.monk = {}                  # merged GMCP + prompt/gs monk fields
        self._monk_line = ""            # last rendered status line
        self.jugger = {}                # merged GMCP + prompt juggernaut
        self._jugger_line = ""          # last rendered status line
        self.mage = {}                  # merged GMCP + prompt mage
        self._mage_line = ""            # last rendered status line
        self.knight = {}                # merged GMCP + prompt knight
        self._knight_line = ""          # last rendered status line
        self.druid = {}                 # merged GMCP + gs druid fields
        self._druid_line = ""           # last rendered status line
        self.warder = {}                # merged GMCP + prompt/gs warder fields
        self._warder_line = ""          # last rendered status line
        self.shaman = {}                # merged GMCP shaman fields
        self._shaman_line = ""          # last rendered status line
        self.shaman_skills = {}         # Track: shskills levels/costs
        self.shaman_cats = {}           # Track: {category: {gxp, levels}}
        self._shaman_cat = None         # category header being read
        # Shaman Wilds dead reckoning (see wilds.py)
        self._wilds_on = False          # standing in the Shaman Wilds
        self._wilds_pos = None          # (x, y) on the shmap grid, or None
        self._wilds_last = None         # the cell before, for the ley check
        self._wilds_pend = []           # [(dir, sent_at)] awaiting a room line
        self._wilds_picked = {}         # {(x, y): shgather time}
        self._wilds_grid_cache = None   # {"seed", "grid"} from disk / shmap
        self._wilds_shmap = wilds.ShmapReader()
        self._wilds_route = []          # moves still to make
        self._wilds_done = None         # callback when the route is walked
        self._wilds_job = None          # Tk after() id: step timeout / pacing
        self._wilds_sweep = None        # None = off, else terrain ("" = any)
        self._wilds_find = None         # `Find <text>` while it runs
        self._wilds_find_last = None    # text for `Find resume`
        self._wilds_find_seen = set()   # cells searched this Find
        self._find_map = None           # `Find <text>` off the wilds
        self._find_map_area = None      # the area it stays in
        self._find_map_seen = set()     # vnums searched this Find
        self._find_map_blocked = set()  # (vnum, dir) moves that went nowhere
        self._find_map_from = None      # (vnum, sent_at) while a step is out
        self._find_map_edge = None      # (vnum, dir) of that step
        self._find_map_job = None
        self.blade_win = None           # detached Bladesinger Status panel
        self.craft_win = None           # detached Crafting panel (any guild)
        self.craft_state = craft.new_state()    # merged Craft.* + cscore text
        self._craft_announced = set()   # builds already alerted as finished
        self._craft_dirty = False       # state changed since the snapshot file
        self._kill_pending = []         # kills awaiting their payout lines
        self._xp_seen = None            # last Char.XP total
        self._xp_jump = 0               # biggest single XP gain since a kill
        self.kill_win = None            # detached kill tracker (#kills best)
        self._fight_t0 = None           # when in_combat last went on
        self._fight_end = None          # (secs, at) of the fight that ended
        self._party_fight = False       # a mob is on a party member
        self.blade_flags = {}           # prompt [CoCsBlMsRvFl] -> active effects
        self.blade_skills = []          # ordered `skills` rows, for the panel
        self.blade_total_spent = None
        self._blade_skills_capture = None   # accumulator during a `skills` read
        # #roomrefresh probe: monotonic time the request went out, and the
        # Room.* packages that came back. None = no request outstanding.
        # While it IS outstanding, gmcp_room_info reports and charts NOTHING
        # (see there) - a solicited Room.Info is indistinguishable from a
        # move, and charting one would lay a spurious edge.
        self._room_refresh_at = None
        self._room_refresh_seen = []
        self._room_refresh_info_due = False
        self._gmcp_supported = {}       # last Core.Supported, for #gmcpsub
        self.stat1 = ""
        self.stat2 = ""
        self.room_vnum = None
        self.mipraw = False
        self.mipraw_buf = []
        self.gmcpraw_buf = []
        self.markers_debug = False      # #markers: report italic/underline
                                        # lines (mob/player room markers)
        self.viking_state = {}          # merged BBE feed (guild MIP+GMCP)
        # The Viking feed also arrives on GMCP as structured JSON. Keys
        # GMCP has delivered at least once are dropped from the MIP BBE
        # packet - per-KEY supersession, because BBE is a single tag
        # carrying every feed, so the usual whole-tag retirement in
        # GMCP_SUPERSEDES cannot express it.
        self._viking_gmcp_keys = set()  # BBE keys GMCP has taken over
        self._viking_gmcp_rows = {}     # key -> {group: {identity: rec}}
        self._viking_gmcp_sweep = {}    # package -> rows buffered mid-sweep
        self._viking_voyage = {}        # voyage + voyage_meta, merged
        self._viking_gmcp_window = {}   # hird_from / landmark_chunk
        self._voyage_due = None         # next voyage arrival (time.time())
        self._viking_campaign = {}      # merged GMCP Guild.Info campaign
        self._campaign_due = None       # host's next campaign tile (time)
        self._settler_line = None       # last info-pane edict/action line
        # Cube: the masked-exit cube explorer (see cmd_cube)
        self._cube_on = False
        self._cube_job = None
        self._cube_map = None           # cube.CubeMap, loaded on first use
        self._cube_last = None          # last Room.Info (num, name, exits)
        self._cube_pending = None       # (from room, mask, sent at)
        self._cube_fought = False
        self._cube_combat_end = 0.0
        self._cube_arrived = 0.0
        self._cube_fight_t0 = 0.0       # when the current fight started
        self._cube_wait_t0 = None       # waiting on a devil here since
        self._cube_swung = False        # ... and already sent it a kill
        self._cube_portals = set()      # portal rooms already stopped at
        self._cube_ends = set()         # one-exit rooms already stopped at
        self._cube_goal = None          # `Cube to <room>` destination
        self._cube_why = ""             # what the walker is waiting on
        self._cube_find = None          # `Cube find <word>`: NPC to stop at
        self._cube_seen = set()         # rooms entered this run (find tour)
        self._cart_cd_until = None      # cart cooldown end (time.time())
        # Guild.Map sends w, h and pos on three DIFFERENT packets, so the
        # pieces of VMAPH are held here until all four are known.
        self._viking_map_dims = {}
        self._viking_map_dims = None    # (cols, rows) the cache was saved at
        self._viking_map_saved = None   # last wall set written to disk
        self._viking_last_cell = None   # best-known map cell (see walk_to)
        self._load_viking_map()
        self._load_viking_bands()
        self.vperf = False              # #vperf: time the BBE hot path
        self.vperf_stats = {}           # rolling window accumulator
        self.viking_win = None
        self.help_win = None
        self.viking_spells = ""         # active-spell status line
        self._voyage_line = None        # last info-pane voyage summary
        self._ships_at = None           # when the last SHIPS sweep landed
        self._raid_line = None          # last info-pane raid summary
        self.viking_skills = None       # last parsed `vskills` (skill costs)
        self._vskills_capture = False   # arming flag while reading `vskills`
        self._vskills_lines = []        # accumulated `vskills` output lines
        self._vsettle_capture = False   # arming flag while reading
        self._vsettle_lines = []        # `settlements` output lines
        self._vpouch_capture = False    # arming flag while reading `vpouch`
        self._vpouch_lines = []         # accumulated `vpouch` output lines
        self._satchel_lines = None      # `stashlist` lines while Satchel reads
        self._herds_queue = None        # lineages Herds has still to read
        self._herds_lines = []          # the current market readout
        self._herds_sent = 0            # buys Herds has sent this run
        self._vtradestock_capture = False  # arming flag for `vtrade stock`
        self._vtradestock_lines = []    # accumulated `vtrade stock` lines
        self._vtrade_stock = {}         # last parsed `vtrade stock` totals
        self._vtradeprices_capture = False  # arming flag for `vtrade prices`
        self._vtradeprices_lines = []   # accumulated `vtrade prices` lines
        self._vtradeprices_next = None  # step to chain into after the capture
        self._vtrade_prices = {}        # last parsed `vtrade prices` map
        self._bands_lines = None        # a price table mid-capture
        self._vtrade_bands = {}         # good -> (min, max, read at)
        self._overview_good = None      # a market overview mid-read
        self._caps_lines = None         # a `vtrade stock` readout mid-read
        self._raid_caps = {}            # good -> the cap set on it
        self._goods_pulling = False     # the Goods button's pull is running
        self._goods_hold = None         # hold whose table is being read
        self._goods_done = set()        # holds whose table has ended
        self._goods_pulled = {}         # hid -> {good: (lvl, sup, dem, buy, sell)}
        self._goods_job = None          # the pull's finish timer
        self._goods_win = None          # the best-sells popup
        self._missionlist_capture = False  # arming flag for `vmission list`
        self._missionlist_lines = []    # accumulated `vmission list` lines
        self._missionlist_saw_board = False  # True once 'Global Mission Board' seen
        self._mission_picks = []        # current Missionlist recommendation
        self._missionlist_top5 = False  # `Missionlist top5` quota override
        self._vnlist_top5 = False       # `VNlist top5` quota override
        self._vnlist_capture = False    # arming flag for `vmission newbie`
        self._vnlist_lines = []         # accumulated `vmission newbie` lines
        self._vnlist_metric = "daler"   # VNlist's optimization target
        self._newbie_picks = []         # current VNlist recommendation
        self._viking_focus_bind = None  # root <FocusIn> -> raise status win
        self.changeling = {}            # merged prompt + GMCP changeling
                                        # fields (form, flux, ff, bioplasts)
        self.changeling_status = ""     # changeling status-bar line
        self.blade_status = ""          # bladesinger Mode/Eff/Blur/G2N line
                                        # shown in the status bar
        self.necro_status = ""          # necro Status[w/p/v/r] Cr[..] line
                                        # shown in the status bar
        self.changeling_forms = {}      # {name_lower: {name,fam,next}} from
                                        # the `forms` table (attack-form pick)
        self.changeling_form_points = 0  # `Available Points` from `forms`
        # one-shot "run once a fresh guild-map position arrives" hook, used
        # by VN to wait out a city enter/leave before pathing the next leg.
        self._viking_pos_cb = None
        self._viking_pos_job = None
        self._viking_pos_armed = 0.0
        # Necromancer "Track" tracker (see necro.py). tracked = {name: low}
        # (low threshold or None), persisted per-character; necro_counts =
        # latest known value for any power/reagent/corpse name (runtime).
        self.tracked = {}
        self.necro_counts = {}
        self._necro_powers_capture = None   # accumulator during a `powers` read
        self._necro_gmcp_sweep = None       # accumulator during a Guild.Powers sweep
        self._necro_auto_last = {}          # auto-command cooldown timestamps
        self._necro_follower = ""           # raised undead's name: never a target
        # `Reagents` restock: while _reagents_target is set we capture the
        # fresh `gs` reagent counts, then buy each up to the target.
        self._reagents_target = None
        self._reagents_have = {}
        self.vars = {}
        self.kills = []
        self.merc_state = {}    # latest BBC mercenary feed (see mip_mercenary)
        self.last_unknown_mip = ""
        self._fff_combat = False
        self._fff_enemy = ""    # last K the mud sent (see mip_vitals_composite)
        self._ascended = False  # 3k ascended mode (see _ascended_scan_line)
        self._hold_job = None
        # #dmg splits rounds by whatever burst this character has: a
        # STATE (3s bladesinger portals, katmud_scripts sets
        # portals_active) or a per-round PROC whose line arrives just
        # before that round's damage line (3k eradication - see
        # dmg_split_text). _dmg_burst latches the proc for one round.
        self.dmg = {"with": dict(rounds=0, hits=0, damage=0),
                    "without": dict(rounds=0, hits=0, damage=0)}
        self._dmg_burst = False
        # Damage TAKEN, diffed from `(cstats` snapshots - see
        # _cstats_capture. `taken` is ours (survives #dmg reset
        # independently); _cstats_prev is the last raw boot counter.
        self.taken = dict(rounds=0, damage=0)
        self._cstats_pending = False
        self._cstats_prev = None
        # Eternal powers, from `(powers` - see _powers_capture. Cooldowns
        # are kept as absolute ready-at times so the pane counts down
        # between polls instead of showing a frozen figure.
        self.powers = {}
        self._powers_pending = False
        self._powers_polled_at = 0.0
        self.vitals_max = {}
        self._maxes_dirty = False
        self.last_deltas = ""
        self.blur_portal = ""
        # Bladesinger skill-GXP tracker (see blade.py). blade_skill_costs =
        # {name: cost-or-None} from the last `skills` readout; blade_available
        # = live spendable GXP derived from the prompt G2N line; blade_glvl =
        # current guild level. Shared `tracked` dict names a skill to watch.
        self.blade_skill_costs = {}
        self.blade_available = None
        self.blade_glvl = None
        # GMCP Guild.State gxp/gtnl; once gxp arrives it owns blade_available.
        self._blade_gmcp_gxp = None
        self._blade_gmcp_gtnl = None
        # Blur reset length: a KNOWN constant (blade.BLUR_RESET_SECS, derived
        # from the GMCP `reset` step - see blade.py), not something we watch
        # the hpbar and guess at. Overridable per character.
        self.blur_reset_secs = blade.BLUR_RESET_SECS
        # Auto-blur (Part D): fire the FIRST blur late in a reset cycle so all
        # `max` charges get spent before the reset refills them - an unused
        # charge at refill is wasted GXP + defense. The fade trigger ("...
        # disintegrates into nothingness" -> blur) chains the rest, so only the
        # kickoff needs deciding. Both inputs are now KNOWN constants measured
        # off the GMCP reset counter (blade.py), not learned at runtime:
        # 1350 rounds a cycle, 48 rounds a blur.
        #
        #   kickoff threshold% = 100*(1 - (max-1)*BLUR_DURATION_SECS
        #                                       /BLUR_RESET_SECS) - margin
        #
        # It is (max-1), not max: you cannot cast blur while one is already
        # running, so the chain needs max-1 full burns to fit, and the last
        # charge only has to be CAST before the refill - it may run past it.
        # For max=8: 7*48 = 336 rounds, so fire with ~405 rounds left = 70%.
        #
        # This assumes continuous combat, which is the only case that can be
        # scheduled for: the reset deadline advances every 2s tick whether or
        # not you fight (wire-proven - the cycle wrapped through 12 idle
        # minutes), but a blur only burns in combat ROUNDS. Idle long enough
        # and no kickoff time can save the charges, because the client cannot
        # fight on your behalf.
        self.blur_auto = True              # master switch (Toggle blur)
        self._blur_auto_last = 0.0         # cooldown stamp for the kickoff send
        self.blur_auto_pct_eff = None      # last computed threshold (pane hint)
        self.status_notes = []          # one-time status-pane warnings
        self._warned_fields = set()
        self.guild_login_sent = False

        self.load_layers()

        # --- map / speedruns / landmarks ---
        self.tmap = None
        self.locator = None
        self.speedruns = {}
        self.landmarks = {}
        self.walk = []
        self._walk_job = None
        self._walk_done_cb = None       # fires once a walk reaches its goal
        # A walk the USER asked for (Go/Sprint) is allowed to leave a fight -
        # fleeing is a legitimate move and the mud, not the client, decides
        # whether it works. Only programmatic walks keep the combat guard.
        self._walk_ignore_combat = False
        self._last_move = None
        # --- area roaming bot (Bot / Hunt commands) ---
        self._bot_on = False
        self._bot_mode = "aggro"        # "aggro" (wait for aggro) | "hunt"
        self._bot_mapless = False       # `Bot mapless`/`Hunt mapless`: no
                                        # sqlite map needed, roam by direction
                                        # only (see _bot_pick_move_mapless)
        self._bot_last_dir = None       # mapless-only: last direction moved
                                        # (avoid immediately reversing it)
        self._bot_area_id = None
        self._bot_area_name = ""
        self._bot_start_vnum = None     # room Bot was started in (return point)
        self._bot_prev_vnum = None      # room we came from (avoid backtrack)
        self._bot_fence_vnum = None     # `Fence <dir>`: the room the fence
        self._bot_fence_dir = None      #   binds; bot may not leave it <dir>
        self._bot_in_combat = False     # was the last tick a combat tick?
        self._bot_combat_end = 0.0      # when the last fight ended
        self._bot_homing = False        # running the post-deadman return walk
        self._bot_home_reason = ""      # _bot_stop() message once home (deadman
                                        # vs. area-cleared - whichever armed it)
        self._bot_recheck = False       # re-look this room (start / post-combat)
        self._bot_no_combat_rooms = 0   # Hunt-only: consecutive rooms entered
                                        # with no fight; resets on any combat
        self._hunt_filter = None        # optional mob-name filter (Hunt n zombie)
        self._bot_battle = False        # `Battle <target>`: only target-named mobs count
        self._hunt_watch = None         # optional 2nd keyword (Hunt zombie boss):
                                        # seeing THIS mob stops the hunt + alerts
        self._hunt_attacked = False     # swung at this room's mob, waiting for
                                        # the fight to register (autocombat then
                                        # finishes it - don't roam meanwhile)
        self._hunt_attacked_at = 0.0    # when that swing was sent
        self._hunt_whiffs = 0           # consecutive swings that never engaged
        self._hunt_kw = None            # keyword the last swing actually used,
                                        # so "There is no <kw> here." is ours
                                        # (bad keyword); cap stops a dead loop
        self._hunt_lines = []           # recent room text (keyword-parse fallback)
        self._bot_job = None
        # --- marker-driven room assessment: the MUD asets look_monster
        # (italic, SGR3) / look_player (underline, SGR4) so the room's
        # auto-look flags mobs / players instantly; the bot reads those
        # instead of waiting + parsing. Flags are accumulated as the room
        # text streams in (poll_queue) and read on the prompt that ends it. ---
        self._bot_waiting_room = False  # sent a move/look, awaiting the display
        self._bot_room_ready = False    # prompt/packet seen -> display complete
        self._bot_ready_at = 0.0        # when the room became ready
        self._bot_room_t0 = 0.0         # when we entered (for debug timing)
        self._bot_first_line_at = 0.0   # first room line after a move (wire RTT)
        self._bot_debug = False         # `Bot debug`: per-room timing report
        self._bot_room_mob = False      # an italic (mob) line seen this room
        self._bot_mob_lines = []        # the italic lines (for kill keyword)
        # --- Hunt-only: the 3s minimap cross ("-O-"/"-1-"/"-*-" cells one
        # and two rooms away in each direction, magenta=mob/green=player,
        # "#"=charted dead end) read during the same room-wait window, to
        # bias _bot_pick_move toward mobs and away from known-empty dead
        # ends. ---
        self._bot_minimap = {}          # direction -> _MMCell
        # --- Hunt-only: spawn memory routing (see _hunt_spawn_step) ---
        self._hunt_spawn_done = set()   # spawn rooms already visited this run
        self._hunt_spawn_goal = None    # vnum being walked to, for the message
        self._hunt_spawn_routing = False  # last pick was a step toward one
        self._mm_pending = []           # [(col, char, spans), ...] lone "-X-"
                                        # rows seen before the @ row, oldest
                                        # first, capped at 2 (N2 then N1)
        self._mm_south_col = None       # set once the @ row is seen; the
                                        # next 2 lone "-X-" rows at this
                                        # column are south (S1 then S2)
        self._mm_south_count = 0        # how many south rows captured so far
        # party whitelist: auto roster from `pwho` + manual bot_party_whitelist
        self._bot_party = set()         # lowercase names from the last pwho
        self._bot_pwho_at = 0.0
        self._pwho_capturing = False
        self._pwho_buf = []
        # --- Chaossea: Sea of Chaos item hunt (mapless temp-map + examine/
        # target/loot/retreat loop). See docs/superpowers/specs/2026-06-20-
        # mapless-wander-and-chaossea-design.md. ---
        self._chaossea_on = False
        self._chaossea_fight_mode = False  # True = `Chaossea fight`: kill
                                           # every mutant, ignore loot/items
        self._corpse_seen = False          # a corpse is lying in this room
        self._chaossea_dm_paused = False   # deadman: paused in place, all
                                           # state held; resumes on release
        self._chaossea_dm_kills_at_trip = 0  # len(self.kills) snapshotted
                                           # when the trip began - a kill
                                           # while paused resolves via mud
                                           # autocombat but its Corpse
                                           # cascade send was dropped by the
                                           # deadman guard; release re-fires
                                           # it - see _chaossea_tick.
        self._chaossea_job = None
        self._chaossea_map = {}         # fake_vnum -> {direction: fake_vnum}
        self._chaossea_room_exits = {}  # fake_vnum -> live exits seen there
        self._chaossea_rooms_checked = set()  # fake vnums whose mutants were
                                        # all examined/killed once - sea mobs
                                        # neither respawn nor wander, so a
                                        # re-entry never re-examines them
                                        # (for BFS frontier-seeking)
        self._chaossea_cur = "f00001"
        self._chaossea_next_id = 1
        self._chaossea_last_dir = None
        self._chaossea_has_charm = False
        self._chaossea_has_cube = False
        self._chaossea_room_mobs = 0    # mutant count seen this room
        self._chaossea_mob_idx = 0      # which ordinal (1-based) we're on
        self._chaossea_examine_buf = []
        self._chaossea_examine_pending = False
        self._chaossea_examine_sent_at = 0.0   # when the examine was sent
        self._chaossea_examine_last_line = 0.0  # last reply line seen
        self._chaossea_waiting_room = False
        self._chaossea_room_ready = False
        self._chaossea_room_mob = False
        self._chaossea_mob_lines = []
        self._chaossea_floor_wants = []
        self._chaossea_pre_move_room = None  # set (to self.room) just before
                                             # a move attempt; None means no
                                             # move is pending a blocked-check
        self._chaossea_got_ddd = False  # a DDD landed since the last move was
                                        # sent - the move-succeeded signal (see
                                        # _chaossea_handle_blocked: every room
                                        # in Sea of Chaos shares one name+vnum,
                                        # so comparing self.room can't tell a
                                        # real move from a rejected one)
        self._chaossea_pre_move_mobs = 0    # examined mut count before a move,
                                            # snapshotted before _chaossea_enter_room
                                            # zeroes the live counter
        self._chaossea_room_done = False   # every mutant in this room checked
        self._chaossea_pending_loot = None  # items the just-killed mutant had
                                            # (None = not currently fighting
                                            # one - distinct from [], "fought
                                            # one that carried nothing we need")
        self._chaossea_was_fighting = False
        self._chaossea_post_kill_wait = False  # a kill landed; holding for
                                               # the guild's post-kill resume
                                               # gate (e.g. vrest) before loot
        self._chaossea_engage_at = 0.0      # time.time() when the last kill was sent
        self._chaossea_engage_whiffs = 0    # consecutive kills that never engaged
        self._chaossea_exits_retry = 0      # consecutive bare-DDD 'look' retries
                                            # for the current room (see
                                            # _chaossea_exits_unknown_retry)
        # --- path bot (Run): imported tintin steppers, fixed route + a
        # per-area target whitelist; map-independent so it works on 3k. ---
        self._run_on = False
        self._run_name = ""
        self._run_path = []             # ordered step strings
        self._run_idx = 0
        self._run_loop = False
        self._run_mobs = []             # [(match_lower, target)]
        self._run_setup = []
        self._run_lines = []            # room text since the last step
        self._run_mob_latch = None
        self._run_find = None           # (phrase, message) for a `find` bot
        self._run_reactions = []        # `reactions` entries (see _run_react)
        self._run_fired = set()         # `once` latch keys already spent
        self._run_hold_until = 0.0      # numeric pause: hold movement till
        self._run_hold_phrase = ""      # pause:true - phrase that releases it
        self._run_hold_deadline = 0.0   # ...and the ceiling if it never comes
        self._run_hold_why = ""
        self._run_room_enter_t = 0.0    # time.time() this room's lines started
        # Step when the room ARRIVES, not on a clock. Run was the last engine
        # still paced purely by run_move_ms: it sat out the full timer even
        # though a nil-lag mud lands the room in ~100-200ms, which both felt
        # sluggish next to tintin AND made the single-shot mob scan a race
        # (lower the timer for speed and it reads a room that hasn't landed).
        # Bot/Hunt have gated on the prompt for months - same two flags here.
        self._run_waiting_room = False  # sent a step, awaiting the display
        self._run_expect_room = False   # ...and a room packet will release it
        self._run_room_ready = False    # prompt seen -> display complete
        self._run_wait_t0 = 0.0         # when the wait began (timer fallback)
        self._run_acted = False         # already mob-checked this room?
        self._run_killing = False       # in/awaiting a fight right now
        self._run_kill_start = 0.0      # when the current kill/fight started
        self._run_engaged = False       # in_combat seen true this fight
        self._run_combat_end = 0.0
        self._run_kills = 0             # stats only (kill_pattern count)
        self._run_started = 0.0
        self._run_job = None
        self._run_after_kill = []       # commands sent when a fight ends (loot)
        self._run_skip = []             # room substrings that make Run skip it
        self._run_room_player = False   # non-party player marker seen this room
        self._run_precheck = None       # pending {"cmd","fail_contains",...}
        self._run_precheck_job = None   # scheduled settle/timeout for it
        # --- guild macro runner: gated multi-step sequences (e.g. the
        # bladesinger "Autoregen <item>" rune chain) defined per-guild in
        # the cascade's "macros" section. Each step sends its command, then
        # (if it has a `wait` substring) holds until that text is seen or
        # the per-step timeout fires; a step with wait=None fires and the
        # runner advances immediately, no hold. ---
        self._macro_on = False
        self._macro_name = ""
        self._macro_steps = []          # [(cmd, wait_lower_or_None), ...]
        self._macro_idx = 0
        self._macro_job = None
        # --- post-kill resume gate: a GUILD setting (post_kill_resume_text),
        # not per-bot. When set (e.g. bladesinger revalrie), every bot engine
        # holds after a kill until that text arrives or the timeout elapses. ---
        self._resume_pending = False
        self._resume_deadline = 0.0
        self._resume_text = ""
        self._resume_vitals = []        # vitals-gated alternative (e.g. viking
        self._resume_vitals_margin = 20  # vrest: no end text, just wait for
                                        # hp/seid/vig/rad to top back up)
        # --- Explore: auto-chart an area's open stubs. Probes each cardinal/
        # ordinal stub through the charting gate (one gated move at a time);
        # short hops to the next stub (<=2 rooms) stay gated so the probe's
        # from-room is always packet-confirmed, and only a jump of >2 rooms drops
        # charting for a fast, arrival-verified walk across the mapped region.
        # Non-directional stubs (up/down/enter/out/special) are
        # flagged for manual review. Adjudicable mischarts (two exits from one
        # room to one target; two rooms reaching one target the same direction)
        # are auto-re-charted off room-ids + exit topology alone. Unrated rooms
        # are walked-to and rated: a room that rates into this area folds in
        # (its stubs become reachable), an overland border rates area-less
        # ('Caution is Advised') and is left. `Mapcheck` reports it all read-
        # only. ---
        self._explore_on = False
        self._explore_area_id = None
        self._explore_area_name = ""
        self._explore_start_n = 0       # stub count at start (for the report)
        self._explore_tried = set()     # (from_vnum, direction) done/failed
        self._explore_fence = set()     # `Explore fence <dir>`: edges never taken
        self._explore_recharted = set()  # (from,dir) re-stubbed to fix a dupe
                                        # this run (bounds the re-chart loop)
        self._explore_flagged = set()   # (from,dir) reported for manual review
        self._explore_rated_tried = set()  # unrated rooms we walked to + rated
        self._explore_rating = None     # vnum we walked to and are rating now
        self._explore_rate_back = None  # reverse of the entry edge, to retreat
                                        # from a room that rated foreign
        self._explore_plan = []         # remaining commands for the current run
        self._explore_target = None     # the stub being probed right now
        self._explore_travel = False    # walking to a distant stub room with
                                        # charting OFF (fast); re-armed to probe
        self._explore_travel_dest = None  # vnum a charting-off leg is heading
                                        # to - verified on arrival before probe
        self._explore_travel_wait = 0   # ticks waited for the arrival to settle
        self._explore_entered_chart = False
        self._explore_job = None
        # chartwalk extras (Chart <entry>): bootstrap into a fresh area via an
        # entry command, run Explore over it, then return to where you started.
        self._explore_phase = "explore"  # "bootstrap" | "explore" | "return"
        self._explore_return_to = None   # vnum to walk back to when done (or None)
        self._explore_simple = False     # only take compass exits
        self._explore_entry = ""         # the entry command used (for the report)
        self._explore_return_cmd = None  # optional explicit return command
        # --- Agent: the autonomous assistant (see agent_spec.md). One self-
        # rescheduling tick loop that picks the highest-priority goal each
        # tick (chart -> hunt -> survive -> home-on-deadman) driven by a per-
        # guild profile. SCAFFOLD STAGE: the tick names its chosen goal but
        # does not act yet; behaviour lands guild-by-guild (Changeling first).
        self._agent_on = False
        self._agent_mode = "full"        # "full" | "hunt" | "explore"
        self._agent_phase = "chart"      # phased plan: "chart" then "sweep"
        self._agent_area_id = None
        self._agent_area_name = ""
        self._agent_start_vnum = None    # room Agent was started in (return point)
        self._agent_goal = ""            # the goal chosen on the last tick
        self._agent_debug = False        # `Agent debug`: per-tick goal report
        self._agent_job = None
        self._agent_homing = False       # running the post-deadman walk home
        self._agent_explore_started = False  # chart phase: kicked off Explore
        self._agent_explore_retries = 0  # chart phase: Explore start attempts
        self._agent_hunt_started = False     # sweep phase: kicked off Hunt
        self._agent_recharting = False   # re-charting after Hunt boxed itself in
        self._agent_prechart_rooms = 0   # area room count before a re-chart
        self._agent_gate_until = 0.0     # waiting for score before the sweep
        self._agent_heal_at = 0.0        # last heal action (cooldown)
        self._agent_flee_at = 0.0        # last flee action (cooldown)
        self._agent_form_at = 0.0        # last form-ensure (cooldown)
        self.area_class_top = None       # top monster class of the current area
                                         # (from the rating "class range" line)
        self.changeling_best_kill = None  # best-kill class from plain `score`
        # --- trigger runaway guard: a trigger whose command produces output
        # that matches the same trigger again can loop forever (feedback over
        # the wire). Count consecutive fires of one pattern; once it passes
        # TRIGGER_RECURSION_LIMIT we suppress the command until a *different*
        # trigger fires or the user sends a manual command (which resets it). ---
        self._trig_run_pattern = None   # pattern of the current consecutive run
        self._trig_run_count = 0        # how many times it has fired in a row
        self._trig_run_warned = False   # warned once for this runaway episode
        # Global flood breaker: the consecutive guard above misses an
        # ALTERNATING loop (trigger A's output fires B, B's fires A, ...), which
        # keeps resetting the consecutive run. This counts ALL trigger fires in
        # a sliding window regardless of pattern; past the limit it trips and
        # PAUSES all trigger firing until reload/relaunch. Plus an optional
        # per-trigger "cooldown" (seconds) so one trigger can't refire on its
        # own echo. Reset in load_layers (so #reload re-arms).
        self._trig_fires = deque()      # timestamps of recent trigger fires
        self._trig_tripped = False      # flood breaker has tripped
        self._trig_cooldowns = {}       # pattern -> last fire time
        # --- mob database (vscan1 capture, see mobdb.py) ---
        self._vscan_buf = []            # accumulating box lines
        # mapping / record state (spec 6.3)
        self.mapping = False
        self.mapping_auto = False
        self._session_new_rooms = set()
        self._record_scope = None
        self._rating_pending_rid = None
        self._rating_sent_at = 0.0
        self._pending_persist = None
        # --- sqlite map backend (3s redesign); "tin" keeps the legacy
        # TinMap path untouched. A process is one or the other, never
        # both, so the two paths branch rather than share state. ---
        self.map_backend = self.setting("map_backend", "tin")
        self.mapdb = None
        # `Toggle mapdetail`: include the current room's exits + notes in
        # the lower-right info pane. Persisted per-character (Toggle saves),
        # so it survives a reboot (off by default; see _mapdetail_lines).
        self.show_mapdetail = bool(self.setting("show_mapdetail", False))
        # `Toggle flat`: Hunt only takes cardinal/ordinal exits (skips u/d),
        # for areas that get harder as you descend. Persisted; off by default.
        self.hunt_flat = bool(self.setting("hunt_flat", False))
        # `Toggle ignorecombat`: charting + Explore walk on through fights
        # (no gate hold, no auto-pause) - for mapping past aggro trash.
        self.chart_ignore_combat = bool(self.setting("chart_ignore_combat",
                                                     False))
        # `Toggle rest`: the post-kill vitals hold (rest until full). Text
        # holds like bladesinger revalrie are not affected.
        self.rest_on = bool(self.setting("rest", True))
        # Hunt-only "area cleared" safety net: after this many consecutive
        # rooms with no combat, walk back to the start room (re-pathfinding
        # via _bot_home_step, same as the deadman return) and stop. 0 = off.
        self.hunt_clear_limit = int(self.setting("hunt_clear_limit", 50) or 0)
        self.wander_clear_limit = int(
            self.setting("wander_clear_limit", 50) or 0)
        # --- two map modes (see the `Chart` command) ---
        # FOLLOWING (default): the current room follows the vnum in each
        # DDD packet. The client never writes the map, so a fast walk can
        # lag ~1s but can neither lose you (the next DDD re-pins) nor chart
        # a wrong edge (it charts nothing at all). CHARTING (`Chart`
        # toggle): the only mode that writes. Outgoing commands are
        # buffered and released ONE at a time, each gated on the
        # slow-but-authoritative BAD packet, so the player can never
        # outrun the charting.
        self._sql_cur_vnum = None       # current room (DDD-confirmed)
        self._sql_virtual = set()       # one-number virtual zones: never chart
        self._field = None              # battlefield map (see _field_room)
        self._field_last = None         # (num, name, exits) of the last room
        self._field_pend = []           # (dir, sent_at) steps awaiting a room
        self._wf_chat = None            # [Warfields] message still wrapping
        # 6-digit room ids: high part keyed by low-5, seeded from the db at
        # open so truncated DDD ids resolve to the full id immediately.
        self._sql_vnum_hi = {}
        self._sql_charting = False      # chart mode on? (Chart / #map on)
        self._sql_pending = None        # new room held until rating
        self._sql_in_house = False      # inside a [House]; not charted
        self._sql_bad = None            # last BAD payload, awaiting DDD
        self._viking_biome_on = False   # in the biome (room 50960); main map suppressed
        self._sql_ddd = None            # last DDD payload, awaiting BAD
        self._sql_rating_pending = False  # rating sent, awaiting name
        self._sql_rating_active = False   # name seen; swallow the burst
        self._sql_rate_overland = False   # last rating was an overland room
                                          # ('AREA RATING -> ... [Mud]')
        # charting lockstep gate
        self._sql_chart_buf = deque()   # commands queued behind the gate
        self._sql_gate_open = True      # may the next queued cmd be sent?
        self._sql_gate_job = None       # no-BAD timeout handle (after id)
        self._sql_chart_from = None     # room the in-flight cmd was sent from
        self._sql_chart_move = None     # the in-flight cmd (candidate edge)
        self._sql_combat_hold_job = None  # retry handle while combat holds gate
        self._sql_rating_job = None       # hard fallback so a rating reply
        #                                   that never parses can't stall the
        #                                   gate (see sql_send_rating)
        self._sql_chart_debug = False     # #chartdebug: trace gate events
        self._sql_late_move = None        # (from, via) of a move whose no-BAD
        #                                   window elapsed before its packet;
        #                                   a late arrival still charts it
        self._sql_chart_combat_paused = False  # charting auto-paused for a
        #                                   fight; resume when it ends
        self._sql_chart_resume_job = None  # debounced post-combat resume timer

        self.build_ui()
        self.load_scripts(announce=False)
        self.start_map_loader()
        self.root.after(30, self.poll_queue)
        self.root.after(1000, self.tick)
        self.root.after(200, self.restore_status_window)
        self.connect()

    # ------------------------------------------------ config layering
    @staticmethod
    def compile_triggers(items):
        out = []
        for t in items:
            try:
                cd = float(t.get("cooldown", 0) or 0)
                out.append((t["pattern"], re.compile(t["pattern"]),
                            t.get("command", ""), t.get("sound", ""), cd))
            except (re.error, KeyError, ValueError, TypeError):
                pass
        return out

    @staticmethod
    def compile_gags(patterns):
        out = []
        for p in patterns:
            try:
                out.append((p, re.compile(p)))
            except re.error:
                pass
        return out

    @staticmethod
    def compile_highlights(items):
        """[{pattern, color}] -> [(regex, color)]; bad entries skipped."""
        out = []
        for h in items:
            color = h.get("color") if isinstance(h, dict) else None
            if not (isinstance(color, str) and
                    re.fullmatch(r"#[0-9a-fA-F]{6}", color)):
                continue
            try:
                out.append((re.compile(h.get("pattern") or ""), color))
            except re.error:
                pass
        return out

    def setting(self, key, default=None):
        return (self.cascade.get("settings", {}) or {}).get(key,
                                                            default)

    def set_setting(self, key, value, scope="character"):
        err = self.cascade.save_entry(scope, "settings", key, value)
        if err:
            self.write_local(f"settings save failed: {err}", "#cc6666")

    def _toggle_web_dashboard(self):
        """Settings menu checkbox. Global scope: the hub is one shared
        process, and the picker (which reads global.json) is what starts
        it. Turning it off only stops future launches from starting the
        hub - an already-running one keeps serving until it's closed."""
        on = self.web_dashboard_var.get()
        self.set_setting("web_dashboard", on, scope="global")
        if on:
            picker.ensure_hub_running()
            self.write_local("web dashboard on (hub starting)", "#88aa88")
        else:
            self.write_local(
                "web dashboard off - no hub on future launches "
                "(any running hub keeps serving)", "#88aa88")

    def load_layers(self):
        c = self.cascade
        self.aliases = dict(c.get("aliases", {}) or {})
        trig_items = c.get("triggers", []) or []
        self.triggers = self.compile_triggers(trig_items)
        # re-arm the flood breaker on (re)load - "fix the trigger and #reload".
        # Direct assignment (not .clear()) so it's safe on the first
        # load_layers, which runs before __init__ sets these.
        self._trig_fires = deque()
        self._trig_tripped = False
        self._trig_cooldowns = {}
        self.trigger_modes = {
            t["pattern"]: t["mode"] for t in trig_items
            if t.get("mode") in ("party", "noparty") and "pattern" in t}
        # Per-trigger loop override: "recursion_limit" raises (or removes, with
        # 0 = unlimited) the consecutive-fire cap for THIS pattern AND exempts
        # it from the global flood breaker. For MUD-forced loops that must fire
        # hundreds/thousands of times (e.g. "the rocks crumble beneath your
        # feet" -> out, which self-terminates when an `out` finally succeeds).
        self.trigger_limits = {}
        for t in trig_items:
            if "recursion_limit" in t and "pattern" in t:
                try:
                    self.trigger_limits[t["pattern"]] = \
                        max(0, int(t["recursion_limit"]))
                except (ValueError, TypeError):
                    pass
        # A trigger may carry "toggle": "<name>" to be gated by a runtime
        # Toggle switch (e.g. the necro kill-harvest trigger -> Toggle
        # harvest). pattern -> toggle name; on/off state in setting
        # "trigger_toggles" (default on), shown in the Toggles list.
        self.trigger_toggle_of = {
            t["pattern"]: t["toggle"] for t in trig_items
            if t.get("toggle") and "pattern" in t}
        self.trigger_toggles = dict(self.setting("trigger_toggles", {})
                                    or {})
        self.keys = dict(c.get("keys", {}) or {})
        self.gags = self.compile_gags(c.get("gags", []) or [])
        self.highlights = self.compile_highlights(
            c.get("highlights", []) or [])
        self.chat_gags = self.compile_gags(c.get("chat_gags", []) or [])
        self.ignores = {str(n).strip().lower()
                        for n in c.get("ignores", []) or []}
        kp =c.get("kill_patterns", []) or DEFAULT_KILL_PATTERNS
        self.kill_res = self.compile_gags(kp)
        # On-kill loot routine (first-class, replaces the per-guild
        # "dealt the killing blow to" trigger): {solo, party, toggle}. Fired
        # by _fire_corpse from the kill detection in track_combat_line.
        self.corpse_cfg = dict(c.get("corpse", {}) or {})
        # Baseline combat routine: {start, if: {round, hp, cmd}}. Fired
        # once per fight by _on_combat_change (start) and the round-count
        # check in track_combat_line/gmcp_guild_state (if). See cmd_combat.
        self.combat_cfg = dict(c.get("combat", {}) or {})
        vit = c.get("vitals")
        self.vitals_cfg = vit if isinstance(vit, list) and vit \
            else DEFAULT_VITALS
        self.login_commands = list(c.get("login_commands", []) or [])
        # Mud-wide login-time setup (additive across layers, not clobbered
        # by a guild's login_commands): 3s needs the room-marker asets and
        # DISPLAY_ROOMID set for every character regardless of guild.
        self.setup_commands = list(c.get("setup_commands", []) or [])
        # Track watch-list is per-mud-AND-guild: the character file is shared
        # across muds (3s-Din + 3k-Din), and blade skill names vs necro
        # power/reagent names must not intermingle across a gswap. No fallback
        # to a shared "tracked" - a fresh mud+guild starts EMPTY rather than
        # inheriting stale entries (e.g. blade's iron runes leaking onto necro).
        self.tracked = dict(self.setting(self._tracked_key(), {}) or {})
        self._load_upkeep_panic()
        self.necro_guard = bool(self.setting("necro_guard", True))
        self.evoke_age_auto = bool(self.setting("evoke_age_auto", True))
        # Angel side + glvl: no GMCP source, learned from text and saved to
        # the role layer (see angel_scan_line / gmcp_guild_state).
        self.angel_side = self.setting("angel_side")
        self.angel_glvl = self.setting("angel_glvl")
        # Default ON since 2026-09-15: MIP is gone for good, so GMCP is
        # the only transport left. Opt-in made sense while both ran; now
        # it just means a player who never found the toggle gets nothing.
        # Only a character who explicitly turned it OFF keeps it off -
        # set_setting is written from _toggle_gmcp alone, so a character
        # who never touched it has no stored value and picks this up.
        self.gmcp_on = bool(self.setting("gmcp", True))
        self.blur_reset_secs = (self.setting("blur_reset_secs")
                                or blade.BLUR_RESET_SECS)
        self.blur_auto = bool(self.setting("blur_auto", True))
        # MIP registry: built ONCE at startup (spec 5). tag -> decl.
        # Rooms the map audits must not treat as faults (see mud.json):
        # deliberately non-Euclidean Chaos geometry, and stateful rooms whose
        # exits change. Charted correctly; they simply break the "a reverse
        # exit exists and names where I came from" assumption.
        self.irregular_rooms = set(c.get("irregular_rooms", []) or [])
        self.mip_registry = dict(c.get("mip", {}) or {})
        char_layer = c.layers.get("character") or {}
        self.vitals_max = dict(char_layer.get("seen_max", {}))
        self.deadman_minutes = self.setting("deadman_minutes", 15)
        self.rating_swallow = self.compile_gags(
            self.setting("rating_swallow_patterns",
                         DEFAULT_RATING_SWALLOW))

    # --------------------------------------------- per-character windows
    def _win_state(self, key, default=None):
        """One window-state value for THIS character.

        Falls back to the old global `settings` key, which every
        character used to share, so an existing install keeps its
        positions until this character saves its own."""
        p = profiles.get(self.profiles_data, self.profile_id) or {}
        win = p.get("window")
        if isinstance(win, dict) and key in win:
            return win[key]
        stash = (self.profiles_data.get("settings", {})
                 .get("window", {}).get(self.profile_id) or {})
        if key in stash:
            return stash[key]
        return self.profiles_data.get("settings", {}).get(key, default)

    # Guild -> (window-open flag, opener). Only the guild's own status
    # window is ever restored, matching the guild gating on the Tools menu.
    STATUS_WINDOWS = {
        "vikings": ("viking_open", "open_viking_status"),
        "elementals": ("elemental_open", "open_elemental_status"),
        "bladesingers": ("bladesinger_open", "open_bladesinger_status"),
    }

    def restore_status_window(self):
        """Reopen the guild status window if it was open when this
        character last quit, so a viking doesn't have to pull it up by
        hand every login. Deferred a beat past build_ui so the window
        opens over a laid-out main window rather than a zero-size one."""
        if self._win_state("craft_open"):
            try:
                self.open_craft_status()
            except tk.TclError:
                pass
        entry = self.STATUS_WINDOWS.get((self.guild or "").lower())
        if not entry:
            return
        flag, opener = entry
        if not self._win_state(flag):
            return
        try:
            getattr(self, opener)()
        except tk.TclError:
            pass

    def _save_win_state(self, **values):
        """Persist window state for this character only - see
        profiles.save_window for why this isn't a whole-file save."""
        profiles.save_window(self.profile_id, values)
        p = profiles.get(self.profiles_data, self.profile_id)
        if p is not None:               # keep our snapshot in step
            w = p.get("window")
            if not isinstance(w, dict):
                w = p["window"] = {}
            w.update(values)

    # ------------------------------------------------ UI construction
    def build_ui(self):
        self.root.title(f"KatMUD \u2014 {self.display_name} "
                        f"({self.guild}) {self.host}:{self.port}")
        s0 = self.profiles_data.setdefault("settings", {})
        # Restore the last size/position (the +X+Y in a Tk geometry string is
        # virtual-desktop coords, so this also restores which monitor). Saved
        # on close; restored as-is so a second-monitor spot survives (the WM
        # re-clamps if that monitor is now gone). Per CHARACTER, so a 3s and
        # a 3k client don't fight over one position.
        try:
            self.root.geometry(self._win_state("main_geometry")
                               or "1280x800")
        except tk.TclError:
            self.root.geometry("1280x800")
        self.root.configure(bg="#1a1a1a")
        if self._win_state("main_zoomed"):
            try:
                self.root.state("zoomed")
            except tk.TclError:
                pass
        s = self.profiles_data.setdefault("settings", {})
        fam = s.get("font_family", MONO)
        size = s.get("font_size", 11)
        self.base_font = tkfont.Font(family=fam, size=size)
        self.bold_font = tkfont.Font(family=fam, size=size,
                                     weight="bold")
        self.small_font = tkfont.Font(family=fam, size=size)
        self.small_bold = tkfont.Font(family=fam, size=size,
                                      weight="bold")

        menubar = tk.Menu(self.root)
        m_set = tk.Menu(menubar, tearoff=0)
        m_set.add_command(label="Font...", command=self.font_dialog)
        m_set.add_separator()
        m_set.add_command(label="Bigger   Ctrl+=",
                          command=lambda: self.bump_font(+1))
        m_set.add_command(label="Smaller  Ctrl+-",
                          command=lambda: self.bump_font(-1))
        m_set.add_separator()
        self.web_dashboard_var = tk.BooleanVar(
            value=bool(self.setting("web_dashboard", False)))
        m_set.add_checkbutton(label="Web dashboard (phone)",
                              variable=self.web_dashboard_var,
                              command=self._toggle_web_dashboard)
        m_set.add_separator()
        m_set.add_command(label="Command Help...",
                          command=self.open_help_window)
        menubar.add_cascade(label="Settings", menu=m_set)
        m_tools = tk.Menu(menubar, tearoff=0)
        m_tools.add_command(label="Aliases && Triggers...",
                            command=lambda: dialogs.BuilderDialog(self))
        m_tools.add_command(label="Keybindings...",
                            command=lambda: dialogs.KeybindDialog(self))
        if self.guild.lower() == "vikings":
            m_tools.add_command(label="Viking Status...",
                                command=self.open_viking_status)
        if self.guild.lower() == "elementals":
            m_tools.add_command(label="Elemental Status...",
                                command=self.open_elemental_status)
        if self.guild.lower() == "bladesingers":
            m_tools.add_command(label="Bladesinger Status...",
                                command=self.open_bladesinger_status)
        if self.mud == "3s":
            m_tools.add_command(label="Crafting...",
                                command=self.open_craft_status)
        m_tools.add_command(label="Kills...",
                            command=self.open_kill_tracker)
        m_tools.add_command(label="Kills (all characters)...",
                            command=lambda: self.open_kill_tracker(True))
        m_tools.add_separator()
        m_tools.add_command(label="Reload cascade",
                            command=self.reload_cascade)
        m_tools.add_separator()
        m_tools.add_command(label="Switch Character...",
                            command=self._switch_character)
        menubar.add_cascade(label="Tools", menu=m_tools)
        self.root.config(menu=menubar)
        if self._viking_focus_bind is None:     # raise popups with the main
            self._viking_focus_bind = self.root.bind(
                "<FocusIn>", self._viking_raise_with_main, add="+")
        self.root.bind("<Control-equal>", lambda e: self.bump_font(+1))
        self.root.bind("<Control-plus>", lambda e: self.bump_font(+1))
        self.root.bind("<Control-minus>", lambda e: self.bump_font(-1))
        if sys.platform == "darwin":    # Mac users reach for Cmd, not Ctrl
            self.root.bind("<Command-equal>", lambda e: self.bump_font(+1))
            self.root.bind("<Command-plus>", lambda e: self.bump_font(+1))
            self.root.bind("<Command-minus>", lambda e: self.bump_font(-1))

        # --- top bar ---
        self.topbar = tk.Frame(self.root, bg="#222236")
        self.tb = {}
        for key, init in [("uptime", "up ?"), ("reboot", ""),
                          ("room", "?"), ("rounds", "rnd 0"),
                          ("idle", "idle 0:00"), ("deadman", "DM ok")]:
            lbl = tk.Label(self.topbar, text=init, bg="#222236",
                           fg="#99aacc", font=self.small_font, padx=10)
            lbl.pack(side="left")
            self.tb[key] = lbl
        self.tb["deadman"].configure(fg="#66cc66")
        self.tb["room"].configure(fg="#ccccff")
        if self.guild.lower() == "vikings":
            tk.Button(self.topbar, text="Goods", command=self.cmd_goods,
                      bg="#33334d", fg="#ccccff", relief="flat",
                      font=self.small_font, padx=8, pady=0
                      ).pack(side="right", padx=4)

        # --- main split ---
        self.paned = tk.PanedWindow(self.root, orient="horizontal",
                                    bg="#1a1a1a", sashwidth=5)
        # The output and, under it while scrolled back, the live strip
        # (scrollview.LiveStrip: the newest lines keep showing).
        self.text_frame = tk.Frame(self.paned, bg="#101014")
        self.text = tk.Text(self.text_frame, bg="#101014", fg="#cccccc",
                            font=self.base_font, wrap="word",
                            state="disabled", padx=8, pady=6,
                            insertbackground="#cccccc",
                            selectbackground="#334466")
        self.text.pack(side="top", fill="both", expand=True)
        self.live = scrollview.LiveStrip(
            self.text_frame, self.text,
            lines=int(self.setting("scrollback_live_lines", 8) or 0),
            font=self.base_font)
        self.live.widget.bind("<Button-1>", lambda e: self.entry.focus_set())
        self.finder = scrollview.Finder(self.text)
        right = self.right_pane = tk.PanedWindow(self.paned, orient="vertical",
                                                 bg="#1a1a1a", sashwidth=5)
        self.chat = tk.Text(right, bg="#14101a", fg="#ccaadd",
                            font=self.small_font, wrap="word",
                            state="disabled", padx=6, pady=4, height=14)
        self.map = MapPane(right, self.click_exit,
                           walk_cb=self.walk_to_room,
                           width=300, height=260,
                           fonts={"room": self.small_bold,
                                  "exit": self.small_bold,
                                  "trail": self.small_font})
        self.info = tk.Text(right, bg="#10141a", fg="#88aabb",
                            font=self.small_font, wrap="word",
                            state="disabled", padx=6, pady=4, height=8)
        # Tracked-item highlights (necro Track): dim-red bg when a count is
        # below its low threshold; a faint header for the section.
        self.info.tag_configure("track_low", background="#3a1414",
                                foreground="#ffb0b0")
        self.info.tag_configure("track_hdr", foreground="#cc9933")
        self.info.tag_configure("necro_ok", foreground="#46c246")
        self.info.tag_configure("necro_bad", foreground="#e0703a")
        # eternal powers: ready vs cooling. Deliberately muted - the
        # block sits in the pane permanently, so it must not shout.
        self.info.tag_configure("power_rdy", foreground="#7fc47f")
        self.info.tag_configure("power_cd", foreground="#c98686")
        self.info.tag_configure("angel_on", foreground="#46c246")
        self.info.tag_configure("angel_off", foreground="#666666")
        right.add(self.chat, minsize=80)
        right.add(self.map, minsize=100, height=240)
        right.add(self.info, minsize=60)
        self.paned.add(self.text_frame, minsize=400)
        self.paned.add(right, minsize=220, width=320)

        self.vit_frame = tk.Frame(self.root, bg="#15151c")
        self.bars = []
        self.build_vitals()

        self.status = tk.Label(self.root, text="disconnected",
                               anchor="w", bg="#222230", fg="#8899aa",
                               font=self.small_font, padx=8)
        self.entry = tk.Entry(self.root, bg="#1e1e26", fg="#eeeeee",
                              font=self.base_font,
                              insertbackground="#eeeeee", relief="flat")
        self.entry.bind("<Return>", self.on_enter)
        self.entry.bind("<Tab>", self.complete_input)
        self.entry.bind("<Up>", self.history_up)
        self.entry.bind("<Down>", self.history_down)
        # Numpad must be intercepted at the WIDGET level: Tk runs
        # widget-class bindings before toplevel bindings, so a
        # root-level "break" is too late.
        self.entry.bind("<KeyPress>", self.on_keypress)
        self.root.bind("<KeyPress>", self.on_keypress)
        self.root.bind("<Escape>", self.handle_escape)
        self.root.bind("<Control-f>", self.find_open)
        self.root.bind("<Prior>", lambda e: self.page_output(-1))
        self.root.bind("<Next>", lambda e: self.page_output(+1))

        self.topbar.pack(side="top", fill="x")
        self.entry.pack(side="bottom", fill="x", padx=2, pady=2)
        self.status.pack(side="bottom", fill="x")
        self.vit_frame.pack(side="bottom", fill="x")
        self.paned.pack(side="top", fill="both", expand=True)
        self.root.after(200, self.restore_pane_sashes)  # once panes are sized
        self.entry.focus_set()
        # Launched detached by the picker, which then exits: claim the
        # foreground ourselves once drawn (picker.py grants the right).
        self.root.after(300, self._take_focus)
        self.text.bind("<Button-1>", self.click_press)
        self.text.bind("<B1-Motion>", self.click_drag)
        self.text.bind("<ButtonRelease-1>", self.click_release)
        self.text.bind("<Button-3>", self.output_context_menu)
        if sys.platform == "darwin":
            # Aqua Tk 8.6 reports right-click as Button-2 (Tk 8.7+ moved it
            # to 3, bound above); Ctrl-click is the Mac one-button habit.
            self.text.bind("<Button-2>", self.output_context_menu)
            self.text.bind("<Control-Button-1>", self.output_context_menu)

        for w in self.cascade.warnings:
            self.write_local(f"[config] {w}", "#cc9933")
        for e in self.cascade.errors:
            self.write_local(f"[config] ERROR: {e}", "#cc6666")

    def reload_cascade(self):
        self.cascade.reload()
        self.load_layers()
        self.build_vitals()
        self.write_local("[cascade reloaded]", "#66cc66")
        for w in self.cascade.warnings:
            self.write_local(f"[config] {w}", "#cc9933")
        for e in self.cascade.errors:
            self.write_local(f"[config] ERROR: {e}", "#cc6666")

    # ------------------------------------------------ guild swap (Gswap)
    # Same character, same connection, swapped guild object (3k 'gswap').
    # The cascade's guild layer is retargeted and reloaded live - every
    # `self.guild`-gated branch (guild chat alias, harvest trigger, vitals,
    # necroguard) re-points itself off the new string. No relaunch.
    GUILD_ALIASES = {
        "blade": "bladesingers", "bs": "bladesingers",
        "bladesinger": "bladesingers", "bladesingers": "bladesingers",
        "necro": "necromancers", "nec": "necromancers",
        "necromancer": "necromancers", "necromancers": "necromancers",
    }

    def _available_guilds(self):
        gdir = paths.guild_dir(self.mud)
        if not os.path.isdir(gdir):
            return []
        return sorted(f[:-5] for f in os.listdir(gdir)
                      if f.endswith(".json") and not f.startswith("_"))

    def cmd_gswap(self, arg):
        name = arg.strip().lower()
        avail = ", ".join(self._available_guilds()) or "(none)"
        if not name:
            self.write_local(
                f"Active guild: {self.guild}. Gswap <guild> to switch. "
                f"Available: {avail}", "#cc9933")
            return
        self.switch_guild(name)

    def switch_guild(self, name):
        canonical = self.GUILD_ALIASES.get(name.lower(), name.lower())
        if canonical == self.guild.lower():
            self.write_local(f"Already a {canonical}.", "#cc9933")
            return
        if not os.path.exists(paths.guild_file(self.mud, canonical)):
            avail = ", ".join(self._available_guilds()) or "(none)"
            self.write_local(
                f"No '{canonical}' guild layer for {self.mud}. "
                f"Available: {avail}", "#cc6666")
            return
        self._vocab_save()              # the dictionary is per guild too
        self._vocab_obj = None
        self.guild = canonical
        self._load_viking_map()         # no-op unless swapping TO vikings
        self._load_viking_bands()
        self.cascade.guild = canonical
        self.cascade.reload()
        self.load_layers()
        self.build_vitals()
        for w in self.cascade.warnings:
            self.write_local(f"[config] {w}", "#cc9933")
        for e in self.cascade.errors:
            self.write_local(f"[config] ERROR: {e}", "#cc6666")
        # Drop the outgoing guild's status leftovers so the info pane and
        # the blur/portal line don't show stale data under the new guild.
        self.blur_portal = ""
        self.last_deltas = ""
        for k in ("worth", "protection", "veil", "reset", "circle",
                  "corpses", "glamor", "glamor_pct", "glamor_left",
                  "glamor_max", "tport", "tier"):
            self.vars.pop(k, None)
        self.update_info()
        self.root.title(f"KatMUD — {self.display_name} "
                        f"({self.guild}) {self.host}:{self.port}")
        self.write_local(f"[gswap → {canonical}]", "#66cc66")
        self._send_on_activate()

    def _send_on_activate(self):
        """Fire the active guild layer's `on_activate` batch to the MUD -
        the mud-side reflex/panic reconfiguration that must follow a gswap
        (and runs once at guild login so the default guild is set up too)."""
        cmds = list(self.cascade.get("on_activate", []) or [])
        if not cmds:
            return
        self.write_local(f"[guild activate: {len(cmds)} command(s)]",
                         "#557755")
        for c in cmds:
            self.send_line(c, manual=True)

    # ------------------------------------------------ vitals row
    def build_vitals(self):
        for child in self.vit_frame.winfo_children():
            child.destroy()
        self.bars = []
        for spec in self.vitals_cfg:
            bar = VitalsBar(self.vit_frame, spec.get("label", "?"),
                            spec.get("color", "#888888"),
                            width=spec.get("width", 190),
                            warn=spec.get("warn"),
                            warn_below=spec.get("warn_below"),
                            warn_above=spec.get("warn_above"),
                            hide_max=bool(spec.get("hide_max")),
                            font=self.small_bold)
            bar.pack(side="left", padx=4, pady=3)
            self.bars.append((spec, bar))
        self.update_vitals()

    def update_vitals(self):
        if self.guild.lower() == "angels":
            self._angel_consecrate_tick()
        v = self.vitals
        for spec, bar in self.bars:
            if spec.get("enemy"):
                enemy = v.get("enemy", "")
                if len(enemy) > 1:
                    bar.label = enemy[:18]
                    bar.set(v.get("enemycond", 0), 100)
                else:
                    bar.label = spec.get("label", "Enemy")
                    bar.set(0, 0)
            else:
                cur_f = spec.get("cur", "")
                top = v.get(spec.get("max", ""), 0) or \
                    self.vitals_max.get(cur_f, 0)
                bar.set(v.get(cur_f, 0), top)
        self._vital_rules_check()

    # ------------------------------------------------ fonts
    def apply_fonts(self, family=None, size=None):
        s = self.profiles_data.setdefault("settings", {})
        if family:
            s["font_family"] = family
        if size:
            s["font_size"] = max(7, min(32, size))
        fam = s.get("font_family", self.base_font.cget("family"))
        size = s.get("font_size", self.base_font.cget("size"))
        self.base_font.configure(family=fam, size=size)
        self.bold_font.configure(family=fam, size=size)
        self.small_font.configure(family=fam, size=size)
        self.small_bold.configure(family=fam, size=size)
        bar_h = max(22, size * 2 + 6)
        for _spec, b in self.bars:
            b.h = bar_h
            b.configure(height=bar_h)
        self.update_vitals()
        self.map.redraw()
        # Fonts stay global (unlike window position), but the write is
        # still targeted so it can't revert another client's entry.
        profiles.save_settings({"font_family": fam, "font_size": size})

    def bump_font(self, delta):
        s = self.profiles_data.setdefault("settings", {})
        cur = s.get("font_size", self.base_font.cget("size"))
        self.apply_fonts(size=cur + delta)
        return "break"

    def font_dialog(self):
        dialogs.FontDialog(self)

    # ------------------------------------------------ keybindings
    def on_keypress(self, event):
        if event.state & 0x4:          # Ctrl held
            return None
        if not self.echo_on:
            self.last_manual = time.time()
            return None
        keysym = None
        if sys.platform == "win32" and event.keycode in \
                WIN_NUMPAD_KEYCODES:
            keysym = WIN_NUMPAD_KEYCODES[event.keycode]
        elif event.keysym in KP_KEYSYMS or event.keysym in self.keys:
            keysym = event.keysym
        if event.char or keysym:
            self.last_manual = time.time()
            if self.deadman_tripped:
                self.deadman_tripped = False
                self.write_local(
                    "*** Deadman released - traffic resumed ***",
                    "#66cc66")
        if keysym and keysym in self.keys:
            if keysym in KP_KEYSYMS and \
                    self.setting("numpad_only_when_empty", False) and \
                    self.entry.get():
                return None
            self.process_input(self.keys[keysym], manual=True)
            return "break"
        return None

    def click_exit(self, direction):
        self.last_manual = time.time()
        self.send_line(direction, manual=True)

    # ------------------------------------------------ text panes
    def ensure_tag(self, widget, tag):
        ident = (str(widget), tag)
        if ident in self._known_tags:
            return
        opts = tag_to_style(tag)
        kwargs = {}
        if "foreground" in opts:
            kwargs["foreground"] = opts["foreground"]
        if opts.get("background"):
            kwargs["background"] = opts["background"]
        if opts.get("bold"):
            kwargs["font"] = self.bold_font
        if opts.get("underline"):
            kwargs["underline"] = True
        widget.tag_configure(tag, **kwargs)
        self._known_tags.add(ident)

    def _web_record(self, buf, line):
        """Append to a dashboard ring buffer (spec: docs/superpowers/specs/
        2026-06-21-web-dashboard-design.md). buf is one of
        self._web_output/_web_chats/_web_tells; deque(maxlen=...) drops
        the oldest entry once full, so this never needs its own trim."""
        buf.append({"t": time.time(), "line": line})

    def write_spans(self, spans, newline=True, widget=None):
        widget = widget or self.text
        if widget is self.text:
            self._web_record(self._web_output,
                             "".join(chunk for chunk, _tag in spans))
        at_bottom = widget.yview()[1] > 0.999
        widget.configure(state="normal")
        for chunk, tag in spans:
            if tag:
                self.ensure_tag(widget, tag)
                widget.insert("end", chunk, tag)
            else:
                widget.insert("end", chunk)
        if newline:
            widget.insert("end", "\n")
        lines = int(widget.index("end-1c").split(".")[0])
        if lines > 5500:
            widget.delete("1.0", f"{lines - 5000}.0")
        widget.configure(state="disabled")
        if at_bottom and not (self.frozen and widget is self.text):
            widget.see("end")
        if widget is self.text:
            self._live_follow()

    def write_local(self, msg, color="#8899aa", widget=None):
        widget = widget or self.text
        tag = f"local{color}"
        ident = (str(widget), tag)
        if ident not in self._known_tags:
            widget.tag_configure(tag, foreground=color)
            self._known_tags.add(ident)
        widget.configure(state="normal")
        widget.insert("end", msg + "\n", tag)
        widget.configure(state="disabled")
        if not (self.frozen and widget is self.text):
            widget.see("end")
        if widget is self.text:
            self._live_follow()
        # Tee client-side narration into the open session log so a single #log
        # captures the [explore]/[chart]/[map]/Mapcheck decisions, #chartdebug
        # traces and the '> cmd' echo (none of which reach the text stream).
        # 'LOCAL ' prefix keeps them filterable: grep '^LOCAL '.
        if self.log_file:
            try:
                self.log_file.write("LOCAL " + msg + "\n")
            except (OSError, ValueError):
                pass

    def status_note(self, key, msg):
        """One-time warning in the lower-right info pane (spec 5.1)
        - never the main output, where combat spam buries it."""
        if key in self._warned_fields:
            return
        self._warned_fields.add(key)
        self.status_notes.append(msg)
        self.update_info()

    def set_status(self, msg):
        self.status_text = msg
        self.show_status()

    # ------------------------------------------------ freeze/scroll
    def click_press(self, _event=None):
        self._cancel_hold()
        self._hold_job = self.root.after(400, self.freeze_output)

    def click_drag(self, _event=None):
        self._cancel_hold()
        self.freeze_output()

    def click_release(self, _event=None):
        self._cancel_hold()
        if not self.frozen:
            self.entry.focus_set()

    def _cancel_hold(self):
        if self._hold_job:
            self.root.after_cancel(self._hold_job)
            self._hold_job = None

    def freeze_output(self, _event=None):
        self._hold_job = None
        if not self.frozen:
            self.frozen = True
            self.status.configure(
                text="PAUSED - select & Ctrl+C to copy, Esc to resume",
                fg="#ffcc55")

    def unfreeze_output(self):
        self.frozen = False
        self.status.configure(fg="#8899aa")
        self.show_status()
        self.text.see("end")
        self.entry.focus_set()

    def _stop_all_automation(self, why="stopped"):
        """Halt every auto-walker (Bot/Hunt/Run/Explore/Agent) and the
        script bot at once - the single kill switch behind both `#stop` and
        the Esc panic-stop. Returns True if anything was actually running."""
        self.cancel_walk()
        acted = False
        if self._bot_on:
            self._bot_stop(why); acted = True
        if self._run_on:
            self._run_stop(why); acted = True
        if self._explore_on:
            self._explore_stop(why); acted = True
        if self._agent_on:
            self._agent_stop(why); acted = True
        if self._macro_on:
            self._macro_stop(why); acted = True
        if getattr(self, "_cube_on", False):
            self._cube_stop(why); acted = True
        if getattr(self, "_chaossea_on", False):
            self._chaossea_stop(why); acted = True
        if self._wilds_route or self._wilds_sweep is not None:
            self._wilds_stop("[wilds] " + why + "."); acted = True
        if self._find_map:
            self._find_map_stop("[find] " + why + "."); acted = True
        # SF2 gauntlet (katmud_scripts.py): its var holds the args while it
        # runs and "off" once stopped; `sf2 off` is its own stop.
        if str(self.vars.get("sf2", "")).strip().lower() not in (
                "", "0", "off"):
            self.process_input("sf2 off")
            acted = True
        # also halt the script-based bot (katmud_scripts.py reads this var;
        # "off" is its documented stop) so this is one kill switch for every
        # automation style.
        if str(self.vars.get("bot", "")).strip().lower() not in (
                "", "0", "off"):
            self.vars["bot"] = "off"
            self.write_local("[script bot: stopped]", "#aa88cc")
            acted = True
        return acted

    def handle_escape(self, _event=None):
        # Esc writes a HOLD marker into an open session log so a Claude-driven
        # test walk (which reads the log before every command) stops. Flushed
        # so it reaches disk now. No log open -> nothing extra happens.
        if self.log_file:
            try:
                self.log_file.write("HOLD\n")
                self.log_file.flush()
            except (OSError, ValueError):
                pass
        if self.frozen:
            self.unfreeze_output()
            return "break"
        # Esc is also the panic kill switch for any running auto-walker: stop
        # it before touching the entry/chart buffer, so a long Explore (or any
        # automation) can always be interrupted with a single keypress.
        if self._bot_on or self._run_on or self._explore_on \
                or self._agent_on or self._macro_on or self._chaossea_on:
            self._stop_all_automation("Esc")
            self.entry.delete(0, "end")
            return "break"
        # In charting mode, Esc drops the whole queued command buffer (and
        # any in-flight gate wait) before clearing the entry, so a runaway
        # paste can be stopped cold.
        if self.map_backend == "sqlite" and self._sql_charting \
                and (self._sql_chart_buf or not self._sql_gate_open):
            n = len(self._sql_chart_buf)
            self._sql_chart_buf.clear()
            self._sql_gate_cancel_timer()
            self._sql_gate_open = True
            self._sql_chart_from = self._sql_chart_move = None
            self.write_local(
                f"[chart] queue cleared ({n} command(s) dropped)",
                "#ffaa44")
            self.entry.delete(0, "end")
            return "break"
        self.entry.delete(0, "end")
        return None

    def _live_follow(self):
        # getattr: a #hotswap keeps the old window, which has no strip.
        live = getattr(self, "live", None)
        if live is not None:
            live.follow()

    # ------------------------------------------------ find (Ctrl+F)
    def find_open(self, _event=None):
        """A find bar over the input line. Enter = next older hit,
        Shift+Enter = next newer, Esc = close. Case-insensitive plain text;
        it pauses the output (like scrolling back) so the hit stays put."""
        if getattr(self, "finder", None) is None:
            return "break"              # a #hotswap'd window has no finder
        if getattr(self, "find_bar", None) is None:
            self.find_bar = tk.Frame(self.root, bg="#222230")
            tk.Label(self.find_bar, text="Find:", bg="#222230", fg="#8899aa",
                     font=self.small_font, padx=6).pack(side="left")
            self.find_entry = tk.Entry(
                self.find_bar, bg="#1e1e26", fg="#eeeeee",
                font=self.base_font, insertbackground="#eeeeee",
                relief="flat")
            self.find_entry.pack(side="left", fill="x", expand=True)
            self.find_info = tk.Label(self.find_bar, text="", bg="#222230",
                                      fg="#8899aa", font=self.small_font,
                                      padx=8)
            self.find_info.pack(side="left")
            self.find_entry.bind("<Return>", lambda e: self.find_step(True))
            self.find_entry.bind("<Shift-Return>",
                                 lambda e: self.find_step(False))
            self.find_entry.bind("<Escape>", self.find_close)
        if not self.find_bar.winfo_ismapped():
            self.find_bar.pack(side="bottom", fill="x", before=self.status)
        self.find_entry.focus_set()
        self.find_entry.select_range(0, "end")
        return "break"

    def find_step(self, older=True):
        pat = self.find_entry.get()
        if pat != self.finder.pattern:
            n = self.finder.search(pat)
            self._find_count = n
        pos = self.finder.step(older=older)
        if pos is None:
            self.find_info.configure(text="no matches" if pat else "",
                                     fg="#cc6666")
            return "break"
        self.freeze_output()
        self.find_info.configure(
            text=f"{self._find_count} found  (Enter older, Shift+Enter "
                 "newer, Esc close)", fg="#8899aa")
        return "break"

    def find_close(self, _event=None):
        self.finder.clear()
        self.finder.pattern = ""
        self.find_bar.pack_forget()
        self.entry.focus_set()
        return "break"

    def page_output(self, direction):
        if not self.frozen:
            self.freeze_output()
        self.text.yview_scroll(direction, "pages")
        return "break"

    # ------------------------------------------------ status line
    def _with_enc(self, text):
        """Append the GMCP encumbrance reading to the status line. The game
        only ever says this in words ("you are encumbered"), so the number is
        worth carrying; it is a percentage of what you can carry. None until
        the first Char.Vitals arrives, and on a mud that does not speak GMCP
        it simply never appears."""
        if self.enc is None:
            return text
        return f"{text}    Enc: {self.enc:g}%"

    def show_status(self):
        if self.frozen:
            return
        # Changelings put form/FF/Flux/chaos on the status bar under the
        # hpbars instead of the (redundant) connection text - the connection
        # state lives in the title bar + topbar anyway.
        if self.guild.lower() == "changelings" and self.changeling_status:
            text = self.changeling_status
        elif self.guild.lower() == "bladesingers" and self.blade_status:
            text = self.blade_status
        elif self.guild.lower() == "necromancers" and self.necro_status:
            text = self.necro_status
        elif self.guild.lower() == "monks" and self._monk_line:
            text = self._monk_line
        elif self.guild.lower() == "juggernauts" and self._jugger_line:
            text = self._jugger_line
        elif self.guild.lower() == "mages" and self._mage_line:
            text = self._mage_line
        elif self.guild.lower() == "knights" and self._knight_line:
            text = self._knight_line
        elif self.guild.lower() == "druids" and self._druid_line:
            text = self._druid_line
        elif self.guild.lower() == "warders" and self._warder_line:
            text = self._warder_line
        elif self.guild.lower() == "angels" and self._angel_line:
            text = self._angel_line
        elif self.guild.lower() == "shamans" and self._shaman_line:
            text = self._shaman_line
        elif self.guild.lower() == "cyborgs" and self._cyborg_line:
            text = self._cyborg_line
        elif self.guild.lower() == "fremen" and self._fremen_line:
            text = self._fremen_line
        elif self.guild.lower() == "gentech" and self._gentech_bar:
            text = self._gentech_bar
        elif self.stat1 or self.stat2:
            text = f"{self.stat1}    {self.stat2}"
        elif self.viking_spells:
            text = self.viking_spells
        else:
            text = self.status_text
        self.status.configure(text=self._with_enc(text))

    BP_RE = re.compile(
        r"B:\s*(\d+)/(\d+)\s*\((\d+)%\)\s+P:\s*(\d+)/(\d+)\s*\((\d+)%\)")
    # 3k has no portal mechanic (unlike 3s) - its bladesinger status line is
    # one consolidated "[Mode:... Eff:... BL <n/m>(p%) G2N:...]" line instead
    # of the separate HP:/B:P: line 3s sends.
    BLADE_STATUS_RE = re.compile(
        r"Mode:(\S*)\s+Eff:(\S*)\s+BL\s*<(\d+)/(\d+)>\((\d+)%\)\s+G2N:(\S*)")

    def capture_statline(self, clean):
        changed = False
        if self.guild.lower() == "bladesingers" and clean.startswith("[Mode:"):
            self.blade_status = clean.strip().lstrip("[").rstrip("]").strip()
            changed = True
            m = self.BLADE_STATUS_RE.search(clean)
            if m:
                bn, bm, bp = int(m.group(3)), int(m.group(4)), int(m.group(5))
                if self.blur_reset_pct is not None:
                    bp = self.blur_reset_pct
                rt = f"  reset {blade.fmt_secs(self.blur_reset_secs)}"
                at = (f"  auto@{self.blur_auto_pct_eff}%"
                      if self.blur_auto and self.blur_auto_pct_eff is not None
                      else "")
                self.blur_portal = (f"Blur: {bn}/{bm} ({bp:.0f}%)"
                                    + rt + at)
                self.vars.update(blur_n=bn, blur_max=bm, blur_pct=bp,
                                 bp_t=time.time())
                self._maybe_auto_blur(bn, bm, bp)
                self.update_info()
        elif clean.startswith("[") and "] [" in clean:
            self.stat1 = clean.strip(); changed = True
            if self.guild.lower() == "bladesingers":
                flags = blade.parse_flags(clean)
                if flags is not None and flags != self.blade_flags:
                    self.blade_flags = flags
                    self.update_info()
        elif clean.startswith("G2N:"):
            self.stat2 = clean.strip(); changed = True
            if self.guild.lower() == "elementals":
                # This line's G2N is the SIZE track and prints with every
                # prompt, so the panel's "next size" no longer waits for the
                # player to type `guild score`. Written into elem_score
                # beside the scraped fields, which is what the panel reads.
                n = elemental.parse_g2n_size(clean)
                if n is not None and self.elem_score.get("next_size") != n:
                    self.elem_score["next_size"] = n
                    self._refresh_elem_win()
        elif clean.startswith("HP:"):
            m = self.BP_RE.search(clean)
            if m:
                bn, bm, bp, pn, pm, pp = (int(x) for x in m.groups())
                # GMCP carries this percentage exactly; the hpbar rounds it
                # to a whole percent, which is 13.5 rounds of the cycle.
                if self.blur_reset_pct is not None:
                    bp = self.blur_reset_pct
                if self.portal_reset_pct is not None:
                    pp = self.portal_reset_pct
                rt = f"  reset {blade.fmt_secs(self.blur_reset_secs)}"
                at = (f"  auto@{self.blur_auto_pct_eff}%"
                      if self.blur_auto and self.blur_auto_pct_eff is not None
                      else "")
                self.blur_portal = (f"Blurs: {bn}/{bm} ({bp:.0f}%)  "
                                    f"Portals: {pn}/{pm} ({pp:.0f}%)"
                                    + rt + at)
                self.vars.update(blur_n=bn, blur_max=bm, blur_pct=bp,
                                 portal_n=pn, portal_max=pm,
                                 portal_pct=pp, bp_t=time.time())
                self._maybe_auto_blur(bn, bm, bp)
                self.update_info()
        if changed:
            self.show_status()
        return changed

    def _blur_threshold(self, bm):
        """Reset% at which to fire the kickoff blur. Manual `blur_auto_pct`
        (>0) wins; otherwise derive from the time to burn the charges vs the
        full reset wall time, backed off by `blur_auto_margin_pct`. Only
        `bm - 1` burns need to fit: the last charge merely has to be cast
        before the refill, not finish. Returns None when the per-charge time
        has not been measured yet (no fire)."""
        manual = self.setting("blur_auto_pct", 0) or 0
        if manual > 0:
            return max(1, min(99, int(manual)))
        per = (self.setting("blur_duration_secs", 0)
               or blade.BLUR_DURATION_SECS)
        if not (self.blur_reset_secs and per):
            return None
        margin = self.setting("blur_auto_margin_pct", 5) or 0
        pct = 100.0 * (1 - ((bm - 1) * per) / self.blur_reset_secs) - margin
        return max(5, min(95, int(round(pct))))

    def _maybe_auto_blur(self, bn, bm, bp):
        """Kickoff the blur chain late in a reset cycle so every charge is spent
        before the refill wastes it. Fires once when still at MAX charges and
        reset% has reached the computed threshold; the fade trigger re-casts
        through the remaining charges. Gated by the `blur` Toggle + a cooldown
        (the B count lags the send by a round). send_line honours deadman."""
        if not self.blur_auto or self.guild.lower() != "bladesingers":
            self.blur_auto_pct_eff = None
            return
        thr = self._blur_threshold(bm)
        self.blur_auto_pct_eff = thr
        if thr is None or bn < bm or bp < thr:
            return
        if time.time() - self._blur_auto_last < 15:    # don't double-fire
            return
        self._blur_auto_last = time.time()
        self.write_local(
            f"[blur: kickoff at {bp}% reset ({bm} charges to spend)]",
            "#cc66ff")
        self.send_line(self.setting("blur_command", "blur"), gated=False)

    # ------------------------------------------------ networking
    def connect(self):
        if self.conn and self.conn.alive:
            self.write_local("Already connected. #disconnect first.")
            return
        self.mip_sent = False
        self.password_sent = False
        self._logged_in = False
        self.guild_login_sent = False
        # Per LOGIN: GenEff/TechEff take whichever source arrives first
        # (GMCP or hpbar), then GMCP only - an empty dict restarts that.
        self.gentech = {}
        self._gentech_line = ""
        self._gentech_bar = ""
        # Supersession is per-CONNECTION. It is established by a package's
        # first packet, so it must not survive into a connection that may
        # never negotiate GMCP at all - a reconnect where the mud does not
        # offer option 201 would otherwise keep MIP's chat, room and exit
        # tags retired with nothing replacing them, silently (observed
        # 2026-08-31: DDD stayed superseded across a reconnect and every
        # room packet was dropped unread).
        self._gmcp_superseded = set()
        # Per-KEY Viking supersession is per-connection for the same reason,
        # and the buffers behind it are too: a sweep half-collected when the
        # link dropped must not be completed by the next connection's pages.
        self._viking_gmcp_keys = set()
        self._viking_gmcp_rows = {}
        self._viking_gmcp_sweep = {}
        self._viking_voyage = {}
        self._viking_gmcp_window = {}
        self._voyage_due = None
        self._viking_campaign = {}
        self._campaign_due = None
        self._viking_map_dims = {}
        # A stated maximum is only authoritative while GMCP is actually
        # running: a reconnect that never negotiates it must fall back to
        # the high-water guess rather than freeze on a stale number.
        self._gmcp_max_keys = set()
        # Read fresh every connect: telnet options are negotiated once, at
        # connect, so `Toggle gmcp` only takes effect here. Both transports
        # then run at the same time (see TelnetFilter and docs/gmcp/port.md);
        # GMCP is opt-in, not a trade against MIP.
        self.conn = MudConnection(self.host, self.port, self.queue,
                                  self.mip_pin,
                                  gmcp=self.gmcp_on)
        self.conn.start()

    def disconnect(self):
        if self.conn:
            self.conn.stop()

    # ------------------------------------------------ credentials
    def get_login_password(self, rejected=False):
        """Stored password, or prompt. Returns (password_or_None,
        was_prompted). On rejection: re-prompt naming the key
        explicitly (spec 3)."""
        if not rejected:
            pw = credentials.get_password(self.mud, self.character)
            if pw:
                return pw, False
        key = credentials.key_label(self.mud, self.character)
        if rejected:
            msg = (f"Stored password for {self.mud}/{self.character} "
                   f"was rejected.\nEnter new password (stored as "
                   f"{key} on success),\nor Cancel to type it "
                   "yourself:")
        else:
            extra = ("" if credentials.available() else
                     f"\n\nNOTE: {credentials.UNAVAILABLE_MSG}")
            msg = (f"No stored password for {self.mud}/"
                   f"{self.character}.\nEnter it to log in (stored as "
                   f"{key} on success),\nor Cancel to type it "
                   f"yourself.{extra}")
        pw = simpledialog.askstring("KatMUD password", msg,
                                    parent=self.root, show="*")
        return pw, True

    def confirm_login(self):
        """First vitals packet = actually logged in. Store a prompted
        password now (spec 3: store on success)."""
        if self._logged_in:
            return
        self._logged_in = True
        if self._pending_store_pw and credentials.available():
            err = credentials.set_password(self.mud, self.character,
                                           self._pending_store_pw)
            self.write_local(
                "[password stored in credential manager]"
                if not err else f"[password store failed: {err}]",
                "#557755" if not err else "#cc6666")
        self._pending_store_pw = None
        # Prime the readouts, every mud and every character. Nothing
        # backfills on connect: GMCP only sends a package when its value
        # CHANGES (a subscribed package can stay silent indefinitely - see
        # docs/gmcp/port.md), and the blur/portal charge counts n/m are
        # text-only in the hpbar with no packet equivalent at all. One `hp`
        # fills them in rather than waiting for the first thing to move.
        self.send_line("hp", manual=True)

    AUTH_FAIL_RE = re.compile(r"wrong password|incorrect password|"
                              r"password incorrect", re.IGNORECASE)

    def check_auth_failure(self, clean):
        if not self.password_sent or self._logged_in:
            return
        if self.AUTH_FAIL_RE.search(clean):
            self.password_sent = False
            self._pending_store_pw = None
            pw, prompted = self.get_login_password(rejected=True)
            if pw:
                self.password_sent = True
                self._pending_store_pw = pw if prompted else None
                self.conn.send(pw)
                self.write_local("[password re-sent]", "#557755")

    # ------------------------------------------------ map support
    def start_map_loader(self):
        if self.map_backend == "sqlite":
            self.start_sql_map()
            return
        mpath = paths.map_file(self.mud)
        spath = paths.speedruns_file(self.mud)
        legacy = os.path.join(paths.mud_dir(self.mud),
                              "speedruns.tin")
        if os.path.exists(legacy):
            self.write_local(
                "[map] NOTE: legacy speedruns.tin present but "
                f"IGNORED - this build loads {os.path.basename(spath)}",
                "#cc9933")
        patches, perrs = mapdata.collect_patches(self.cascade,
                                                 self.mud)
        for e in perrs:
            self.write_local(f"[map] patch file: {e}", "#cc6666")

        def loader():
            try:
                tmap = mapdata.TinMap(mpath, patches=patches)
                sr = {}
                if os.path.exists(spath):
                    sr = mapdata.load_speedruns(spath)
                self.queue.put(("maploaded", tmap, sr))
            except FileNotFoundError:
                self.queue.put(("maploaded", None,
                                f"map file not found: {mpath}"))
            except Exception as e:
                self.queue.put(("maploaded", None,
                                f"map load error: {e}"))

        if os.path.exists(mpath):
            threading.Thread(target=loader, daemon=True).start()
        else:
            self.write_local(f"[map] no map file: {mpath}", "#cc9933")

    def _wizmap(self):
        """The wizard mapper (katmud_lib/wizmap.py) for a wizard-guild
        character on the sqlite map, or None. Imported lazily: the module
        is local-only, and the client runs the same without it."""
        if (self.guild or "").lower() != "wizard" \
                or self.map_backend != "sqlite" or self.mapdb is None:
            return None
        try:
            from . import wizmap
        except ImportError:
            return None
        return wizmap

    # ============================================= sqlite backend (4)
    # Auto-charting for 3s. On every room change the MUD sends a BAD
    # (room) and DDD (exits) MIP packet; both carry the room vnum, our
    # canonical key. We buffer the pair, reconcile via mapparse, and
    # chart any room we haven't seen. Pathfinding / go / visual render
    # come in later stages - this stage only builds the database.
    def start_sql_map(self):
        path = paths.map_db_file(self.mud)
        try:
            self.mapdb = mapsql.MapDB(path)
        except Exception as e:                       # noqa: BLE001
            self.write_local(f"[map] sqlite open failed: {e}", "#cc6666")
            self.mapdb = None
            return
        self.write_local(
            f"[map] sqlite backend: {self.mapdb.room_count()} rooms in "
            f"{os.path.basename(path)}", "#66cc66")
        # Pre-learn the high part of every full (6+ digit) charted room so
        # truncated DDD ids resolve to the full room from the first packet.
        self._sql_vnum_hi = {}
        for r in self.mapdb.conn.execute(
                "SELECT vnum FROM rooms WHERE vnum > 99999"):
            self._sql_learn_vnum(r["vnum"])
        self.sql_set_status()

    # ---- packet intake -------------------------------------------------
    # FOLLOWING mode reads location straight off DDD (it carries the vnum
    # and also fires on every look/glance, giving free re-pins); BAD just
    # refreshes the displayed room name. CHARTING mode ignores DDD as a
    # location source and waits for BAD - the authoritative movement
    # signal - then charts the room behind the lockstep gate.
    def _sql_learn_vnum(self, vnum):
        """Record a full (6+ digit) id's high part keyed by its low 5, so a
        later truncated DDD id can be lifted back to the full id."""
        if vnum is not None and vnum > 99999:
            self._sql_vnum_hi[vnum % 100000] = vnum - (vnum % 100000)

    def _sql_resolve_low5(self, vnum):
        """Lift a 5-digit wire id to its full 6-digit id using the high part
        pre-seeded from the DB. Idempotent on ids already full."""
        if vnum is None:
            return None
        hi = self._sql_vnum_hi.get(vnum % 100000)
        return hi + (vnum % 100000) if hi else vnum

    def _sql_canon_vnum(self, tilde, bracket=None):
        return self._sql_resolve_low5(tilde)

    def sql_on_bad(self, data):
        self._sql_bad = data
        # The Shaman Wilds report ONE room id for 625 cells, like the
        # viking biome: never chart it (wilds.py tracks position instead).
        self._viking_biome_on = (data.startswith('[50960]')
                                 or self._wilds_on)
        if self._sql_charting:
            if not self._viking_biome_on:
                self.sql_reconcile_chart()
        else:
            self.sql_follow_bad(data)

    def sql_on_ddd(self, data):
        self._sql_ddd = data
        if self._sql_charting:
            self.sql_reconcile_chart()
        else:
            self.sql_follow_ddd(mapparse.parse_exits(data))

    # ---- following: DDD is the location authority ----
    def sql_follow_ddd(self, pe):
        """A DDD packet in following mode: its trailing vnum is the proven
        current room, so we just move '@' there. We never predict or
        chart - on a fast run '@' may lag the player by ~1s then catch up
        packet by packet, but it can't be lost (the next DDD re-pins) or
        mis-charted (nothing is written). An uncharted vnum means the
        player has walked off the known map; the renderer flags it - use
        Chart to map onward."""
        if pe.vnum is None:
            return
        vnum = self._sql_resolve_low5(pe.vnum)   # DDD has no bracket: lift it
        moved = (self._sql_cur_vnum is not None and vnum != self._sql_cur_vnum)
        # getattr default, not self._speedwalk_remaining: a #hotswap into
        # code that adds an __init__ attribute must not raise here.
        if moved and getattr(self, "_speedwalk_remaining", 0) > 0:
            self._speedwalk_remaining -= 1
        self._sql_cur_vnum = vnum
        self.room_vnum = vnum
        # self.exits must be settled before _chaossea_on_room_packet runs -
        # it synchronously captures self.exits into _chaossea_room_exits, so
        # calling it first (as before) always recorded the PREVIOUS room's
        # exit list under the new room's fake id. The (expensive) map render
        # still happens after, so neither bot waits on it.
        if pe.exits:
            self.exits = pe.exits
        elif moved:
            # An exits-less DDD with an UNCHANGED vnum is usually a
            # same-room glance, and keeping the old list is correct then.
            # But the vnum here just changed, so this is NOT a glance at
            # the room we're standing in - these are stale exits from the
            # room we just left. Treat them as unknown rather than handing
            # a bot a neighbor's exit list (caused a live Chaossea move
            # into a nonexistent 'out' exit - see logs/normal-20260623.log).
            # (This vnum-change check is itself blind inside a zone that
            # collapses every room to one vnum, e.g. the Sea of Chaos -
            # see _chaossea_exits_unknown_retry for that case.)
            self.exits = []
        self._bot_on_room_packet()
        self._chaossea_on_room_packet(bool(pe.exits))
        if pe.exits:
            self.map.update_room(exits=pe.exits)
        self.sql_set_status()
        self.update_info()

    def sql_follow_bad(self, data):
        """A BAD packet in following mode: refresh the displayed room
        name only (location comes from DDD). Charting is off - nothing is
        written to the map."""
        pr = mapparse.parse_room(data)
        if pr is None:
            return
        self.room = pr.short_desc or self.room
        # BAD carries the bracket: learn the full id and show it (location
        # itself still comes from DDD).
        self.room_vnum = self._sql_canon_vnum(pr.vnum, pr.bracket_vnum)
        self.map.update_room(room=pr.short_desc)
        self.update_info()

    # ---- charting: BAD-gated, one room at a time ----
    def sql_reconcile_chart(self):
        """Pair the BAD + DDD of a single gated move into one observation
        and chart it. Pairing is by the vnum the packets REPORT (a lone
        glance DDD must never shift an arrival-order pairing); we act only
        once both agree on the room."""
        # A lone DDD (no BAD pending) whose id is the room we're standing in
        # is a glance/scan/look refresh, not a move: 3s sends BAD *before*
        # DDD on a real room change, and `look` never re-emits BAD for the
        # current room, so a DDD that arrives with no BAD and the current
        # vnum can only be an in-place refresh. Release the gate at once
        # instead of stalling the full no-BAD window - that ~2.5s wait on
        # every glance was the bulk of the charting slog.
        if self._sql_ddd is not None and self._sql_bad is None:
            gated = self._sql_chart_move is not None
            pe = mapparse.parse_exits(self._sql_ddd)
            if (pe.vnum is not None
                    and self._sql_resolve_low5(pe.vnum)
                    == (self._sql_chart_from if gated
                        else self._sql_cur_vnum)):
                if pe.exits:
                    self.exits = pe.exits
                    self.map.update_room(exits=pe.exits)
                self._sql_ddd = None
                if not gated:
                    return              # free-running: no gate to release
                self._sql_chart_dbg(
                    f"refresh in {self._sql_chart_from} "
                    f"('{self._sql_chart_move}') - no move, gate released")
                self._sql_chart_from = self._sql_chart_move = None
                self._sql_gate_release()
                return
        if self._sql_bad is None or self._sql_ddd is None:
            return
        pr = mapparse.parse_room(self._sql_bad)
        if pr is None:                      # BAD with no id: unusable
            self._sql_bad = None
            return
        pe = mapparse.parse_exits(self._sql_ddd)
        if pe.vnum is not None and pe.vnum != pr.vnum:
            self._sql_chart_dbg(f"BAD ~{pr.vnum} / DDD ~{pe.vnum} disagree "
                                "- waiting for the pair to settle")
            return                          # different rooms; wait to catch up
        bad, ddd = self._sql_bad, self._sql_ddd
        self._sql_bad = self._sql_ddd = None
        obs = mapparse.parse_packets(bad, ddd)
        if obs is None:
            return
        self.room = obs.short_desc or self.room
        self.exits = obs.exits
        self.room_vnum = obs.vnum
        self.map.update_room(room=obs.short_desc, exits=obs.exits)
        for w in obs.warnings:
            self.write_local(f"[map] {w}", "#cc9933")
        if self.mapdb is not None:
            self._sql_chart_arrival(obs)
        self._last_move = None
        self.update_info()

    def _sql_check_virtual(self, obs, frm, via):
        """A move that lands on the SAME room number under a DIFFERENT room
        name is a virtual zone - every room of it reports one number
        (Warfields battlefields: 62440 for all of Fort Wagner). Charting it
        makes one junk room, so take it off the map and skip it from now on.
        A maze room whose exit loops back to itself keeps its name, so it is
        not caught by this."""
        if obs.vnum in self._sql_virtual or not via or frm != obs.vnum:
            return
        row = self.mapdb.get_room(obs.vnum)
        if row is None or not row["short_desc"] or not obs.short_desc \
                or row["short_desc"] == obs.short_desc:
            return
        self._sql_virtual.add(obs.vnum)
        self.mapdb.delete_room(obs.vnum)
        self.write_local(
            f"[map] room {obs.vnum} is a virtual zone (one number, many "
            "rooms) - taken off the map, not charted.", "#cc9933")

    def _sql_chart_arrival(self, obs):
        """A gated command produced a room (BAD = movement confirmed).
        Chart the room and the edge that led here from _sql_chart_from,
        then reopen the gate for the next queued command. A BRAND-NEW room
        defers to `rating` (area/coder + [House] detection) and the gate
        stays shut until sql_finish_room reopens it - 'until the new room
        is charted' is literal."""
        self._sql_gate_cancel_timer()       # BAD arrived: no fallback needed
        frm, via = self._sql_chart_from, self._sql_chart_move
        self._sql_chart_from = self._sql_chart_move = None
        if frm is None and self._sql_late_move is not None:
            # This packet is the late arrival of a move whose no-BAD window
            # already elapsed (and no newer move has pumped since). Chart it
            # off the stashed (from, move) so the edge isn't lost - but only
            # when the stashed command is movement-like (a compass dir or a
            # listed exit of the from-room), so a timed-out NON-move (e.g.
            # 'kill dragon') followed by some other room change can't fabricate
            # a junk exit named after it.
            sfrm, svia = self._sql_late_move
            if sfrm is not None and (
                    svia in self.COMPASS_DIRS
                    or (self.mapdb is not None
                        and svia in self.mapdb.exit_dirs(sfrm))):
                frm, via = sfrm, svia
                self._sql_chart_dbg(f"late arrival - recovered move '{via}' "
                                    f"from {frm}")
        self._sql_late_move = None
        free = frm is None and via is None
        if free:
            # Nothing went through the gate: work out which sent command
            # (if any) brought us here.
            frm = self._sql_cur_vnum
            via = self._sql_attribute(frm, obs.vnum)
            if via is None:
                frm = None
        else:
            self.__dict__.setdefault("_sql_sent", deque()).clear()
        # Moves still queued at the mud: a `rating` sent now would be
        # answered for wherever they land, not for this room.
        outstanding = free and any(
            c in self.COMPASS_DIRS or c in [e.lower() for e in obs.exits]
            for c, _t in self.__dict__.get("_sql_sent", ()))
        self._sql_cur_vnum = obs.vnum       # full id (parse_packets recovered)
        self._sql_learn_vnum(obs.vnum)
        self._sql_migrate_truncated(obs)
        self._sql_chart_dbg(
            f"arrival {obs.vnum} via '{via}' from {frm} "
            f"({'known' if self.mapdb.has_room(obs.vnum) else 'NEW'})")

        if obs.vnum in self._sql_virtual or frm == obs.vnum:
            # didn't actually move (refresh), or a virtual room: never chart
            self._sql_check_virtual(obs, frm, via)
            self.sql_set_status()
            self._sql_gate_release()
            return
        if self.mapdb.has_room(obs.vnum):   # known room: (re)link + move on
            self._sql_in_house = False
            self._sql_chart(frm, via, obs.vnum)
            row = self.mapdb.get_room(obs.vnum)
            if row is not None and row["area_id"] is None:
                # known but UNRATED (a charting miss / legacy row): the area
                # never heals on its own because known rooms aren't re-rated.
                # Re-rate now to backfill it - so walking/Exploring an area in
                # Chart mode fills in every missing area_id. Gate stays shut
                # until sql_finish_room reopens it (pend stays None -> the
                # refresh path just sets the area). Not while a rating is
                # already out or moves are in flight - the reply would land
                # on the wrong room; a later visit backfills it.
                self.sql_set_status()
                if outstanding or self._sql_pending is not None \
                        or getattr(self, "_sql_rating_pending", False):
                    self._sql_gate_release()
                    return
                self.sql_send_rating()
                return
            self.sql_set_status()
            self._sql_gate_release()
            return
        # Only one room can wait on `rating` at a time, and `rating` is
        # answered for wherever the mud has you when it reads it - so with a
        # rating already out, or moves still queued at the mud, leave this
        # room for a later visit rather than file it under the wrong area
        # (or chart a player house). Following carries on regardless.
        if self._sql_pending is not None or outstanding:
            self._sql_chart_dbg(
                f"new room {obs.vnum} not charted yet - "
                + ("a rating is still out" if self._sql_pending is not None
                   else "moves still in flight") + "; next visit charts it")
            self.sql_set_status()
            return
        # new room: hold it until rating reveals area + house status; the
        # gate stays closed until sql_finish_room finishes (or times out).
        self._sql_pending = {"obs": obs, "from": frm, "via": via}
        self.sql_send_rating()

    def _sql_migrate_truncated(self, obs):
        """If this room was previously charted under a truncated id (before the
        6-digit high part was known), re-key that old row to the full id so
        revisiting heals the data. Guarded by a short-desc match so two
        genuinely different rooms sharing the low-5 form are never merged."""
        full = obs.vnum
        if self.mapdb.has_room(full):
            return
        twins = {full % 100000}                 # 6-digit low-5 (legacy heal)
        for twin in twins:
            if twin == full or twin <= 0:
                continue
            trow = self.mapdb.get_room(twin)
            if trow is not None and trow["short_desc"] == obs.short_desc:
                self.mapdb.migrate_vnum(twin, full)
                self.write_local(
                    f"[map] healed truncated room {twin} -> {full}", "#88aacc")
                return

    def _sql_chart(self, from_v, via, dst):
        """Link from_v --via--> dst for a CONFIRMED traversal. `via` must
        be a LISTED exit of from_v - we never fabricate an exit a room
        doesn't advertise (that bug created phantom edges like 34 nw->33).
        link_exit overwrites to_vnum, so this also HEALS a mis-charted edge
        and fills a special exit's destination (e.g. nw='climb over logs')
        while preserving its command columns.

        `via` may be the canonical direction, the literal command of an
        existing special exit (mapped back to that exit's direction), OR a
        direction the room never advertised - a hidden exit we just walked.
        The charting gate confirms one move from_v --via--> dst at a time,
        so recording even an unlisted exit can't fabricate a phantom; that
        is why this no longer bails when `via` isn't already listed (it was
        silently dropping edges into known rooms that lacked a stub)."""
        if from_v is None or not via or from_v == dst:
            return
        # Rooms reached only by dying (3s Ethereal Tomb): charting the
        # death as an exit makes routing walk you into the killer.
        if dst in (self.setting("death_rooms", []) or []):
            self._sql_chart_dbg(f"edge {from_v} -{via}-> {dst} DROPPED "
                                "(death room)")
            return
        if not self.mapdb.has_room(from_v):
            self._sql_chart_dbg(
                f"edge {from_v} -{via}-> {dst} DROPPED (from-room uncharted)")
            return
        direction = via
        if direction not in self.mapdb.exit_dirs(from_v):
            for e in self.mapdb.iter_exits(from_v):
                if (e["command"] or "").lower() == via:
                    direction = e["direction"]
                    break
        self.mapdb.link_exit(from_v, direction, dst)
        self._sql_chart_dbg(f"linked {from_v} -{direction}-> {dst}")

    def _sql_stale_move_check(self, now):
        """Tick: a listed exit sent more than the no-room window ago with no
        room packet since most likely put us in a room with no number (the
        3s Megatech elevator) - forget the position until the next packet,
        as the gate's timeout did for typed moves. Never for Explore/Agent:
        their probes into closed doors must not stall them."""
        q = self.__dict__.get("_sql_sent")
        if not q or not self._sql_charting or self._sql_cur_vnum is None \
                or self._explore_on or self._agent_on:
            return
        win = max(500, int(self.setting("chart_nobad_ms",
                                        self._SQL_CHART_NOBAD_MS))) / 1000.0
        exits = None
        for c, t in q:
            if now - t <= win:
                return
            if exits is None:
                exits = self._sql_from_exits(self._sql_cur_vnum)
            if c in exits:
                self._sql_chart_dbg(f"'{c}' from {self._sql_cur_vnum} sent "
                                    "no room - position unknown until the "
                                    "next packet")
                self._sql_cur_vnum = None
                q.clear()
                return

    def _sql_note_sent(self, cmd):
        """Remember a command sent while charting, for _sql_attribute."""
        c = cmd.strip().lower()
        if not c:
            return
        q = self.__dict__.setdefault("_sql_sent", deque())
        q.append((SHORT_DIRS.get(c, c), time.time()))
        while len(q) > 40:
            q.popleft()

    def _sql_from_exits(self, frm):
        """Exit name (direction or special command) -> destination vnum or
        None, for the room a move left: the map's exits, overridden by that
        room's own Room.Info where we have it (the mud's word wins)."""
        out = {}
        if self.mapdb is not None and self.mapdb.has_room(frm):
            for e in self.mapdb.iter_exits(frm):
                out[e["direction"].lower()] = e["to_vnum"]
                if e["command"]:
                    out[e["command"].lower()] = e["to_vnum"]
        prev = getattr(self, "_gmcp_prev_room", None)
        if prev and prev[0] == frm:
            for d, v in prev[1].items():
                d = str(d).lower()
                if isinstance(v, int) and v > 0:
                    out[d] = v
                else:
                    out.setdefault(d, None)
        return out

    def _sql_attribute(self, frm, dst):
        """Which sent command moved us frm -> dst, or None. Consumes it and
        everything sent before it (processed already, so not moves).
          1. an exit of frm the mud/map says leads to dst,
          2. else the OLDEST listed exit of frm not known to lead elsewhere
             (a fast walk n;n;e is consumed one step per room packet),
          3. else a lone unlisted command - a hidden exit (climb tree),
          4. else nothing: following carries on, the step isn't charted.
        A listed exit left unanswered past the no-room window means a move
        landed somewhere with no room number (the Megatech elevator), so
        frm is no longer where we were: chart nothing."""
        q = self.__dict__.setdefault("_sql_sent", deque())
        if frm is None:
            q.clear()
            return None
        exits = self._sql_from_exits(frm)
        now = time.time()
        win = max(500, int(self.setting("chart_nobad_ms",
                                        self._SQL_CHART_NOBAD_MS))) / 1000.0
        stale = False
        while q and now - q[0][1] > win:
            stale = stale or q[0][0] in exits
            q.popleft()
        if stale:
            q.clear()
            self._sql_chart_dbg(f"a move from {frm} went unanswered - "
                                f"position unknown, {dst} not linked")
            return None
        cmds = [c for c, _t in q]
        pick = next((i for i, c in enumerate(cmds)
                     if exits.get(c) == dst), None)
        if pick is None:
            pick = next((i for i, c in enumerate(cmds)
                         if c in exits and not exits[c]), None)
        if pick is None and len(cmds) == 1 and cmds[0] not in exits:
            pick = 0
        if pick is None:
            q.clear()
            self._sql_chart_dbg(f"can't tell which of {cmds} moved {frm} "
                                f"-> {dst} - not linked")
            return None
        for _ in range(pick + 1):
            q.popleft()
        return cmds[pick]

    # ---- charting lockstep gate ----
    # No-BAD release window. A command that produced no room packet by now
    # didn't move us (chat, 'open door', a wall bump), so we stop waiting and
    # send the next one. This MUST exceed worst-case room-packet latency:
    # live 3s traces show a move's BAD can land >1.2s after the command
    # (dragon rooms etc.), so a shorter window fires mid-move and the late
    # packet can't chart the edge. 2.5s is the proven-safe value. The
    # _sql_late_move stash (see _sql_gate_timeout) is the backstop for the
    # rarer spike that still overruns this. Tunable via chart_nobad_ms.
    _SQL_CHART_NOBAD_MS = 2500

    def _sql_pump(self):
        """Send the next queued command if the gate is open. Records the
        room we send FROM and the command itself so the matching BAD can
        chart the edge, clears the packet buffers so only THIS arrival's
        BAD/DDD pair, and arms the no-BAD fallback timer."""
        if not self._sql_gate_open or not self._sql_chart_buf:
            return
        # Never release a queued charting move into active combat: hold the
        # buffer and retry once the fight ends, so the bot fights where it
        # stands instead of walking out mid-combat (autocombat + the kill
        # trigger resolve the fight; the next move waits). A single guarded
        # retry avoids stacking timers.
        if self.in_combat and not self.chart_ignore_combat:
            if self._sql_combat_hold_job is None:
                self._sql_combat_hold_job = self.root.after(
                    400, self._sql_pump_retry)
            return
        cmd, manual = self._sql_chart_buf.popleft()
        self._sql_gate_open = False
        self._sql_chart_from = self._sql_cur_vnum
        self._sql_chart_move = cmd.strip().lower()
        self._sql_chart_manual = manual
        self._sql_bad = self._sql_ddd = None
        # A fresh move supersedes any timed-out one: its late packet would
        # now be ambiguous, so drop the stash rather than risk mischarting.
        self._sql_late_move = None
        self._sql_chart_dbg(f"pump '{self._sql_chart_move}' "
                            f"from {self._sql_chart_from}")
        self._raw_send(cmd, manual)
        nobad = max(500, int(self.setting("chart_nobad_ms",
                                          self._SQL_CHART_NOBAD_MS)))
        self._sql_gate_job = self.root.after(nobad, self._sql_gate_timeout)

    def _sql_pump_retry(self):
        """Combat-hold retry: combat paused the gate; try to pump again."""
        self._sql_combat_hold_job = None
        self._sql_pump()

    def _sql_gate_timeout(self):
        """The no-BAD window elapsed. The command MIGHT be a non-move (no
        room packet coming) or a real move whose BAD is merely late. We
        can't tell yet, so we release the gate to stay responsive but STASH
        the in-flight (from, move): if its BAD/DDD then arrive before the
        next command pumps, the arrival still charts the edge instead of
        dropping it (the bug that left exits NULL when a move's packet
        overran this window). A fresh pump clears the stash."""
        self._sql_gate_job = None
        if self._sql_chart_from is not None and self._sql_chart_move:
            self._sql_late_move = (self._sql_chart_from, self._sql_chart_move)
            self._sql_chart_dbg(
                f"no-BAD timeout after '{self._sql_chart_move}' from "
                f"{self._sql_chart_from} - released; will still chart it if "
                "its packet arrives before the next move")
            # A typed move down a LISTED exit that sent no room packet most
            # likely put us in a room with no vnum (the 3s Megatech elevator).
            # Keeping the old vnum would chart the step OUT of it as an edge
            # from the room we left - that linked Megatech floor 100's 34405
            # to floor 150's 34406. Forget the position until the next room
            # packet re-pins it; a late packet still charts via the stash.
            # Typed only: Explore waits on a known position, and its probes
            # into closed doors must not stall it.
            frm, mv = self._sql_chart_from, self._sql_chart_move
            if getattr(self, "_sql_chart_manual", False) and (
                    mv in self.mapdb.exit_dirs(frm)
                    or any((e["command"] or "").lower() == mv
                           for e in self.mapdb.iter_exits(frm))):
                self._sql_cur_vnum = None
                self._sql_chart_dbg(f"'{mv}' from {frm} sent no room - "
                                    "position unknown until the next packet")
            self._sql_chart_from = self._sql_chart_move = None
            # Open the gate but DELAY the pump one beat: Explore now queues
            # whole plans in the buffer, so an instant pump would send the
            # next move (dropping the stash) the moment this timer fires -
            # a BAD landing just past the window would then chart under the
            # WRONG move. The grace mirrors the ~0.4s tick gap that used to
            # protect the stash by accident. Pump is a no-op if an arrival
            # (or a user command) already claimed the gate meanwhile.
            self._sql_gate_open = True
            self.root.after(400, self._sql_pump)
            return
        self._sql_chart_from = self._sql_chart_move = None
        self._sql_gate_release()

    def _sql_gate_cancel_timer(self):
        if self._sql_gate_job is not None:
            self.root.after_cancel(self._sql_gate_job)
            self._sql_gate_job = None

    def _sql_gate_release(self):
        """Reopen the gate and let the next queued command through."""
        self._sql_gate_cancel_timer()
        self._sql_gate_open = True
        self._sql_pump()

    def sql_set_chart_mode(self, on, announce=True):
        """Enter/leave charting (map-building) mode. Entering arms the
        lockstep gate; leaving drops any queued commands (like Esc) and
        returns to free-running following. The map pane recolours via the
        `mapping` flag so the mode is always visible. announce=False
        suppresses the verbose banner (used by the combat auto-pause, which
        prints its own concise note)."""
        if on and not self._sql_charting:
            self._sql_charting = True
            self._sql_gate_open = True
            if announce:
                self.write_local(
                    "[CHART ON - building the map from each room packet; "
                    "commands go out at once (Explore still steps one at a "
                    "time). Chart again to leave.]", "#ffaa44")
            self._sql_chart_current_room()
        elif not on and self._sql_charting:
            n = len(self._sql_chart_buf)
            self._sql_chart_buf.clear()
            self._sql_gate_cancel_timer()
            if self._sql_combat_hold_job is not None:
                self.root.after_cancel(self._sql_combat_hold_job)
                self._sql_combat_hold_job = None
            if self._sql_rating_job is not None:
                self.root.after_cancel(self._sql_rating_job)
                self._sql_rating_job = None
            self._sql_pending = None
            self._sql_late_move = None
            self._sql_gate_open = True
            self._sql_chart_from = self._sql_chart_move = None
            self._sql_charting = False
            if announce:
                self.write_local(
                    "[CHART OFF - following mode]"
                    + (f" ({n} queued command(s) dropped)" if n else ""),
                    "#44aaff")
        self.sql_set_status()

    def _sql_chart_dbg(self, msg):
        """#chartdebug trace - shows what the lockstep gate is doing so a
        wrong-room edge or a stall can be seen as it happens."""
        if self._sql_chart_debug:
            self.write_local(f"[chart] {msg}", "#8899bb")

    def _sql_chart_current_room(self):
        """Entering Chart mode: make sure the room we're STANDING in is on
        the map before the first move, so that move's outbound exit has a
        charted from-room to attach to. Without this the first exit out of
        an uncharted room is silently dropped (the has_room guard in
        _sql_chart) and only reappears later as a reverse edge - the 'take
        it, reverse it, repeat 2-3x' slog, and the source of edges that
        looked assigned to the wrong room.

        A `look` does NOT re-emit BAD for the current room on 3s (BAD only
        fires on a real room change), so we can't wait for a packet - we
        synthesise the observation from the live following-mode state
        (self.room / self.exits / current vnum, all kept fresh by the DDD/
        BAD follow handlers) and run it through the normal new-room rating
        flow. Already-charted rooms need nothing."""
        v = self._sql_cur_vnum
        if v is None or self.mapdb is None or self.mapdb.has_room(v):
            return
        obs = mapparse.RoomObservation(
            vnum=v, exits=list(self.exits or []),
            short_desc=self.room if self.room not in ("", "?") else "",
            warnings=[])
        self._sql_chart_dbg(f"charting start room {v} before first move")
        self._sql_gate_open = False         # hold moves until it's charted
        self._sql_pending = {"obs": obs, "from": None, "via": None}
        self.sql_send_rating()

    def sql_send_rating(self):
        """Auto-send `rating` for a newly entered room and arm the
        swallow window. Sent raw (not via send_line) so it never
        becomes a bogus _last_move.

        Also arms a HARD fallback timer: rating completion otherwise rides
        only on incoming MUD text (sql_rating_capture), so a `rating` reply
        that never parses - or after which no text happens to arrive - left
        the charting gate stuck shut until the player's NEXT move flushed
        it (the 'charting doesn't take until I move 2-3x' bug). The timer
        force-finishes the pending room (area unknown) so the gate always
        advances on its own."""
        wiz = self._wizmap()
        if wiz is not None and wiz.rate(self) is True:
            return                      # wizard area: area comes from path
        self._rating_sent_at = time.time()
        # The room this rating is FOR - a reply that lands after a move must
        # not backfill the room we have since walked into.
        self._sql_rating_vnum = self._sql_cur_vnum
        self._sql_rating_pending = True
        self._sql_rating_active = True
        self._sql_rate_overland = False
        if self._sql_rating_job is not None:
            self.root.after_cancel(self._sql_rating_job)
        self._sql_rating_job = self.root.after(
            int(RATING_TIMEOUT * 1000) + 500, self._sql_rating_timeout)
        if self.conn:
            self.conn.send("rating")
            self.last_sent = time.time()

    def _sql_rating_timeout(self):
        """Rating reply never parsed within the window: stop waiting and
        finish the pending room with area unknown, so the gate can't hang."""
        self._sql_rating_job = None
        if not (self._sql_rating_pending or self._sql_rating_active):
            return
        self._sql_rating_pending = False
        self._sql_rating_active = False
        self._sql_chart_dbg("rating timed out - finishing room area-unknown")
        self.sql_finish_room(area="", coder="")

    def sql_rating_capture(self, clean):
        """Swallow a client-initiated rating burst and finalize the
        pending room. Mirrors the TinMap rating_capture mechanics but
        persists into sqlite. Returns True if the line was swallowed."""
        if not (self._sql_rating_pending or self._sql_rating_active):
            return False
        if time.time() - self._rating_sent_at > RATING_TIMEOUT:
            if self._sql_rating_pending:
                self._sql_rating_pending = False
                self.sql_finish_room(area="", coder="")
            self._sql_rating_active = False
            return False
        m = AREA_LINE_RE.match(clean)
        if m:
            area, coder = mapdata.split_area(m.group(1))
            self._sql_rating_pending = False
            self.sql_finish_room(area, coder)
            return True
        if NO_RATING_RE.match(clean):
            # Resolve immediately instead of stalling. Deliberately does NOT
            # set _sql_rate_overland: this room is IN an area, we just cannot
            # learn its name, and Explore uses that flag to tell a genuine
            # overland border from a capture miss.
            if self._sql_rating_pending:
                self._sql_rating_pending = False
                v = self._sql_cur_vnum
                self.write_local(
                    "[map] room %s is in an area the mud has never rated - "
                    "it stays unnamed (not overland)" % v, "#cc9933")
                self.sql_finish_room(area="", coder="")
            return True
        if RATING_LINE_RE.match(clean):
            # Guild halls send NO AREA NAME and put the guild in the bracket
            # ('Caution is Advised [Elemental]', logs 2026-08-29; Witches,
            # Warders, ...). Only real overlands say [Mud], so
            # any other bracket names the area - handled like AREA NAME.
            tag = re.search(r"\[([^\]]+)\]\s*$", clean)
            tag = tag.group(1).strip() if tag else ""
            if tag and tag.lower() != "mud":
                self._sql_rating_pending = False
                self.sql_finish_room(tag, "")
                return True
            # AREA RATING with no AREA NAME first = overland, area unknown. The
            # overland marker is 'AREA RATING -> Caution is Advised [Mud]' - note
            # it so Explore can tell a real overland border from a capture miss.
            low = clean.lower()
            if "caution is advised" in low or low.rstrip().endswith("[mud]"):
                self._sql_rate_overland = True
            if self._sql_rating_pending:
                self._sql_rating_pending = False
                self.sql_finish_room(area="", coder="")
            return True
        for _p, rx in self.rating_swallow:
            if rx.search(clean):
                # The class-range line is swallowed from the display, but it
                # carries the area's top monster class - grab it for the Agent
                # safety gate before it's eaten (every room-entry rating
                # refreshes it, so the current area's ceiling is always known).
                top = changeling.parse_rating_top(clean)
                if top is not None:
                    self.area_class_top = top
                return True
        return False

    def sql_finish_room(self, area, coder):
        """Persist the pending new room now that area + house status are
        known. [House] -> not charted (submap is out of scope). Plain
        '#map rate' refresh (no pending room) just updates the area."""
        if self._sql_rating_job is not None:   # rating resolved: drop the
            self.root.after_cancel(self._sql_rating_job)  # hard fallback
            self._sql_rating_job = None
        pend = self._sql_pending
        self._sql_pending = None
        is_house = coder.strip().lower() == "house"

        if pend is None:
            v = self.__dict__.get("_sql_rating_vnum") or self._sql_cur_vnum
            if v is not None and area and self.mapdb.has_room(v):
                self.mapdb.set_room_area(
                    v, self.mapdb.get_or_create_area(area, coder))
                self.write_local(f"[map] backfilled area for {v}: {area}",
                                 "#66cc66")
                self.sql_set_status()
            elif v is not None and not area and self.mapdb.has_room(v) \
                    and self.mapdb.get_room(v)["area_id"] is None:
                ov = self._sql_overland_area_for(v)
                if ov is not None:
                    self.mapdb.set_room_area(v, ov)
                    self.write_local(f"[map] {v} joined overland "
                                     f"'{self._area_name(ov)}'", "#66cc66")
                    self.sql_set_status()
            # a re-rate held the charting gate shut (no-BAD timer cancelled on
            # arrival) - reopen it whether or not a name came back, else the
            # walk stalls. Guarded so a manual non-gated #map rate is untouched.
            if self._sql_charting and not self._sql_gate_open:
                self._sql_gate_release()
            return

        obs, prev, via = pend["obs"], pend["from"], pend["via"]
        if is_house:
            self._sql_in_house = True
            self.write_local(
                f"[map] room {obs.vnum} is a player house - left off the "
                "main map (house submap is out of scope)", "#cc9933")
            self.sql_set_status(extra="(in house)")
            self._sql_gate_release()        # room resolved: send next
            return

        self._sql_in_house = False
        area_id = self.mapdb.get_or_create_area(area, coder) if area \
            else self._sql_overland_area_for(obs.vnum, prev, via)
        if area_id is not None and not area:
            area = self._area_name(area_id)
        self.mapdb.upsert_room(obs.vnum, short_desc=obs.short_desc,
                               area_id=area_id)
        for d in obs.exits:                  # stub the room's own exits
            self.mapdb.ensure_exit(obs.vnum, d)
        # inbound edge, and the reverse edge when the room advertises it
        self._sql_chart(prev, via, obs.vnum)
        rev = REVERSE_DIR.get(via)
        if rev and rev in [e.lower() for e in obs.exits] \
                and prev is not None and self.mapdb.has_room(prev):
            self.mapdb.link_exit(obs.vnum, rev, prev)
        self.write_local(
            f"[mapped {obs.vnum}: {obs.short_desc}"
            + (f" - {area}" if area else " - area unknown") + "]",
            "#66cc66")
        self.sql_set_status()
        self._sql_gate_release()            # new room charted: send next

    def _sql_overland_area_for(self, vnum, prev=None, via=None):
        """Named overland area for a room that rated with no AREA NAME, or
        None. A room already in an overland keeps it (an area-less re-chart
        must not wipe it back to NULL). Otherwise, only a room that rated as
        overland ('Caution is Advised') joins, and only an overland it is
        compass-linked to - the move just made (prev/via) or a charted exit.
        Hubs rate area-less too but hang off portal/enter, so stay out."""
        old = self.mapdb.get_room(vnum)
        if old is not None and self.mapdb.is_overland_area(old["area_id"]):
            return old["area_id"]
        if not self._sql_rate_overland:
            return None
        cands = [prev] if (prev is not None
                           and via in self.CARDINAL_DIRS) else []
        cands += sorted(self.mapdb.compass_neighbours(vnum))
        for n in cands:
            r = self.mapdb.get_room(n)
            if r is not None and self.mapdb.is_overland_area(r["area_id"]):
                return r["area_id"]
        return None

    def sql_mapoverland(self, arg):
        """`Mapoverland <name>`: standing on an area-less overland room, name
        its whole compass-connected area-less patch as overland `<name>` so
        Explore, Mapcheck and the map pane treat it like an area. In a named
        overland, `Mapoverland` re-floods it to pick up rooms charted since."""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None or not self.mapdb.has_room(v):
            self.write_local("Stand in a charted room first.", "#cc6666")
            return
        aid = self.mapdb.get_room(v)["area_id"]
        name = arg.strip()
        if aid is None and not name:
            self.write_local("Usage: Mapoverland <name> (e.g. Mapoverland "
                             "Science Overland)", "#cc9933")
            return
        res = self.mapdb.name_overland(v, name)
        if res is None:
            self.write_local(
                f"[map] can't: room {v} is in area '{self._area_name(aid)}'"
                if aid is not None else
                f"[map] can't: '{name}' is already a normal area", "#cc6666")
            return
        aid, n = res
        self.write_local(f"[map] overland '{self._area_name(aid)}': {n} "
                         "room(s) added", "#66cc66")
        self.sql_set_status()

    def sql_set_status(self, extra=""):
        """Render the neighborhood map pane for the sqlite backend
        (stage 8): a BFS grid of charted rooms around the current one
        (current area only, via MapDB.neighborhood), the current room
        marked '@', and a status line saying whether it is charted, still
        new/mapping, or in a house. Stub exits (known direction, unmapped
        destination) render as dashed spokes so what's unexplored is
        visible. The MAPPING banner doubles as the auto-charting-on
        indicator.
        While Chaossea is active it owns the pane instead (its rooms
        aren't real charted vnums) - this is called unconditionally on
        every DDD/BAD packet regardless of which bot is running, so
        without this guard it stomped _chaossea_render_map's draw on the
        very next packet, every time (confirmed live: the pane never
        showed the path at all)."""
        if self._chaossea_on or self._field is not None:
            return                      # its own map owns the pane
        if self._viking_biome_on:
            self.map.set_graph(None, status="guild biome - following",
                               mapping=False)
            return
        v = self._sql_cur_vnum
        if v is None or self.mapdb is None:
            self.map.set_graph(None, status="no room yet", mapping=False)
            return
        row = self.mapdb.get_room(v)
        area_name, coder = "", ""
        if row is not None and row["area_id"] is not None:
            a = self.mapdb.conn.execute(
                "SELECT name, author FROM areas WHERE area_id=?",
                (row["area_id"],)).fetchone()
            if a:
                area_name, coder = a["name"], (a["author"] or "")
        # Only the rooms the pane can actually show (~7x7 cells around '@').
        # radius=None scanned the WHOLE area every step - an iter_exits query
        # per room, hundreds of them in a big area like the Ruins of Niroth,
        # all to draw cells that clip off-pane. That O(area) rebuild on every
        # move was the bot's hidden ~1-2s/room stall (and it grew as the bot
        # entered larger areas). A bounded radius makes it O(visible).
        grid, collisions = self.mapdb.neighborhood(
            v, radius=self.setting("map_radius", 5))
        center_area = row["area_id"] if row is not None else None
        payload = {}
        for (x, y), vn in grid.items():
            here = vn == v
            if here and row is None:
                # current room not charted yet: no charted exits exist,
                # so show the live MIP exits as spokes and flag it 'new'.
                exits, stubs, links = list(self.exits or []), [], {}
            else:
                ex_rows = self.mapdb.iter_exits(vn)
                exits = [e["direction"] for e in ex_rows]
                # Where each charted exit actually LEADS. The pane used to
                # draw a solid connector whenever the neighbouring cell was
                # occupied, without checking the exit went to that room - so
                # 1191's dangling `sw` stub rendered as a real link into 272
                # Banana Tree Street, which merely happened to sit southwest
                # of it.
                links = {e["direction"]: e["to_vnum"] for e in ex_rows
                         if e["to_vnum"] is not None}
                vn_row = self.mapdb.get_room(vn)
                vn_area = vn_row["area_id"] if vn_row is not None else None
                # A foreign-area border room (placed only for connection
                # context when this pane is centered on the overland - see
                # MapDB.neighborhood) shows its link in, but not its OWN
                # open stubs: those are unexplored ground for ITS area, not
                # this pane's, and rendering them here is what was "bleeding"
                # a dungeon's stubs onto the overland map.
                stubs = ([] if not here and vn_area != center_area else
                         [e["direction"] for e in ex_rows
                          if e["to_vnum"] is None])
            payload[(x, y)] = {
                "rid": vn, "exits": exits, "stubs": stubs, "links": links,
                "here": here, "collide": (x, y) in collisions,
                "house": here and self._sql_in_house,
                "new": here and row is None,
            }
        if row is not None:
            state = "charted"
        elif self._sql_in_house:
            state = "in house"
        else:
            state = "new/mapping"
        mode = "charting" if self._sql_charting else "following"
        status = f"#{v} {state} - {mode}"
        if extra:
            status += f"  {extra}"
        self.map.set_graph(payload, area=area_name, coder=coder,
                           status=status, mapping=self._sql_charting)

    def sql_map_command(self, a):
        """`#map` subcommands for the sqlite backend. Charting is
        automatic; on/off just pause it. (Pathfinding / landmarks /
        render arrive in later stages.)"""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.",
                             "#cc6666")
            return
        if a in ("", "here"):
            v = self._sql_cur_vnum
            if v is None:
                self.write_local("No room yet - walk so MIP reports one.",
                                 "#cc6666")
                return
            row = self.mapdb.get_room(v)
            if row is None:
                self.write_local(f"Room {v}: not charted"
                                 + (" (in house)" if self._sql_in_house
                                    else "") + ".", "#cc9933")
                return
            area = ""
            if row["area_id"] is not None:
                ar = self.mapdb.conn.execute(
                    "SELECT name, author FROM areas WHERE area_id=?",
                    (row["area_id"],)).fetchone()
                if ar:
                    area = ar["name"] + (f" [{ar['author']}]"
                                         if ar["author"] else "")
            self.write_local(
                f"Room {v}: {row['short_desc']}  area: {area or '?'}")
            ex_rows = self.mapdb.iter_exits(v)
            if not ex_rows:
                self.write_local("  exits: (none charted)")
            for e in sorted(ex_rows, key=lambda r: r["direction"]):
                dest = e["to_vnum"]
                notes = []
                if e["command"]:
                    notes.append(f"cmd:{e['command']}")
                if e["setup_command"]:
                    notes.append(f"setup:{e['setup_command']}")
                if e["wait_seconds"]:
                    notes.append(f"wait:{e['wait_seconds']}s")
                note = ("  [" + ", ".join(notes) + "]") if notes else ""
                self.write_local(
                    f"  {e['direction']:<8} -> "
                    f"{('room ' + str(dest)) if dest is not None else '?'}"
                    f"{note}")
        elif a in ("on", "start"):
            self.sql_set_chart_mode(True)
        elif a in ("off", "stop"):
            self.sql_set_chart_mode(False)
        elif a == "rate":
            if self._sql_cur_vnum is None:
                self.write_local("No room yet.", "#cc6666")
                return
            self._sql_pending = None     # refresh area only, don't chart
            self.sql_send_rating()
            self.write_local("[re-rating current room]", "#ffaa44")
        else:
            self.write_local("Usage: #map here | on | off | rate")

    # ---- landmarks + go (stage 5) ----
    # Landmarks are mud-wide (one namespace per map), not per character/guild.
    def sql_landmark(self, arg):
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.",
                             "#cc6666")
            return
        bits = arg.split()
        if not bits or bits[0] == "list":
            rows = self.mapdb.landmarks_for()
            if not rows:
                self.write_local("No landmarks. "
                                 "#landmark add <tag>.", "#cc9933")
                return
            for r in sorted(rows, key=lambda r: r["tag"]):
                self.write_local(f"  {r['tag']:<16} room {r['vnum']}")
            self.write_local(f"{len(rows)} landmark(s). 'Go <tag>' to "
                             "travel.")
            return
        action = bits[0]
        if action not in ("add", "del"):
            self.write_local("Usage: #landmark add|del <tag> "
                             "| #landmark list", "#cc6666")
            return
        if len(bits) < 2:
            self.write_local(f"Usage: #landmark {action} <tag>", "#cc6666")
            return
        tag = bits[1].lower()
        if action == "add":
            v = self._sql_cur_vnum
            if v is None or not self.mapdb.has_room(v):
                self.write_local("Stand in a charted room first.",
                                 "#cc6666")
                return
            self.mapdb.add_landmark(tag, v)
            self.write_local(f"[landmark '{tag}' -> room {v}]", "#66cc66")
        else:
            self.mapdb.remove_landmark(tag)
            self.write_local(f"[landmark '{tag}' removed]", "#66cc66")

    def sql_go(self, tag):
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.",
                             "#cc6666")
            return
        tag = tag.strip().lower()
        if not tag:
            self.write_local("Usage: #go <landmark>", "#cc6666")
            return
        # Landmarks win, so a landmark that happens to be named with digits
        # keeps working; a bare vnum is the fallback. Handy for chasing a
        # room the map audits name by number ("Go 530") without having to
        # landmark it first.
        dst = self.mapdb.resolve_landmark(tag)
        if dst is None and tag.isdigit() and self.mapdb.has_room(int(tag)):
            dst = int(tag)
        if dst is None:
            if tag.isdigit():
                self.write_local(f"Room {tag} isn't on the map.", "#cc6666")
            else:
                self.write_local(f"No landmark '{tag}'. #landmark list to "
                                 "see them, or Go <vnum>.", "#cc6666")
            return
        cur = self._sql_cur_vnum
        if cur is None:
            self.write_local("Not located yet - walk so MIP reports a "
                             "room.", "#cc6666")
            return
        if dst == cur:
            self.write_local(f"You're already at '{tag}' (room {dst}).",
                             "#aa88cc")
            return
        edges = self.mapdb.find_path(cur, dst)
        if edges is None:
            self.write_local(f"No path found to '{tag}' (room {dst}).",
                             "#cc6666")
            return
        # speedrun letters are the inverse of the cascade speedwalk map,
        # so the generated string round-trips through expand_speedwalk.
        sw = self.cascade.get("speedwalk", {}) or {}
        rev = {v: k for k, v in sw.items()
               if isinstance(k, str) and len(k) == 1
               and isinstance(v, str)}
        body = mapsql.speedrun_string(edges, rev.get)
        sep = self.setting("command_separator", ";")
        label = tag
        if tag.isdigit():
            row = self.mapdb.get_room(dst)
            if row is not None and row["short_desc"]:
                label = f"{tag} ({row['short_desc']})"
        self.write_local(
            f"[Go {label}: {len(edges)} steps -> {sep}{body}]", "#aa88cc")
        steps, err = self.expand_speedwalk(body)
        if err:
            self.write_local(f"[speedwalk] {err}", "#cc6666")
            return
        for s in steps:
            self.send_line(s, manual=True)
        self._sql_blast_reset()         # Go follows charted edges; don't
        #                                 let its steps mis-chart arrivals

    def _sql_blast_reset(self):
        """Clear the last-move marker after a Go/speedwalk blast. Following
        mode tracks location from DDD (not from sent moves), so there is no
        per-keystroke charting state to unwind here any more; this stays a
        cheap no-op hook for the tin backend's _last_move."""
        self._last_move = None

    # ---- mapfix: special-exit editing (stage 7) ----
    _MAPFIX_FIELDS = {"cmd": "command", "command": "command",
                      "setup": "setup_command", "return": "return_command",
                      "wait": "wait_seconds"}

    @staticmethod
    def _fmt_special_exit(e):
        dest = e["to_vnum"]
        parts = [f"{e['direction']} -> "
                 + (f"room {dest}" if dest is not None else "?")]
        for col, label in (("command", "cmd"), ("setup_command", "setup"),
                           ("return_command", "return")):
            if e[col]:
                parts.append(f"{label}:{e[col]}")
        if e["wait_seconds"]:
            parts.append(f"wait:{e['wait_seconds']}s")
        return "  ".join(parts)

    def sql_mapfix(self, arg):
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.",
                             "#cc6666")
            return
        v = self._sql_cur_vnum
        bits = arg.split(None, 2)
        if not bits:                                   # list specials here
            if v is None:
                self.write_local("No room yet.", "#cc6666")
                return
            specials = [e for e in self.mapdb.iter_exits(v)
                        if e["command"] or e["setup_command"]
                        or e["return_command"] or e["wait_seconds"]]
            if not specials:
                self.write_local(
                    "No special exits here. Usage: #mapfix <dir> "
                    "cmd|setup|return|wait <value> | relink <vnum|clear> "
                    "| <dir> clear",
                    "#cc9933")
                return
            for e in specials:
                self.write_local("  " + self._fmt_special_exit(e))
            return
        if v is None or not self.mapdb.has_room(v):
            self.write_local("Stand in a charted room first.", "#cc6666")
            return
        direction = bits[0].lower()
        if len(bits) == 1:                             # show one exit
            e = self.mapdb.get_exit(v, direction)
            if e is None:
                self.write_local(f"No exit '{direction}' here "
                                 "(set one with #mapfix <dir> cmd ...).",
                                 "#cc9933")
            else:
                self.write_local("  " + self._fmt_special_exit(e))
            return
        sub = bits[1].lower()
        if sub == "clear":
            for col in ("command", "setup_command", "return_command"):
                self.mapdb.set_exit_field(v, direction, col, None)
            self.mapdb.set_exit_field(v, direction, "wait_seconds", 0)
            self.write_local(f"[mapfix {direction}: special fields "
                             "cleared]", "#66cc66")
            return
        if sub == "relink":
            # fix/clear a wrong destination (to_vnum). 'clear' NULLs it so
            # the edge re-charts on the next traversal; a vnum points it at
            # a charted room. Command/setup/return columns are untouched.
            target = bits[2].strip().lower() if len(bits) > 2 else ""
            if target in ("", "clear", "none", "null"):
                self.mapdb.link_exit(v, direction, None)
                self.write_local(
                    f"[mapfix {direction}: destination cleared - will "
                    "re-chart on next traversal]", "#66cc66")
                return
            try:
                tv = int(target)
            except ValueError:
                self.write_local("relink needs a room vnum or 'clear'.",
                                 "#cc6666")
                return
            if not self.mapdb.has_room(tv):
                self.write_local(f"Room {tv} isn't charted - can't link "
                                 "to it.", "#cc6666")
                return
            self.mapdb.link_exit(v, direction, tv)
            self.write_local("[mapfix] " + self._fmt_special_exit(
                self.mapdb.get_exit(v, direction)), "#66cc66")
            return
        field = self._MAPFIX_FIELDS.get(sub)
        if field is None:
            self.write_local("Usage: #mapfix <dir> "
                             "cmd|setup|return|wait <value> | relink "
                             "<vnum|clear> | clear | <dir>", "#cc6666")
            return
        value = bits[2] if len(bits) > 2 else ""
        if field == "wait_seconds":
            try:
                value = int(value)
            except ValueError:
                self.write_local("wait needs an integer (seconds).",
                                 "#cc6666")
                return
        else:
            value = value or None          # empty value clears that field
        self.mapdb.set_exit_field(v, direction, field, value)
        self.write_local("[mapfix] " + self._fmt_special_exit(
            self.mapdb.get_exit(v, direction)), "#66cc66")

    # ---- Toggle command -------------------------------------------------
    # Alternate spellings accepted for a toggle name.
    _TOGGLE_ALIASES = {"mapdetails": "mapdetail"}

    def _toggle_registry(self):
        """name -> (short description, current on/off, flip callable). The
        home for side-pane switches; future ones (dmg/rnd, xp deltas, ...)
        slot in here."""
        reg = {
            "charting": ("map building", self._sql_charting,
                         self.sql_chart_toggle),
            "mapdetail": ("room info in pane", self.show_mapdetail,
                          self._toggle_mapdetail),
            "flat": ("Hunt/Find skip up/down exits", self.hunt_flat,
                     self._toggle_hunt_flat),
            "ignorecombat": ("charting/Explore/Find walk on through fights",
                             self.chart_ignore_combat,
                             self._toggle_chart_ignore_combat),
            "gmcp": ("GMCP feed (reconnect to apply)", self.gmcp_on,
                     self._toggle_gmcp),
            "rest": ("rest until full after a kill", self.rest_on,
                     self._toggle_rest),
        }
        if self.guild.lower() == "necromancers":
            reg["necroguard"] = ("auto con/protection/veil",
                                 self.necro_guard, self._toggle_necroguard)
        if self.guild.lower() == "bladesingers":
            reg["blur"] = ("auto-blur before reset wastes charges",
                           self.blur_auto, self._toggle_blurauto)
        if self.guild.lower() == "elementals":
            reg["evokeage"] = ("one `evoke age` per fight",
                               self.evoke_age_auto, self._toggle_evoke_age)
        if self.mud == "3s":
            alerts = self.setting("craft_alerts") or {}
            for key, desc in craft.ALERTS + (
                    ("csound", "crafting: sound on alerts"),):
                reg[key] = (desc, alerts.get(key, key != "csound"),
                            (lambda k=key: self._toggle_craft_alert(k)))
        for name in sorted(set(self.trigger_toggle_of.values())):
            pats = [p for p, n in self.trigger_toggle_of.items()
                    if n == name]
            desc = "trigger: " + ", ".join(pats)
            reg[name] = (desc[:40],
                         self.trigger_toggles.get(name, True),
                         (lambda n=name: self._toggle_trigger(n)))
        # The corpse routine's gate (e.g. 'harvest') is a Toggle switch too,
        # registered here so it stays listable/flippable now that it's no
        # longer carried by a trigger's "toggle" key.
        ctog = (self.corpse_cfg or {}).get("toggle")
        if ctog and ctog not in reg:
            reg[ctog] = ("corpse loot routine",
                         self.trigger_toggles.get(ctog, True),
                         (lambda n=ctog: self._toggle_trigger(n)))
        return reg

    def cmd_toggle(self, arg):
        """`Toggle <name>` flips a switch; `Toggle` / `Toggles` (or no
        name) lists them all with their on/off state."""
        reg = self._toggle_registry()
        name = arg.strip().lower()
        name = self._TOGGLE_ALIASES.get(name, name)
        if not name:
            self.write_local("Toggles:")
            for key, (desc, state, _flip) in reg.items():
                self.write_local(
                    f"  {key:<11} {('on' if state else 'off'):<3}  {desc}")
            return
        if name not in reg:
            self.write_local(f"No toggle '{name}'. 'Toggle' lists them.",
                             "#cc9933")
            return
        reg[name][2]()

    def _toggle_mapdetail(self):
        self.show_mapdetail = not self.show_mapdetail
        self.set_setting("show_mapdetail", self.show_mapdetail)
        self.write_local(
            f"[mapdetail {'on' if self.show_mapdetail else 'off'}]",
            "#44aaff")
        self.update_info()

    def _toggle_hunt_flat(self):
        self.hunt_flat = not self.hunt_flat
        self.set_setting("hunt_flat", self.hunt_flat)
        self.write_local(
            f"[flat {'on' if self.hunt_flat else 'off'}] Hunt/Find "
            f"{'skip' if self.hunt_flat else 'allow'} up/down exits.",
            "#44aaff")

    def _toggle_chart_ignore_combat(self):
        self.chart_ignore_combat = not self.chart_ignore_combat
        self.set_setting("chart_ignore_combat", self.chart_ignore_combat)
        self.write_local(
            f"[ignorecombat {'on' if self.chart_ignore_combat else 'off'}] "
            f"Charting/Explore {'walk on through' if self.chart_ignore_combat else 'stop for'}"
            " fights.", "#44aaff")

    def _toggle_rest(self):
        self.rest_on = not self.rest_on
        self.set_setting("rest", self.rest_on)
        self.write_local(
            f"[rest {'on' if self.rest_on else 'off'}] Bots "
            f"{'wait for full vitals' if self.rest_on else 'go straight on'}"
            " after a kill.", "#44aaff")

    def _toggle_necroguard(self):
        self.necro_guard = not self.necro_guard
        self.set_setting("necro_guard", self.necro_guard)
        self.write_local(
            f"[necroguard {'on' if self.necro_guard else 'off'}"
            " - auto con/protection/veil]", "#44aaff")

    def _toggle_evoke_age(self):
        self.evoke_age_auto = not self.evoke_age_auto
        self.set_setting("evoke_age_auto", self.evoke_age_auto)
        self.write_local(
            f"[evokeage {'on' if self.evoke_age_auto else 'off'}"
            " - one `evoke age` per fight]", "#44aaff")

    def _toggle_blurauto(self):
        self.blur_auto = not self.blur_auto
        self.set_setting("blur_auto", self.blur_auto)
        self.write_local(
            f"[blur {'on' if self.blur_auto else 'off'}"
            " - auto-fire the kickoff blur before a reset wastes charges]",
            "#44aaff")

    def _toggle_gmcp(self):
        """Telnet options are negotiated once, at connect - so unlike every
        other Toggle this one cannot take effect on the running session. Say
        so, or it looks broken."""
        self.gmcp_on = not self.gmcp_on
        self.set_setting("gmcp", self.gmcp_on)
        self.write_local(
            f"[gmcp {'on' if self.gmcp_on else 'off'}"
            " - takes effect on the NEXT connect, not this one]", "#44aaff")
        if self.gmcp_on:
            self.write_local(
                "  MIP went silent last time GMCP was on. If the hpbars "
                "read 0, check the scrollback for '[MIP handshake sent'"
                " and try #mip before blaming GMCP.", "#cc9933")

    def _toggle_trigger(self, name):
        new = not self.trigger_toggles.get(name, True)
        self.trigger_toggles[name] = new
        self.set_setting("trigger_toggles", self.trigger_toggles)
        self.write_local(
            f"[{name} {'on' if new else 'off'}"
            f" - {'' if new else 'not '}firing its trigger(s)]", "#44aaff")

    # ---- chart mode + room editing commands (Chart/Maproom/...) ----
    def sql_chart_toggle(self):
        """`Chart` - toggle map-building mode (see sql_set_chart_mode)."""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.", "#cc6666")
            return
        # A manual toggle is an explicit override: cancel any pending
        # combat auto-resume so the user's choice sticks through the fight.
        self._sql_chart_combat_paused = False
        if self._sql_chart_resume_job is not None:
            self.root.after_cancel(self._sql_chart_resume_job)
            self._sql_chart_resume_job = None
        self.sql_set_chart_mode(not self._sql_charting)

    # in_combat is a property so EVERY setter (FFF round/enemy, damage tracker,
    # kill trigger, bot/run logic) funnels combat-edge detection through one
    # place - used to auto-pause manual charting during a fight.
    @property
    def in_combat(self):
        return self._in_combat

    @in_combat.setter
    def in_combat(self, value):
        value = bool(value)
        prev = getattr(self, "_in_combat", False)
        self._in_combat = value
        if value != prev:
            self._on_combat_change(value)

    def _on_combat_change(self, fighting):
        """Combat just started or ended. Manual charting no longer pauses
        for a fight: nothing waits behind the gate any more (free-running
        charting, 2026-12-19), so it charts straight through. Only a pause
        left over from before that (a #hotswap mid-fight) is resumed."""
        if fighting:
            self._panic_reverse_arm()
            self._combat_start_fired = False
            self._combat_if_fired = set()
            self._try_combat_start()
            # on_vitals cannot see a fight start: 3s sends Char.Vitals only
            # when hp/sp CHANGE (logs/gmcp_20261010_161707.log), so a fight
            # nobody hits you in (party, not tanking) sends none at all.
            self.call_hook("on_combat_start")
        if self.map_backend != "sqlite" or self.mapdb is None:
            return
        if self._bot_on or self._run_on or self._explore_on or self._agent_on:
            return
        if not fighting and self._sql_chart_combat_paused:
            if self._sql_chart_resume_job is not None:
                self.root.after_cancel(self._sql_chart_resume_job)
            self._sql_chart_resume_job = self.root.after(
                1500, self._sql_chart_resume)

    def _sql_chart_resume(self):
        """Debounced resume of charting paused for combat."""
        self._sql_chart_resume_job = None
        if self.in_combat or not self._sql_chart_combat_paused:
            return                          # re-engaged / overridden meanwhile
        self._sql_chart_combat_paused = False
        if not self._sql_charting:
            self.write_local("[chart resumed]", "#ffaa44")
            self.sql_set_chart_mode(True, announce=False)

    def sql_areadetail(self):
        """`Areadetail` - the current room's area: name, coder, rooms
        charted, every vscan'd mob filed under it with its class, its
        untested exits (stubs) by room, and its links to other areas."""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None:
            self.write_local("[areadetail] location unknown - move a room "
                             "first.", "#cc6666")
            return
        row = self.mapdb.get_room(v)
        if row is None or row["area_id"] is None:
            self.write_local(f"[areadetail] room {v} has no area yet - rate "
                             "it (move, or #map rate).", "#cc9933")
            return
        aid = row["area_id"]
        ar = self.mapdb.conn.execute(
            "SELECT name, author FROM areas WHERE area_id=?",
            (aid,)).fetchone()
        name = (ar["name"] if ar else None) or "?"
        coder = (ar["author"] if ar else None) or "?"
        mobs = self.mapdb.area_mobs(aid, name)
        self.write_local(f"Area: {name}   coder: {coder}", "#ccccff")
        self.write_local(f"  rooms charted: {self.mapdb.area_room_count(aid)}"
                         f"   mobs scanned: {len(mobs)}")
        width = max((len(m["name"]) for m in mobs), default=0)
        if mobs:
            self.write_local("  Mobs:")
        for m in mobs:
            cls = m["class"]
            cls = f"{cls:,}" if isinstance(cls, int) else (cls or "?")
            self.write_local(f"    {m['name']:<{width}}  {cls}")
        stubs = {}
        for r in self.mapdb.stubs_in_area(aid):
            stubs.setdefault(r["from_vnum"], []).append(r["direction"])
        if stubs:
            self.write_local(f"  (Go <vnum> runs straight to a room, no '#'"
                             f" - e.g. Go {min(stubs)})", "#8899bb")
        self.write_local(f"  Untested exits ({sum(map(len, stubs.values()))}):")
        for fv in sorted(stubs):
            room = self.mapdb.get_room(fv)
            desc = (room["short_desc"] if room else None) or "?"
            self.write_local(f"    #{fv} {desc}: "
                             + ", ".join(sorted(stubs[fv])))
        links = self.mapdb.area_links(aid)
        self.write_local(f"  Links to other areas ({len(links)}):")
        for e in links:
            self.write_local(
                f"    #{e['from_vnum']} {e['direction']} -> "
                f"{e['area_name'] or '(unrated)'} (#{e['to_vnum']})")

    def sql_maproom(self):
        """`Maproom` - details of the current room: area, coder, room id,
        charted exits, and the player's notes."""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None:
            self.write_local("No room yet - walk so a room packet "
                             "reports one.", "#cc6666")
            return
        row = self.mapdb.get_room(v)
        if row is None:
            self.write_local(
                f"Room {v}: not charted"
                + (" (in house)" if self._sql_in_house else "")
                + ". Use Chart to add it.", "#cc9933")
            return
        area, coder = "?", ""
        if row["area_id"] is not None:
            ar = self.mapdb.conn.execute(
                "SELECT name, author FROM areas WHERE area_id=?",
                (row["area_id"],)).fetchone()
            if ar:
                area = ar["name"] or "?"
                coder = ar["author"] or ""
        self.write_local(f"Room {v}: {row['short_desc']}", "#ccccff")
        self.write_local(f"  area: {area}"
                         + (f"   coder: {coder}" if coder else ""))
        ex_rows = self.mapdb.iter_exits(v)
        if not ex_rows:
            self.write_local("  exits: (none charted)")
        for e in sorted(ex_rows, key=lambda r: r["direction"]):
            dest = e["to_vnum"]
            notes = []
            if e["command"]:
                notes.append(f"cmd:{e['command']}")
            if e["setup_command"]:
                notes.append(f"setup:{e['setup_command']}")
            if e["return_command"]:
                notes.append(f"return:{e['return_command']}")
            if e["wait_seconds"]:
                notes.append(f"wait:{e['wait_seconds']}s")
            note = ("  [" + ", ".join(notes) + "]") if notes else ""
            self.write_local(
                f"  {e['direction']:<8} -> "
                f"{('room ' + str(dest)) if dest is not None else '?'}"
                f"{note}")
        if row["notes"]:
            self.write_local("  notes:", "#ccaa66")
            for ln in row["notes"].splitlines():
                self.write_local(f"    {ln}", "#ccaa66")

    def sql_maprerate(self):
        """`Maprerate` - force a fresh `rating` for the CURRENT room and write
        its area, in any mode. For backfilling a room whose area came up NULL
        (a charting-time capture miss). Watch for '[map] backfilled area...'."""
        if self.map_backend != "sqlite" or self.mapdb is None:
            self.write_local("[map] needs the sqlite backend.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None:
            self.write_local("No room yet.", "#cc6666")
            return
        if not self.mapdb.has_room(v):
            self.write_local(f"[map] room {v} isn't charted - Chart it first.",
                             "#cc9933")
            return
        cur = self.mapdb.get_room(v)
        had = cur["area_id"]
        self.write_local(
            f"[map] re-rating room {v} (area_id now: {had})...", "#88aacc")
        self.sql_send_rating()

    def sql_mapnote(self, arg):
        """`Mapnote <text>` appends a note line to the current room;
        `Mapnote` alone shows it, `Mapnote clear` wipes it."""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None or not self.mapdb.has_room(v):
            self.write_local("Stand in a charted room first.", "#cc6666")
            return
        text = arg.strip()
        cur = self.mapdb.get_room(v)["notes"] or ""
        if not text:
            self.write_local(f"Room {v} notes: {cur or '(none)'}")
            return
        if text.lower() == "clear":
            self.mapdb.set_room_note(v, None)
            self.write_local(f"[room {v}: notes cleared]", "#66cc66")
            return
        new = (cur + "\n" + text) if cur else text
        self.mapdb.set_room_note(v, new)
        self.write_local(f"[room {v}: note added]", "#66cc66")

    def sql_maplink(self, arg):
        """`Maplink <direction> [command...] <destvnum>` manually
        (re)points an exit. <direction> is the canonical token; the middle
        words, if any, are the literal command to send when it differs
        from the token; <destvnum> is the room it leads to (stubbed if not
        yet charted). The exit's setup/return/wait columns are preserved."""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None or not self.mapdb.has_room(v):
            self.write_local("Stand in a charted room first.", "#cc6666")
            return
        bits = arg.split()
        if len(bits) < 2:
            self.write_local("Usage: Maplink <direction> [command] "
                             "<destvnum>", "#cc6666")
            return
        direction = bits[0].lower()
        try:
            dest = int(bits[-1])
        except ValueError:
            self.write_local("Last argument must be the destination room "
                             "vnum.", "#cc6666")
            return
        command = " ".join(bits[1:-1]) or None
        if not self.mapdb.has_room(dest):
            self.mapdb.upsert_room(dest)        # stub so the link's FK holds
            self.write_local(f"[room {dest} stubbed - walk there to fill "
                             "in its details]", "#cc9933")
        self.mapdb.link_exit(v, direction, dest)
        if command and command.lower() != direction:
            self.mapdb.set_exit_field(v, direction, "command", command)
        else:
            self.mapdb.set_exit_field(v, direction, "command", None)
        self.write_local("[maplink] " + self._fmt_special_exit(
            self.mapdb.get_exit(v, direction)), "#66cc66")
        self.sql_set_status()

    def sql_mapunlink(self, arg):
        """`Mapunlink <direction>` or `Mapunlink <command>` removes an
        exit from the current room (a phantom or a wrong link)."""
        if self.mapdb is None:
            self.write_local("[map] sqlite backend not loaded.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None or not self.mapdb.has_room(v):
            self.write_local("Stand in a charted room first.", "#cc6666")
            return
        key = arg.strip()
        if not key:
            self.write_local("Usage: Mapunlink <direction> | <command>",
                             "#cc6666")
            return
        kl = key.lower()
        if kl in self.mapdb.exit_dirs(v):
            self.mapdb.delete_exit(v, kl)
            self.write_local(f"[unlinked {kl} from room {v}]", "#66cc66")
            self.sql_set_status()
            return
        for e in self.mapdb.iter_exits(v):
            if (e["command"] or "").lower() == kl:
                self.mapdb.delete_exit(v, e["direction"])
                self.write_local(
                    f"[unlinked {e['direction']} ({key}) from room {v}]",
                    "#66cc66")
                self.sql_set_status()
                return
        self.write_local(f"No exit '{key}' here.", "#cc9933")

    def _sql_move_plan(self, direction):
        """Resolve a single-word movement against the current room's
        charted exit. Returns (seq, to_vnum, wait):
          seq     - command sequence to send instead of the bare direction
                    when the exit carries a special setup/command (mapfix's
                    'numpad-7 for nw sends climb over logs'); None means
                    'send the typed direction unchanged'.
          to_vnum - the exit's charted destination (or None).
          wait    - the exit's wait_seconds (0 if none). On a MANUAL move
                    this paces the step (send setup, wait, then move); Go
                    avoids wait>0 exits entirely (find_path excludes them)."""
        if self.mapdb is None or self._sql_cur_vnum is None:
            return None, None, 0
        e = self.mapdb.get_exit(self._sql_cur_vnum, direction)
        if e is None:
            return None, None, 0
        setup, cmd = e["setup_command"], e["command"]
        seq = None
        if setup or (cmd and cmd != direction):
            seq = []
            if setup:
                seq.append(setup)
            seq.append(cmd if cmd else direction)
        return seq, e["to_vnum"], e["wait_seconds"]

    @property
    def LANDMARK_FILE(self):
        return os.path.join(paths.mud_dir(self.mud), "landmarks.json")

    def _tin_landmark_list(self):
        """`#landmark` / `#landmark list` on the tin backend.

        The sqlite side has listed landmarks all along (sql_landmark);
        here bare `#landmark` only ever printed usage, which reads as
        "wrong syntax" rather than "not a thing on this backend". The
        room number is the map room id - 3k has no vnum - matching what
        the info pane shows after the room name."""
        if not self.landmarks:
            self.write_local("No landmarks yet. #landmark add <name>.",
                             "#cc9933")
            return
        for nm in sorted(self.landmarks):
            d = self.landmarks[nm] or {}
            desc = (d.get("desc") or "").strip()
            self.write_local(f"  {nm:<14} room {str(d.get('rid')):<8}"
                             f"{desc}")
        self.write_local(f"{len(self.landmarks)} landmark(s). "
                         "'Go <name>' to travel.")

    def load_landmarks(self):
        data, _err = paths.load_json(self.LANDMARK_FILE, default={})
        self.landmarks = data

    def save_landmarks(self):
        paths.save_json(self.LANDMARK_FILE, self.landmarks)

    def _same_room_text(self, room_text, rid):
        """Does `room_text` describe the room the map calls `rid`?

        Compared with norm_key so exit ORDER doesn't matter: the MUD
        sends 'The Trunk (e,ne)' where the map stores 'The Trunk (ne,e)'.
        """
        room = self.tmap.rooms.get(rid) if self.tmap else None
        if room is None or not room_text:
            return False
        nm, ex, _v = mapdata.split_name(room_text)
        mnm, mex, _mv = mapdata.split_name(room.name or "")
        return mapdata.norm_key(nm, ex) == mapdata.norm_key(mnm, mex)

    # ---- Section Z pause (3k) --------------------------------------------
    # Kikipopo's Section Z is left with `pause game` from anywhere out of
    # combat and re-entered at the exact room with `unpause game`. Neither
    # is a charted exit, so tin_advance_position can't dead-reckon through
    # them, and every room on a level is named "Section 42", so
    # Locator.on_room can't recover the position from the text either. The
    # room is only knowable for free at the moment of the pause - so note
    # it then, and pin it back on the way in.
    SZ_PAUSE = "pause game"
    SZ_UNPAUSE = "unpause game"
    # How long the arm waits for the arrival packet. Deliberately the
    # SAME constant the move credits use: it is the same question - how
    # long a 3k room packet can take before we stop expecting it - and
    # two independent numbers for it would only ever drift.
    SZ_RESTORE_WINDOW_S = TIN_PENDING_MAX_S

    def _sz_hook(self, cmd):
        """Watch the outgoing command for the pause pair. Never swallows
        it - both still go to the MUD unchanged."""
        if self.map_backend == "sqlite":
            return          # 3s locates from vnums, and has no Section Z
        c = " ".join((cmd or "").lower().split())
        if c == self.SZ_PAUSE:
            self._sz_note_pause()
        elif c == self.SZ_UNPAUSE:
            self._sz_arm_restore()

    def _sz_note_pause(self):
        """Remember where we are, before the pause takes us out of it."""
        if not self.locator or not self.locator.located:
            self.write_local("[sectionz] not located on the map - nothing "
                             "noted. Mapfind/Mapgo before you pause.",
                             "#cc9933")
            return
        rid = self.locator.room_id
        # The `character` layer, not `role`: a Gswap while paused must not
        # lose the note. It is shared across muds by name, hence the mud
        # stamp - a 3k note must never be offered on 3s.
        err = self.cascade.save_entry(
            "character", "sectionz_pause", None,
            {"room": rid, "mud": self.mud, "at": time.time()})
        if err:
            self.write_local(f"[sectionz] couldn't note the room: {err}",
                             "#cc6666")
            return
        self.write_local(f"[sectionz] noted room {rid}: {self._sz_name(rid)}"
                         " - 'unpause game' will put you back.", "#66cc66")

    def _sz_name(self, rid):
        room = self.tmap.rooms.get(rid) if self.tmap else None
        return mapdata.split_name(room.name or "")[0] if room else "?"

    def _sz_note(self):
        """The stored note, if there is one and it is this mud's."""
        note = self.cascade.get("sectionz_pause")
        if not isinstance(note, dict) or note.get("mud") != self.mud:
            return None
        return note if isinstance(note.get("room"), int) else None

    def _sz_arm_restore(self):
        """`unpause game` sent: expect an arrival packet imminently."""
        note = self._sz_note()
        if note is None:
            return
        self._sz_restore = note["room"]
        self._sz_restore_at = time.time()
        self._sz_noted_at = note.get("at")

    def _sz_ago(self, then):
        if not isinstance(then, (int, float)):
            return "some time"
        secs = max(0, int(time.time() - then))
        h, m = secs // 3600, (secs % 3600) // 60
        return f"{h}h {m}m" if h else f"{m}m"

    def _sz_try_restore(self):
        """First thing in map_locate. True = this packet is the unpause
        arrival, the position is set, and nothing else should touch it.

        Guarded twice, because an unpause can be REFUSED mud-side - the
        dungeon was cleared, its timer lapsed, or `reset dungeon` made a
        different instance - and a refusal produces no arrival packet at
        all. So the text must still match the noted room, AND it must
        arrive promptly; otherwise a stale arm would fire on whatever
        unrelated room turned up minutes later.

        The text check is a sanity gate, not proof: it catches "you came
        back at the entrance instead", but Section Z's repeated names mean
        it cannot tell your Section 42 from the one a level down."""
        rid = self._sz_restore
        if rid is None:
            return False
        self._sz_restore = None
        if time.time() - self._sz_restore_at > self.SZ_RESTORE_WINDOW_S:
            # Say so: silence here looks exactly like "no note was ever
            # saved", and this is the branch a refused unpause produces.
            self.write_local(
                f"[sectionz] noted room {rid} ({self._sz_name(rid)}, "
                f"{self._sz_ago(self._sz_noted_at)} ago) but no arrival "
                "came - was the unpause refused? Map left alone.", "#cc9933")
            return False
        if not self._same_room_text(self.room, rid):
            self.write_local(
                f"[sectionz] noted room {rid} ({self._sz_name(rid)}, "
                f"{self._sz_ago(self._sz_noted_at)} ago) but arrived "
                "somewhere else - leaving the map alone. Mapfind/Mapgo if "
                "you need to fix it.", "#cc9933")
            return False
        self.locator.force(rid)
        # `unpause game` is still stamped on _last_move. Left there, the
        # next real move hands it to on_room, tmap.follow fails on it, and
        # we drop into name matching in a maze of identical names - lost
        # on step one.
        self._last_move = None
        self._tin_moves_pending = 0
        self.write_local(f"[sectionz] back in room {rid}: "
                         f"{self._sz_name(rid)} (noted "
                         f"{self._sz_ago(self._sz_noted_at)} ago).",
                         "#66cc66")
        self.render_tin_map(rid)
        return True

    def map_locate(self, vnum=None):
        if not self.locator or not self.room:
            return
        # Before the pending-move block below: that returns early, and
        # would eat the arrival packet the restore is waiting for. Tested
        # on the state, not by calling in - this runs on every room
        # packet, and an armed restore is the rare case.
        # getattr, not a bare read: #hotswap swaps the class without
        # re-running __init__, so a session started before this feature
        # existed has no _sz_restore - same reason as the pending-move
        # read below.
        if isinstance(getattr(self, "_sz_restore", None), int) \
                and self._sz_try_restore():
            return
        pending = getattr(self, "_tin_moves_pending", 0)
        if pending and time.time() - getattr(self, "_tin_moves_at", 0.0)                 > TIN_PENDING_MAX_S:
            # The wire went quiet with credits outstanding: those moves are
            # never getting a packet. Drop them rather than let them eat
            # the next real relocation.
            pending = self._tin_moves_pending = 0
        if pending:
            # tin_advance_position already walked this move on the map;
            # the arrival packet confirms it and tells us nothing more.
            # Re-deriving here would either double-apply the command or
            # re-identify us from ambiguous room text - the two things
            # this design exists to avoid.
            self._tin_moves_pending = pending - 1
            if self.locator.located:
                self._mapdbg(f"packet {self.room!r}: spent a move credit "
                             f"({pending} -> {pending - 1}), marker stays "
                             f"{self.locator.room_id}")
                self.render_tin_map(self.locator.room_id)
                return
        was_located = self.locator.located
        prev_rid = self.locator.room_id
        rid = self.locator.on_room(self.room, self.exits,
                                   last_cmd=self._last_move,
                                   vnum=vnum)
        self._mapdbg(f"packet {self.room!r}: no credit, on_room("
                     f"last_move={self._last_move!r}) from {prev_rid} -> "
                     f"{rid}" + ("" if rid is not None
                                 else f" (ambiguous: "
                                      f"{len(self.locator.cands)} cands)"))
        if rid is None and prev_rid is not None \
                and self._same_room_text(self.room, prev_rid):
            # The packet is re-describing the room we already know we are
            # in - a `look`, or one of 3k's spontaneous room lines. It
            # tells us nothing new, so it must not throw the position
            # away just because the text is ambiguous (41 of the 91
            # Treehouse rooms are). Live 2026-09-06: any packet after a
            # non-move dropped the pane to the compass view mid-area.
            self.locator.force(prev_rid)
            rid = prev_rid
        if rid is None:
            self.maybe_map_new_room(prev_rid, was_located)
            rid = self.locator.room_id
        if rid is not None:
            if self.mapping and rid not in self._session_new_rooms \
                    and rid < mapdata.PATCH_RID_BASE:
                self.exit_mapping("tracking returned to known "
                                  "territory")
            self.handle_record(prev_rid, rid)
            self.render_tin_map(rid)
        else:
            n = len(self.locator.cands)
            self.map.set_graph(
                None,
                status=(f"locating... ({n} candidates)" if n
                        else "unmapped - Mapfind/Mapgo to fix"),
                mapping=self.mapping)

    # How many BAB packets may wait for their plain lines. Bursts of
    # three are normal (one emote emits two packets plus any reply);
    # anything near this means plain lines have stopped arriving.
    BAB_QUEUE_MAX = 12

    def _mapdbg(self, msg):
        """One line of `#mapdebug` narration. Off by default; this sits in
        the send path, so the flag is checked before anything is built."""
        if getattr(self, "_map_debug", False):
            self.write_local("[map] " + msg, "#7788aa")

    def tin_advance_position(self, cmd):
        """Move the map marker the moment a charted exit is SENT.

        3k's MIP room packets can't be relied on to arrive promptly, so
        waiting for one before updating position leaves the pane lagging
        behind (or lost, when the room text is ambiguous). The map already
        knows where this exit goes, so go there now - the same thing
        tintin's mapper does. A room packet, if one does arrive, still
        runs through Locator.on_room afterwards.

        Three outcomes, in order:
          - a charted exit          -> move to where the map says it goes
          - a move the map lacks    -> we have LEFT the map; say so, and
                                       wait for Mapfind/Mapgo rather than
                                       leaving the marker in the room we
                                       just walked out of
          - anything else           -> not movement at all; ignore it
        """
        if self.map_backend == "sqlite":
            return                  # 3s has vnums on the wire; not needed
        if not self.tmap or not self.locator or not self.locator.located:
            self._mapdbg(f"send {cmd!r}: not located - marker cannot move")
            return
        here = self.locator.room_id
        # A from-anywhere teleport ('ho'/'home' to a player house, a recall)
        # cannot be an EDGE: the map can only express a move out of one
        # specific room, and these work from every room on the mud. Charted
        # as edges they are actively wrong - the shared 3kdb map had 'home'
        # pointing six rooms at ANOTHER player's house (see
        # muds/3k/map-extra.json). Declared as command -> destination rid
        # instead, so the destination is right wherever it is sent from.
        dest = (self.setting("teleport_rooms", None) or {}).get(
            (cmd or "").strip().lower())
        if dest is not None and int(dest) in self.tmap.rooms:
            if int(dest) == here:
                return
            self._tin_prev_room = here
            self.locator.force(int(dest))
            self._tin_moves_pending = getattr(
                self, "_tin_moves_pending", 0) + 1
            self._tin_moves_at = time.time()
            room = self.tmap.rooms.get(int(dest))
            if room is not None:
                self.map.update_room(room=room.name)
            self.render_tin_map(int(dest))
            return
        tgt = self.tmap.follow(here, (cmd or "").strip())
        if tgt is not None:
            if tgt == here:
                self._mapdbg(f"send {cmd!r}: exit of {here} leads back to "
                             f"{here} - marker held")
                return
            self._mapdbg(f"send {cmd!r}: {here} -> {tgt} (charted exit), "
                         f"credits {self._tin_moves_pending} -> "
                         f"{self._tin_moves_pending + 1}")
            self._tin_prev_room = here
            self.locator.force(tgt)
            # This move is SPENT. mip_room calls map_locate while
            # _last_move is still set (it clears it afterwards), and
            # map_locate dead-reckons too - so without this the arrival
            # packet applied the same command a second time and left us a
            # room ahead. Live 2026-09-06: `ne` twice in Terra's Terrific
            # Treehouse put the marker two rooms on, and the move after
            # that wasn't an exit of the wrong room, so the pane went
            # unmapped.
            self._tin_moves_pending = getattr(
                self, "_tin_moves_pending", 0) + 1
            self._tin_moves_at = time.time()
            room = self.tmap.rooms.get(tgt)
            if room is not None:
                self.map.update_room(room=room.name)
            self.render_tin_map(tgt)
            return
        if not self._is_move_command(cmd, here):
            # `eq`, `look`, `kill`, the corpse routine, chat: we haven't
            # moved, so hold the marker - but LEAVE THE CREDITS ALONE.
            #
            # This used to zero them, on the reasoning that a packet such
            # a command provokes describes the room we are already in and
            # must not be charged against a move credit. But spending a
            # credit MEANS "hold position", which is exactly right for
            # that packet - while zeroing throws away the credit for a
            # move whose packet has not landed yet. 3k sends fewer room
            # packets than a bot sends moves, so there is usually one
            # outstanding, and the orphaned packet then falls through to
            # on_room, which cannot dead-reckon (last_move is now `kill
            # ripper`) and must re-derive from room text - ambiguous in
            # Section Z, so the marker jumps or drops. Live capture
            # logs/3kDinMapdebug.log: two moves, one packet, `kill
            # ripper`, and the marker was adrift; earlier in the same
            # capture the same path walked it backwards 25234 -> 25233.
            #
            # Credits still expire on their own: TIN_PENDING_MAX_S drops
            # them when the wire goes quiet, which is what a fight does.
            self._mapdbg(f"send {cmd!r}: not a move out of {here} - "
                         f"marker held, {self._tin_moves_pending} credit(s) "
                         f"kept")
            return
        # A real move down an exit the map doesn't have. Anything we
        # displayed from here on would be a guess, so show nothing.
        self._mapdbg(f"send {cmd!r}: a move, but {here} has no such exit "
                     f"on the map - left the map, marker dropped")
        self.locator.force(None)    # force(None) == lost: room_id None
        self.map.set_graph(None, status="unmapped - Mapfind/Mapgo to fix",
                           mapping=self.mapping)

    def tin_undo_last_move(self):
        """Put the marker back after a move the MUD refused.

        Position advances when a direction is SENT (3k's room packets are
        too slow and too sparse to wait for), so a refusal - a walling mob,
        a closed door - leaves the marker a room ahead of the player. Live
        2026-09-06: a [walling] mob in Kayos refused seven moves in a row,
        and the map silently walked seven rooms without us."""
        prev = getattr(self, "_tin_prev_room", None)
        if prev is None or not self.locator:
            return
        if self.locator.room_id == prev:
            return
        self.locator.force(prev)
        self._tin_prev_room = None
        # The move was credited when it was SENT, and a refusal yields no
        # arrival packet - so without this every refusal leaves the count
        # one high forever. Live: a Kayos [walling] mob refused seven in a
        # row, which would have swallowed the next seven relocations.
        self._tin_moves_pending = max(
            0, getattr(self, "_tin_moves_pending", 0) - 1)
        self.render_tin_map(prev)

    def render_tin_map(self, rid):
        """Draw the tt++ map pane centred on room `rid`."""
        room = self.tmap.rooms.get(rid)
        if room is None:
            return
        grid, collisions = self.tmap.neighborhood(rid, 3)
        payload = {}
        for (x, y), gid in grid.items():
            r = self.tmap.rooms.get(gid)
            if r is None:
                continue
            _nm, exits, _v = mapdata.split_name(r.name)
            # draw_graph needs BOTH of these or it draws no connector at
            # all: a solid line requires links[d] to name the room
            # actually drawn in the neighbouring cell, and a dashed spoke
            # requires the exit to be a stub. Room.exits is
            # {command: target_rid}, 0 meaning tintin charted no
            # destination. Omitting them (until 2026-09-06) left 3k's
            # pane drawing floating boxes with nothing joining them.
            links = {d: t for d, t in r.exits.items() if t}
            stubs = [d for d in exits if not r.exits.get(d)]
            payload[(x, y)] = {"rid": gid, "exits": exits,
                               "stubs": stubs, "links": links,
                               "here": gid == rid,
                               "collide": (x, y) in collisions,
                               "house": r.house}
        self.map.set_graph(payload, area=room.area, coder=room.coder,
                           status=f"#{rid}", mapping=self.mapping)

    # -------------------------------------------- mapping mode (6.3)
    def enter_mapping(self, auto=False):
        if self.mapping:
            return
        self.mapping = True
        self.mapping_auto = auto
        n = 0
        if self.locator and self.locator.located and self.tmap:
            cur = self.tmap.rooms.get(self.locator.room_id)
            if cur and cur.area:
                n = sum(1 for r in self.tmap.rooms.values()
                        if r.area == cur.area)
        self.write_local(
            f"[mapping mode{' (auto)' if auto else ''}: new rooms "
            f"will be rated and added automatically; {n} rooms in "
            "current area]", "#ffaa44")

    def exit_mapping(self, why=""):
        if not self.mapping:
            return
        self.mapping = False
        self.write_local(
            f"[mapping mode off{': ' + why if why else ''}]",
            "#ffaa44")

    def _is_move_command(self, cmd, prev_rid):
        """Did `cmd` plausibly move us out of room prev_rid?

        _raw_send stamps _last_move on EVERY command sent, so without
        this the auto-mapper reads `eq` or `i` as movement and mints a
        patch room duplicating the one we're standing in (live: a 3-room
        3k house had grown to 13 patch rooms, edges labelled `eq`, `i`,
        `ho`, `unkeep shield`).

        A command counts as a move if the room we left offers it - either
        as a charted exit or in the exit list the MUD reported in its
        name - or if it's declared in `movement_commands`. That setting
        is for mud-side aliases no room can advertise: 3k grants `home`
        from every room its owner has linked a house teleport to, and
        never lists it among the room's exits."""
        cmd = (cmd or "").strip().lower()
        if not cmd:
            return False
        declared = {str(c).strip().lower()
                    for c in (self.setting("movement_commands", []) or [])}
        # Match the bare verb too: 3k's `home` takes an optional house
        # number ('home 481' goes to a clan house rather than your own),
        # and both are moves. Only the declared list gets this - doing it
        # for room exits would let 'look north' pass as a move.
        if cmd in declared or cmd.split()[0] in declared:
            return True
        room = self.tmap.rooms.get(prev_rid) if self.tmap else None
        if room is None:
            return False
        if cmd in {str(e).strip().lower() for e in room.exits}:
            return True
        _nm, exits, _v = mapdata.split_name(room.name)
        return cmd in {e.strip().lower() for e in exits}

    def maybe_map_new_room(self, prev_rid, was_located):
        """Locator lost us. Auto-enter mapping ONLY on a confident fix
        for the previous room (spec 6.3 safeguard: a lost locator in
        mapped territory must not trigger spurious mapping); in
        mapping mode, create the room from observed MIP data."""
        if not self.tmap:
            return
        # Before anything else, including auto-entering mapping mode - a
        # non-move must not flip the client into mapping either.
        if not self._is_move_command(self._last_move, prev_rid):
            return
        if not self.mapping:
            if was_located and prev_rid is not None and \
                    self._last_move and \
                    self.setting("auto_mapping", True):
                self.enter_mapping(auto=True)
            else:
                return
        if not self.mapping or not self._last_move or prev_rid is None:
            return
        name, exits, _v = mapdata.split_name(self.room)
        if not name:
            return
        use_exits = self.exits or exits
        full = f"{name} ({','.join(use_exits)})" if use_exits else name
        rid = self.tmap.alloc_rid()
        room_patch = {"op": "add_room", "room": rid, "name": full}
        edge_in = {"op": "add_edge", "room": prev_rid,
                   "exit": self._last_move, "to": rid}
        self.tmap.apply_patch(room_patch, "live")
        self.tmap.apply_patch(edge_in, "live")
        patches = [room_patch, edge_in]
        lm = self._last_move.lower()
        if lm in REVERSE_DIR and REVERSE_DIR[lm] in \
                [e.lower() for e in use_exits]:
            edge_back = {"op": "add_edge", "room": rid,
                         "exit": REVERSE_DIR[lm], "to": prev_rid}
            self.tmap.apply_patch(edge_back, "live")
            patches.append(edge_back)
        self._session_new_rooms.add(rid)
        self.locator.force(rid)
        self._pending_persist = (rid, patches)
        self.send_rating(rid)

    def send_rating(self, rid):
        """Mapping mode only: auto-send rating, swallow the response
        (spec 6.5)."""
        self._rating_pending_rid = rid
        self._rating_sent_at = time.time()
        self._rating_got_name = False
        if self.conn:
            self.conn.send("rating")
            self.last_sent = time.time()

    def rating_capture(self, clean):
        """True = line swallowed (client-initiated rating response).

        The window stays open for the WHOLE burst (the AREA RATING
        and Monster-class lines arrive AFTER the name line), and an
        AREA RATING line with no preceding AREA NAME means an
        overland room - finalize immediately as area-unknown rather
        than waiting out the timeout. Conservative: only known
        patterns are eaten; anything else flows through."""
        if self._rating_pending_rid is None and \
                not getattr(self, "_rating_got_name", False):
            return False
        if time.time() - self._rating_sent_at > RATING_TIMEOUT:
            if self._rating_pending_rid is not None:
                self._rating_pending_rid = None
                self.finish_pending_room(area="", coder="")
            self._rating_got_name = False
            return False
        m = AREA_LINE_RE.match(clean)
        if m:
            area, coder = mapdata.split_area(m.group(1))
            rid = self._rating_pending_rid
            self._rating_pending_rid = None
            self._rating_got_name = True
            room = self.tmap.rooms.get(rid) if (self.tmap and
                                                rid is not None) \
                else None
            if room:
                room.area, room.coder = area, coder
            self.finish_pending_room(area=area, coder=coder)
            return True
        if RATING_LINE_RE.match(clean):
            if self._rating_pending_rid is not None:
                # rating line arrived with NO name line first:
                # overland room, no area to record
                self._rating_pending_rid = None
                self._rating_got_name = True
                self.finish_pending_room(area="", coder="")
            return True
        for _p, rx in self.rating_swallow:
            if rx.search(clean):
                return True
        return False

    def finish_pending_room(self, area, coder):
        """Persist held patches now that area (and House status) is
        known. [House] -> character scope (spec 6.2.1); else -> mud
        map-extra sidecar."""
        pending = self._pending_persist
        if not pending:
            return
        rid, patches = pending
        self._pending_persist = None
        is_house = coder.lower() == "house"
        for p in patches:
            if p["op"] == "add_room":
                p["area"] = area
                p["coder"] = coder
                if is_house:
                    p["house"] = True
        room = self.tmap.rooms.get(rid) if self.tmap else None
        if room:
            room.house = is_house
        if is_house:
            err = None
            for p in patches:
                err = err or self.cascade.save_entry(
                    "character", "map_patches", None, p)
            scope_txt = "character (house)"
        else:
            err = mapdata.append_extra_patches(self.mud, patches)
            scope_txt = "mud"
        tag = room.name if room else str(rid)
        if err:
            self.write_local(f"[map] persist failed: {err}", "#cc6666")
        else:
            self.write_local(
                f"[mapped: {tag}"
                + (f" - {area}" if area else " - area unknown")
                + f" -> {scope_txt} scope]", "#66cc66")
        self.map_locate()

    # ------------------------------------------ record override (6.3)
    def arm_record(self, scope):
        if self.map_backend == "sqlite":
            self.write_local("[#record is tin-only; use #mapfix (or "
                             "Mapfix) for sqlite special exits.]",
                             "#cc9933")
            return
        if scope not in config.LAYER_SCOPES:
            self.write_local(
                "Scope must be character|guild|mud|global", "#cc6666")
            return
        if scope == "guild" and self.guild.lower() == "none":
            self.write_local("No guild on this profile - guild scope "
                             "unavailable.", "#cc6666")
            return
        if not (self.locator and self.locator.located):
            self.write_local("Not located - stand somewhere known "
                             "first.", "#cc6666")
            return
        self._record_scope = scope
        self.write_local(
            f"[record armed -> {self.cascade.label_for(scope)}: issue "
            "the command, arrive, and the observed edge is saved]",
            "#ffaa44")

    def handle_record(self, prev_rid, new_rid):
        if not self._record_scope or prev_rid is None or \
                not self._last_move or prev_rid == new_rid:
            return
        scope = self._record_scope
        self._record_scope = None
        prev_room = self.tmap.rooms.get(prev_rid)
        op = "redirect" if (prev_room and self._last_move in
                            prev_room.exits) else "add_edge"
        patch = {"op": op, "room": prev_rid,
                 "exit": self._last_move, "to": new_rid}
        self.tmap.apply_patch(patch, scope)
        err = self.cascade.save_entry(scope, "map_patches", None,
                                      patch)
        if err:
            self.write_local(f"[record] save failed: {err}",
                             "#cc6666")
        else:
            self.write_local(
                f"[recorded: room {prev_rid} '{self._last_move}' -> "
                f"room {new_rid} at {self.cascade.label_for(scope)}]",
                "#66cc66")

    # ------------------------------------------------ go / walking
    def resolve_targets(self, name):
        name = name.strip().lower()
        if name in self.landmarks:
            return [(self.landmarks[name]["rid"],
                     self.landmarks[name].get("desc", ""))]
        return [(rid, desc)
                for rid, _typ, desc in self.speedruns.get(name, [])]

    def resolve_landmark(self, name):
        t = self.resolve_targets(name)
        return t[0] if t else (None, None)

    def start_go(self, name):
        if self.map_backend == "sqlite":
            self.sql_go(name)
            return
        if not self.tmap:
            self.write_local("Map not loaded.", "#cc6666")
            return
        targets = self.resolve_targets(name)
        if not targets:
            self.write_local(f"No landmark or speedrun '{name}'. "
                             "#speedruns to list.", "#cc6666")
            return
        if not self.locator or not self.locator.located:
            self.write_local("Not located on the map yet - walk a "
                             "room or two so I can find you.",
                             "#cc6666")
            return
        path, dst, used_avoid = self.tmap.path_any_nearest(
            self.locator.room_id, [r for r, _d in targets])
        if path is None:
            self.write_local(f"No path to '{name}' from here.",
                             "#cc6666")
            return
        if not path:
            self.write_local("You're already there.", "#aa88cc")
            return
        self.cancel_walk(quiet=True)
        self.walk = list(path)
        self._walk_ignore_combat = True          # manual Go: combat is no bar
        desc = dict(targets).get(dst, "")
        note = (f" - nearest of {len(targets)} '{name}' entries"
                if len(targets) > 1 else "")
        note += " - via avoid-flagged exits" if used_avoid else ""
        self.write_local(f"[go {name}: {len(path)} steps{note}"
                         + (f" - {desc}" if desc else "") + "]",
                         "#aa88cc")
        self._walk_step()

    def walk_to_room(self, rid):
        """Minimap click on a room further than one step away."""
        if self.map_backend == "sqlite":
            self.sql_go(str(rid))       # tmap/locator are tin-only
            return
        if not (self.tmap and self.locator and self.locator.located):
            return
        path, _used_avoid = self.tmap.path_any(self.locator.room_id,
                                               rid)
        if not path:
            return
        self.cancel_walk(quiet=True)
        self.walk = list(path)
        self._walk_step()

    def cancel_walk(self, quiet=False):
        if self._walk_job:
            self.root.after_cancel(self._walk_job)
            self._walk_job = None
        if self.walk and not quiet:
            self.write_local(f"[walk cancelled, {len(self.walk)} "
                             "steps remaining]", "#aa88cc")
        self.walk = []
        self._walk_ignore_combat = False
        # A cancelled/aborted walk never reached its goal, so any pending
        # arrival callback (e.g. the next leg of a VN errand) is dropped.
        self._walk_done_cb = None

    def _fire_walk_done(self):
        """A walk reached its goal: run the one-shot arrival callback, if
        any. Cleared first so a callback that starts a new walk can set its
        own without it being wiped here."""
        self._walk_ignore_combat = False
        cb = self._walk_done_cb
        self._walk_done_cb = None
        if cb:
            cb()

    def _walk_step(self):
        self._walk_job = None
        if not self.walk:
            return
        if self.in_combat and not self._walk_ignore_combat:
            self.write_local("[walk aborted: combat]", "#ff5555")
            self.walk = []
            self._walk_done_cb = None
            return
        if self.deadman_tripped:
            self.write_local("[walk aborted: deadman]", "#ff5555")
            self.walk = []
            self._walk_done_cb = None
            return
        ms = self.setting("walk_ms", 0)
        if ms <= 0:
            steps = self.walk
            self.walk = []
            for cmd in steps:
                self.send_line(cmd)
            self.write_local(f"[sent {len(steps)} steps]", "#aa88cc")
            self._fire_walk_done()
            return
        cmd = self.walk.pop(0)
        self.send_line(cmd)
        if self.walk:
            self._walk_job = self.root.after(ms, self._walk_step)
        else:
            self.write_local("[arrived]", "#aa88cc")
            self._fire_walk_done()

    # ------------------------------------------------ area roaming bot
    # A deliberately basic hunter: roam every charted room sharing the
    # CURRENT room's area (no path, no per-area setup), pausing whenever a
    # mob engages so the MUD's autocombat + the kill trigger handle the
    # fight, then resuming. Stop with `Bot off` / `#stop` / disconnect.
    # ---- room presence markers --------------------------------------------
    # The MUD asets `look_monster italics` (SGR 3) and `look_player underline`
    # (SGR 4) wrap mob / player lines in the auto-look that lands when you
    # enter a room. The AnsiParser carries those as the "I" / "U" tag bits;
    # italics has no font so it's invisible, underline shows (fine). This is
    # the instant presence signal the bot reads instead of waiting + parsing.
    @staticmethod
    def _line_markers(spans):
        """(has_italic, has_underline) for one line's spans - True if ANY
        non-blank span carries that marker."""
        ital = under = False
        for text, tag in spans:
            if not tag or not text.strip():
                continue
            parts = tag.split("_")
            if "I" in parts:
                ital = True
            if "U" in parts:
                under = True
        return ital, under

    def _report_line_markers(self, spans, clean):
        ital, under = self._line_markers(spans)
        if ital and under:
            self.write_local(f"[marker] mob+player: {clean}", "#cc66cc")
        elif ital:
            self.write_local(f"[marker] mob: {clean}", "#cc66cc")
        elif under:
            self.write_local(f"[marker] player: {clean}", "#cc66cc")

    def cmd_bot(self, arg):
        self._bot_command(arg, "aggro")

    def cmd_hunt(self, arg):
        self._bot_command(arg, "hunt")

    def cmd_battle(self, arg):
        """`Battle <target>` | `Battle off`: Hunt a Warfields battle without
        the map (every field room shares one number), attacking ONLY mobs
        whose name has the word <target> - your own side's soldiers come
        through as mobs too. `Bot off` on the battle-over line stops it."""
        a = arg.strip().lower()
        if a in ("off", "stop", "halt"):
            self._bot_command(a, "hunt")
            return
        if not a or " " in a:
            self.write_local("Usage: Battle <target> (one word from the enemy's "
                             "names, e.g. Battle confederate) | Battle off",
                             "#cc6666")
            return
        if self._bot_on:
            self._bot_command(a, "hunt")        # says what is already running
            return
        self._bot_start("hunt", mapless=True, hunt_filter=a)
        self._bot_battle = True
        self.write_local(f"[battle] only mobs named '{a}' count - the rest "
                         "are walked past.", "#66cc66")

    def _bot_wants(self, name):
        """A mob the bot should engage: hostile, and under `Battle` its name
        must have the target word."""
        if not self._bot_name_hostile(name):
            return False
        if not self._bot_battle:
            return True
        words = {re.sub(r"[^a-z0-9']", "", t) for t in name.lower().split()}
        return self._hunt_filter in words

    def cmd_fence(self, arg):
        """`Fence <dir> [target] [watch]` - hunt every direction from THIS
        room except <dir>. Split off from the old `Hunt <dir>` so that Hunt
        keeps the keyword forms and one word means one thing.

        Unlike the old form this sends NO opening move and does NOT invert
        the direction: <dir> is a real exit of the room you are standing in,
        which is the only way to fence a named exit like `leave` at all.
        Speedruns drop you inside the area, so the room you start in is
        normally one you want to fight in - Fence hunts it like any other."""
        self._bot_command(arg, "hunt", fence=True)

    def _bot_command(self, arg, mode, fence=False):
        verb = ("Fence" if fence
                else "Bot" if mode == "aggro" else "Hunt")
        a = arg.strip().lower()
        if a in ("off", "stop", "halt"):
            if self._bot_on:
                self._bot_stop("stopped")
            else:
                self.write_local(f"{verb} is not running.", "#cc9933")
            return
        if a == "debug":
            self._bot_debug = not self._bot_debug
            self.write_local(
                f"[bot] debug {'on' if self._bot_debug else 'off'} - "
                "reports per-room: ready time + trigger + mob/player flags + "
                "decision.", "#6699cc")
            return
        if self._bot_on:
            running = "Bot" if self._bot_mode == "aggro" else "Hunt"
            self.write_local(
                f"{running} already roaming"
                + (f" '{self._bot_area_name}'" if not self._bot_mapless
                   else " (mapless)")
                + f". {running} off to stop.", "#cc9933")
            return
        words = a.split()
        first = words[0] if words else ""
        if fence:
            if not first:
                self.write_local(
                    "Usage: Fence <dir> [target] [watch] - hunts every "
                    "direction from this room EXCEPT <dir>. The direction "
                    "is the way you will NOT go.", "#cc9933")
                return
            fence_vnum = self._sql_cur_vnum
            if fence_vnum is None:
                self.write_local("[fence] location unknown.", "#cc9933")
                return
            # Validate against the room's REAL exits, not a compass table:
            # the exits worth fencing are often named (`leave`, `enter`,
            # `shadows`), and those are exactly what the old reverse-compass
            # derivation could not express.
            here = [e["direction"] for e in self.mapdb.iter_exits(fence_vnum)]
            if first not in here:
                self.write_local(
                    f"[fence] no '{first}' exit here. This room's exits: "
                    + (", ".join(here) if here else "(none charted)"),
                    "#cc9933")
                return
            filt, watch = self._hunt_targets(words[1:])
            self._bot_start(mode, fence_vnum=fence_vnum, fence_dir=first,
                            hunt_filter=filt, hunt_watch=watch)
            return
        if mode == "hunt" and first in self._REVERSE_DIR:
            # `Hunt <dir>` used to mean "step <dir>, then fence the room you
            # left". It is now `Fence <dir>`, which names the way you will
            # NOT go. Refuse rather than fall through to the keyword path,
            # which would send `kill nw`.
            self.write_local(
                f"Hunt no longer takes a direction. Use 'Fence {first}' to "
                f"hunt every direction from this room EXCEPT {first}.",
                "#cc9933")
            return
        mapless = (first == "mapless")
        rest = words[1:] if mapless else words
        fence_vnum = fence_dir = None
        if mapless and rest[:1] == ["fence"]:
            # `Hunt mapless fence <dir>`: never take <dir> from this room,
            # checked against its live exits (Megacity: the elevator is `n`
            # from every floor's lobby and sends you to whichever floor it
            # was last set to, so it can't be charted).
            fence_dir = rest[1] if len(rest) > 1 else ""
            fence_vnum = self._sql_cur_vnum
            if fence_dir not in (self.exits or []) or fence_vnum is None:
                self.write_local(
                    f"[fence] no '{fence_dir}' exit here (or location "
                    "unknown). This room's exits: "
                    + (", ".join(self.exits or []) or "(none)"), "#cc9933")
                return
            rest = rest[2:]
        filt, watch = self._hunt_targets(rest)
        self._bot_start(mode, mapless=mapless, fence_vnum=fence_vnum,
                        fence_dir=fence_dir, hunt_filter=filt,
                        hunt_watch=watch)

    @staticmethod
    def _hunt_targets(words):
        """The trailing `[<target> [<watch>]]` of any Hunt form (plain,
        `mapless`, or fenced `Hunt <dir>`) -> (target, watch). Both are single
        kill keywords, positional: the mob to attack, and the mob whose
        appearance stops the hunt. One parse rule for all three entry shapes,
        so `Hunt north einherjer eihwaz` arms the watch like the plain form
        does. Extra words are ignored."""
        return (words[0] if words else None,
                words[1] if len(words) > 1 else None)

    # ============================================================ Agent
    # Autonomous assistant (agent_spec.md). SCAFFOLD STAGE: the tick loop
    # runs and reports the goal it WOULD pursue each tick; it does not yet
    # move/fight/heal. Behaviour is added guild-by-guild (Changeling first),
    # reusing the _bot_* marker/assess/home helpers rather than forking them.
    def cmd_agent(self, arg):
        a = arg.strip().lower()
        if a in ("off", "stop", "halt"):
            if self._agent_on:
                self._agent_stop("stopped")
            else:
                self.write_local("Agent is not running.", "#cc9933")
            return
        if a == "debug":
            self._agent_debug = not self._agent_debug
            self.write_local(
                f"[agent] debug {'on' if self._agent_debug else 'off'} - "
                "reports the goal chosen each tick.", "#6699cc")
            return
        if a in ("", "status"):
            self._agent_status()
            return
        if a in ("on", "full", "hunt", "explore"):
            if self._agent_on:
                self.write_local(
                    f"Agent already running in '{self._agent_area_name}'. "
                    "Agent off to stop.", "#cc9933")
                return
            mode = "full" if a in ("on", "") else a
            self._agent_start(mode)
            return
        self.write_local(
            "Usage: Agent [on|hunt|explore|off|debug|status]", "#cc9933")

    def _agent_status(self):
        if not self._agent_on:
            self.write_local("[agent] off.", "#aa88cc")
            return
        self.write_local(
            f"[agent] mode={self._agent_mode} phase={self._agent_phase} "
            f"goal={self._agent_goal or '?'} area='{self._agent_area_name}' "
            f"hp={self._agent_hp_pct()}% pools={self._agent_pool_pct()}% "
            f"(area top={self.area_class_top}, best kill={self.changeling_best_kill})",
            "#6699cc")

    def _agent_s(self, key, default_ms):
        return max(0.1, float(self.setting(key, default_ms)) / 1000.0)

    def _agent_hp_pct(self):
        cur = self.vitals.get("hp")
        top = self.vitals.get("hpmax") or self.vitals_max.get("hp", 0)
        if not cur or not top:
            return 100
        return int(100 * cur / top)

    def _agent_pool_pct(self):
        """Lowest of the guild pools (gp1/gp2) as a %, or 100 if none. For
        changelings gp1=Protoplasm, gp2=Stamina (both already 0-100)."""
        best = 100
        for f in ("gp1", "gp2"):
            cur = self.vitals.get(f)
            top = self.vitals.get(f + "max") or self.vitals_max.get(f, 0)
            if cur is not None and top:
                best = min(best, int(100 * cur / top))
        return best

    def _agent_start(self, mode="full"):
        if self.map_backend != "sqlite" or self.mapdb is None:
            self.write_local("[agent] needs the sqlite map backend.", "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None:
            self.write_local("[agent] location unknown - move a room so the "
                             "map locates you, then Agent on.", "#cc6666")
            return
        area_id = self._bot_area_of(v)
        if area_id is None:
            self.write_local("[agent] this room has no charted area - can't "
                             "scope the run. Map it first.", "#cc6666")
            return
        self._agent_on = True
        self._agent_mode = mode
        # Phased plan: chart the whole area first, then sweep.
        # An explore-only run never reaches sweep; a hunt-only run skips chart.
        self._agent_phase = "sweep" if mode == "hunt" else "chart"
        self._agent_area_id = area_id
        self._agent_area_name = self._area_name(area_id)
        self._agent_start_vnum = v
        self._agent_goal = ""
        self._agent_homing = False
        self._agent_explore_started = False
        self._agent_explore_retries = 0
        self._agent_hunt_started = False
        self._agent_recharting = False
        self._agent_prechart_rooms = 0
        self._agent_gate_until = 0.0
        self._agent_heal_at = self._agent_flee_at = self._agent_form_at = 0.0
        self.write_local(
            f"[agent] running in '{self._agent_area_name}' (mode={mode}). "
            "Phased: chart the area, then sweep it - healing/fleeing via the "
            f"{self.guild} profile. Agent off / #stop to halt; Agent debug for "
            "per-tick goals.", "#66cc66")
        # Prime attack-form data so the sweep can pick the levelling form.
        if self.guild.lower() == "changelings":
            self.send_line("forms")
        self._agent_reschedule(0.6)

    def _agent_stop(self, why=""):
        self._agent_on = False
        self._agent_homing = False
        self._agent_goal = ""
        if self._agent_job:
            self.root.after_cancel(self._agent_job)
            self._agent_job = None
        # Stop any sub-engine the Agent was driving so they don't keep moving.
        if self._explore_on:
            self._explore_stop("agent stopped")
        if self._bot_on:
            self._bot_stop("agent stopped")
        self.write_local(f"[agent] {why or 'off'}.", "#aa88cc")

    def _agent_reschedule(self, secs):
        if self._agent_job:
            self.root.after_cancel(self._agent_job)
        self._agent_job = self.root.after(int(secs * 1000), self._agent_tick)

    def _agent_unknown_stubs(self):
        if self.mapdb is None or self._agent_area_id is None:
            return 0
        try:
            return len(self.mapdb.stubs_in_area(self._agent_area_id))
        except Exception:
            return 0

    # --- the loop: deadman -> combat survival -> phase machine -------------
    def _agent_tick(self):
        self._agent_job = None
        if not self._agent_on:
            return
        if not (self.conn and self.conn.alive):
            self._agent_stop("disconnected"); return
        # Deadman is law: stop the sub-engines and walk home, then stop. The
        # Agent never keeps deadman alive (its sends are non-manual anyway).
        if self.deadman_tripped:
            if not self._agent_homing:
                self._agent_homing = True
                self._agent_goal = "home"
                if self._explore_on:
                    self._explore_stop("agent: deadman")
                if self._bot_on:
                    self._bot_stop("agent: deadman")
                self.write_local("[agent] deadman tripped - returning to start "
                                 "room, then stopping.", "#ffaa33")
                self._agent_home_step()
            return
        # Combat survival overlay (any phase): the sub-engine pauses in combat,
        # so the Agent owns heal/flee here.
        if self.in_combat:
            self._agent_goal = "survive"
            if self._agent_debug:
                self.write_local(
                    f"[agent] survive hp={self._agent_hp_pct()}% "
                    f"pools={self._agent_pool_pct()}%", "#6699cc")
            self._agent_combat_survival()
            self._agent_reschedule(self._agent_s("agent_combat_ms", 1200))
            return
        if self._agent_phase == "chart":
            self._agent_chart_tick(); return
        if self._agent_phase == "gate":
            self._agent_gate_tick(); return
        self._agent_sweep_tick()

    def _agent_room_count(self):
        if self.mapdb is None or self._agent_area_id is None:
            return 0
        try:
            return self.mapdb.conn.execute(
                "SELECT COUNT(*) c FROM rooms WHERE area_id=?",
                (self._agent_area_id,)).fetchone()["c"]
        except Exception:
            return 0

    def _agent_chart_tick(self):
        """Phase 1: chart the area via the Explore engine, then advance to the
        safety gate (or, when re-charting after Hunt boxed itself in, straight
        back to the sweep). Also entered mid-run to extend the map."""
        self._agent_goal = "chart"
        if self._explore_on:
            self._agent_reschedule(1.0); return        # let Explore run
        if not self._agent_explore_started:
            # Kick off Explore. It sets _explore_on synchronously when it takes;
            # if it didn't (transient location/area hiccup), retry a few times
            # rather than silently skipping the whole chart phase.
            if not self._agent_recharting:
                self.write_local("[agent] phase 1/2: charting the area.",
                                 "#6699cc")
            self.cmd_explore("")
            if self._explore_on:
                self._agent_explore_started = True
            else:
                self._agent_explore_retries += 1
                if self._agent_explore_retries > 3:
                    self._agent_explore_started = True   # give up; fall through
                    self.write_local("[agent] couldn't start charting here.",
                                     "#cc9933")
            self._agent_reschedule(1.5); return
        # Explore has finished (or we gave up starting it).
        if self._agent_recharting:
            self._agent_recharting = False
            if self._agent_room_count() <= self._agent_prechart_rooms:
                self._agent_stop("area swept - remaining stubs unreachable "
                                 "(special exits?)")
                return
            self.write_local(f"[agent] charted more ("
                             f"{self._agent_room_count()} rooms) - resuming "
                             "hunt.", "#66cc66")
            self._agent_explore_started = False
            self._agent_phase = "sweep"             # gate already passed
            self._agent_reschedule(0.4); return
        left = self._explore_stub_count()
        if self._agent_mode == "explore":
            self._agent_stop(f"charted '{self._agent_area_name}'"
                             + (f" ({left} stub(s) unreachable)" if left else ""))
            return
        self._agent_phase = "gate"
        self._agent_reschedule(0.3)

    def _agent_gate_tick(self):
        """Between charting and hunting: is this area safe? Compare the area's
        top monster class (from rating) to this character's best kill (plain
        score). Changeling-scoped for now; other guilds pass straight through."""
        self._agent_goal = "gate"
        if self.guild.lower() != "changelings":
            self._agent_phase = "sweep"
            self._agent_reschedule(0.3); return
        if self._agent_gate_until == 0.0:
            self.changeling_best_kill = None
            self.send_line("score")             # refresh best kill
            self.send_line("forms")             # refresh attack-form data
            self._agent_gate_until = time.time() + self._agent_s(
                "agent_gate_timeout_ms", 5000)
            self.write_local("[agent] safety check: reading score/rating...",
                             "#6699cc")
            self._agent_reschedule(0.5); return
        top, best = self.area_class_top, self.changeling_best_kill
        if best is None and time.time() < self._agent_gate_until:
            self._agent_reschedule(0.4); return     # still waiting for score
        if top is not None and best is not None:
            if top > best:
                self._agent_stop(
                    f"safety gate: area top class {top:,} > your best kill "
                    f"{best:,} - too tough, not hunting here")
                return
            self.write_local(f"[agent] safety gate OK: area top {top:,} <= best "
                             f"kill {best:,}.", "#66cc66")
        else:
            self.write_local(f"[agent] safety gate: incomplete data (area "
                             f"top={top}, best kill={best}) - proceeding with "
                             "caution.", "#cc9933")
        self._agent_phase = "sweep"
        self._agent_reschedule(0.3)

    def _agent_sweep_tick(self):
        """Phase 2: hunt the area via the Hunt engine, keeping ourselves in the
        levelling form between fights. Survival is handled in the combat
        overlay; Hunt handles movement, markers, party-skip and deadman."""
        self._agent_goal = "hunt"
        if not self._bot_on:
            if self._agent_hunt_started:
                # Hunt stopped on its own. The usual cause is a room with no
                # charted same-area exit (its exits are still unwalked stubs):
                # the area isn't fully charted here. If open stubs remain,
                # re-chart from this spot to extend the map, then resume.
                if self._agent_unknown_stubs() > 0:
                    self._agent_recharting = True
                    self._agent_prechart_rooms = self._agent_room_count()
                    self._agent_explore_started = False
                    self._agent_explore_retries = 0
                    self._agent_hunt_started = False
                    self._agent_phase = "chart"
                    self.write_local(
                        "[agent] hunt boxed in - charting more of "
                        f"'{self._agent_area_name}' "
                        f"({self._agent_unknown_stubs()} stub(s) open), then "
                        "resuming.", "#cc9933")
                    self._agent_reschedule(0.5); return
                self._agent_stop("area swept - no more reachable rooms"); return
            self._agent_hunt_started = True
            self.write_local("[agent] phase 2/2: sweeping (hunting).", "#6699cc")
            self._bot_start("hunt")
            self._agent_reschedule(1.0); return
        self._agent_ensure_form()
        self._agent_reschedule(self._agent_s("agent_tick_ms", 800))

    def _agent_ensure_form(self):
        now = time.time()
        if now - self._agent_form_at < self._agent_s("agent_form_cooldown_ms",
                                                     8000):
            return
        cmd = self.agent_hook("ensure_form", default=None)
        if cmd:
            self._agent_form_at = now
            self.write_local(f"[agent] {cmd}", "#88aacc")
            self.send_line(cmd)

    def _agent_combat_survival(self):
        now = time.time()
        flee_pct = int(self.setting("agent_flee_pct", 30))
        heal_pct = int(self.setting("agent_heal_pct", 90))
        if self.agent_hook("should_flee",
                           default=self._agent_hp_pct() < flee_pct) \
                and now - self._agent_flee_at > self._agent_s(
                    "agent_flee_cooldown_ms", 4000):
            self._agent_flee_at = now
            self._agent_flee()
            return
        if self.agent_hook("should_heal",
                           default=self._agent_hp_pct() < heal_pct) \
                and now - self._agent_heal_at > self._agent_s(
                    "agent_heal_cooldown_ms", 3000):
            self._agent_heal_at = now
            losing = self._agent_hp_pct() < int(
                self.setting("agent_triceratops_pct", 50))
            cmds = self.agent_hook("low_hp", losing,
                                   default=self._agent_default_heal())
            for c in (cmds or []):
                self.write_local(f"[agent] heal: {c}", "#88aacc")
                self.send_line(c)

    def _agent_default_heal(self):
        c = (self.setting("agent_heal_command", "") or "").strip()
        return [c] if c else []

    def _agent_flee(self):
        cmd = (self.setting("agent_flee_command", "") or "").strip()
        if cmd:
            self.write_local(f"[agent] flee: {cmd}", "#ffaa33")
            self.send_line(cmd)
            return
        e = self._agent_pick_exit()
        if e is None:
            self.write_local("[agent] flee: no usable exit from here!",
                             "#cc6666")
            return
        self.write_local(f"[agent] flee: leaving via {e['direction']}",
                         "#ffaa33")
        self._bot_send_move(e)

    def _agent_pick_exit(self):
        v = self._sql_cur_vnum
        if self.mapdb is None or v is None:
            return None
        cands = [e for e in self.mapdb.iter_exits(v)
                 if e["to_vnum"] is not None and not e["wait_seconds"]]
        return random.choice(cands) if cands else None

    def _agent_home_step(self):
        """Post-deadman walk home: re-pathfind each step and send ONE edge via
        _raw_send (the sanctioned deadman bypass, like _bot_home_step). Pauses
        for combat; stops once home or if no path."""
        self._agent_job = None
        if not (self._agent_on and self._agent_homing):
            return
        if not (self.conn and self.conn.alive):
            self._agent_stop("disconnected during return"); return
        if self.in_combat:
            self._agent_job = self.root.after(1000, self._agent_home_step)
            return
        cur, home = self._sql_cur_vnum, self._agent_start_vnum
        if cur is None:
            self._agent_job = self.root.after(1500, self._agent_home_step)
            return
        if home is None or cur == home:
            self._agent_stop("deadman - back at start room"); return
        edges = self.mapdb.find_path(cur, home)
        if not edges:
            self._agent_stop(f"deadman - no path back to start from {cur}")
            return
        for c in self._edge_cmds(edges[0]):
            self._raw_send(c)                   # bypasses the deadman gate
        self._agent_job = self.root.after(
            int(self._bot_move_s() * 1000), self._agent_home_step)

    def _area_name(self, area_id):
        if area_id is None or self.mapdb is None:
            return "?"
        row = self.mapdb.conn.execute(
            "SELECT name FROM areas WHERE area_id=?", (area_id,)).fetchone()
        return row["name"] if row and row["name"] else "?"

    def _bot_area_of(self, vnum):
        if self.mapdb is None or vnum is None:
            return None
        row = self.mapdb.get_room(vnum)
        return row["area_id"] if row else None

    def _bot_start(self, mode="aggro", mapless=False, fence_vnum=None, fence_dir=None, hunt_filter=None, hunt_watch=None):
        verb = "bot" if mode == "aggro" else "hunt"
        v = None
        area_id = None
        if not mapless:
            if self.map_backend != "sqlite" or self.mapdb is None:
                self.write_local(f"[{verb}] needs the sqlite map backend "
                                 f"(or '{verb.title()} mapless' in an "
                                 "uncartographable zone).", "#cc6666")
                return
            v = self._sql_cur_vnum
            if v is None:
                self.write_local(f"[{verb}] location unknown - move a room "
                                 f"so the map locates you, then "
                                 f"{verb.title()}.", "#cc6666")
                return
            area_id = self._bot_area_of(v)
            if area_id is None:
                self.write_local(f"[{verb}] this room has no charted area - "
                                 "can't scope the hunt. Map it first.",
                                 "#cc6666")
                return
        self._bot_on = True
        self._bot_mode = mode
        self._bot_mapless = mapless
        self._bot_last_dir = None
        self._bot_area_id = area_id
        self._bot_area_name = self._area_name(area_id) if area_id else ""
        self._bot_start_vnum = v
        self._bot_prev_vnum = None
        self._bot_fence_vnum = fence_vnum
        self._bot_fence_dir = fence_dir
        self._bot_in_combat = self.in_combat
        self._bot_combat_end = 0.0
        self._bot_homing = False
        self._bot_home_reason = ""
        self._bot_no_combat_rooms = 0
        self._bot_recheck = True        # first tick looks at the current room
        self._hunt_filter = hunt_filter
        self._hunt_watch = hunt_watch
        self._hunt_attacked = False
        self._hunt_whiffs = 0
        self._hunt_kw = None
        self._hunt_spawn_done = set()
        self._hunt_spawn_goal = None
        self._hunt_spawn_routing = False
        self._hunt_lines = []
        self._bot_waiting_room = False
        self._bot_room_ready = False
        self._bot_room_mob = False
        self._bot_mob_lines = []
        self.send_line("pwho")          # seed the party whitelist
        self._bot_pwho_at = time.time()
        markers = ("reads the room's mob (italic) / player (underline) "
                   "markers - set 'aset look_monster italics' and "
                   "'aset look_player underline' on the MUD")
        where = (f"area '{self._bot_area_name}'" if not mapless
                 else "blind (mapless - no map, no area)")
        home = ("stops in place" if mapless else "walks back to start")
        if mode == "hunt":
            aa = (self.setting("autoattack_command", "") or "").strip()
            how = (f"autoattack '{aa}'" if aa else "kill <keyword>")
            if hunt_filter:
                how += f", filter='{hunt_filter}'"
            if hunt_watch:
                how += (f"; STOPS + alerts the moment a mob matching "
                        f"'{hunt_watch}' is in the room")
            limit = self.wander_clear_limit if mapless else self.hunt_clear_limit
            clear = (f", or {limit} rooms with no combat," if limit else "")
            if fence_dir:
                # The argument names the way you will NOT go, which reads
                # backwards at a glance - so say it in full, every start.
                self.write_local(
                    f"[fence] fencing off '{fence_dir}': the bot will hunt "
                    f"in any direction from this room EXCEPT '{fence_dir}'. "
                    "It DOES fight in this room.", "#66cc66")
                if not mapless:     # the level lock lives in _bot_pick_move
                    self.write_local(
                        "[fence] locked to this level - only n/s/e/w/ne/nw/"
                        "se/sw, no u, d, enter or leave.", "#66cc66")
            self.write_local(
                f"[hunt] roaming {where} - {markers}; "
                f"attacks any mob it finds via {how}, skips rooms with a "
                f"non-party player. Hunt off to stop. (Needs autocombat ON; "
                f"on deadman{clear} it {home}.)",
                "#66cc66")
        else:
            self.write_local(
                f"[bot] roaming {where} - {markers}; "
                "fights aggro as it comes, skips rooms with a non-party "
                f"player. Bot off to stop. (Needs autocombat ON; on deadman "
                f"it {home}.)",
                "#66cc66")
        self._bot_reschedule(0.6)

    def _bot_stop(self, why=""):
        # A Fence run rides mode "hunt", so name it by the fence, not the
        # mode - otherwise `Fence se` stops with a "[hunt] ..." line.
        verb = ("fence" if self._bot_fence_vnum
                else "hunt" if self._bot_mode == "hunt" else "bot")
        self._bot_on = False
        self._bot_homing = False
        self._bot_home_reason = ""
        self._bot_recheck = False
        self._bot_waiting_room = False
        self._bot_room_ready = False
        self._hunt_attacked = False
        self._hunt_whiffs = 0
        self._hunt_filter = None
        self._hunt_watch = None
        self._bot_battle = False
        self._bot_fence_vnum = None
        self._bot_fence_dir = None
        if self._bot_job:
            self.root.after_cancel(self._bot_job)
            self._bot_job = None
        self.write_local(f"[{verb}] {why or 'off'}.", "#aa88cc")

    def _bot_reschedule(self, secs):
        if self._bot_job:
            self.root.after_cancel(self._bot_job)
        self._bot_job = self.root.after(int(secs * 1000), self._bot_tick)

    def _bot_tick(self):
        self._bot_job = None
        if not self._bot_on:
            return
        if not (self.conn and self.conn.alive):
            self._bot_stop("disconnected"); return
        # --- deadman: finish any fight, then walk back to the start room
        # and stop. The bot does NOT keep deadman alive - that's the whole
        # safety: idle keyboard -> trip -> come home. ---
        if self.deadman_tripped:
            if self.in_combat:
                self._bot_reschedule(1.0); return   # don't leave mid-fight
            if self._bot_mapless:
                self._bot_stop_in_place("deadman tripped"); return
            if not self._bot_homing:
                self._bot_homing = True
                self._bot_home_reason = ("deadman tripped - returning to "
                                         "start room, then stopping.")
                self.write_local(f"[bot] {self._bot_home_reason}", "#ffaa33")
                self._bot_home_step()
            return                                  # _bot_home_step drives now
        if self._sql_cur_vnum is None:
            self._bot_reschedule(2.0); return
        # --- combat gating: never move while engaged ---
        if self.in_combat:
            self._bot_in_combat = True
            self._hunt_attacked = False     # the swing connected; the fight is
            self._hunt_whiffs = 0           # now tracked by the post-kill path
            self._bot_reschedule(1.0); return
        if self._bot_in_combat:                 # fight just ended
            self._bot_in_combat = False
            self._bot_combat_end = time.time()
            self._bot_no_combat_rooms = 0        # a fight happened - area's still live
            self._bot_recheck = True            # re-look THIS room for more mobs
            self._arm_post_kill_resume()        # guild revalrie hold (if set)
            self._bot_reschedule(self._bot_postcombat_s()); return
        if self._bot_recheck and (
                time.time() - self._bot_combat_end < self._bot_postcombat_s()
                or self._post_kill_holding()):
            self._bot_reschedule(0.3); return   # loot/harvest/revalrie first
        # --- area boundary (mapless has no area concept - skip) ---
        if not self._bot_mapless and \
                self._bot_area_of(self._sql_cur_vnum) != self._bot_area_id:
            self._bot_stop(f"left area '{self._bot_area_name}' - "
                           "re-Bot where you want to hunt"); return
        # --- (re)look the current room: start, or after a kill ---
        if self._bot_recheck:
            self._bot_recheck = False
            self._bot_enter_room(refresh=True); return
        # --- assess the room from its markers, once the display is in ---
        if self._bot_waiting_room and not self._bot_room_ready:
            # safety fallback: neither prompt nor packet fired in time.
            self._bot_room_ready = True
            self._bot_ready_at = time.time()
            if self._bot_debug:
                self._bot_debug_report("SAFETY-TIMER")
        if self._bot_room_ready:
            if self._bot_assess() != "move":
                return                          # assess rescheduled itself
        # --- pick and send the next roam step ---
        if self._bot_mapless:
            d = self._bot_pick_move_mapless()
            if d is None:
                self._bot_stop("no exit from here"); return
        else:
            e = self._bot_pick_move()
            if e is None:
                self._bot_stop(f"no charted exit within "
                               f"'{self._bot_area_name}' from here"); return
        # Hunt-only area-cleared safety net: this room contributed no combat
        # (we're about to leave it). Bot (aggro) stays an unbounded passive
        # roam, untouched. Reuses the deadman walk-home (_bot_home_step,
        # which re-pathfinds via mapdb.find_path every step) rather than
        # recording a reverse trail - that's what made the now-removed Run
        # engine's version of this fragile. `Battle` has no cap: the battle
        # ends itself (the battle-over trigger stops it).
        if self._bot_mode == "hunt" and not self._bot_battle \
                and not self._hunt_spawn_routing:
            self._bot_no_combat_rooms += 1
            limit = (self.wander_clear_limit if self._bot_mapless
                     else self.hunt_clear_limit)
            if limit and self._bot_no_combat_rooms >= limit:
                reason = (f"area cleared - no combat in "
                         f"{self._bot_no_combat_rooms} rooms")
                if self._bot_mapless:
                    self._bot_stop_in_place(reason); return
                self._bot_home_reason = (
                    f"{reason}, returning to start room, then stopping.")
                self._bot_homing = True
                self.write_local(f"[hunt] {self._bot_home_reason}", "#ffaa33")
                self._bot_home_step()
                return
        self._bot_prev_vnum = self._sql_cur_vnum
        if self._bot_mapless:
            self._bot_send_move_mapless(d)
        else:
            self._bot_send_move(e)
        self._bot_enter_room(refresh=False)     # entry auto-look carries markers

    def _bot_enter_room(self, refresh):
        """Begin a room visit: clear the per-room marker flags and wait for
        the display to land (the prompt sets _bot_room_ready). A normal move
        gets the markers for free from the entry auto-look; start / post-combat
        rechecks send an explicit look (refresh=True) to re-read the room."""
        self._bot_room_mob = False
        self._bot_mob_lines = []
        self._hunt_lines = []
        self._bot_minimap = {}
        self._mm_pending = []
        self._mm_south_col = None
        self._mm_south_count = 0
        self._hunt_attacked = False     # any fresh look re-evaluates the room
        self._hunt_kw = None
        if not refresh:
            self._hunt_whiffs = 0       # new room: fresh whiff budget
        self._bot_room_ready = False
        self._bot_waiting_room = True
        self._bot_ready_at = 0.0
        self._bot_room_t0 = time.time()
        self._bot_first_line_at = 0.0
        if refresh:
            self.send_line(self.setting("bot_refresh_command", "glance"))
        self._bot_reschedule(self._bot_safety_s())

    def _bot_on_prompt(self):
        """GA/EOR prompt ended the line - one signal that the room display is
        complete (see also _bot_on_room_packet)."""
        if not self._bot_on or self._bot_homing:
            return
        if self._pwho_capturing:
            self._finish_pwho()
        self._bot_room_displayed("prompt")

    def _bot_on_room_packet(self):
        """The room MIP packet (BAD/DDD) is the other completion signal, and on
        3s it lands right after the room text - BEFORE a GA that the server may
        hold until its next tick. Whichever arrives first marks the room ready,
        so the bot never waits a tick for a laggy prompt.

        NOT when GMCP Room.Info fed it: that packet arrives BEFORE the room's
        Room.Contents and text, so a room judged here looked empty and the
        bot walked on (logs/din-20261009.log, Ruins of Niroth). On GMCP the
        room is released by gmcp_room_contents instead.

        The walk home judges no rooms, so ANY room packet that shows we
        moved releases its next step at once; bot_move_ms is only the
        fallback for one that never comes."""
        if self._bot_on and self._bot_homing:
            if self._bot_job and \
                    self._sql_cur_vnum != getattr(self, "_bot_home_from", None):
                self.root.after_cancel(self._bot_job)
                self._bot_job = self.root.after(0, self._bot_home_step)
            return
        if getattr(self, "_gmcp_info_feed", False):
            return
        if self._bot_on and not self._bot_homing:
            self._bot_room_displayed("packet")

    def _bot_room_displayed(self, src):
        """Room display complete: the markers are all in, so mark ready and
        assess now (reschedule(0)). First of prompt/packet to fire wins."""
        if self._bot_waiting_room and not self._bot_room_ready:
            self._bot_room_ready = True
            self._bot_ready_at = time.time()
            if self._bot_debug:
                self._bot_debug_report(src)
            self._bot_reschedule(0)

    def _bot_debug_report(self, src):
        """Per-room timing split: wire = move sent -> first room line arrived
        (server round-trip); client = first line -> room ready (our parse +
        render + scheduling). Pinpoints whether a slow room is the MUD or us."""
        total = self._bot_ready_at - self._bot_room_t0
        if self._bot_first_line_at:
            wire = self._bot_first_line_at - self._bot_room_t0
            client = self._bot_ready_at - self._bot_first_line_at
            split = f"(wire {wire:.2f} + client {client:.2f})"
        else:
            split = "(no room line seen)"
        mm = f" minimap={self._bot_minimap}" if self._bot_mode == "hunt" else ""
        self.write_local(
            f"[bot] ready in {total:.2f}s {split} via {src}; "
            f"mob={self._bot_room_mob} "
            f"player={getattr(self, '_gmcp_room_player', False)}{mm}",
            "#6699cc")

    def _bot_assess(self):
        """Decide what to do in the just-displayed room. Returns "move" (caller
        roams on) or anything else (this method already rescheduled the tick)."""
        # Watch target FIRST - before the player-skip and before any attack.
        # A ceded room still counts as a sighting (the user wants to know
        # eihwaz is up even if someone else is standing on it), and checking
        # after the attack branch would send `kill <target>`, whiff, and roam
        # straight past the mob we were waiting for.
        watch_line = self._hunt_watch_line()
        if watch_line:
            self._hunt_watch_alert(watch_line)
            return "stop"
        # Non-party player -> cede it. GMCP Room.Contents lists players on
        # entry; one who walks in later is their bad form, not ours to plan
        # around.
        if getattr(self, "_gmcp_room_player", False):
            self.write_local("[bot] player in room - moving on.", "#cc9933")
            return "move"
        if self._bot_room_mob:
            if self._bot_mode == "hunt":        # actively engage
                # We only reach here OUT of combat. If we already swung at this
                # mob, the fight just hasn't registered yet (3s can lag a beat
                # before the first hit lands) - autocombat finishes the mob once
                # engaged, so WAIT for combat to start; never roam off a live
                # mob. The tick's in_combat block clears _hunt_attacked once the
                # fight is real, and the post-kill re-look moves us on. Only if
                # combat never starts within the grace did the keyword whiff.
                grace = max(1.0, self.setting("hunt_engage_grace_ms", 4000)
                            / 1000.0)
                if self._hunt_attacked:
                    if time.time() - self._hunt_attacked_at < grace:
                        self._bot_reschedule(0.4)   # poll for combat to start
                        return "wait"
                    self._hunt_attacked = False      # never engaged -> whiffed
                cap = int(self.setting("hunt_max_whiffs", 5))
                if self._hunt_whiffs >= cap:
                    self.write_local(
                        f"[hunt] couldn't engage the mob after {cap} tries "
                        "(keyword?) - moving on.", "#cc9933")
                    return "move"
                if self._hunt_try_attack():
                    self._hunt_attacked = True
                    self._hunt_attacked_at = time.time()
                    self._hunt_whiffs += 1
                    self._bot_reschedule(self._hunt_settle_s())
                    return "attack"
                return "move"                   # nothing attackable here
            # aggro mode: give an aggressive mob a beat to bite, then move on
            if (not self.in_combat
                    and time.time() - self._bot_ready_at
                    < self._bot_aggro_wait_s()):
                self._bot_reschedule(0.3)
                return "wait"
            return "move"
        return "move"                           # empty room

    def _bot_move_s(self):
        return max(0.3, self.setting("bot_move_ms", 1500) / 1000.0)

    def _bot_safety_s(self):
        return max(0.8, self.setting("bot_safety_ms", 2500) / 1000.0)

    def _bot_aggro_wait_s(self):
        return max(0.0, self.setting("bot_aggro_wait_ms", 1500) / 1000.0)

    def _bot_postcombat_s(self):
        return max(0.0, self.setting("bot_postcombat_ms", 2500) / 1000.0)

    # ---- party whitelist (pwho roster + manual bot_party_whitelist) -------
    def _bot_whitelist(self):
        """Lowercase set of names the bot treats as friendly: the manual
        bot_party_whitelist setting + the last pwho roster + the player."""
        names = {str(n).strip().lower()
                 for n in (self.setting("bot_party_whitelist", []) or [])
                 if str(n).strip()}
        names |= self._bot_party
        if self.character:
            names.add(self.character.lower())
        names.discard("")
        return names

    def _line_is_party(self, clean):
        """True if any word of an underlined (player) line is a whitelisted
        name. Word-based (not first-token) so it survives pretitles."""
        wl = self._bot_whitelist()
        if not wl:
            return False
        toks = {re.sub(r"[^a-z0-9']", "", t.lower()) for t in clean.split()}
        return bool(toks & wl)

    def _scan_pwho(self, clean):
        """Capture the `pwho` roster: between the 'Name ... Creator' header
        and the trailing blank line, each line's first token is a member."""
        s = clean.rstrip()
        if not self._pwho_capturing:
            ls = s.lstrip()
            if ls.startswith("Name") and "Location" in s and "Creator" in s:
                self._pwho_capturing = True
                self._pwho_buf = []
            return
        if not s.strip():                       # blank line ends the table
            self._finish_pwho(); return
        tok = s.split()[0].strip().lower()
        if tok:
            self._pwho_buf.append(tok)

    def _finish_pwho(self):
        if self._pwho_buf:
            self._bot_party = set(self._pwho_buf)
        self._pwho_capturing = False
        self._pwho_buf = []

    # ---- post-kill resume gate (guild setting, shared by all bot engines) --
    def _arm_post_kill_resume(self):
        """Call when a fight ends. If the active guild defines
        `post_kill_resume_text` (e.g. bladesinger revalrie) and/or
        `post_kill_resume_vitals` (e.g. viking vrest, which has no end text -
        see _vitals_topped_up), arm a hold so the bot waits before resuming.
        Neither setting -> no-op."""
        txt = (self.setting("post_kill_resume_text", "") or "").strip()
        vitals = self.setting("post_kill_resume_vitals", None) or []
        if not getattr(self, "rest_on", True):     # `Toggle rest` off
            vitals = []
        if not txt and not vitals:
            return
        # Ascended (3k): guild powers are off, so revalrie can't be cast and
        # its resume line would never come. `is True`: #hotswap skips
        # __init__, so the attribute may not exist yet.
        if getattr(self, "_ascended", False) is True:
            return
        # The text/vitals dip may only happen solo (e.g. bladesinger revalrie
        # is cast by the noparty kill-trigger). If so, don't arm in a party or
        # we'd wait the full timeout for a release condition that never comes.
        if self.setting("post_kill_resume_noparty_only", False) \
                and self.party_on():
            return
        self._resume_text = txt
        self._resume_vitals = list(vitals)
        self._resume_vitals_margin = float(
            self.setting("post_kill_resume_vitals_margin", 20))
        self._resume_pending = True
        # 0 (or less) = NO deadline: wait as long as the condition takes.
        # The timeout is a net for a resume line that never comes, but on
        # 3k it was catching real revalries instead - a full refill from
        # low sp is ~12000 sp at ~17/round on 2s rounds, about 23 MINUTES,
        # against a 40s net. It fired every time and put the bot back in a
        # fight with no sp.
        secs = int(self.setting("post_kill_resume_timeout", 90))
        self._resume_deadline = (None if secs <= 0
                                 else time.time() + max(1, secs))

    def _vitals_topped_up(self):
        """True once every field named in self._resume_vitals is within
        self._resume_vitals_margin of its tracked max. A field with no known
        cur/max yet doesn't block (can't wait on data that never arrived)."""
        for f in self._resume_vitals:
            cur = self.vitals.get(f)
            top = self.vitals.get(f + "max") or self.vitals_max.get(f, 0)
            if cur is None or not top:
                continue
            if top - cur > self._resume_vitals_margin:
                return False
        return True

    def _post_kill_holding(self):
        """True while a bot should keep waiting for the post-kill resume
        condition (resume text and/or topped-up vitals). Clears on arrival
        (text: poll_queue via _resume_scan_line; vitals: checked here on every
        poll) or on timeout (here)."""
        if self.guild.lower() == "angels" and self._angel_cease_hold():
            return True
        if not self._resume_pending:
            return False
        if self._resume_vitals and self._vitals_topped_up():
            self._resume_pending = False
            return False
        if self._resume_deadline is not None \
                and time.time() >= self._resume_deadline:
            self._resume_pending = False
            self.write_local("[bot: resume condition never came - resuming]",
                             "#888899")
            return False
        return True

    def _ascended_scan_line(self, clean):
        """The hpbar says which mode we're in, every round - so this needs
        no ascend/descend text and survives login and reboot."""
        if ASCENDED_BAR_RE.match(clean):
            self._ascended = True
        elif MORTAL_BAR_RE.match(clean):
            self._ascended = False

    def _resume_scan_line(self, clean):
        """One output line: if we're holding for the post-kill resume text and
        it just arrived, release the hold."""
        if self._resume_pending and self._resume_text \
                and self._resume_text in clean:
            self._resume_pending = False

    def _bot_name_hostile(self, name):
        """A mob name (Room.Contents) or italic line worth attacking: not
        scenery GMCP called an item (the Blood Eagle ritual scene renders
        italic in the mob slot), and not our own follower - Room.Contents
        lists the merc, the thrall and "A warband in service to <char>" as
        monsters, so any word that is the merc's or thrall's name, or a
        party/own name, rules it out."""
        low = name.strip().lower()
        if low.endswith("."):
            low = low[:-1].strip()
        if low in getattr(self, "_gmcp_room_items", ()):
            return False
        words = {re.sub(r"[^a-z0-9']", "", t) for t in low.split()}
        merc = str((getattr(self, "merc_state", None) or {})
                   .get("name") or "").lower()
        thrall = viking.parse_thrall_follower(
            (getattr(self, "viking_state", None) or {})
            .get("THRALL_FOLLOWER", ""))
        for own in (merc, (thrall or {}).get("name", "").lower()):
            if own and own in words:
                return False
        # A necro's raised undead: one word ("zcorl") matches as a word of
        # "Zcorl the Grimare"; an unnamed "a grimare" only as the whole name.
        undead = getattr(self, "_necro_follower", "")
        if undead and (low == undead or (" " not in undead
                                         and undead in words)):
            return False
        return not self._line_is_party(name)

    def _bot_scan_markers(self, spans, clean):
        """One room line, while waiting for the room display: italic -> a mob
        is here (keep the line for a kill keyword). Read on the prompt by
        _bot_assess; players come from GMCP Room.Contents."""
        if not self._bot_first_line_at and clean.strip():
            self._bot_first_line_at = time.time()    # wire RTT marker
        ital, _under = self._line_markers(spans)
        if ital and self._bot_wants(clean):
            self._bot_room_mob = True
            self._bot_mob_lines.append(clean)
            self._bot_mob_lines = self._bot_mob_lines[-10:]
        self._hunt_lines.append(clean)          # legacy keyword fallback
        self._hunt_lines = self._hunt_lines[-40:]
        if self._bot_mode == "hunt":
            self._mm_scan_line(spans, clean)

    # ---- Hunt-only: 3s minimap cross parsing (radius-2 N/S/E/W + dead-end
    # boundary marker "#") ---------------------------------------------------
    # Dashes flank a N/S cell only when that cell itself has its own extra
    # E/W exit dangling off the spine - a cell without one renders with no
    # dash on that side at all (confirmed live: a N1 cell with no west
    # exit of its own rendered "O-", not "-O-"), so both sides are
    # independently optional rather than required.
    _MM_SINGLE_RE = re.compile(r"^\s*[#-]?([O1-9*])-?\s*$")
    # near/far: "mob" | "player" | None (empty/unclassified/not rendered).
    # deadend: True only if a "#" boundary token was seen on that side -
    # confirms there's nothing further out, vs. simply not having rendered
    # that far (which leaves deadend False, i.e. "unknown beyond here").
    _MMCell = namedtuple("_MMCell", "near far deadend")

    @staticmethod
    def _mm_span_tag_at(spans, col):
        """The tag covering character index `col` of a line's spans."""
        pos = 0
        for text, tag in spans:
            if col < pos + len(text):
                return tag
            pos += len(text)
        return None

    def _mm_classify(self, ch, spans, col):
        """A minimap cell char -> "mob" / "player" / None (empty/unknown)."""
        if ch == "O":
            return None
        if ch not in "123456789*":
            return None
        tag = self._mm_span_tag_at(spans, col)
        fg = None
        if tag:
            for part in tag.split("_")[1:]:
                if part.startswith("f") and len(part) > 1:
                    fg = int(part[1:])
        if fg in (35, 95):
            return "mob"
        if fg in (32, 92):
            return "player"
        return None          # unrecognized color - treat as neutral

    _MM_KIND_RANK = {None: 0, "player": 1, "mob": 2}

    def _mm_scan_side(self, clean, spans, idx, sign):
        """Walk outward from @ (index idx) in steps of 2, direction `sign`
        (-1 west, +1 east): depth 0 (offset 2) is 'near'. Originally
        capped at depth 1 ('far', offset 4) on the assumption the wire
        never renders past radius-2 - confirmed false live: a room with no
        exit on the opposite side (e.g. "(w,n,s)", no east) extends this
        side past radius-2 with the row width freed up by the empty side,
        and a real mob showed up there. So this keeps walking - depth 1+
        all fold into 'far', with a mob/player signal at any of those
        depths beating a plain empty one found at another depth (a mob
        three rooms out is still worth biasing toward; there's no reason
        to let a closer empty reading hide it). A "#" at any depth ends
        the walk and marks a confirmed charted dead end; any other
        non-cell character (blank padding, or running off the line) ends
        it with deadend left False. Returns None if nothing usable was
        found on this side at all."""
        near = far = None
        deadend = False
        depth = 0
        while True:
            pos = idx + sign * 2 * (depth + 1)
            if not (0 <= pos < len(clean)):
                break
            ch = clean[pos]
            if ch == "#":
                deadend = True
                break
            if ch != "O" and ch not in "123456789*":
                break
            kind = self._mm_classify(ch, spans, pos)
            if depth == 0:
                near = kind
            elif far is None or self._MM_KIND_RANK[kind] > \
                    self._MM_KIND_RANK[far]:
                far = kind
            depth += 1
        if near is None and far is None and not deadend:
            return None
        return self._MMCell(near, far, deadend)

    def _mm_scan_line(self, spans, clean):
        """Feed one room-display line through the minimap cross parser.
        West/east come straight off the @ row (read outward in both
        directions, radius-1 then radius-2); north/south are the nearest
        two lone "-X-" rows immediately before/after it (shape-matched, not
        a fixed line offset, since the cross can render 4 or 5 columns
        wide). See docs/superpowers/specs/2026-06-18-hunt-minimap-design.md
        (radius-1 design) - radius-2 + the "#" dead-end marker extend it.
        Vertical (N/S) dead-end detection is deliberately not attempted: no
        captured example confirms where/whether "#" renders there, so N/S
        cells always report deadend=False (unknown, never wrongly so)."""
        idx = clean.find("@")
        if idx >= 0:
            # A missing exit renders as blank, not a dash (no "-" there at
            # all) - so west/east are each gated on their OWN dash, not on
            # each other. This must trigger on '@' alone, not "and has a
            # dash on at least one side": a room with no e/w exits at all
            # (e.g. "(n,s)") has @ flanked by blank on both sides, and
            # still needs this branch to run so north's pending capture
            # gets drained into _bot_minimap and south gets (re-)armed for
            # *this* room - otherwise both stayed stuck on whatever the
            # previous room (that did have an e/w exit) last left there.
            has_w = idx > 0 and clean[idx - 1] == "-"
            has_e = idx < len(clean) - 1 and clean[idx + 1] == "-"
            if has_w:
                w = self._mm_scan_side(clean, spans, idx, -1)
                if w is not None:
                    self._bot_minimap["w"] = w
            if has_e:
                e = self._mm_scan_side(clean, spans, idx, +1)
                if e is not None:
                    self._bot_minimap["e"] = e
            pend = [p for p in self._mm_pending if p[0] == idx]
            if pend:
                col, ch, sp = pend[-1]
                near = self._mm_classify(ch, sp, col)
                far = None
                if len(pend) > 1:
                    col2, ch2, sp2 = pend[-2]
                    far = self._mm_classify(ch2, sp2, col2)
                if near is not None or far is not None:
                    self._bot_minimap["n"] = self._MMCell(near, far, False)
            self._mm_pending = []
            self._mm_south_col = idx
            self._mm_south_count = 0
            return
        m = self._MM_SINGLE_RE.match(clean)
        if m:
            col = m.start(1)
            if self._mm_south_col is not None and col == self._mm_south_col \
                    and self._mm_south_count < 2:
                kind = self._mm_classify(m.group(1), spans, col)
                slot = "near" if self._mm_south_count == 0 else "far"
                cell = self._bot_minimap.get(
                    "s", self._MMCell(None, None, False))
                self._bot_minimap["s"] = cell._replace(**{slot: kind})
                self._mm_south_count += 1
                if self._mm_south_count >= 2:
                    self._mm_south_col = None
            elif self._mm_south_col is None:
                self._mm_pending = (
                    self._mm_pending + [(col, m.group(1), spans)])[-2:]

    def _bot_pick_move_mapless(self):
        """Plain mapless wander: pick a random direction from the CURRENT
        room's live exit list (self.exits, kept fresh every room regardless
        of charting), excluding the exact opposite of the last direction
        moved when another option exists (the closest mapless equivalent of
        the charted picker's anti-backtrack rule - there's no vnum here to
        compare against). Returns None if there are no exits at all (a real
        dead end, not a charting gap)."""
        exits = list(self.exits or [])
        if self._bot_fence_vnum and self._sql_cur_vnum == self._bot_fence_vnum:
            exits = [d for d in exits if d != self._bot_fence_dir]
        if not exits:
            return None
        reverse = _DIR_OPPOSITE.get(self._bot_last_dir)
        forward = [d for d in exits if d != reverse]
        pool = forward or exits
        return random.choice(pool)

    def _bot_send_move_mapless(self, direction):
        self._bot_last_dir = direction
        self.send_line(direction)

    def _bot_pick_move(self):
        """A random charted exit whose destination is in the hunt area,
        preferring not to immediately backtrack. Skips timed (wait>0) and
        unmapped (to_vnum NULL) exits. Hunt first walks to the nearest
        known spawn room it has not visited this run (_hunt_spawn_step)."""
        v = self._sql_cur_vnum
        cands = self._bot_move_cands(v)
        if not cands:
            return None
        self._hunt_spawn_routing = False
        if self._bot_mode == "hunt":
            step = self._hunt_spawn_step(v, cands)
            if step is not None:
                self._hunt_spawn_routing = True
                return step
        forward = [e for e in cands if e["to_vnum"] != self._bot_prev_vnum]
        pool = forward or cands
        if self._bot_mode != "hunt" or not self._bot_minimap:
            return random.choice(pool)
        weights = [self._mm_move_weight(e["direction"]) for e in pool]
        return random.choices(pool, weights=weights)[0]

    def _bot_move_cands(self, v):
        """The exits of room `v` the bot may take: charted, untimed, into
        the hunt area, and the flat/Fence limits."""
        cands = []
        for e in self.mapdb.iter_exits(v):
            to = e["to_vnum"]
            if to is None or e["wait_seconds"]:
                continue
            if self._bot_area_of(to) != self._bot_area_id:
                continue
            # A Fence run is level-locked by definition ("I only want to
            # kill HERE"): another level usually means another difficulty
            # band, which means changing your setup. So Fence implies
            # `flat` for its whole duration - u/d and every named exit
            # (enter/leave/shadows) are out. The persisted hunt_flat
            # toggle is NOT touched; the lock belongs to the run.
            if self._bot_mode == "hunt" \
                    and (self.hunt_flat or self._bot_fence_vnum) \
                    and e["direction"] not in self.CARDINAL_DIRS:
                continue
            cands.append(e)
        if self._bot_fence_vnum and v == self._bot_fence_vnum:
            # `Fence <dir>`: the one exit of this room we never take.
            cands = [e for e in cands if e["direction"] != self._bot_fence_dir]
        return cands

    def _hunt_spawn_step(self, v, cands):
        """First exit toward the nearest proven spawn room (spawn_obs
        respawns >= 1) of a mob Hunt wants, that this run has not visited
        yet - over the same exits Hunt may take, so the walk never leaves
        the area or breaks flat/Fence. None: no such room is reachable,
        and the caller falls back to the usual pick."""
        self._hunt_spawn_done.add(v)
        db = self._spawn_db()
        if db is None:
            return None
        try:
            rows = db.spawn_rooms(self._bot_area_id)
        except sqlite3.Error:
            return None
        goals = {}
        for r in rows:
            if r["vnum"] not in self._hunt_spawn_done \
                    and self._bot_wants(r["display"]):
                goals.setdefault(r["vnum"], r["display"])
        if not goals:
            return None
        first, dist, queue = {}, {v: 0}, deque()
        for e in cands:
            if e["to_vnum"] not in dist:
                first[e["to_vnum"]] = e
                dist[e["to_vnum"]] = 1
                queue.append(e["to_vnum"])
        while queue:
            u = queue.popleft()
            if u in goals:
                if self._hunt_spawn_goal != u:
                    self._hunt_spawn_goal = u
                    self.write_local(
                        f"[hunt] heading for known spawn [{u}] "
                        f"({goals[u]}) - {dist[u]} step(s).", "#6699cc")
                return first[u]
            for e in self._bot_move_cands(u):
                w = e["to_vnum"]
                if w not in dist:
                    dist[w] = dist[u] + 1
                    first[w] = first[u]
                    queue.append(w)
        return None

    # mob cell (near or far - same weight, no distance tiering): walk toward
    # it. player cell: Hunt already eats a wasted step skipping a non-party
    # player on arrival, so don't walk into one on purpose. Confirmed dead
    # end with nothing at any captured depth: deprioritized, but never to
    # zero (random.choices errors on all-zero weights, and this format-sniff
    # is fragile enough that a hard exclusion would be unsafe - it stays
    # selectable as a last resort). No data (None - includes u/d/diagonals,
    # which this minimap never reports): unchanged neutral pick.
    _MM_KIND_WEIGHTS = {"mob": 6.0, "player": 0.25}
    _MM_DEADEND_EMPTY_WEIGHT = 0.15

    def _mm_move_weight(self, direction):
        cell = self._bot_minimap.get(direction)
        if cell is None:
            return 1.0
        for kind in (cell.near, cell.far):      # near wins over far
            if kind in self._MM_KIND_WEIGHTS:
                return self._MM_KIND_WEIGHTS[kind]
        if cell.deadend and cell.near is None and cell.far is None:
            return self._MM_DEADEND_EMPTY_WEIGHT
        return 1.0

    def _hunt_settle_s(self):
        return max(0.5, self.setting("hunt_settle_ms", 1800) / 1000.0)

    def _hunt_watch_line(self):
        """The room's mob line naming the `Hunt <target> <watch>` watch mob,
        or None. Reads ONLY the italic look_monster lines - the authoritative
        'this is a mob standing here' signal - so a tell, a chat line or a
        room description mentioning the name can't false-alarm the stop.
        Word-boundary match, so 'eihwaz' won't fire on 'eihwazian'."""
        if not self._hunt_watch:
            return None
        rx = re.compile(r"\b" + re.escape(self._hunt_watch) + r"\b", re.I)
        for line in self._bot_mob_lines:
            if rx.search(line):
                return line
        return None

    def _hunt_watch_alert(self, line):
        """Loud stop: the point of a watch target is a rare spawn the user may
        be away from the keyboard for. Same channel as a reminder / incoming
        tell (bar + tell_sound), plus the ntfy push so it reaches the phone -
        no-op when ntfy_topic isn't configured. Caller stops the bot."""
        found = line.strip()
        bar = "/" * 60
        self.write_local("", "#ffcc44")
        self.write_local(bar, "#ffcc44")
        self.write_local(f"HUNT: '{self._hunt_watch}' SPOTTED: {found}",
                         "#ffcc44")
        self.write_local(bar, "#ffcc44")
        self.write_local("", "#ffcc44")
        play_sound(self.setting("tell_sound", "beep"))
        self._push_ntfy_tell(f"[{self.character}] hunt: "
                             f"'{self._hunt_watch}' spotted - {found}")
        self._bot_stop(f"'{self._hunt_watch}' is here - stopped in place")

    def _hunt_try_attack(self):
        """Engage a mob in the current room. Returns True if an attack was
        sent (caller waits to see if combat starts), False if there was
        nothing to attack (caller moves on).

        Primary path: the guild's `autoattack_command` setting (e.g. Gentech
        'autokill') - one command that targets whatever's in the room; we let
        in_combat tell us if it took. If the setting contains the token '{t}'
        (e.g. bards 'cacophony {t}', jedi 'focus force taunt on {t}'), it needs
        an explicit target: we take a kill keyword from the italic (look_monster)
        mob line, and if none can be found there's nothing to attack. Fallback
        (setting empty): `kill <keyword>` on that same keyword. Called only when
        a mob marker is present, so the keyword comes from a known mob line."""
        aa = (self.setting("autoattack_command", "") or "").strip()
        if aa and self._hunt_filter and "{t}" not in aa:
            # Targeted hunt on a guild whose autoattack self-targets (e.g.
            # gentech 'autokill', monks 'akill'): sending it would attack
            # whatever's in the room, which is exactly what the filter is
            # there to prevent. Name the target explicitly instead - the
            # MUD's "There is no <target> here." then moves us on.
            self._hunt_kw = self._hunt_filter
            self.send_line(f"kill {self._hunt_filter}")
            return True
        if aa:
            if "{t}" in aa:
                kw = self._hunt_filter or self._bot_kill_keyword()
                if not kw:
                    return False
                self._hunt_kw = kw
                self.send_line(aa.replace("{t}", kw))
            else:
                self._hunt_kw = None    # self-targeting: no keyword to whiff
                self.send_line(aa)
            return True
        kw = self._hunt_filter or self._bot_kill_keyword()
        if kw:
            self._hunt_kw = kw
            self.send_line(f"kill {kw}")
            return True
        return False

    def _hunt_note_no_target(self, clean):
        """The MUD says the keyword we just swung at isn't here. Believe it
        on the first try - mark the room mobless and let the tick roam on -
        instead of burning the whole whiff budget waiting out the engage
        grace five times.

        This used to be gated on self._hunt_filter, so it only ever fired
        for a keyword the USER typed. A keyword we derived from the mob line
        was never believed, which is how `Hunt nw` beside `Oladus the Blind.`
        sent `kill blind` against "There is no blind here." indefinitely
        (3s, 2026-09-09) - the whiff budget resets on every room entry, so
        the roam kept coming back and starting the five over again."""
        if not self._bot_on or not self._hunt_attacked:
            return
        low = clean.lower()
        kw = self._hunt_filter or self._hunt_kw
        # "There is nothing to attack!" answers a self-targeting autoattack
        # (angel `kill first`), which has no keyword to whiff (3s,
        # 2026-12-14: the mob walked out between the look and the swing).
        if "there is nothing to attack" not in low and (
                not kw or f"there is no {kw.lower()}" not in low):
            return
        self._bot_room_mob = False
        self._hunt_attacked = False
        self._bot_reschedule(0)

    def _bot_kill_keyword(self):
        """A kill keyword for the mob in the room. Prefers the italic
        (look_monster) lines captured this room - we KNOW those are mobs - and
        falls back to the legacy room-text heuristic if those came up empty."""
        for line in self._bot_mob_lines:
            kw = self._keyword_from_mob_line(line)
            if kw:
                return kw
        return self._hunt_parse_target()

    # Words that begin a POST-noun modifier in a creature's short description,
    # so the kill keyword is the noun just BEFORE them. Prepositions /
    # relativizers + the participles MUDs commonly use for "doing X". NOT
    # "and" - that joins adjectives ("a cute and fuzzy squirrel" -> squirrel).
    _MOB_NOUN_STOPWORDS = frozenset("""
        of in on at with from to near by behind beside beneath under over
        around against upon inside outside atop that who which whom whose here
        is are was were be been being
        holding wielding carrying wearing bearing testing examining guarding
        standing sitting lying kneeling leaning looking watching sleeping
        resting working eating drinking fighting riding floating hovering
        blocking patrolling wandering reading writing talking praying chanting
        muttering grumbling snarling growling prowling searching digging
        waiting hanging crawling perched covered made wrapped dressed clad
    """.split())

    def _keyword_from_mob_line(self, line):
        """Kill keyword from a known mob line: the noun at the END of the
        leading noun phrase (after a leading article, before any post-noun
        modifier). Drops bracket tags ('[wounded]'). So 'A cute and fuzzy
        Squirrel.' -> 'squirrel', while 'A scientist testing blunt prototypes
        [scratched].' -> 'scientist' (stops at the participle 'testing'). The
        old 'first word' rule mis-fired on adjective-prefixed mobs."""
        s = re.sub(r"\[[^\]]*\]", "", line).strip().rstrip(".")
        words = [w for w in (t.strip(",.;:") for t in s.split()) if w]
        if words and words[0].lower() in ("a", "an", "the", "some"):
            words = words[1:]
        if not words:
            return None
        # '<Name> the <Epithet>' is a proper name, so the head noun is the
        # word BEFORE the 'the' - the opposite of the last-noun rule below.
        # ('Oladus the Blind.' -> oladus, not blind; live 3s 2026-09-09,
        # where `kill blind` drew "There is no blind here.")
        #
        # ONLY at index 1, i.e. 'the' directly after the name. Any later
        # 'the' belongs to a trailing prepositional phrase, where the rule
        # below already gets it right - matching those would turn every
        # 'Warlord of the Monkey.' in Celestial Zodiacs into 'of'.
        if len(words) > 2 and words[1].lower() == "the":
            return words[0].lower()
        keep = []
        for w in words:
            if w.lower() in self._MOB_NOUN_STOPWORDS:
                # A stopword only ends the noun phrase when we've already
                # banked a noun ('scientist testing ...' -> scientist). When
                # it LEADS the phrase ('a wandering tourist', 'a prowling
                # cat') it's an adjective, not a 'doing X' verb - skip it and
                # keep scanning for the real noun.
                if keep:
                    break
                continue
            keep.append(w)
        kw = keep[-1] if keep else (words[-1] if words else None)
        return kw.lower() if kw else None

    # Default room-creature line patterns (group 1 = the kill keyword), the
    # fallback when no look_monster marker line was captured. Override per
    # cascade with setting "mob_line_patterns" (list of regex, group 1 = kw).
    DEFAULT_MOB_PATTERNS = [
        r"^(?:A|An|The|Some)\s+.*?\b(\w+)\s+(?:is|are)\b.*\bhere\b",
    ]

    def _hunt_parse_target(self):
        """Best-effort: scan the buffered room text for a mob and return a
        kill keyword, or None. UNVERIFIED format - see DEFAULT_MOB_PATTERNS."""
        pats = self.setting("mob_line_patterns") or self.DEFAULT_MOB_PATTERNS
        compiled = []
        for p in pats:
            try:
                compiled.append(re.compile(p, re.I))
            except re.error:
                pass
        undead = getattr(self, "_necro_follower", "")
        for line in self._hunt_lines:
            if undead and undead in line.lower():
                continue                    # our own raised follower
            for rx in compiled:
                m = rx.search(line)
                if m and m.group(1):
                    return m.group(1).lower()
        return None

    @staticmethod
    def _edge_cmds(e):
        """One exit -> the command(s) to traverse it: setup_command (if any)
        then the special command or the bare direction. Mirrors
        _sql_move_plan / speedrun_string."""
        out = []
        if e["setup_command"]:
            out.append(e["setup_command"])
        direction, cmd = e["direction"], e["command"]
        out.append(cmd if (cmd and cmd != direction) else direction)
        return out

    def _bot_send_move(self, e):
        for c in self._edge_cmds(e):
            self.send_line(c)

    def _bot_stop_in_place(self, reason):
        """Mapless equivalent of walking home: there's no verified path back
        to anywhere (the temp-map's reciprocal edges, where one even exists,
        are an assumption, not a proof - see the design doc), so the safest
        thing on a deadman trip or the no-combat limit is to just stop right
        here rather than guess a route. Combat is never abandoned mid-fight -
        callers only invoke this once self.in_combat is already False."""
        self._bot_stop(f"{reason} (mapless - stopped in place, no map to "
                       "walk home through)")

    def _bot_home_step(self):
        """Walk-home return (deadman trip, or Hunt's area-cleared limit):
        re-pathfind to the start room each step (so a fight or any drift
        can't strand us) and send ONE edge. Uses _raw_send to bypass the
        deadman send-gate - this bounded walk-home is the sanctioned
        exception to deadman, not continuous botting. Pauses for combat,
        stops once home / if no path. _bot_home_reason (set by whichever
        trigger armed _bot_homing) supplies the stop message."""
        self._bot_job = None
        if not (self._bot_on and self._bot_homing):
            return
        if not (self.conn and self.conn.alive):
            self._bot_stop("disconnected during return"); return
        if self.in_combat:
            self._bot_job = self.root.after(1000, self._bot_home_step)
            return
        cur, home = self._sql_cur_vnum, self._bot_start_vnum
        if cur is None:
            self._bot_job = self.root.after(1500, self._bot_home_step)
            return
        if home is None or cur == home:
            self._bot_stop(self._bot_home_reason or "back at start room")
            return
        edges = self.mapdb.find_path(cur, home)
        if not edges:
            self._bot_stop(self._bot_home_reason or
                           f"no path back to start from {cur}")
            return
        for c in self._edge_cmds(edges[0]):
            self._raw_send(c)                   # bypasses the deadman gate
        self._bot_home_from = cur               # arriving elsewhere steps on
        self._bot_job = self.root.after(
            int(self._bot_move_s() * 1000), self._bot_home_step)

    # ---- Cube: walk the masked-exit cubes by room number ---------------
    # The exits there are thisway/thatway/... masks, assigned PER ROOM and
    # reshuffled weekly; room numbers are honest. katmud_lib/cube.py holds
    # the map and the plan; this is the walker: one step, wait for the
    # room, wait out any fight and the post-kill hold, step again.
    # A refused step: the cubes' "There is no reason to 'thatway' here."
    # and the 9th plane's "You cannot go east." (full direction name).
    CUBE_REFUSED_RE = re.compile(r"There is no reason to '(\w+)' here"
                                 r"|You cannot go (\w+)")
    CUBE_LONG_DIRS = {"n": "north", "s": "south", "e": "east", "w": "west"}

    def _cube_load(self):
        if self._cube_map is None:
            data, err = paths.load_json(paths.cube_map_file(self.mud))
            self._cube_map = cube.CubeMap.from_json({} if err else data)
        elif not isinstance(self._cube_map, cube.CubeMap):
            # built by the class from before a #hotswap: rebuild it on the
            # reloaded one, or every new method on it fails silently
            self._cube_map = cube.CubeMap.from_json(self._cube_map.to_json())
        return self._cube_map

    def _cube_save(self):
        try:
            paths.save_json(paths.cube_map_file(self.mud),
                            self._cube_map.to_json())
        except OSError as e:
            self.write_local(f"[cube] map save failed: {e}", "#cc6666")

    def _cube_on_room(self, num, name, exits):
        """Every Room.Info: learn masked rooms (walking by hand teaches the
        map too) and every room while Cube runs, resolve the walker's
        pending step, and stop it on a room not named like the one Cube
        started in, or at a portal it has not stopped at before (the 6th
        plane's way down - it never steps through one itself)."""
        self._cube_last = (num, name, exits)
        masked = cube.is_masked(exits)
        learning = masked or self._cube_on
        reshuffled = False
        if learning:
            reshuffled = self._cube_load().observe(num,
                                                   cube.walk_exits(exits))
        p = self._cube_pending
        if self._cube_on and p and num != p[0]:
            reshuffled |= self._cube_load().learn(p[0], p[1], num)
            self._cube_pending = None
            self._cube_arrived = time.time()
            self._cube_wait_t0 = None
            self._cube_swung = False
            self._cube_seen.add(num)
        if "portal" in exits and num not in self._cube_load().portals:
            self._cube_map.portals.add(num)
            learning = True
        if learning:
            self._cube_save()
        if not self._cube_on:
            return
        if reshuffled:
            self.write_local("[cube] the exits no longer match the saved "
                             "map - the masks were reshuffled, relearning.",
                             "#ffaa33")
        if self._cube_goal is not None:
            self._cube_reschedule(1.0)          # `Cube to`: the tick decides
            return
        # A search (`Cube find`) walks through differently named rooms
        # (the woman's "The Chamber of Agony" on the 9th plane).
        if self._cube_find is None and                 self._cube_base(name) != self._cube_name:
            self._cube_stop(f"reached '{name}' [{num}]")
            play_sound(self.setting("tell_sound", "beep"))
            return
        if "portal" in exits and num not in self._cube_portals:
            self._cube_portals.add(num)
            self._cube_stop(f"found a portal at [{num}] - Cube again to "
                            "keep looking past it")
            play_sound(self.setting("tell_sound", "beep"))
            return
        # The way out of the cubes is a masked room with ONE exit (3s,
        # 2026-10-10: 22280, six moves past the sign). The map also holds
        # a second one (22305), so each stops Cube once, like a portal.
        ends = self._cube_ends
        if self._cube_find is None and masked and len(exits) == 1 \
                and num not in ends:
            ends.add(num)
            self._cube_stop(f"one-exit room at [{num}] - Cube again to keep "
                            "looking past it")
            play_sound(self.setting("tell_sound", "beep"))
            return
        # Room.Contents ticks us the moment it lands; this is the fallback
        self._cube_reschedule(1.0)

    @staticmethod
    def _cube_base(name):
        """'Swirling Mists - With A Big Sign' -> 'Swirling Mists': on 3s the
        sign sits in cube 3's CENTER, a cube room like the rest."""
        return name.split(" - ")[0].strip()

    def _cube_scan_line(self, clean):
        # `Cube find <word>` also reads the room text: with brief mode off a
        # long description names the River Styx and nothing else does.
        want = self._cube_find
        if isinstance(want, str) and want and want in clean.lower():
            here = self._cube_last[0] if self._cube_last else "?"
            self._cube_stop(f"saw '{want}' at [{here}]: {clean.strip()[:70]}")
            play_sound(self.setting("tell_sound", "beep"))
            return
        m = self.CUBE_REFUSED_RE.search(clean)
        p = self._cube_pending
        word = m and (m.group(1) or m.group(2)).lower()
        if m and p and word in (p[1], self.CUBE_LONG_DIRS.get(p[1])):
            self._cube_load().dead(p[0], p[1])
            self._cube_save()
            self._cube_pending = None
            self._cube_reschedule(0.3)

    def _cube_reschedule(self, secs):
        if self._cube_job:
            self.root.after_cancel(self._cube_job)
        self._cube_job = self.root.after(int(secs * 1000), self._cube_tick)

    def _cube_tick(self):
        self._cube_job = None
        if not self._cube_on:
            return
        if not (self.conn and self.conn.alive):
            self._cube_stop("disconnected"); return
        if self.deadman_tripped:
            self._cube_stop("deadman tripped - stopped in place"); return
        now = time.time()
        if self._cube_pending:
            if now - self._cube_pending[2] > 8:
                self._cube_stop("no answer to the last move"); return
            self._cube_why = "waiting for the last move to land"
            self._cube_reschedule(0.5); return
        # fights: wait them out, then the post-kill hold, then resume
        if self.in_combat:
            if not self._cube_fought:
                self._cube_fight_t0 = now
            self._cube_fought = True
            self._cube_wait_t0 = None       # the next devil gets a fresh wait
            self._cube_swung = False
            self._cube_why = "in combat"
            self._cube_reschedule(1.0); return
        if self._cube_fought:
            self._cube_fought = False
            # The post-kill hold only after an actual kill: a devil that
            # engaged and broke off (logs/din-20261010.log [22252]) left
            # revalrie's resume line never coming, and the hold sat out
            # its whole timeout.
            if self._last_kill_at >= self._cube_fight_t0:
                self._cube_combat_end = now
                self._arm_post_kill_resume()
                self._cube_reschedule(self._bot_postcombat_s()); return
        if (now - self._cube_combat_end < self._bot_postcombat_s()
                or self._post_kill_holding()):
            self._cube_why = "post-kill hold (corpse routine / revalrie)"
            self._cube_reschedule(0.5); return
        # Room.Contents (the mobs) lands just after Room.Info and ticks us
        # itself (gmcp_room_contents); this is only the fallback if it never
        # comes.
        if not getattr(self, "_gmcp_room_seen", False) \
                and now - self._cube_arrived < 1.0:
            self._cube_why = "waiting for the room's Room.Contents"
            self._cube_reschedule(1.0 - (now - self._cube_arrived)); return
        # Everything in the cubes is aggro: a devil here means a fight is
        # coming, so wait for it rather than leave and get hunted. Room.Death
        # counts each one out. Safety net for one that never swings: attack
        # it after 5s, and if that starts nothing either, move on.
        hostile = [n for n in self._gmcp_room_monsters
                   if self._bot_name_hostile(n)]
        if hostile:
            if self._cube_wait_t0 is None:
                self._cube_wait_t0 = now
            if now - self._cube_wait_t0 < 5.0:
                self._cube_why = f"waiting for {hostile[0]} to attack"
                self._cube_reschedule(0.5); return
            if not self._cube_swung:
                self._cube_swung = True
                self._cube_wait_t0 = now
                kw = (self._keyword_from_mob_line(hostile[0])
                      or hostile[0].split()[-1])
                self.write_local(f"[cube] {hostile[0]} has not attacked - "
                                 f"kill {kw}", "#66aacc")
                self.send_line(f"kill {kw}")
                self._cube_reschedule(0.5); return
            self.write_local(f"[cube] {hostile[0]} never fought - moving "
                             "on.", "#cc9933")
        self._cube_why = ""
        cur = self._cube_last[0]
        if self._cube_goal is not None:
            path = self._cube_load().route(cur, self._cube_goal)
            if path == []:
                self._cube_stop(f"arrived at [{cur}]")
                play_sound(self.setting("tell_sound", "beep"))
                return
            if path is None:
                self._cube_stop(f"no known route from [{cur}] to "
                                f"[{self._cube_goal}]"); return
            mask, why = path[0], f"to [{self._cube_goal}], {len(path)} left"
        else:
            plan = self._cube_load().plan(cur)
            if plan is None and self._cube_find:
                # a search keeps going: walk the known rooms not yet seen
                # this run, so their descriptions get read
                step = self._cube_map.tour(cur, self._cube_seen)
                plan = step and (step[0], f"revisit [{step[1]}]")
            if plan is None:
                self._cube_stop("nothing left to explore from here"); return
            mask, why = plan
        self._cube_pending = (cur, mask, now)
        self.write_local(f"[cube] [{cur}] {mask} ({why}) - "
                         f"{len(self._cube_map.rooms)} rooms known",
                         "#66aacc")
        self.send_line(mask)
        self._cube_reschedule(0.5)

    def _cube_stop(self, why):
        self._cube_on = False
        self._cube_goal = None
        self._cube_find = None
        self._cube_pending = None
        if self._cube_job:
            self.root.after_cancel(self._cube_job)
            self._cube_job = None
        self.write_local(f"[cube] stopped: {why}.", "#ffaa33")

    def cmd_cube(self, arg):
        """`Cube`: walk the masked-exit cubes by room number, pausing for
        fights, until a room that is not one of them. `Cube off` stops,
        `Cube reset` forgets the saved map, `Cube status` reports."""
        arg = arg.strip().lower()
        if arg in ("off", "stop"):
            if self._cube_on:
                self._cube_stop("off")
            return
        if arg == "retry":
            n = self._cube_load().forget_dead_ends()
            self._cube_save()
            self.write_local(f"[cube] {n} exits that went nowhere (or were "
                             "refused) will be tried again.", "#66aacc")
            return
        if arg == "reset":
            self._cube_map = cube.CubeMap()
            self._cube_save()
            self.write_local("[cube] saved map cleared.", "#66aacc")
            return
        if arg == "status":
            m = self._cube_load()
            if not self._cube_portals <= m.portals:
                m.portals |= self._cube_portals
                self._cube_save()
            portals = ", ".join(f"[{p}]" for p in sorted(m.portals))                 or "none yet"
            self.write_local(
                f"[cube] {'running' if self._cube_on else 'off'}; "
                f"{len(m.rooms)} rooms known; here: "
                f"{self._cube_last[0] if self._cube_last else '?'}; "
                f"portal rooms: {portals}"
                + (f"; waiting: {self._cube_why}"
                   if self._cube_on and self._cube_why else ""), "#66aacc")
            return
        goal = find = None
        if arg.startswith("find "):
            find = arg[5:].strip()
        elif arg.startswith("to"):
            try:
                goal = int(arg[2:].strip().strip("[]"))
            except ValueError:
                self.write_local("[cube] usage: Cube to <room number>",
                                 "#cc6666")
                return
        elif arg not in ("", "on"):
            self.write_local("[cube] usage: Cube [to <room>|off|reset|"
                             "status]", "#cc6666")
            return
        last = self._cube_last
        if not last:
            self.write_local("[cube] no room seen yet - move or look first.",
                             "#cc9933")
            return
        if "portal" in last[2]:
            self._cube_portals.add(last[0])     # already found: look past it
        if cube.is_masked(last[2]) and len(last[2]) == 1:
            self._cube_ends.add(last[0])        # same for a one-exit room
        # the start room was seen before Cube ran (only masked rooms are
        # learned passively), so seed it
        self._cube_load().observe(last[0], cube.walk_exits(last[2]))
        self._cube_load()
        self._cube_on = True
        self._cube_goal = goal
        self._cube_find = find or None
        self._cube_seen = {last[0]}
        self._cube_name = self._cube_base(last[1])
        self._cube_pending = None
        self._cube_fought = False
        self._cube_combat_end = 0.0
        self._cube_arrived = time.time()
        if goal is not None:
            self.write_local(f"[cube] walking from [{last[0]}] to [{goal}] "
                             "by known exits. Cube off / Esc to stop.",
                             "#66aacc")
            self._cube_reschedule(0)
            return
        self.write_local(f"[cube] exploring from [{last[0]}] - stops at any "
                         f"room not named '{self._cube_name}'. Cube off / "
                         "Esc to "
                         "stop.", "#66aacc")
        # one-exit rooms the saved map already knows: no need to explore
        known = []
        for r, ex in sorted(self._cube_map.rooms.items()):
            if r != last[0] and len(ex) == 1 and cube.is_masked(ex):
                path = self._cube_map.route(last[0], r)
                if path:
                    known.append(f"[{r}] {len(path)} moves")
        if known:
            self.write_local("[cube] one-exit rooms already mapped: "
                             + ", ".join(known) + " - `Cube to <room>` "
                             "walks there.", "#66aacc")
        self._cube_reschedule(0)

    def cmd_chaossea(self, arg):
        a = arg.strip().lower()
        if a in ("off", "stop", "halt"):
            if self._chaossea_on:
                self._chaossea_stop("stopped")
            else:
                self.write_local("Chaossea is not running.", "#cc9933")
            return
        if a == "clear":
            # The maze regenerates between visits (leave to train skills,
            # come back), so the temp map from the last trip is garbage.
            # Wipe it and re-seed from the room we stand in - WITHOUT
            # restarting the run: mode and found-item progress (charm/cube
            # are real inventory) survive, unlike a stop/start.
            self._chaossea_clear_map()
            if self._chaossea_on:
                self.write_local(
                    "[chaossea] temp map cleared - re-mapping from this "
                    "room.", "#66cc66")
                self.send_line(self.setting("bot_refresh_command", "glance"),
                               gated=False)
                self._chaossea_reschedule(0.6)
            else:
                self.write_local(
                    "[chaossea] temp map cleared. (Starting Chaossea "
                    "clears it automatically too.)", "#aa88cc")
            return
        if self._chaossea_on:
            self.write_local(
                "Chaossea already running. Chaossea off to stop.",
                "#cc9933")
            return
        if a == "resume":
            self._chaossea_resume()
            return
        if a and a not in ("fight", "fighting"):
            self.write_local(
                "Chaossea [fight] | Chaossea resume | Chaossea clear | "
                f"Chaossea off - unrecognized arg '{a}'.", "#cc9933")
            return
        self._chaossea_start(fight_mode=a in ("fight", "fighting"))

    def _chaossea_clear_map(self):
        """Reset the temp map + room-cycle state to a fresh f00001 seeded
        at the CURRENT room. The single reset used by both `_chaossea_start`
        and `Chaossea clear` (a NORMAL re-entry lands in a regenerated
        maze) - one body, so a new per-run field can't be reset in one
        path and leak stale in the other (the bug class that bit this
        feature three times). Deliberately does NOT touch run identity
        (_chaossea_on / fight_mode / dm_paused) or found-item progress
        (has_charm / has_cube - real inventory, survives a map wipe)."""
        self._chaossea_map = {}
        self._chaossea_room_exits = {}
        # fake ids get reallocated after a wipe, so a stale checked set
        # would falsely mark brand-new rooms as already examined
        self._chaossea_rooms_checked = set()
        self._chaossea_cur = "f00001"
        self._chaossea_next_id = 1
        self._chaossea_last_dir = None
        self._chaossea_reset_cycle()

    def _chaossea_reset_cycle(self):
        """Reset only the VOLATILE state - what the loop is doing right
        now (room readiness, examine/engage progress, post-kill waits) -
        never what it has LEARNED (map/position/found items). Split out of
        _chaossea_clear_map so `Chaossea resume` can restart the loop while
        keeping the learned state."""
        self._chaossea_room_mobs = 0
        self._chaossea_mob_idx = 0
        self._chaossea_examine_buf = []
        self._chaossea_examine_pending = False
        self._chaossea_waiting_room = True
        self._chaossea_room_ready = False
        self._chaossea_room_mob = False
        self._chaossea_mob_lines = []
        self._chaossea_floor_wants = []
        self._chaossea_pre_move_room = None
        self._chaossea_got_ddd = False
        self._chaossea_pre_move_mobs = 0
        self._chaossea_pending_loot = None
        self._chaossea_was_fighting = False
        self._chaossea_post_kill_wait = False
        self._chaossea_room_done = False
        self._chaossea_engage_at = 0.0
        self._chaossea_engage_whiffs = 0
        self._chaossea_exits_retry = 0
        self._chaossea_skip_ddds = 0
        self._chaossea_room_entered_at = time.time()
        self._chaossea_cask_room = False
        self._chaossea_fin = None
        self._chaossea_fin_at = 0.0
        self._chaossea_fin_seq = 0
        self._chaossea_cask_opened = False

    # The cask/portal room ends the sea (fight mode; the 3s admins' Lera
    # autostepper, areas/chaossea.lua): its boss carries the "mutant" alias
    # too, so `kill mutant` takes it. Then `open cask` - coins go straight
    # to you, gear falls to the floor (logs/galdr-20261206.log:34078-34100)
    # - `get all`, re-read the floor with Room.Refresh, and only then
    # `enter portal`. Any doubt stops BEFORE the portal: loot is never
    # walked away from.
    CHAOSSEA_CASK = "cask of chaotic energy"
    CHAOSSEA_PORTAL = "glowing portal"
    CHAOSSEA_FIN_WAIT_S = 5.0

    def _chaossea_fin_scan_line(self, clean):
        if clean.strip().startswith("You open the cask!"):
            self._chaossea_cask_opened = True

    def _chaossea_finish(self):
        items = getattr(self, "_gmcp_room_items", set())
        now = time.time()
        if self._chaossea_fin is None:
            self.write_local("[chaossea] cask room cleared - opening the "
                             "cask.", "#66cc66")
            self._chaossea_fin = "opening"
            self._chaossea_fin_at = now
            self._chaossea_cask_opened = False
            if any(self.CHAOSSEA_CASK in i and "(looted)" in i
                   for i in items):
                self._chaossea_cask_opened = True   # already open: still pick up
            else:
                self.send_line("open cask")
            self._chaossea_reschedule(1.5)      # let the gear lines land
            return
        if self._chaossea_fin == "opening":
            if not self._chaossea_cask_opened:
                if now - self._chaossea_fin_at < self.CHAOSSEA_FIN_WAIT_S:
                    self._chaossea_reschedule(0.3); return
                self._chaossea_stop("the cask didn't open - stopping before "
                                    "the portal"); return
            self.send_line("get all")
            self._chaossea_fin = "checking"
            self._chaossea_fin_at = now
            self._chaossea_fin_seq = getattr(self, "_gmcp_contents_seq", 0)
            self.conn.send_gmcp(
                'Room.Refresh { "packages": [ "Room.Contents" ] }')
            self._chaossea_reschedule(0.3)
            return
        # checking
        if getattr(self, "_gmcp_contents_seq", 0) == self._chaossea_fin_seq:
            if now - self._chaossea_fin_at < self.CHAOSSEA_FIN_WAIT_S:
                self._chaossea_reschedule(0.3); return
            self._chaossea_stop(
                "couldn't re-check the floor (no Room.Refresh answer) - "
                "stopping before the portal; pick up any gear and 'enter "
                "portal' yourself"); return
        if getattr(self, "_gmcp_room_partial", False) is True:
            self._chaossea_stop(
                "the floor list came back cut short - stopping before the "
                "portal; pick up any gear and 'enter portal' yourself")
            return
        # Anything get all left (too heavy, ...) - not just names the cask
        # announced, so a naming mismatch can't hide loot. A Blood Eagle
        # rite's scene is scenery.
        left = sorted(i for i in items if self.CHAOSSEA_CASK not in i
                      and self.CHAOSSEA_PORTAL not in i and "corpse" not in i
                      and "ritual scene" not in i)
        if left:
            self._chaossea_stop("gear still on the floor: " + ", ".join(left)
                                + " - stopping before the portal"); return
        self.send_line("enter portal")
        self._chaossea_stop("sea done - looted the cask and entered the "
                            "portal")

    def _chaossea_start(self, fight_mode=False):
        self._chaossea_on = True
        self._chaossea_fight_mode = fight_mode
        self._chaossea_dm_paused = False
        self._chaossea_has_charm = False
        self._chaossea_has_cube = False
        self._chaossea_clear_map()
        if fight_mode:
            self.write_local(
                "[chaossea] fight mode - kills every mutant it meets, "
                "ignores drops, dives any 'down' exit on sight; at the end "
                "kills the boss, loots the cask and enters the portal. "
                "Chaossea off to stop. (Needs autocombat ON.)", "#66cc66")
        else:
            self.write_local(
                "[chaossea] hunting for a chaotic charm + cube of raw chaos "
                "- examines every mutant, fights the ones carrying a needed "
                "item (or that aggro/block you), retreats once both are "
                "found. Chaossea off to stop. (Needs autocombat ON.)",
                "#66cc66")
        self._chaossea_arm()

    def _chaossea_arm(self):
        """Shared start/resume tail: refuse under the chart gate, then
        kickstart with a display refresh. Every later room display is the
        natural reply to Chaossea's own previous move, but there is no
        previous move yet at start/resume - so without an explicit refresh
        it just sits waiting for a display that never spontaneously
        arrives (confirmed live: it took a manual glance to get it moving
        at all). Same fix Bot uses at its own start
        (_bot_enter_room(refresh=True))."""
        if self.map_backend == "sqlite" and self._sql_charting:
            self.write_local(
                "[chaossea] WARNING: charting mode is ON - Chaossea's "
                "movement commands will be buffered by the chart gate and "
                "nothing will happen. Turn charting off first (#chart off).",
                "#cc6666")
            self._chaossea_stop(); return
        self.send_line(self.setting("bot_refresh_command", "glance"),
                       gated=False)
        self._chaossea_reschedule(0.6)

    def _chaossea_resume(self):
        """`Chaossea resume` - restart the loop KEEPING the previous run's
        temp map, position, mode and found items. Exists for the
        train-skills round trip: `retreat from the sea` teleports out from
        the room you stand in, and with a cube `return to the sea`
        teleports back into THAT SAME room; mobs neither respawn nor
        wander, so the old map is still true and _chaossea_cur still names
        the room you're standing in. Only the volatile room-cycle state
        resets. Assumes you really did return to the room you left - a
        resume anywhere else corrupts the temp map (use Chaossea clear or
        a fresh start there instead)."""
        self._chaossea_on = True
        self._chaossea_dm_paused = False
        self._chaossea_last_dir = None  # don't 'avoid reversing' a stale dir
        self._chaossea_reset_cycle()
        mode = "fight" if self._chaossea_fight_mode else "item hunt"
        self.write_local(
            f"[chaossea] resuming {mode} with the previous temp map "
            f"({len(self._chaossea_map)} room(s) known) - assumes you're "
            "back in the room you left ('return to the sea'). Chaossea "
            "off to stop.", "#66cc66")
        self._chaossea_arm()

    def _chaossea_stop(self, why=""):
        self._chaossea_on = False
        if self._chaossea_job:
            self.root.after_cancel(self._chaossea_job)
            self._chaossea_job = None
        self.write_local(f"[chaossea] {why or 'off'}.", "#aa88cc")
        if self.map_backend == "sqlite":
            self.sql_set_status()   # unblock the map pane (guard was _chaossea_on)

    def _chaossea_reschedule(self, secs):
        if self._chaossea_job:
            self.root.after_cancel(self._chaossea_job)
        self._chaossea_job = self.root.after(
            int(secs * 1000), self._chaossea_tick)

    @staticmethod
    def _chaossea_mob_keyword(idx):
        """Every mob in Sea of Chaos IDs to the single keyword "mutant"
        regardless of its random short description - so
        targeting never needs per-mob name parsing, only an ordinal suffix
        to disambiguate more than one in a room. PROVISIONAL: the exact
        ordinal syntax this MUD expects ("mutant 2" vs "2.mutant" etc.) is
        unconfirmed - adjust this one spot once verified live."""
        return "mutant" if idx <= 1 else f"mutant {idx}"

    def _chaossea_wants(self, has_charm, has_cube):
        """Which items are still worth examining/fighting for, given what
        we already have."""
        want = []
        if not has_charm:
            want.append("a chaotic charm")
        if not has_cube:
            want.append("a cube of raw chaos")
        return want

    def _chaossea_next_examine(self):
        """Send the next unchecked mutant's `examine`, or - once every
        mutant in the room has been checked - decide the room is done and
        let the tick move to the next room."""
        self._chaossea_mob_idx += 1
        if self._chaossea_mob_idx > self._chaossea_room_mobs:
            self._chaossea_room_done = True
            self._chaossea_reschedule(0)
            return
        self._chaossea_examine_buf = []
        self._chaossea_examine_pending = True
        self._chaossea_examine_sent_at = time.time()
        self._chaossea_examine_last_line = 0.0
        kw = self._chaossea_mob_keyword(self._chaossea_mob_idx)
        if self.setting("chaossea_tick_debug"):
            self.write_local(
                f"[cs-exam] send idx={self._chaossea_mob_idx}/"
                f"{self._chaossea_room_mobs} kw={kw}", "#888888")
        self.send_line(f"examine {kw}")
        self._chaossea_reschedule(self._bot_safety_s())

    def _chaossea_next_kill(self):
        """Fight-mode equivalent of _chaossea_next_examine: no examine step
        at all, just attack the next unchecked mutant in ordinal order, or -
        once every mutant in the room is dead - mark the room done."""
        self._chaossea_mob_idx += 1
        if self._chaossea_mob_idx > self._chaossea_room_mobs:
            self._chaossea_room_done = True
            self._chaossea_reschedule(0)
            return
        self._chaossea_engage_mob(self._chaossea_mob_idx, [])

    def _chaossea_examine_scan_line(self, clean):
        if self._chaossea_examine_pending and self.in_combat:
            # The mutant attacked. Its reply has already landed, but combat
            # lines never stop arriving, so "settle" would never fire and
            # the buffer swallowed the whole fight (3 times, 10k+ lines in
            # logs/normal-20260923.log). Nothing to read it for: the fight
            # happens regardless, and the post-fight rescan picks up any
            # item it drops via _chaossea_floor_wants.
            self._chaossea_examine_pending = False
            self._chaossea_examine_buf = []
            if self.setting("chaossea_tick_debug"):
                self.write_local("[cs-exam] abandoned - a fight started",
                                 "#888888")
            return
        if self._chaossea_examine_pending:
            self._chaossea_examine_buf.append(clean)
            self._chaossea_examine_last_line = time.time()
            if self.setting("chaossea_tick_debug"):
                self.write_local(f"[cs-exam] +line: {clean}", "#888888")

    def _chaossea_finish_examine(self, via="prompt"):
        """The reply to an `examine` landed - decide what to do with
        this mutant from the accumulated text, then either attack it or
        move on to the next one in the room. `via` says what decided the
        reply was complete: "prompt" (a GA-driven prompt event - never
        happens on 3s, which sends no GA), "settle" (reply lines stopped
        arriving), or "timeout" (nothing arrived at all)."""
        self._chaossea_examine_pending = False
        if self.setting("chaossea_tick_debug"):
            self.write_local(
                f"[cs-exam] finish via={via} "
                f"lines={len(self._chaossea_examine_buf)}", "#888888")
        text = " ".join(self._chaossea_examine_buf).lower()
        want = self._chaossea_wants(self._chaossea_has_charm,
                                    self._chaossea_has_cube)
        carries = [item for item in want if item in text]
        if self.setting("chaossea_tick_debug"):
            self.write_local(f"[cs-exam] want={want} carries={carries}",
                             "#888888")
        if carries:
            self._chaossea_engage_mob(self._chaossea_mob_idx, carries)
            return
        self._chaossea_next_examine()

    def _chaossea_engage_mob(self, idx, carrying):
        """Attack the mutant at this ordinal; Task 9 handles the post-kill
        loot + goal update once combat clears (same in_combat gating the
        tick already does for every other bot in this client)."""
        self._chaossea_pending_loot = carrying
        self._chaossea_engage_at = time.time()
        self._chaossea_engage_whiffs = 0
        kw = self._chaossea_mob_keyword(idx)
        if self.setting("chaossea_tick_debug"):
            self.write_local(f"[cs-kill] engage idx={idx} "
                             f"carrying={carrying}", "#888888")
        self.send_line(f"kill {kw}")
        self._chaossea_reschedule(self._hunt_settle_s())

    def _chaossea_enter_room(self):
        self._chaossea_room_mob = False
        self._chaossea_mob_lines = []
        self._chaossea_floor_wants = []
        self._chaossea_room_mobs = 0
        self._chaossea_mob_idx = 0
        self._chaossea_examine_buf = []
        self._chaossea_examine_pending = False
        self._chaossea_room_ready = False
        self._chaossea_waiting_room = True
        self._chaossea_exits_retry = 0
        self._chaossea_room_entered_at = time.time()
        self._chaossea_reschedule(self._bot_safety_s())

    def _chaossea_on_prompt(self):
        if not self._chaossea_on:
            return
        if self._chaossea_skip_ddds > 0:
            return
        self._chaossea_room_displayed()

    def _chaossea_on_room_packet(self, has_exits=True):
        if self._chaossea_on:
            self._chaossea_got_ddd = True
            if self._chaossea_skip_ddds > 0:
                self._chaossea_skip_ddds -= 1
                self._chaossea_mob_lines = []
                self._chaossea_floor_wants = []
                self._chaossea_room_mob = False
                return
            self._chaossea_room_displayed(has_exits)

    def _chaossea_room_displayed(self, has_exits=True):
        if self._chaossea_waiting_room and not self._chaossea_room_ready:
            if not has_exits:
                # The Sea of Chaos collapses every room to one vnum, and
                # its DDD packets routinely omit the exits field entirely
                # (confirmed live - logs/normal-20260623.log:357,544) -
                # self.exits may still hold a stale, unrelated room's list
                # in that case (sql_follow_ddd's moved-detection can't
                # catch it here since the vnum never changes), so don't
                # let _chaossea_pick_move act on it.
                self._chaossea_exits_unknown_retry()
                return
            self._chaossea_room_ready = True
            # 'out' is excluded here too - see _chaossea_pick_move - so a
            # room bordering the zone exit doesn't look like it always has
            # something left to explore.
            self._chaossea_room_exits[self._chaossea_cur] = [
                d for d in self.exits if d != "out"]
            self._chaossea_render_map()
            # Don't snapshot room_mobs here: a glance's reply prints its
            # lone DDD BEFORE its room text (confirmed live - logs/
            # normal-20260703.log:35166-35170), so a count taken at the
            # DDD misses every mob a glance reveals - that's the start-
            # room mob-miss. Let the marker scan keep collecting for one
            # settle beat (waiting_room stays True until the tick runs);
            # the tick's fall-through takes the count.
            self._chaossea_reschedule(
                self.setting("chaossea_ready_settle_ms", 500) / 1000.0)

    def _chaossea_exits_unknown_retry(self):
        """Re-poke with 'look' and wait for a fresh response instead of
        trusting self.exits, bounded so a room that never reveals exits
        stops Chaossea cleanly rather than looping forever."""
        cap = int(self.setting("chaossea_exits_retry_cap", 5))
        if self._chaossea_exits_retry >= cap:
            self._chaossea_stop(
                "can't determine this room's exits - stuck (no exits in "
                f"{cap} attempts)")
            return
        self._chaossea_exits_retry += 1
        self.write_local(
            f"[chaossea] room gave no exits (attempt "
            f"{self._chaossea_exits_retry}/{cap}) - retrying with 'look'",
            "#cc9933")
        # 'look' re-triggers the italic-marker mob/player scan for this
        # room; clear what the failed attempt already collected so a
        # successful retry doesn't double-count mob lines.
        self._chaossea_room_mob = False
        self._chaossea_mob_lines = []
        self._chaossea_floor_wants = []
        self.send_line("look")
        self._chaossea_reschedule(self._bot_safety_s())

    def _chaossea_scan_markers(self, spans, clean):
        if "a glowing portal (swirling chaotically)" in clean.lower():
            if self._chaossea_fight_mode:
                # The sea's end: fight its boss here, then loot and leave
                # (_chaossea_finish). Never walk on from this room.
                self._chaossea_cask_room = True
                return
            self._chaossea_stop("reached the boss/treasure room (glowing portal) - stopping")
            return
        if clean.lower().startswith("a cask of chaotic energy"):
            self._chaossea_cask_room = True
            return
        # A wanted item lying on the floor ("A chaotic charm.", or with a
        # stack count "A cube of raw chaos {112}.") - a mutant killed in an
        # aggro fight, or by fight mode which ignores drops, leaves it here.
        floor = re.sub(r"\s*\{\d+\}$", "",
                       clean.strip().rstrip(".")).lower()
        if floor in self._chaossea_wants(self._chaossea_has_charm,
                                         self._chaossea_has_cube):
            self._chaossea_floor_wants.append(floor)
            return
        ital, _under = self._line_markers(spans)
        if ital:
            if clean.lstrip().lower().startswith("a ritual scene depicting"):
                # A Blood Eagle rite's leftover ("A ritual scene depicting
                # a <mob> {chaotic}, spread by the Blood Eagle.") renders
                # in the mob-line slot of every room a corpse was rited in
                # (logs/normal-20260703.log:35108) - scenery, not a target,
                # and counting one costs 5 whiffed `kill mutant`s.
                return
            self._chaossea_room_mob = True
            self._chaossea_mob_lines.append(clean)

    def _chaossea_after_kill(self):
        """A fight just cleared. If Chaossea initiated it, pending_loot is
        set: in fight mode, ignore whatever it carried entirely and move on
        to the next mutant; otherwise loot, update the goal state, then
        resume the examine loop for any remaining mutants in this room.
        pending_loot None means the fight was never bot-engaged (an aggro
        mutant, and typically the merc/warband lands the blow since the
        player never targeted it) - whatever room state was pending when
        it broke out is stale now (the dead mutant's line is still in
        _chaossea_mob_lines, ordinals shifted), so rescan from scratch."""
        if self._chaossea_pending_loot is None:
            self._chaossea_enter_room()
            self.send_line(self.setting("bot_refresh_command", "glance"))
            return
        if self._chaossea_fight_mode:
            self._chaossea_pending_loot = None
            self._chaossea_next_kill()
            return
        self.send_line("get all")          # cube isn't bind-on-pickup
        if "a chaotic charm" in self._chaossea_pending_loot:
            self.send_line("get charm")    # bind-on-pickup, get-all skips it
            self._chaossea_has_charm = True
        if "a cube of raw chaos" in self._chaossea_pending_loot:
            self._chaossea_has_cube = True
        self._chaossea_pending_loot = None
        self._chaossea_next_examine()

    def _chaossea_handle_blocked(self):
        """The last move produced no fresh DDD at all - in this zone that
        can mean either a wall or a mob in the way, and there is no
        captured wire text to tell them apart (see design doc). (Comparing
        self.room text instead of "got a DDD" was the original signal here
        and it's wrong: every room in a layer shares one generic name+vnum
        - e.g. "Layer one of the Sea of Chaos [1409]" - so a real,
        successful move into a different physical room still looks
        "unchanged" by text and used to misfire this path every time -
        confirmed live.) Since this only fires after the room's mutants
        have ALL already been examined (nothing here was confirmed to
        carry the charm/cube), it's safe to force-fight one without
        missing loot, then retry. Gives up once no mutants are left rather
        than retrying a real wall forever.
        Reads _chaossea_pre_move_mobs (snapshotted before the move sent),
        not the live _chaossea_room_mobs - the move section's
        _chaossea_enter_room() call already zeroed that for the NEXT room
        before this handler ever runs."""
        if self._chaossea_pre_move_mobs > 0:
            self._chaossea_pre_move_mobs -= 1
            self._chaossea_pending_loot = []   # already examined - confirmed
                                               # nothing needed on any of them
            self._chaossea_engage_at = time.time()
            self._chaossea_engage_whiffs = 0
            if self.setting("chaossea_tick_debug"):
                self.write_local(
                    f"[cs-kill] blocked-retry pre_move_mobs="
                    f"{self._chaossea_pre_move_mobs}", "#888888")
            self.send_line("kill mutant")
            self._chaossea_reschedule(self._hunt_settle_s())
            return
        self._chaossea_stop(
            "can't move that way and no mutant left to blame - stuck "
            "(real wall, most likely - needs a live look)")

    def _chaossea_tick(self):
        self._chaossea_job = None
        if not self._chaossea_on:
            return
        if self.setting("chaossea_tick_debug"):
            self.write_local(
                f"[cs-tick-early] combat={self.in_combat} "
                f"dead={self.deadman_tripped} "
                f"was_fight={self._chaossea_was_fighting} "
                f"pkwait={self._chaossea_post_kill_wait} "
                f"loot={self._chaossea_pending_loot} "
                f"wr={self._chaossea_waiting_room} "
                f"rr={self._chaossea_room_ready} "
                # charting routes DDD to sql_reconcile_chart INSTEAD of
                # sql_follow_ddd, and only sql_follow_ddd calls
                # _chaossea_on_room_packet - so with charting on the bot
                # never learns the room displayed, rr stays False forever
                # and the tick re-glances every safety window.
                f"charting={self._sql_charting} "
                f"skip_ddds={self._chaossea_skip_ddds} "
                f"got_ddd={self._chaossea_got_ddd} "
                # The two remaining ways a good DDD never reaches the bot:
                # mip_exits only calls _chaossea_on_room_packet on the
                # sqlite branch, and a superseded tag is dropped before any
                # handler runs at all.
                f"backend={self.map_backend} "
                f"superseded={sorted(self._gmcp_superseded)}", "#888888")
        if not (self.conn and self.conn.alive):
            self._chaossea_stop("disconnected"); return
        if self.deadman_tripped:
            # PAUSE in place, don't stop: Chaossea can't walk home from a
            # collapsed-vnum maze, and a stop discards the temp map + run
            # progress. The deadman contract still holds - the tick sends
            # nothing while tripped (an in-progress fight resolves via
            # mud-side autocombat) - and the run resumes untouched when a
            # keypress releases it.
            if not self._chaossea_dm_paused:
                self._chaossea_dm_paused = True
                self._chaossea_dm_kills_at_trip = len(self.kills)
                self._corpse_seen = False
                self.write_local(
                    "[chaossea] deadman tripped - paused in place, state "
                    "held. Type anything to release and resume.", "#ffaa44")
            self._chaossea_reschedule(1.0); return
        if self._chaossea_dm_paused:
            self._chaossea_dm_paused = False
            self.write_local("[chaossea] deadman released - resuming.",
                             "#66cc66")
            # Either signal will do, and the CORPSE is the reliable one:
            # kills only grows when the killing-blow text matched, which it
            # doesn't when a merc or hirdmadr lands the blow - and then a
            # real kill leaves nothing to react to (live 2026-09-07).
            if (len(self.kills) > self._chaossea_dm_kills_at_trip
                    or getattr(self, "_corpse_seen", False)) \
                    and not self.in_combat:
                # A kill landed via mud-side autocombat while paused - the
                # tick never saw it happen (this branch is the first one
                # reached after the trip), so _chaossea_was_fighting never
                # latched and the kill-text's _fire_corpse call had its send
                # silently dropped by the deadman guard. Re-fire the Corpse
                # cascade for real now, then feed the SAME post-kill
                # transition a normal in-view kill takes (see the
                # in_combat->False edge below) instead of falling through to
                # the engage/whiff-retry branch, which would otherwise
                # 'kill <keyword>' a mutant that's already dead.
                mob = self.kills[-1][0] if self.kills else ""
                self._corpse_seen = False
                self._fire_corpse(mob)
                self._chaossea_post_kill_wait = True
                self._arm_post_kill_resume()
                self._chaossea_reschedule(0.3); return
        if self.in_combat:
            self._chaossea_was_fighting = True
            self._chaossea_engage_whiffs = 0   # the swing connected - real fight
            self._chaossea_reschedule(1.0); return
        if self._chaossea_was_fighting:
            self._chaossea_was_fighting = False
            # Arm the gate for EVERY fight, not just bot-engaged ones
            # (pending_loot set): an aggro mutant's fight ends the same
            # way - killing-blow line, corpse cascade, vrest - and
            # skipping the gate here let the tick fall through to the
            # room's still-pending deferred count, which engaged the
            # dead mutant's stale room line for 5 whiffed `kill mutant`s
            # (confirmed live - logs/normal-20260704.log:420-627).
            self._chaossea_post_kill_wait = True
            self._arm_post_kill_resume()       # guild vrest/revalrie hold,
                                               # if the guild config sets one
            self._chaossea_reschedule(0.3); return
        if self._chaossea_post_kill_wait:
            # the guild's own post-kill cascade (e.g. viking vrest) may still
            # be resting - every other bot engine already waits on this gate,
            # Chaossea just never had it wired in (confirmed live: it tried
            # to act mid-rest and never resumed on its own). Distinct from
            # the whiff-cap retry below: this is "the kill definitely landed,
            # just hold the loot/next-mutant step until resting clears."
            if self._post_kill_holding():
                self._chaossea_reschedule(0.3); return
            self._chaossea_post_kill_wait = False
            self._chaossea_after_kill(); return
        if self._chaossea_fin in ("opening", "checking"):
            self._chaossea_finish(); return
        if self._chaossea_pending_loot is not None:
            # sent a kill, not yet in combat - same engage-grace/whiff-cap
            # pattern _bot_assess uses (3s lags a beat before the first hit
            # lands), so a whiffed keyword/ordinal doesn't hang forever
            grace = max(1.0, self.setting("hunt_engage_grace_ms", 4000) / 1000.0)
            if time.time() - self._chaossea_engage_at < grace:
                self._chaossea_reschedule(0.4); return
            self._chaossea_engage_whiffs += 1
            cap = int(self.setting("hunt_max_whiffs", 5))
            if self._chaossea_engage_whiffs >= cap:
                if self._chaossea_fight_mode and self._chaossea_cask_room is True:
                    # never open the cask over a living boss
                    self._chaossea_stop(
                        f"couldn't engage the boss after {cap} tries - "
                        "stopping before the cask"); return
                self._chaossea_pending_loot = None
                self._chaossea_engage_whiffs = 0
                self._chaossea_next_examine(); return
            kw = self._chaossea_mob_keyword(self._chaossea_mob_idx)
            if self.setting("chaossea_tick_debug"):
                self.write_local(
                    f"[cs-kill] whiff retry "
                    f"{self._chaossea_engage_whiffs}/{cap} kw={kw}", "#888888")
            self.send_line(f"kill {kw}")
            self._chaossea_engage_at = time.time()
            self._chaossea_reschedule(0.4); return
        if not self._chaossea_waiting_room and not self._chaossea_room_ready:
            self._chaossea_enter_room(); return
        if not self._chaossea_room_ready:
            if time.time() - self._chaossea_room_entered_at > self._bot_safety_s():
                # DDD didn't arrive in time; poke the server for a fresh display.
                # 'look' often returns a BAD packet without exits, leaving the
                # bot stuck indefinitely - the configured refresh command (glance)
                # reliably produces a DDD with exits.
                #
                # Also settle any fast-travel burst debt before poking: the
                # burst assumes one DDD per step, but this zone repaints only
                # the FINAL room of a wire-speed sequence, and even that
                # arrives late (confirmed live - logs/normal-20260703.log:
                # 35091-35289: 7 moves produced 7 room texts and ZERO DDDs;
                # the leftover skip debt then ate one recovery glance's reply
                # per unit, six glances 2.5s apart). Whatever DDD lands after
                # this poke is the current room's truth, so drop the debt -
                # and drop the mob lines those sprinted-through rooms' texts
                # piled up (no DDD ever arrived to clear them), which would
                # otherwise all count as live mutants standing here.
                self._chaossea_skip_ddds = 0
                self._chaossea_room_mob = False
                self._chaossea_mob_lines = []
                self._chaossea_floor_wants = []
                self.send_line(self.setting("bot_refresh_command", "glance"))
                self._chaossea_room_entered_at = time.time()
            self._chaossea_reschedule(0.3); return
        if self._chaossea_waiting_room:
            self._chaossea_waiting_room = False
            # the deferred room_mobs snapshot (see _chaossea_room_displayed)
            self._chaossea_room_mobs = len(self._chaossea_mob_lines)
        if self.setting("chaossea_tick_debug"):
            self.write_local(
                f"[cs-tick] pre={self._chaossea_pre_move_room} "
                f"got_ddd={self._chaossea_got_ddd} "
                f"xpend={self._chaossea_examine_pending} "
                f"done={self._chaossea_room_done} "
                f"idx={self._chaossea_mob_idx}/{self._chaossea_room_mobs} "
                f"exits={self.exits}", "#888888")
            # WHICH lines were counted as mutants, not just how many - a
            # friendly that renders in the mob slot (own warband, merc)
            # inflates the count, and every whiffed `kill mutant` ends in a
            # rescan-and-glance, which is what glance spam looks like.
            self.write_local(
                "[cs-mobs] " + " | ".join(self._chaossea_mob_lines
                                          or ["(none)"]), "#888888")
        if self._chaossea_pre_move_room is not None:
            unchanged = not self._chaossea_got_ddd
            self._chaossea_pre_move_room = None
            if unchanged:
                self._chaossea_handle_blocked(); return
        if self._chaossea_floor_wants and not self._chaossea_fight_mode:
            # Same pickup commands as the post-kill loot: the charm is
            # bind-on-pickup, which `get all` skips.
            for item in self._chaossea_floor_wants:
                if item == "a chaotic charm" and not self._chaossea_has_charm:
                    self.write_local("[chaossea] a chaotic charm is on the "
                                     "floor - taking it.", "#66cc66")
                    self.send_line("get charm")
                    self._chaossea_has_charm = True
                elif item == "a cube of raw chaos"                         and not self._chaossea_has_cube:
                    self.write_local("[chaossea] a cube of raw chaos is on "
                                     "the floor - taking it.", "#66cc66")
                    self.send_line("get all")
                    self._chaossea_has_cube = True
            self._chaossea_floor_wants = []
        if self._chaossea_has_charm and self._chaossea_has_cube:
            self.send_line("retreat from the sea")
            self._chaossea_stop("got both - retreated"); return
        if self._chaossea_examine_pending:
            # The prompt-driven _chaossea_finish_examine NEVER fires on 3s:
            # protocol.py only emits ("prompt", ...) on telnet GA, and 3s
            # sends no GA - so waiting here alone hung forever on every
            # examine. Finish from the tick instead: "settle" once reply
            # lines stop arriving, or "timeout" if the whole safety window
            # passes (covers a whiffed keyword's reply too - it's a line,
            # so it lands in the buffer and settles).
            now = time.time()
            last = max(self._chaossea_examine_sent_at,
                       self._chaossea_examine_last_line)
            settle = self.setting("chaossea_examine_settle_ms", 800) / 1000.0
            if (self._chaossea_examine_buf and now - last >= settle) \
                    or now - self._chaossea_examine_sent_at >= self._bot_safety_s():
                self._chaossea_finish_examine(
                    "settle" if self._chaossea_examine_buf else "timeout")
                return
            self._chaossea_reschedule(0.3); return   # waiting on an examine
        if not self._chaossea_room_done:
            if self._chaossea_cur in self._chaossea_rooms_checked:
                # been here before, every mutant already examined/killed -
                # sea mobs neither respawn nor wander, so re-examining a
                # backtracked room only wastes time
                if self.setting("chaossea_tick_debug"):
                    self.write_local(
                        f"[cs-tick] {self._chaossea_cur} already checked "
                        f"- skipping examines", "#888888")
                self._chaossea_room_done = True
            elif self._chaossea_mob_idx == 0 and self._chaossea_room_mobs:
                if self._chaossea_fight_mode:
                    self._chaossea_next_kill(); return
                self._chaossea_next_examine(); return
            elif self._chaossea_room_mobs == 0:
                self._chaossea_room_done = True
            else:
                self._chaossea_reschedule(0.3); return
        # room fully checked (or empty) and nothing to fight here - move on
        if self._chaossea_fight_mode and self._chaossea_cask_room is True:
            self._chaossea_finish(); return     # the sea's end: loot, leave
        self._chaossea_room_done = False
        self._chaossea_rooms_checked.add(self._chaossea_cur)
        path = self._chaossea_try_fast_backtrack()
        if path:
            # Dead end in fight mode: pre-advance the temp-map through every
            # step so _chaossea_cur lands at the frontier, send all directions
            # at once (server processes them in sequence at wire speed), and
            # discard the len(path)-1 intermediate DDD packets that arrive
            # before the one we actually care about.
            for d in path:
                self._chaossea_move(d)
            self._chaossea_last_dir = path[-1]
            self._chaossea_pre_move_room = self.room
            self._chaossea_got_ddd = False
            self._chaossea_pre_move_mobs = self._chaossea_room_mobs
            self._chaossea_skip_ddds = len(path) - 1
            for d in path:
                self.send_line(d)
            self._chaossea_enter_room()
            return
        d = self._chaossea_pick_move(self.exits)
        if d is None:
            self._chaossea_stop("no exit from here"); return
        self._chaossea_move(d)
        self._chaossea_last_dir = d
        self._chaossea_pre_move_room = self.room
        self._chaossea_got_ddd = False
        self._chaossea_pre_move_mobs = self._chaossea_room_mobs
        self.send_line(d)
        self._chaossea_enter_room()

    # ------------------------------------------------ Chaossea temp-map
    # A session-local graph for zones that regenerate their layout per visit
    # and collapse every room to one vnum (Sea of Chaos): fake room ids
    # (f00001, f00002, ...) connected by DIRECTIONS TAKEN, no roomid
    # verification at all. Moving through a direction not yet recorded from
    # the current fake room allocates a new one and records BOTH the
    # forward edge and the assumed reciprocal (opposite-direction) edge back
    # - an assumption, not a proof, but the only way to recognize
    # backtracking instead of the map growing without bound. See the design
    # doc (docs/superpowers/specs/2026-06-20-mapless-wander-and-chaossea-
    # design.md) for why this is a reasonable bet for this specific zone.
    def _chaossea_alloc_room(self):
        self._chaossea_next_id += 1
        return f"f{self._chaossea_next_id:05d}"

    def _chaossea_move(self, direction):
        """Record (or reuse) the edge for `direction` from the current fake
        room, advance _chaossea_cur to the result, and return it."""
        cur = self._chaossea_cur
        edges = self._chaossea_map.setdefault(cur, {})
        target = edges.get(direction)
        if target is None:
            self._chaossea_next_id += 1
            target = f"f{self._chaossea_next_id:05d}"
            edges[direction] = target
            opp = _DIR_OPPOSITE.get(direction)
            if opp:
                self._chaossea_map.setdefault(target, {})[opp] = cur
        self._chaossea_cur = target
        return target

    def _chaossea_frontier_step(self):
        """BFS over the temp map for the nearest OTHER room that still has
        a live exit not yet recorded as an edge from it (per the
        _chaossea_room_exits snapshots), returning the first direction to
        step toward it - real retracing once the local pocket is
        exhausted, instead of blind wandering. Returns None if no such
        room is reachable (e.g. nothing visited has unexplored exits, or
        a just-allocated room we've never stood in yet)."""
        start = self._chaossea_cur
        seen = {start}
        queue = deque([(start, [])])
        while queue:
            room, path = queue.popleft()
            if path:
                room_exits = self._chaossea_room_exits.get(room)
                known = self._chaossea_map.get(room, {})
                # 'u' never counts as unexplored: _chaossea_pick_move won't
                # take it. Started below floor 1, the floor's up-exit room was
                # never entered via 'd', so its 'u' is never recorded and it
                # would stay a false frontier the bot keeps walking back to.
                if room_exits and any(e not in known and e not in ("u", "up")
                                      for e in room_exits):
                    return path[0]
            for d, nxt in self._chaossea_map.get(room, {}).items():
                if d in ("u", "up"):
                    continue    # the Sea is descended, never climbed
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append((nxt, path + [d]))
        return None

    def _chaossea_frontier_path(self):
        """Like _chaossea_frontier_step but returns the full BFS path list
        to the nearest room with unexplored exits, not just the first step."""
        start = self._chaossea_cur
        seen = {start}
        queue = deque([(start, [])])
        while queue:
            room, path = queue.popleft()
            if path:
                room_exits = self._chaossea_room_exits.get(room)
                known = self._chaossea_map.get(room, {})
                if room_exits and any(e not in known and e not in ("u", "up")
                                      for e in room_exits):
                    return path
            for d, nxt in self._chaossea_map.get(room, {}).items():
                if d in ("u", "up"):
                    continue    # the Sea is descended, never climbed
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append((nxt, path + [d]))
        return None

    def _chaossea_try_fast_backtrack(self):
        """If the current room is a dead end (all exits already mapped, no
        'd'), return the full BFS path to the nearest frontier so the caller
        can speedwalk there in one burst. Returns None to fall through to
        normal single-step pick_move. Was fight-mode-only, but the checked-
        rooms set now guarantees every room on a backtrack path has already
        had its mutants examined, so item mode can burst through them too
        instead of stopping to re-examine one room at a time."""
        exits_no_out = [d for d in (self.exits or []) if d != "out"]
        if "d" in exits_no_out:
            return None
        known = self._chaossea_map.get(self._chaossea_cur, {})
        if any(d not in known for d in exits_no_out):
            return None
        path = self._chaossea_frontier_path()
        if not path or len(path) <= 1:
            return None
        return path

    def _chaossea_pick_move(self, exits):
        """Movement priority: always dive a 'down' exit the moment it's
        available (the Sea has multiple floors and diving is the goal);
        else prefer a direction not yet recorded from the current fake
        room (drives systematic floor coverage); else BFS the temp map for
        the nearest room with a still-unexplored exit and step toward it;
        else fall back to a known direction, excluding the immediate
        reverse of the last move unless it's the only option. Returns None
        if `exits` is empty (a real dead end).

        'out' is excluded from every candidate list: it's the zone-exit
        command (one 'out' leaves the maze for the lobby, a second leaves
        the lobby for the regular game world entirely), not a maze-internal
        connector - confirmed live when the novelty-preferring pick walked
        the character straight out of the Sea through it. Retreating on
        purpose (item-hunt's goal-complete case) sends it directly, never
        through this picker.

        'u' is excluded for a different reason: the Sea is DESCENDED, never
        climbed. Live, hours into a run, the bot oscillated between two
        rooms forever - Layer three (u,e) had both exits recorded, so the
        frontier BFS routed it UP to Layer two for that room's unexplored
        w/s, and on arrival the dive rule above fired first and sent it
        straight back down, cancelling the plan every time. With no way
        back to a shallower floor that loop cannot form, and anything left
        unexplored up there was reachable going down another way anyway."""
        exits = [d for d in (exits or []) if d not in ("out", "u", "up")]
        if not exits:
            return None
        if "d" in exits:
            return "d"
        known = self._chaossea_map.get(self._chaossea_cur, {})
        unexplored = [d for d in exits if d not in known]
        if unexplored:
            return random.choice(unexplored)
        step = self._chaossea_frontier_step()
        if step:
            return step
        reverse = _DIR_OPPOSITE.get(self._chaossea_last_dir)
        forward = [d for d in exits if d != reverse]
        return random.choice(forward or exits)

    def _chaossea_render_map(self):
        """Embed the session-local fake-room graph into (x,y,z) and draw
        the current floor's slice in the map pane - same payload shape and
        renderer (MapPane.set_graph) as the real charted map, so "where
        have I been" survives a Chaossea break with no new UI. z tracks
        floors (a 'd'/'u' edge changes z, not x/y) so two unrelated floors
        that happen to reuse the same (x,y) never falsely collide; (x,y)
        alone moves via MapPane.DIRS, same as every other direction on the
        real map. Reverting to the normal map needs no special-case
        cleanup: the next real (non-Chaossea) move calls the normal
        sqlite-map render, which overwrites this pane's graph as usual."""
        start = "f00001"
        coords = {start: (0, 0, 0)}
        seen = {start}
        queue = deque([start])
        occupied = {(0, 0, 0): start}
        collide = set()
        while queue:
            room = queue.popleft()
            x, y, z = coords[room]
            for d, nxt in self._chaossea_map.get(room, {}).items():
                if nxt in seen:
                    continue
                seen.add(nxt)
                off = MapPane.DIRS.get(d)
                if off:
                    coord = (x + off[0], y + off[1], z)
                elif d in ("d", "down"):
                    coord = (x, y, z + 1)
                elif d in ("u", "up"):
                    coord = (x, y, z - 1)
                else:
                    coord = (x, y, z)
                coords[nxt] = coord
                if coord in occupied:
                    collide.add(coord)
                else:
                    occupied[coord] = nxt
                queue.append(nxt)
        # the pane draws payload (0,0) at canvas center, so translate
        # everything relative to the current room - anchoring at f00001
        # let 'here' drift off-screen as the walk got further from start
        cur_x, cur_y, cur_z = coords.get(self._chaossea_cur, (0, 0, 0))
        payload = {}
        for room, (x, y, z) in coords.items():
            if z != cur_z:
                continue
            known = self._chaossea_map.get(room, {})
            exits = self._chaossea_room_exits.get(room, [])
            payload[(x - cur_x, y - cur_y)] = {
                "rid": room, "exits": exits,
                "stubs": [d for d in exits if d not in known],
                "here": room == self._chaossea_cur,
                "collide": (x, y, z) in collide,
                "house": False, "new": False,
            }
        label = "fight" if self._chaossea_fight_mode else "item-hunt"
        self.map.set_graph(
            payload, area="Sea of Chaos", coder="",
            status=f"chaossea {label} - {len(coords)} rooms, floor {cur_z}",
            mapping=False)

    # ------------------------------------------------ path bot (Run)
    # Imported tintin steppers (tools/convert_tin_bots.py -> muds/<mud>/
    # bots/*.json): walk a fixed route; in each room, if a line matches the
    # bot's target-mob whitelist, `kill <target>` and wait out combat, then
    # re-check the room; at the end, loop or stop. No map needed - the route
    # is explicit - so unlike Bot/Hunt this runs on the TinMap (3k) muds.
    # Reimplements generic.tin's core loop, not its guild-specific cruft.
    def _run_bots_dir(self):
        return os.path.join(paths.mud_dir(self.mud), "bots")

    def _run_available(self):
        d = self._run_bots_dir()
        if not os.path.isdir(d):
            return []
        return sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json"))

    def _run_bot_data(self, name):
        """One bot definition, or None (the caller reports why)."""
        path = os.path.join(self._run_bots_dir(), f"{name}.json")
        if not os.path.exists(path):
            return None
        data, err = paths.load_json(path, default=None)
        return None if (err or not data) else data

    def _map_exit_vocabulary(self):
        """Every command that is an exit SOMEWHERE on the map. Cached."""
        vocab = getattr(self, "_map_exit_vocab", None)
        if vocab is None:
            vocab = {str(c).strip().lower()
                     for r in self.tmap.rooms.values() for c in r.exits}
            self._map_exit_vocab = vocab
        return vocab

    def _run_walk_step(self, rid, step):
        """Where one path step leaves us, or None if it can't be walked.

        Only `Run <bot> here` needs this. RUNNING a bot never does:
        _run_send_step sends every ';'-separated part in order, so unlock
        chains ('unlock door;open door;n') already work. This exists only
        to work out which room each step lands in, so a resume can match
        the room you are standing in to a step number.

        A step's parts are not all movement - bot paths carry loot ('get
        all') and preconditions ('unlock door', 'swipe card'). A part the
        map knows as an exit command somewhere must resolve from here or
        this route is wrong; a part that is an exit nowhere is not
        movement and leaves the room unchanged."""
        sep = self.setting("command_separator", ";")
        vocab = self._map_exit_vocabulary()
        cur = rid
        for part in [p.strip() for p in str(step).split(sep) if p.strip()]:
            nxt = self.tmap.follow(cur, part)
            if nxt is not None:
                cur = nxt
            elif part.lower() in vocab:
                return None         # a real move the map can't make here
        return cur

    def _run_routes(self, steps, area=None):
        """Every room-by-room route the bot's path could describe.

        A bot path is commands, so once the START room is known each
        later room follows from the map - and the start is recoverable as
        a room the whole path walks from. Several can qualify: 'angels'
        walks both 'Tree of Life' and 'Tree of Life 2.0', which are real
        alternatives rather than an error, so all are returned and the
        caller picks by where the player actually is.

        Searches the bot's own area first when its label happens to name
        a map area (Section Z: 440 rooms, not 54k), then the whole map -
        several bots label themselves something the map doesn't use."""
        if not self.tmap or not steps:
            return []

        def route_from(start):
            route, cur = [start], start
            for step in steps:
                cur = self._run_walk_step(cur, step)
                if cur is None:
                    return None
                route.append(cur)
            return route

        pool = [rid for rid, r in self.tmap.rooms.items() if r.area == area] \
            if area else []
        routes = [r for r in (route_from(rid) for rid in pool) if r]
        if not routes:
            routes = [r for r in (route_from(rid) for rid in self.tmap.rooms)
                      if r]
        # A path of pure actions "walks" from everywhere; that is not a route.
        return [r for r in routes if len(set(r)) > 1]

    def cmd_run_here(self, name, loop=False):
        """`Run <bot> here` - start the bot at the step for THIS room.

        Section Z can be left with `pause game` and re-entered at the same
        room, so a run is routinely interrupted partway; working out where
        to pick up meant counting rooms by hand and trimming the script."""
        if not self.locator or not self.locator.located:
            self.write_local("[run] not located on the map - Mapfind/Mapgo "
                             "to say where you are first.", "#cc6666")
            return
        data = self._run_bot_data(name)
        if data is None:
            avail = ", ".join(self._run_available()) or "(none)"
            self.write_local(f"No bot '{name}'. Available: {avail}", "#cc6666")
            return
        steps = [s for s in (data.get("path") or []) if s]
        routes = self._run_routes(steps, data.get("area"))
        if not routes:
            self.write_local(
                f"[run] can't place '{name}' on the map - no room's exits "
                "follow its whole path. Either the area isn't charted or the "
                f"path uses a move the map lacks. Use 'Run {name} <step>'.",
                "#cc9933")
            return
        here = self.locator.room_id
        # A room belongs to one area, so at most one route can hold it -
        # which is what tells 'Tree of Life' from 'Tree of Life 2.0'.
        hits = sorted({i for route in routes
                       for i, rid in enumerate(route) if rid == here})
        if not hits:
            self.write_local(
                f"[run] this room is not on '{name}'s route ({len(steps)} "
                "steps). Walk to the route, or Mapgo to the right room.",
                "#cc9933")
            return
        if len(hits) > 1:
            self.write_local(
                f"[run] this room is on '{name}'s route {len(hits)} times - "
                "pick one:", "#cc9933")
            for i in hits:
                self.write_local(f"    Run {name} {i}"
                                 f"   ({len(steps) - i} step(s) left)")
            return
        self.write_local(f"[run] '{name}': resuming at step {hits[0]} of "
                         f"{len(steps)}.", "#66cc66")
        self._run_start(name, loop, hits[0])

    def cmd_run(self, arg):
        bits = arg.split()
        if not bits:
            if self._run_precheck:
                self.write_local(
                    f"[run] '{self._run_name}' - checking precondition. "
                    "Run off to stop.", "#cc9933")
            elif self._run_on:
                self.write_local(
                    f"[run] '{self._run_name}' - step {self._run_idx}/"
                    f"{len(self._run_path)}, {self._run_kills} kill(s). "
                    "Run off to stop.", "#cc9933")
            else:
                avail = ", ".join(self._run_available()) or "(none)"
                self.write_local(
                    f"Run <bot> [loop] [<step>|here] | Run resume | "
                    f"Run off. "
                    f"Available: {avail}", "#cc9933")
            return
        a0 = bits[0].lower()
        if a0 in ("off", "stop", "halt"):
            if self._run_on:
                self._run_stop("stopped")
            else:
                self.write_local("Run is not active.", "#cc9933")
            return
        if self._run_on:
            self.write_local(f"[run] '{self._run_name}' already running. "
                             "Run off first.", "#cc9933")
            return
        if a0 == "resume":
            # Restart the last bot from the in-memory step index (survives
            # any stop - deadman, manual, disconnect - until a new run
            # starts or the client closes).
            if not self._run_name:
                self.write_local("[run] nothing to resume.", "#cc9933")
                return
            self._run_start(self._run_name, self._run_loop, self._run_idx)
            return
        loop = False
        start_idx = 0
        here = False
        fast = False
        for b in bits[1:]:
            bl = b.lower()
            if bl in ("loop", "l"):
                loop = True
            elif bl == "here":
                here = True
            elif bl == "fast":
                fast = True
            elif bl.isdigit():
                start_idx = int(bl)
        self._run_fast = fast
        if here:
            self.cmd_run_here(a0, loop)
            return
        self._run_start(a0, loop, start_idx)

    def _run_start(self, name, loop, start_idx=0):
        path = os.path.join(self._run_bots_dir(), f"{name}.json")
        if not os.path.exists(path):
            avail = ", ".join(self._run_available()) or "(none)"
            self.write_local(f"No bot '{name}'. Available: {avail}",
                             "#cc6666")
            return
        data, err = paths.load_json(path, default=None)
        if err or not data:
            self.write_local(f"[run] couldn't load '{name}': "
                             f"{err or 'empty'}", "#cc6666")
            return
        if data.get("_incomplete"):
            self.write_local(f"[run] '{name}' carries trigger logic not yet "
                             "ported (not a Tier-1 bot) - skipping.",
                             "#cc6666")
            return
        steps = [s for s in (data.get("path") or []) if s]
        if not steps:
            self.write_local(f"[run] '{name}' has no path.", "#cc6666")
            return
        if start_idx < 0 or start_idx > len(steps):
            self.write_local(
                f"[run] '{name}' has {len(steps)} steps - can't resume at "
                f"{start_idx}.", "#cc6666")
            return
        self._run_started = time.time()
        self._run_kills = 0
        self._run_name = name
        self._run_path = steps
        self._run_idx = start_idx
        precheck = data.get("precheck")
        if precheck and precheck.get("cmd") and precheck.get("fail_contains"):
            self._run_on = True             # claims the Run slot (Esc/#stop work)
            self._run_precheck = {
                "name": name, "loop": loop, "data": data, "steps": steps,
                "start_idx": start_idx,
                "fail_contains": precheck["fail_contains"].strip().lower(),
                "message": precheck.get("message")
                           or f"precheck '{precheck['cmd']}' failed",
            }
            self.write_local(
                f"[run] '{name}': checking precondition (\"{precheck['cmd']}\")"
                "...", "#cc9933")
            self.send_line(precheck["cmd"])
            self._run_precheck_job = self.root.after(
                int(precheck.get("settle_ms", 1500)), self._run_precheck_timeout)
            return
        self._run_start_finish(name, loop, data, steps, start_idx)

    def _run_precheck_scan_line(self, clean):
        """Watch the response to a pending bot precheck command (e.g. 'exa
        axe' before a treehouse bot, which needs the axe at the end for the
        reward). A line containing fail_contains aborts the launch instead
        of starting the walk; otherwise _run_precheck_timeout lets it
        through once the settle window passes with no match."""
        pc = self._run_precheck
        if not pc or pc["fail_contains"] not in clean.lower():
            return
        if self._run_precheck_job:
            self.root.after_cancel(self._run_precheck_job)
            self._run_precheck_job = None
        name, msg = pc["name"], pc["message"]
        self._run_precheck = None
        self._run_on = False
        self.write_local(f"[run] '{name}' not started - {msg}", "#cc6666")

    def _run_precheck_timeout(self):
        self._run_precheck_job = None
        pc = self._run_precheck
        if not pc:
            return
        self._run_precheck = None
        self._run_start_finish(pc["name"], pc["loop"], pc["data"], pc["steps"],
                               pc.get("start_idx", 0))

    def _run_start_finish(self, name, loop, data, steps, start_idx=0):
        # `grid`: the bot tracks its own position from the moves it makes,
        # so `discover` and `legs` work without the map. Kayos is an open
        # 8x8 the 3kdb map can't hold a fix on, and every bunker and pad
        # was being recorded against the wrong room or not at all.
        self._run_grid = bool(data.get("grid"))
        self._run_grid_xy = self._grid_walk_xy((0, 0), steps[:start_idx])
        # List order is PRIORITY (first wins). Optional per mob:
        #   if      gate on a client var, e.g. "blur_n>=3"
        #   before  commands sent right before the kill, e.g. ["blur"]
        self._run_mobs = [(m["match"].strip().lower(), m["target"].strip(),
                           bool(m.get("contains")),
                           str(m.get("if") or "").strip() or None,
                           [str(c) for c in (m.get("before") or [])])
                          for m in (data.get("mobs") or [])
                          if m.get("match") and m.get("target")]
        self._run_gate_warned = False
        self._run_setup = list(data.get("setup") or [])
        ak = data.get("after_kill") or []
        self._run_after_kill = [ak] if isinstance(ak, str) else list(ak)
        self._run_skip = [str(s).strip().lower()
                          for s in (data.get("skip_phrases") or [])
                          if str(s).strip()]
        self._run_room_player = False
        self._resume_pending = False
        self._run_path = steps
        self._run_idx = start_idx
        self._run_loop = loop or bool(data.get("loop"))
        self._run_name = name
        # `find`: walk the route until this phrase shows up, then stop.
        find = data.get("find") or {}
        match = str(find.get("match") or "").strip().lower()
        self._run_find = (match,
                          str(find.get("message") or "found").strip()) \
            if match else None
        # `discover` / `pickup`: note where things are, and take what's
        # on the floor, while the route runs (Kayos Wars randomises where
        # its bunkers and landing pad sit, so they have to be found).
        # `reactions`: bot-scoped answers to lines the MUD sends. The tin
        # scripts do this with #action; a bot-scoped list is used instead of
        # cascade "triggers" so none of it can fire while hand-playing.
        #   on       phrase to match (substring, case-insensitive)
        #   do       commands to send
        #   after    seconds to wait before sending them (default 0)
        #   pause    true = hold movement till `resume`; a number = N seconds;
        #            "stop" = end the run (recover with `Run resume`)
        #   resume   phrase releasing a pause:true
        #   once     true, or a string naming a latch SHARED with other
        #            reactions (czodiacs has two portal phrases doing one job)
        #   if_clear skip `do` when a whitelisted mob is in the room, so a
        #            chest hunt can't burn combat rounds
        self._run_reactions = [
            {"on": str(r.get("on", "")).strip().lower(),
             "do": [str(c) for c in (r.get("do") or []) if str(c).strip()],
             "after": max(0.0, float(r.get("after") or 0)),
             "pause": r.get("pause"),
             "resume": str(r.get("resume") or "").strip().lower(),
             "once": r.get("once"),
             "if_clear": bool(r.get("if_clear")),
             "say": str(r.get("say") or "").strip()}
            for r in (data.get("reactions") or [])
            if str(r.get("on", "")).strip()]
        self._run_fired = set()
        self._run_hold_until = 0.0
        self._run_hold_phrase = ""
        self._run_hold_deadline = 0.0
        self._run_hold_why = ""
        self._run_discover = [
            {"match": str(d.get("match", "")).strip().lower(),
             "store": str(d.get("store", "found")).strip(),
             "max": int(d.get("max") or 1)}
            for d in (data.get("discover") or [])
            if str(d.get("match", "")).strip()]
        self._run_pickup = [
            {"match": str(p.get("match", "")).strip().lower(),
             "send": str(p.get("send", "")).strip()}
            for p in (data.get("pickup") or [])
            if str(p.get("match", "")).strip()
            and str(p.get("send", "")).strip()]
        self._run_found = {}
        self._run_count = [
            {"match": [str(m).strip().lower()
                       for m in (c.get("match") or []) if str(m).strip()],
             "store": str(c.get("store", "count")).strip()}
            for c in (data.get("count") or [])
            if any(str(m).strip() for m in (c.get("match") or []))]
        self._run_counts = {}
        self._run_strip_tags = bool(data.get("strip_tags"))
        self._run_in_leg = False
        seed = data.get("seed_counts") or {}
        self._run_seed = [
            {"match": str(i.get("match", "")).strip().lower(),
             "store": str(i.get("store", "count")).strip()}
            for i in (seed.get("items") or [])
            if str(i.get("match", "")).strip()]
        self._run_seed_cmd = str(seed.get("send") or "").strip()
        self._run_seeding = bool(self._run_seed and self._run_seed_cmd)
        self._run_blocked = [str(b).strip().lower()
                             for b in (data.get("blocked_phrases") or [])
                             if str(b).strip()]
        self._run_was_blocked = False
        self._run_until = dict(data.get("fast_until") or {})
        self._run_legs = [dict(l) for l in (data.get("legs") or [])]
        self._run_leg_done = 0
        self._run_lines = []
        self._run_mob_latch = None
        self._run_room_enter_t = time.time()
        self._run_waiting_room = False
        self._run_room_ready = False
        self._run_wait_t0 = 0.0
        self._run_acted = False
        self._run_killing = False
        self._run_kill_start = 0.0
        self._run_engaged = False
        self._run_combat_end = 0.0
        self._run_kills = 0
        self._run_started = time.time()
        self._run_on = True
        area = data.get("area", name)
        resuming = f", resuming at step {start_idx}" if start_idx else ""
        self.write_local(
            f"[run] '{name}' ({area}): {len(steps)} steps, "
            f"{len(self._run_mobs)} target mobs"
            + (", looping" if self._run_loop else "") + resuming
            + ". Run off to stop. (Needs autocombat ON; stops on deadman.)",
            "#66cc66")
        if not start_idx:           # entrance setup only applies fresh from
            for c in self._run_setup:   # the start room - skip it on resume
                self.send_line(c)
        self.send_line("pwho")              # seed party whitelist for skipping
        self._bot_pwho_at = time.time()
        # Look at the room we're STANDING in before stepping off it.
        # _run_lines was just cleared, so without this the first tick scans
        # an empty buffer, finds nothing, and walks - skipping whatever is
        # in the start room (live 2026-09-06: kayos left 'A Noisy
        # Battleground' unfought every run). The reply refills the buffer
        # in time for the first tick.
        self.send_line(self.setting("bot_refresh_command", "glance"))
        self._run_step_sent()   # wait for THIS room too - the start room's
                                # mobs matter as much as a stepped-into one's
        if self._run_seeding:
            # Seed the tallies from what we ALREADY carry. Without this a
            # re-run starts at zero keys, so the fast cutoff can never fire
            # on a grid that has already been cleared - there are no more
            # keys to drop. The tintin script sent 'i' at startup for the
            # same reason.
            self.send_line(self._run_seed_cmd)
            self.root.after(
                int(self.setting("run_seed_ms", 2000)), self._run_seed_done)
        self._run_reschedule(0.6)

    def _run_seed_done(self):
        if not self._run_seeding:
            return
        self._run_seeding = False
        have = ", ".join(f"{k} x{v}" for k, v in
                         sorted((self._run_counts or {}).items())) or "nothing"
        self.write_local(f"[run] carrying: {have}", "#88cc88")

    def _run_stop(self, why=""):
        self._run_on = False
        self._run_hold_until = 0.0
        self._run_hold_phrase = ""
        self._run_hold_why = ""

        if self._run_job:
            self.root.after_cancel(self._run_job)
            self._run_job = None
        if self._run_precheck_job:
            self.root.after_cancel(self._run_precheck_job)
            self._run_precheck_job = None
        self._run_precheck = None
        secs = max(1, int(time.time() - self._run_started))
        self.write_local(f"[run] {why or 'off'} (step {self._run_idx}/"
                         f"{len(self._run_path)}, {self._run_kills} kills in "
                         f"{secs}s). Run resume to continue.", "#aa88cc")

    def _run_reschedule(self, secs):
        if self._run_job:
            self.root.after_cancel(self._run_job)
        self._run_job = self.root.after(int(secs * 1000), self._run_tick)

    def _run_move_s(self):
        return max(0.3, self.setting("run_move_ms", 1300) / 1000.0)

    def _run_step_sent(self, expect_room=False):
        """A step went out: start waiting for that room's display.

        expect_room=True means this was MOVEMENT, so GMCP Room.Contents
        will arrive and release the wait at once (gmcp_room_contents).
        False - the startup glance, the post-kill re-scan - means no room
        packet is coming and the run_move_ms timer is the only release.
        """
        self._run_waiting_room = True
        self._run_room_ready = False
        self._run_expect_room = bool(expect_room)
        self._run_wait_t0 = time.time()

    def _run_on_prompt(self):
        """Prompt = the room display is complete, so assess NOW.

        run_move_ms stops being the pace and becomes only a ceiling for the
        case where no prompt arrives."""
        if getattr(self, "_run_waiting_room", False)                 and not getattr(self, "_run_room_ready", False):
            self._run_room_ready = True
            self._run_reschedule(0)

    def _run_settle_s(self):
        return max(0.5, self.setting("run_settle_ms", 1500) / 1000.0)

    def _run_engage_grace_s(self):
        # How long to wait for combat to actually start after sending the kill
        # before giving up on the mob. 3s lags a beat before the first hit lands
        # (same gotcha the Hunt bot guards against with hunt_engage_grace_ms) -
        # the short settle alone made Run roam off a live mob "after 1 round".
        return max(self._run_settle_s(),
                   self.setting("run_engage_grace_ms", 4000) / 1000.0)

    def _run_postcombat_s(self):
        return max(0.0, self.setting("run_postcombat_ms", 2000) / 1000.0)

    def _run_room_attackers(self):
        """Names of mobs whose buffered room line already shows them mid-
        attack, e.g. 'Flesh Golem attacking you!.' or 'Steel Golem
        [scratched] attacking you!.' - the mud's auto-combat already has
        these on you whether or not they're on the kill list, and
        _run_scan_mob's exact-name match never catches them (the suffix
        breaks it). Used to hold movement instead of reading the room as
        clear while self.in_combat hasn't caught up yet."""
        names = []
        for raw in self._run_lines:
            m = RUN_ATTACKING_RE.match(raw.strip())
            if m:
                names.append(m.group(1).strip())
        return names

    def _run_match_mob_line(self, raw, gated=True, ranked=False):
        """Test ONE line against the bot's whitelist. The 3k room shows each
        mob on its own line as '<Long Name>.' (see the capture), so by default
        match line == a botmob's display name; a mob entry with
        "contains": true matches the keyword anywhere in the line (the looser
        keyword style the script bot used). Returns (target_keyword,
        display_name) or (None, None); `ranked` puts the entry's index
        (its priority) in front, `gated` False ignores `if` gates."""
        none = (None, None, None) if ranked else (None, None)
        s = raw.strip()
        if not s:
            return none
        key = s[:-1].strip() if s.endswith(".") else s
        key = RUN_COUNT_TAG_RE.sub("", key).strip()  # drop "{2}" etc.
        if getattr(self, "_run_strip_tags", False):
            key = RUN_STATUS_TAG_RE.sub("", key).strip()
            key = key[:-1].strip() if key.endswith(".") else key
        kl = key.lower()
        # Once Room.Contents has been seen for this room, GMCP decides
        # WHETHER a name is a mob and the text only decides WHICH. Without
        # this, `contains: true` matches the keyword anywhere in ANY
        # buffered line - and `_run_lines` is cleared at the kill, so the
        # post-mortem damage line lands in the empty buffer and becomes the
        # target: "[run] You hit Giant Recruit 4 times for 2638 damage ->
        # kill recruit", then three `There is no recruit here.`
        # (live 2026-09-20).
        #
        # A DAMAGE_RE filter is not enough - "Eris trounced Giant Recruit up
        # and down." matches too - and a blacklist of combat verbs would be
        # guesswork about mud text.
        #
        # This is NOT the stale monster whitelist rejected earlier: it never
        # asks whether that mob is still ALIVE (the counts go stale and are
        # ignored here), only whether the mud ever called that NAME a
        # monster in this room. The structural discriminator would be the
        # look_monster italics marker, which is unavailable because
        # setup_commands has not run since MIP died.
        if getattr(self, "_gmcp_room_seen", False)                 and kl not in getattr(self, "_gmcp_room_mob_names", {}):
            return none
        # GMCP said this is scenery, not a mob. The Blood Eagle ritual
        # scene is italic and sits in the mob-line slot, so only the wire
        # can tell them apart. A BLACKLIST, not a monster whitelist:
        # Room.Contents is entry-only, so a whitelist would go stale and
        # hide a mob that wandered in - while scenery does not change while
        # you stand in the room, so this stays correct for the whole visit.
        # Empty set (3k, which has no GMCP at all) = behaviour unchanged.
        if kl in getattr(self, "_gmcp_room_items", ()):
            return none
        for i, m in enumerate(self._run_mobs):
            match_l, target, contains = m[0], m[1], m[2]
            if not ((match_l in kl) if contains else (kl == match_l)):
                continue
            if gated and len(m) > 3 and m[3] and not self._run_gate_ok(m[3]):
                continue
            return (i, target, key) if ranked else (target, key)
        return none

    def _run_gate_ok(self, cond):
        """A mob entry's `if` gate, e.g. "blur_n>=3", against self.vars.
        An unknown var reads as 0: 3s prints the blur count only in a
        fight, so "unknown fails every gate" would never fight and never
        learn it. Said once per run so it is not silent."""
        if not cond:
            return True
        m = RUN_GATE_RE.match(cond)
        if not m:
            return False
        var, op, n = m.group(1), m.group(2), int(m.group(3))
        val = self.vars.get(var)
        if val is None:
            if not getattr(self, "_run_gate_warned", False):
                self._run_gate_warned = True
                self.write_local(f"[run] {var} unknown yet - reading it as "
                                 "0 until the mud shows it.", "#cc9933")
            val = 0
        return {">=": val >= n, "<=": val <= n, "==": val == n,
                ">": val > n, "<": val < n}[op]

    def _run_before_cmds(self, target):
        """The `before` commands of the mob entry that kill keyword came
        from (e.g. `blur` ahead of Otyg), or []."""
        for m in self._run_mobs:
            if m[1] == target and len(m) > 4 and self._run_gate_ok(m[3]):
                return list(m[4])
        return []

    def _run_scan_mob(self, gated=True):
        """The whitelisted mob seen in this room since the last step, as
        (target_keyword, display_name) or (None, None).

        Prefer the latch set by _run_scan_markers when the line ARRIVED.
        _run_lines is a 60-line window, so a long reply that lands in the
        same step - an `i`, a `who`, an auction history, typed by hand or
        fired by a reaction - can push the mob line out before this runs.
        That is how Blackguard of Capricorn was walked past on 2026-09-09:
        the mob line was the 6th of 68 appends and the window kept the last
        60. Latching on arrival makes the window size irrelevant; the sweep
        below stays as a fallback so this can only ever find MORE than it
        used to."""
        # The `mobs` list order is a priority, so every source is ranked
        # rather than first-found: Room.Contents listed five recruits
        # before two guards (room 149), and Otyg beside a recruit (205).
        # Ties keep the old preference: latch, then GMCP, then text.
        # The latch is matched ungated on arrival, so re-match it here.
        best = (None, None, None)
        if self._run_mob_latch:
            best = self._run_match_mob_line(self._run_mob_latch[1],
                                            gated=gated, ranked=True)
        # GMCP's monster list, which arrives with the room and BEFORE any
        # text - this is what lets the bot act without waiting for the
        # display. Kept honest across kills by gmcp_room_death; scenery
        # never reaches it, because Room.Contents types the Blood Eagle
        # ritual scene as an `item`.
        names = getattr(self, "_gmcp_room_mob_names", {})
        cands = [(n, names.get(n, None))
                 for n in getattr(self, "_gmcp_room_monsters", {})]
        cands += [(raw, None) for raw in self._run_lines]
        for raw, display in cands:
            i, target, key = self._run_match_mob_line(raw, gated=gated,
                                                      ranked=True)
            if target and (best[0] is None or i < best[0]):
                best = (i, target, display or key)
        return best[1], best[2]

    def _run_held(self):
        """Why movement is held right now, or "" if it is not.

        A hold stops the bot STEPPING, nothing else: combat still resolves
        and room mobs are still killed, which is what the blind and stomp
        reactions want (stand and fight, just do not walk).
        """
        now = time.time()
        if self._run_hold_phrase:
            if now >= self._run_hold_deadline:
                phrase, self._run_hold_phrase = self._run_hold_phrase, ""
                self._run_hold_why = ""
                self.write_local(
                    f"[run] gave up waiting for '{phrase}' - carrying on. "
                    "(Was the line gagged, or reworded?)", "#cc9933")
                return ""
            return self._run_hold_why or "held"
        if now < self._run_hold_until:
            return self._run_hold_why or "held"
        return ""

    def _run_release(self, clean):
        """A pause:true reaction ends when its `resume` phrase arrives."""
        if not self._run_hold_phrase:
            return
        if self._run_hold_phrase in clean.lower():
            self._run_hold_phrase = ""
            self._run_hold_why = ""
            self.write_local("[run] resumed.", "#88cc88")

    def _run_react(self, clean):
        """Run the bot's `reactions` against one line of MUD text."""
        low = clean.lower()
        for r in self._run_reactions:
            if r["on"] not in low:
                continue
            latch = r["once"]
            if latch:
                key = latch if isinstance(latch, str) else r["on"]
                if key in self._run_fired:
                    continue
                self._run_fired.add(key)
            if r["say"]:
                self.write_local(f"*** {r['say']} ***", "#ffdd55")
            # if_clear guards the COMMANDS, not the pause: examining a chest
            # mid-fight throws away combat rounds, but standing still while
            # blind is right whether or not something is hitting us.
            if r["do"] and not (r["if_clear"] and self._run_scan_mob()[0]):
                self._run_fire(r["do"], r["after"])
            pause = r["pause"]
            if pause == "stop":
                self._run_stop(r["say"] or f"reaction: {r['on']}")
                return
            if pause is True:
                self._run_hold_why = f"waiting for '{r['resume']}'"                     if r["resume"] else "held"
                if r["resume"]:
                    self._run_hold_phrase = r["resume"]
                    # Ceiling: a resume line that never comes (gagged,
                    # reworded, missed) must not hang the bot forever.
                    self._run_hold_deadline = time.time() + max(
                        5.0, float(self.setting("run_hold_max_s", 120)))
                else:
                    self._run_hold_until = time.time() + 5.0
            elif isinstance(pause, (int, float)) and pause > 0:
                self._run_hold_until = max(self._run_hold_until,
                                           time.time() + float(pause))
                self._run_hold_why = f"pausing {pause:g}s"

    def _run_fire(self, cmds, after=0.0):
        """Send a reaction's commands, optionally after a delay."""
        if after > 0:
            self.root.after(int(after * 1000),
                            lambda: self._run_on and self._run_fire(cmds))
            return
        for c in cmds:
            self.send_line(c)

    def _run_scan_markers(self, spans, clean):
        """One room line for Run: buffer it for the mob scan, and flag a
        non-party player (look_player underline marker) so Run cedes the room
        - the same skip behaviour Bot/Hunt have. On a MUD without the asets
        (e.g. 3k) there's no marker, so skip_phrases is the cross-mud fallback."""
        self._run_prompt_line(clean)
        self._run_lines.append(clean)
        self._run_lines = self._run_lines[-60:]
        if self._run_mob_latch is None:          # survives the 60-line window
            # ungated: the `if` gate is read at scan time, not arrival
            _t, _n = self._run_match_mob_line(clean, gated=False)
            if _t:
                self._run_mob_latch = (_t, _n)
        # A `find` bot walks its route watching for one phrase - the 3k TV
        # area's entrance wanders around Chaos, so the job is to spot it,
        # not to kill anything. Seeing it ends the run.
        find = getattr(self, "_run_find", None)
        if find and self._run_on and find[0] in clean.lower():
            self.write_local(f"*** {find[1]} ***", "#ffdd55")
            self._run_stop(find[1])
            return
        self._run_release(clean)
        self._run_react(clean)
        if not self._run_on:            # a "stop" reaction ended the run
            return
        low = clean.lower()
        # `discover`: note WHERE something is while sweeping. Kayos Wars
        # randomises its bunkers and landing pad each event, so their
        # rooms can't be data - the route has to find them. The locator
        # supplies the room, which is why this can't run unlocated.
        for d in getattr(self, "_run_discover", None) or ():
            if d["match"] not in low:
                continue
            if getattr(self, "_run_grid", False):
                if getattr(self, "_run_in_leg", False):
                    continue    # position isn't tracked inside a leg
                seen = self._run_found.setdefault(d["store"], [])
                xy = self._run_grid_xy
                if xy in seen or len(seen) >= int(d.get("max") or 1):
                    continue
                seen.append(xy)
                self.write_local(f"[run] {d['store']} {len(seen)}: "
                                 f"grid {xy[0]},{xy[1]}", "#88cc88")
                continue
            if not (self.locator and self.locator.located):
                self.write_local(
                    f"[run] saw '{d['store']}' but we are not located on "
                    "the map - can't record where.", "#cc9933")
                continue
            seen = self._run_found.setdefault(d["store"], [])
            rid = self.locator.room_id
            if rid in seen or len(seen) >= int(d.get("max") or 1):
                continue
            seen.append(rid)
            self.write_local(f"[run] {d['store']} {len(seen)}: room {rid}",
                             "#88cc88")
        # `pickup`: something worth taking is on the floor.
        for p in getattr(self, "_run_pickup", None) or ():
            if p["match"] in low:
                self.send_line(p["send"])
        # A refused move. Each area's coder writes their own wording, so
        # the phrases are per-bot data, not guesswork. Two things follow:
        # the step must not count as taken, and the map marker must go
        # back - tin_advance_position moved it when the command was SENT
        # and we never actually left the room.
        for b in getattr(self, "_run_blocked", None) or ():
            if b in low:
                self._run_was_blocked = True
                self.tin_undo_last_move()
                break
        # Inventory reply during the seed window: '3  An intricate digital
        # key.' means we start with three, not zero.
        if getattr(self, "_run_seeding", False):
            for it in self._run_seed:
                if it["match"] in low:
                    m = RUN_INV_COUNT_RE.match(clean)
                    n = int(m.group(1)) if m else 1
                    store = it["store"]
                    self._run_counts[store] = self._run_counts.get(store, 0) + n
                    break
        # `count`: tally confirmations, so a fast run can tell when it has
        # enough (kayos needs 3 keys before the bunkers are any use).
        for c in getattr(self, "_run_count", None) or ():
            if any(m in low for m in c["match"]):
                store = c["store"]
                n = self._run_counts.get(store, 0) + 1
                self._run_counts[store] = n
                self.write_local(f"[run] {store} x{n}", "#88cc88")
                break
        _ital, under = self._line_markers(spans)
        if under and not self._line_is_party(clean):
            self._run_room_player = True

    def _run_room_blocked(self):
        """Reason to skip this room (non-party player, or a skip_phrase like a
        guild disguise), or None to hunt it normally."""
        if self._run_room_player or getattr(self, "_gmcp_room_player", False):
            return "player"
        for raw in self._run_lines:
            low = raw.lower()
            for ph in self._run_skip:
                if ph in low:
                    return f"'{ph}'"
        return None

    def _run_send_step(self, step):
        owed = 0
        for cmd in step.split(";"):
            cmd = cmd.strip()
            if not cmd:
                continue
            if cmd.startswith("#"):
                # A client command, not something to send the MUD. Legs use
                # this to re-pin the map (#mapgo): all three Kayos bunker
                # interiors are the SAME mapped rooms, so entering one has
                # to tell the locator where it now is.
                self.client_command(cmd)
            else:
                self.send_line(cmd)
                owed += 1
        self._run_prompts_owed = owed   # one prompt line per mud command

    def _run_prompt_line(self, clean):
        """A bare prompt LINE ('>') ends the room display - tintin's `^>$`.

        3k has no GMCP and its prompt is newline-terminated, so neither
        Room.Contents nor a protocol "prompt" event ever releases the room
        wait there; without this run_move_ms is the pace. Movement waits
        only, one prompt per command sent, and a prompt with no text since
        the step is a stale one from an earlier command."""
        if not (getattr(self, "_run_waiting_room", False)
                and getattr(self, "_run_expect_room", False)
                and not getattr(self, "_run_room_ready", False)):
            return
        if clean.strip() != str(self.setting("run_prompt_line", ">")):
            return
        if not any(ln.strip() for ln in self._run_lines):
            return
        self._run_prompts_owed = getattr(self, "_run_prompts_owed", 1) - 1
        if self._run_prompts_owed <= 0:
            self._run_on_prompt()

    def _run_tally_met(self):
        """Fast run whose counted requirements are already satisfied."""
        if not getattr(self, "_run_fast", False):
            return False
        if getattr(self, "_run_seeding", False):
            return False
        needs = (getattr(self, "_run_until", None) or {}).get("counts") or {}
        if not needs:
            return False
        counts = getattr(self, "_run_counts", None) or {}
        return all(counts.get(k, 0) >= int(v) for k, v in needs.items())

    def _run_combat_pointless(self):
        """Fast run, on the SWEEP, with the tallies already satisfied.

        The grid is fought for one reason - the keys it drops. Holding
        enough of them, the rest of the sweep exists only to reveal where
        the bunkers and the pad are, so fighting is pure delay. Never
        applies inside a leg: bunker and spaceship mobs BLOCK movement and
        have to be killed."""
        if not getattr(self, "_run_fast", False):
            return False
        if getattr(self, "_run_in_leg", False)                 and self._run_idx > getattr(self, "_run_leg_travel", 0):
            # Inside the objective itself (bunker, spaceship) mobs BLOCK the
            # way and must die. The leg's leading steps are just travel back
            # across the grid, where they don't - and with the keys already
            # in hand, stopping to fight there is pure delay.
            return False
        if getattr(self, "_run_seeding", False):
            return False
        return self._run_tally_met()

    def _run_have_enough(self):
        """Fast run only: is the sweep's job already done?

        The grid exists to yield the keys and to reveal where the legs
        go; once both are in hand the remaining rooms are just reps. The
        bot declares what "enough" means (`fast_until`), so this stays
        data rather than a guess about the area."""
        if not getattr(self, "_run_fast", False):
            return False
        if getattr(self, "_run_seeding", False):
            return False        # still counting what we already hold
        until = getattr(self, "_run_until", None) or {}
        if not until:
            return False
        counts = getattr(self, "_run_counts", None) or {}
        for store, need in (until.get("counts") or {}).items():
            if counts.get(store, 0) < int(need):
                return False
        found = getattr(self, "_run_found", None) or {}
        for store, need in (until.get("found") or {}).items():
            if len(found.get(store) or []) < int(need):
                return False
        return True

    def _run_next_leg(self):
        """Start the next follow-up objective, if there is one.

        Called when the main route finishes. The sweep is what DISCOVERS
        where the legs go (Kayos moves its bunkers and pad every event),
        so the legs can only be built now, not loaded up front. Returns
        True if a leg was queued and the run should continue."""
        while getattr(self, "_run_legs", None):
            leg = self._run_legs[0]
            targets = self._run_leg_targets(leg)
            done = getattr(self, "_run_leg_done", 0)
            if done >= len(targets):
                self._run_legs.pop(0)
                self._run_leg_done = 0
                continue
            steps = self._run_build_leg(leg, targets[done])
            self._run_leg_done = done + 1
            if not steps:
                continue                # unreachable: on to the next target
            self._run_path = steps
            self._run_idx = 0
            # The fast cutoff belongs to the SWEEP only. Its condition stays
            # true once satisfied, so leaving it armed truncated every leg
            # the tick after it was queued - all three bunkers and the pad
            # were queued and abandoned in turn (live 2026-09-06).
            self._run_in_leg = True
            self._run_lines = []
            self._run_mob_latch = None
            self._run_acted = False
            self._run_room_player = False
            self._run_room_enter_t = time.time()
            label = leg.get("label") or leg.get("each") or leg.get("at")
            self.write_local(
                f"[run] {label} {self._run_leg_done}/{len(targets)}: "
                f"{len(steps)} step(s).", "#88cc88")
            self.send_line(self.setting("bot_refresh_command", "glance"))
            return True
        return False

    def _run_leg_targets(self, leg):
        """Which discovered rooms this leg runs against.

        `each` runs the leg once per room found under that name (the 3
        bunkers); `at` runs it once, at the first (the landing pad)."""
        found = getattr(self, "_run_found", None) or {}
        if leg.get("each"):
            return list(found.get(leg["each"]) or [])
        if leg.get("at"):
            return (found.get(leg["at"]) or [])[:1]
        return []

    def _run_build_leg(self, leg, target):
        """The leg, as path steps: walk there, then do the thing.

        Everything is commands and pathfinding produces commands, so a
        leg needs no engine of its own - it becomes more path. Returns []
        when the target can't be reached, and the caller skips it."""
        grid = getattr(self, "_run_grid", False)
        if grid:
            walk = self._grid_route(self._run_grid_xy, target)
            # Every leg ends back where it started: the bunker's exit_path
            # leads out onto its own grid room (the pad leg is the last).
            self._run_grid_xy = target
        else:
            here = self.locator.room_id if (self.locator and
                                            self.locator.located) else None
            if here is None or not self.tmap:
                return []
            walk = self.tmap.path(here, target) if here != target else []
        if walk is None:
            self.write_local(f"[run] no path to room {target} - skipping "
                             "this leg.", "#cc9933")
            return []
        if walk and self._run_tally_met():
            # Nothing left to fight for out here, so don't pace it room by
            # room waiting to scan each one - send the whole walk at once.
            # tin_advance_position still runs per command, so the map keeps
            # up. 3w7s rather than w, wait, w, wait...
            steps = [";".join(walk)]
            self._run_leg_travel = 1
        else:
            steps = list(walk)
            self._run_leg_travel = len(walk)
        if leg.get("send"):
            steps.append(leg["send"])
        if leg.get("pin") and not grid:
            steps.append(f"#mapgo {leg['pin']}")
        path = (leg.get("path_fast") if getattr(self, "_run_fast", False)
                and leg.get("path_fast") else leg.get("path"))
        steps.extend(path or [])
        if leg.get("then"):
            steps.append(leg["then"])
        steps.extend(leg.get("exit_path") or [])
        if leg.get("pin_back") and not grid:
            steps.append(f"#mapgo {target}")
        return steps

    _GRID_DELTA = {"n": (0, 1), "s": (0, -1), "e": (1, 0), "w": (-1, 0),
                   "ne": (1, 1), "nw": (-1, 1), "se": (1, -1),
                   "sw": (-1, -1)}

    @classmethod
    def _grid_walk_xy(cls, xy, steps):
        """Position after taking `steps` from `xy`; non-moves don't count."""
        x, y = xy
        for step in steps:
            for cmd in str(step).split(";"):
                dx, dy = cls._GRID_DELTA.get(cmd.strip().lower(), (0, 0))
                x, y = x + dx, y + dy
        return (x, y)

    @staticmethod
    def _grid_route(here, there):
        """Moves from one grid square to another: east/west, then north/south."""
        dx, dy = there[0] - here[0], there[1] - here[1]
        return (["e" if dx > 0 else "w"] * abs(dx)
                + ["n" if dy > 0 else "s"] * abs(dy))

    def _run_tick(self):
        self._run_job = None
        if not self._run_on:
            return
        if not (self.conn and self.conn.alive):
            self._run_stop("disconnected"); return
        # deadman: the bot never keeps it alive - finish any fight, then stop.
        if self.deadman_tripped:
            if self.in_combat:
                self._run_reschedule(1.0); return
            self._run_stop("deadman tripped"); return
        # Fight resolution is driven SOLELY by in_combat (the FFF K=enemy
        # field): True while a mob is engaged, False the instant it dies/flees.
        # Verified reliable on 3k. We deliberately do NOT gate on the kill line
        # (`dealt the killing blow`) - a necro's undead pet dying produces that
        # line too, which was making the bot leave mid-fight. No time caps: a
        # fight ends when K clears, however long that takes.
        if self.in_combat and not self._run_killing:    # engaged (our kill/aggro)
            self._run_killing = True
            self._run_engaged = True
            self._run_kill_start = time.time()
        if self._run_killing:
            if self.in_combat:
                self._run_engaged = True
                self._run_reschedule(1.0); return        # fight in progress
            if self._run_engaged:                        # enemy cleared -> over
                self._run_killing = False
                self._run_engaged = False
                self._run_combat_end = time.time()
                self._run_acted = False                  # re-check room for more
                self._run_lines = []                     # drop the dead mob line
                self._run_mob_latch = None
                self._run_room_enter_t = time.time()
                self._run_room_player = False
                for c in self._run_after_kill:           # loot, e.g. 'get plate'
                    self.send_line(c)
                self._arm_post_kill_resume()             # guild revalrie hold
                self.send_line(self.setting("run_refresh_command", "look"))
                self._run_step_sent()   # same race after a kill: the re-scan
                                        # must see the look reply, not guess
                self._run_reschedule(self._run_postcombat_s()); return
            # Sent the kill but combat hasn't registered yet. 3s lags a beat
            # before the first hit lands (the Hunt bot's hunt_engage_grace_ms
            # gotcha) - don't roam off a live mob after the short settle. While
            # the target is still in the room AND we're inside the engage grace,
            # keep waiting, re-issuing the kill in case the first whiffed on a
            # keyword/lag; autocombat finishes it once engaged. Only give up
            # once the grace fully expires (mob gone, or keyword never took).
            if time.time() - self._run_kill_start < self._run_engage_grace_s():
                # A player seen since the first kill (their line landed
                # late) means stop poking at a mob that may be theirs.
                target, _name = (None, None) if self._run_room_blocked() \
                    else self._run_scan_mob(gated=False)
                # Ungated above: the blur just spent can gate a lone guard
                # out before the fight registers - it is still there.
                if target:      # re-poke the CHOSEN mob; cheap if dead.
                    # A blur sent before the kill can flip the gate to
                    # recruits mid-grace - the guard fight still stands.
                    target = getattr(self, "_run_kill_target", None) \
                        or target
                    self.send_line(f"kill {target}")
                self._run_reschedule(self._run_settle_s()); return
            self._run_killing = False                    # whiffed - move on
        if time.time() - self._run_combat_end < self._run_postcombat_s() \
                or self._post_kill_holding():
            self._run_reschedule(0.4); return            # loot/harvest/revalrie
        # The room has to have LANDED before its mobs can be scanned. Poll
        # briefly for the prompt; run_move_ms is only the ceiling, so the
        # worst case is the old fixed-timer behaviour and the normal case is
        # ~100-200ms on a nil-lag mud.
        # getattr, not a bare read: #hotswap swaps the class without re-running
        # __init__, so a session started before this feature existed has none
        # of these three - same reason as the pending-move and _sz_restore
        # defaults above. Defaulting to "not waiting" degrades to the old
        # fixed-timer path, which is exactly the right fallback.
        if getattr(self, "_run_waiting_room", False)                 and not getattr(self, "_run_room_ready", False):
            if time.time() - getattr(self, "_run_wait_t0", 0.0)                     < self._run_move_s():
                self._run_reschedule(0.05); return
            self._run_waiting_room = False      # no prompt came - fall back
        # cede a room with a non-party player (or a skip_phrase), else clear
        # its whitelisted mobs before advancing
        if not self._run_acted:
            if self._run_room_attackers() and \
                    time.time() - self._run_room_enter_t < self._run_engage_grace_s():
                # The room text already shows a mob mid-attack, but
                # self.in_combat (FFF K/enemy) hasn't caught up yet - hold
                # movement instead of reading the room as clear.
                self._run_reschedule(self._run_settle_s()); return
            self._run_acted = True
            blocked = self._run_room_blocked()
            if blocked:
                self.write_local(f"[run] {blocked} in room - skipping.",
                                 "#cc9933")
            else:
                if self._run_combat_pointless():
                    target, name = None, None   # keys in hand: just walk
                else:
                    target, name = self._run_scan_mob()
                if target:
                    self.write_local(f"[run] {name} -> kill {target}",
                                     "#88cc88")
                    self._run_killing = True
                    self._run_engaged = False
                    self._run_kill_start = time.time()
                    self._run_kill_target = target
                    for c in self._run_before_cmds(target):  # e.g. blur
                        self.send_line(c)
                    self.send_line(f"kill {target}")
                    self._run_reschedule(self._run_settle_s()); return
        # A fast run stops sweeping the moment it holds everything the
        # follow-up legs need, and goes straight to them.
        if (not getattr(self, "_run_in_leg", False)
                and self._run_have_enough() and self._run_legs):
            self.write_local("[run] have what the objectives need - "
                             "skipping the rest of the route.", "#88cc88")
            self._run_idx = len(self._run_path)
        # A reaction may hold the route (blind, a stomp, a chest to search).
        # Checked here, after combat and the room's mobs, so a hold never
        # stops us fighting - only stepping.
        held = self._run_held()
        if held:
            self._run_reschedule(0.5); return
        # advance along the route
        if self._run_idx >= len(self._run_path):
            if self._run_loop:
                self._run_idx = 0
                self._run_lines = []
                self._run_mob_latch = None
                self._run_room_enter_t = time.time()
                self._run_acted = False
                self._run_room_player = False
                self.write_local("[run] loop complete - restarting route.",
                                 "#88cc88")
                self._run_reschedule(self._run_move_s()); return
            if self._run_next_leg():
                self._run_reschedule(self._run_move_s()); return
            self._run_stop("route complete"); return
        if getattr(self, "_run_was_blocked", False):
            # The last step was refused (a walling mob, a shut door). Don't
            # count it as taken - re-send it instead of walking on down a
            # route we never actually advanced along.
            self._run_was_blocked = False
            self._run_lines = []
            self._run_mob_latch = None
            self._run_send_step(self._run_path[self._run_idx - 1]
                                if self._run_idx else self._run_path[0])
            self._run_step_sent(expect_room=True)
            self._run_reschedule(0.05); return
        step = self._run_path[self._run_idx]
        self._run_idx += 1
        if getattr(self, "_run_grid", False) \
                and not getattr(self, "_run_in_leg", False):
            self._run_grid_xy = self._grid_walk_xy(self._run_grid_xy, [step])
        self._run_lines = []
        self._run_mob_latch = None
        self._run_room_enter_t = time.time()
        self._run_acted = False
        self._run_room_player = False
        self._run_send_step(step)
        self._run_step_sent(expect_room=True)
        self._run_reschedule(0.05)

    # -------------------------------------------- guild macros (gated)
    # A guild's cascade "macros" section names a gated step sequence -
    # send, wait for text, send the next - run with its capitalized name
    # (e.g. "Autoregen sword" for the bladesinger rune chain in
    # muds/3k/guilds/bladesingers.json). New running aliases are pure
    # data: add an entry to "macros", no code change needed.
    def _macro_defs(self):
        return self.cascade.get("macros", {}) or {}

    def cmd_macro(self, name, arg):
        a0 = arg.strip().split()[0].lower() if arg.strip() else ""
        if a0 in ("off", "stop", "halt"):
            if self._macro_on and self._macro_name == name:
                self._macro_stop("stopped")
            elif self._macro_on:
                self.write_local(
                    f"[macro] '{self._macro_name}' is running, not '{name}'.",
                    "#cc9933")
            else:
                self.write_local(f"[macro] '{name}' is not active.",
                                 "#cc9933")
            return
        if self._macro_on:
            self.write_local(
                f"[macro] '{self._macro_name}' already running. "
                f"{self._macro_name.title()} off to stop.", "#cc9933")
            return
        steps = self._macro_defs().get(name)
        if not steps:
            self.write_local(f"[macro] '{name}' has no steps.", "#cc6666")
            return
        item = arg.strip()
        if not item:
            self.write_local(f"Usage: {name.title()} <item>", "#cc9933")
            return
        self._macro_steps = [
            (str(s.get("cmd", "")).replace("{x}", item),
             str(s["wait"]).strip().lower() if s.get("wait") else None)
            for s in steps]
        self._macro_name = name
        self._macro_idx = 0
        self._macro_on = True
        self.write_local(
            f"[macro] '{name}' on '{item}': {len(self._macro_steps)} "
            f"step(s). {name.title()} off to stop.", "#66cc66")
        self._macro_advance()

    def _macro_advance(self):
        if not self._macro_on:
            return
        if self._macro_idx >= len(self._macro_steps):
            self._macro_stop("done")
            return
        cmd, wait = self._macro_steps[self._macro_idx]
        self.send_line(cmd)
        if wait is None:
            self._macro_idx += 1
            self._macro_advance()
            return
        if self._macro_job:
            self.root.after_cancel(self._macro_job)
        self._macro_job = self.root.after(
            int(self.setting("macro_step_timeout_ms", 20000)),
            self._macro_timeout)

    def _macro_timeout(self):
        self._macro_job = None
        if not self._macro_on:
            return
        _cmd, wait = self._macro_steps[self._macro_idx]
        self._macro_stop(
            f"no \"{wait}\" seen within the timeout - stopped at step "
            f"{self._macro_idx + 1}/{len(self._macro_steps)}")

    def _macro_scan_line(self, clean):
        if not self._macro_on or self._macro_idx >= len(self._macro_steps):
            return
        _cmd, wait = self._macro_steps[self._macro_idx]
        if wait is None or wait not in clean.lower():
            return
        if self._macro_job:
            self.root.after_cancel(self._macro_job)
            self._macro_job = None
        self._macro_idx += 1
        self._macro_advance()

    def _macro_stop(self, why=""):
        self._macro_on = False
        if self._macro_job:
            self.root.after_cancel(self._macro_job)
            self._macro_job = None
        self.write_local(f"[macro] '{self._macro_name}' {why or 'off'}.",
                         "#aa88cc")

    # ------------------------------------------------ explore (auto-chart)
    # Walk an area's open stubs and chart the rooms beyond, so you don't have
    # to do it by hand. Scopes to the current room's area; pathfinds to the
    # nearest unprobed stub over charted edges, then sends the stub's move -
    # all THROUGH the charting gate, which lock-steps + rates each arrival.
    # A stub that doesn't chart (locked door, one-way, no BAD) is remembered
    # as tried so it isn't retried; newly-charted rooms add their own stubs to
    # the frontier, so the area fills outward until nothing reachable is left.
    # ---- chartwalk: `Chart <entry> [return] [simple]` -----------------------
    # One-shot initial charter: from the room you stand in, take an entry
    # command into an unknown area, chart every room + complete every stub
    # (bounded to the entry room's rated area_id, so it stops at foreign-area
    # rooms AND the start room), then return to start and report. Reuses the
    # Explore engine: bootstrap to learn the area_id, then `_explore_tick`.
    COMPASS_DIRS = frozenset(
        ("n", "s", "e", "w", "ne", "nw", "se", "sw", "u", "d"))
    # Explore only auto-probes the eight horizontal directions (cardinal +
    # ordinal). Up/down/enter/out/in/special exits break the 2D map and are
    # left for manual review (see _explore_flag_review), not auto-walked.
    CARDINAL_DIRS = frozenset(("n", "s", "e", "w", "ne", "nw", "se", "sw"))
    _REVERSE_DIR = {"n": "s", "s": "n", "e": "w", "w": "e",
                    "ne": "sw", "sw": "ne", "nw": "se", "se": "nw",
                    "u": "d", "d": "u"}
    # Explore keeps charting ON (gated, position confirmed by each room packet)
    # for short hops between stubs - so it can never chart from a stale room.
    # Only a jump of MORE than this many rooms drops charting for a fast walk,
    # which by then is across a mostly-mapped, reliable region.
    _EXPLORE_FAR_HOPS = 2
    # Moves sent per tick on an UNGATED travel leg (charting off). One hop per
    # 0.4s tick made far travel timer-bound; a small burst lets the server
    # queue them while staying interruptible (combat/deadman/Esc are checked
    # between bursts) and bounding any overshoot when a leg goes wrong.
    _EXPLORE_TRAVEL_BURST = 4

    def cmd_chartwalk(self, arg):
        toks = arg.split()
        if toks and toks[0].lower() in ("off", "stop", "halt"):
            if self._explore_on:
                self._explore_stop("stopped")
            else:
                self.write_local("Chart walk is not running.", "#cc9933")
            return
        if self._explore_on:
            self.write_local("[chart] already running. Chart off / #stop "
                             "to stop.", "#cc9933")
            return
        simple = any(t.lower() == "simple" for t in toks)
        toks = [t for t in toks if t.lower() != "simple"]
        if not toks:
            self.write_local("Usage: Chart <entry-cmd> [return-cmd] [simple]",
                             "#cc9933")
            return
        entry = toks[0]
        return_cmd = toks[1] if len(toks) > 1 else None
        self._chartwalk_start(entry, return_cmd, simple)

    def _chartwalk_start(self, entry, return_cmd, simple):
        if self.map_backend != "sqlite" or self.mapdb is None:
            self.write_local("[chart] needs the sqlite map backend.",
                             "#cc6666")
            return
        s = self._sql_cur_vnum
        if s is None:
            self.write_local("[chart] location unknown - move a room first.",
                             "#cc6666")
            return
        self._explore_on = True
        self._explore_phase = "bootstrap"
        self._explore_return_to = s
        self._explore_simple = simple
        self._explore_entry = entry
        self._explore_return_cmd = return_cmd
        self._explore_area_id = None
        self._explore_area_name = "?"
        self._explore_tried = set()
        self._explore_fence = set()
        self._explore_recharted = set()
        self._explore_flagged = set()
        self._explore_rated_tried = set()
        self._explore_rating = None
        self._explore_rate_back = None
        self._explore_plan = []
        self._explore_target = None
        self._explore_travel = False
        self._explore_travel_dest = None
        self._explore_travel_wait = 0
        self._explore_start_n = 0
        self._explore_entered_chart = not self._sql_charting
        if self._explore_entered_chart:
            self.sql_set_chart_mode(True)
        self.write_local(
            f"[chart] entering via '{entry}' from #{s} to auto-chart the area"
            ". Charts every cardinal/ordinal stub (up/down/enter/out flagged "
            "for review), then returns. Chart off / #stop to stop. (Pauses in "
            "combat, stops on deadman; supervise it.)",
            "#66cc66")
        self.send_line(entry)                # gated -> charts the first room
        self._explore_reschedule(0.6)        # tick waits for the gate to settle

    def _chartwalk_bootstrap_done(self):
        """The entry move has settled; the first area room should be charted.
        Learn its area_id and hand off to the Explore loop."""
        v = self._sql_cur_vnum
        if v == self._explore_return_to or v is None \
                or not self.mapdb.has_room(v):
            self._explore_stop(f"entry '{self._explore_entry}' didn't reach a "
                               "new charted room"); return
        area_id = self._bot_area_of(v)
        if area_id is None:
            self._explore_stop("entry room has no area (rating failed?) - "
                               "can't scope the chart"); return
        self._explore_area_id = area_id
        self._explore_area_name = self._area_name(area_id)
        self._explore_start_n = self._explore_stub_count()
        self._explore_phase = "explore"
        self.write_local(
            f"[chart] in '{self._explore_area_name}' (#{v}) - charting outward.",
            "#66cc66")
        self._explore_audit_fix()       # correct any mischarts up front
        self._explore_flag_review()     # surface non-cardinal stubs up front
        self._explore_reschedule(0.2)

    def _chartwalk_begin_return(self):
        """Stubs exhausted - build the walk back to the start room."""
        self._explore_phase = "return"
        cur, s = self._sql_cur_vnum, self._explore_return_to
        plan = None
        edges = (self.mapdb.find_path(cur, s, self._explore_fence)
                 if cur != s else [])
        if edges is not None:
            plan = [c for e in edges for c in self._edge_cmds(e)]
        elif self._explore_return_cmd:
            # asymmetric entry (no charted edge home): walk back to the entry
            # room, then the given return command (e.g. 'out') hops to start.
            entry_room = self._chartwalk_entry_room()
            back = (self.mapdb.find_path(cur, entry_room, self._explore_fence)
                    if entry_room is not None else None)
            if back is not None:
                plan = [c for e in back for c in self._edge_cmds(e)]
                plan.append(self._explore_return_cmd)
        if plan is None:
            self._chartwalk_report("charted, but couldn't auto-return "
                                   f"(stranded at #{cur})")
            self._explore_stop("done (no path home)")
            return
        # Nothing left to chart - walk home fast with charting OFF (the return
        # phase is exempt from the 'charting turned off' stop in the tick).
        if self._sql_charting:
            self.sql_set_chart_mode(False, announce=False)
        self._explore_plan = plan
        self.write_local(
            f"[explore] done - walking back to the entrance #{s} "
            f"({len(plan)} hop(s))", "#66cc66")
        self._explore_reschedule(0.2)

    def _chartwalk_entry_room(self):
        """The first room charted past the start (dest of the entry edge)."""
        for e in self.mapdb.iter_exits(self._explore_return_to):
            if e["command"] == self._explore_entry \
                    or e["direction"] == self._explore_entry:
                return e["to_vnum"]
        return None

    def _chartwalk_report(self, why):
        n = self.mapdb.conn.execute(
            "SELECT COUNT(*) c FROM rooms WHERE area_id=?",
            (self._explore_area_id,)).fetchone()["c"] \
            if self._explore_area_id is not None else 0
        left = self._explore_stub_count()
        self.write_local(
            f"[chart] {why} - '{self._explore_area_name}': {n} rooms charted, "
            f"{left} stub(s) still open.", "#66cc66")

    def cmd_mapwipe(self, arg):
        """`Mapwipe confirm` - DELETE every room + exit of the current room's
        area so it can be re-charted from scratch (the area row/name is kept;
        inbound doors from other areas survive as stubs). Destructive, so bare
        `Mapwipe` only previews. Stand anywhere in the area to wipe."""
        if self.map_backend != "sqlite" or self.mapdb is None:
            self.write_local("[mapwipe] needs the sqlite map backend.",
                             "#cc6666")
            return
        if self._explore_on:
            self.write_local("[mapwipe] stop Explore first (Explore off).",
                             "#cc9933")
            return
        v = self._sql_cur_vnum
        area_id = self._bot_area_of(v) if v is not None else None
        if area_id is None:
            self.write_local("[mapwipe] this room has no charted area - stand "
                             "in a rated room of the area to wipe.", "#cc6666")
            return
        name = self._area_name(area_id)
        n = self.mapdb.conn.execute(
            "SELECT COUNT(*) c FROM rooms WHERE area_id=?",
            (area_id,)).fetchone()["c"]
        if arg.strip().lower() != "confirm":
            self.write_local(
                f"[mapwipe] would DELETE all {n} room(s) + exits of "
                f"'{name}' (#{area_id}) for a clean re-chart. Inbound doors from "
                "other areas become stubs. Type 'Mapwipe confirm' to do it.",
                "#cc9933")
            return
        rd, inb, lmd = self.mapdb.wipe_area(area_id)
        self.write_local(
            f"[mapwipe] wiped '{name}': {rd} room(s) deleted, {inb} inbound "
            f"exit(s) re-stubbed, {lmd} landmark(s) removed. Walk through it in "
            "Chart mode (or run Explore from a charted neighbour) to re-chart.",
            "#66cc66")
        self.sql_set_status()

    def cmd_mapcheck(self, arg):
        """`Mapcheck` - read-only audit of the current room's area. Lists the
        inconsistencies Explore looks for (reverse contradictions, same-
        direction collisions, dupe-target exits, unrated in-area rooms, and
        non-cardinal stubs) WITHOUT changing the map. Identity is room-id +
        area + exits only; short descs are never consulted."""
        if self.map_backend != "sqlite" or self.mapdb is None:
            self.write_local("[mapcheck] needs the sqlite map backend.",
                             "#cc6666")
            return
        v = self._sql_cur_vnum
        area_id = self._bot_area_of(v) if v is not None else None
        if area_id is None:
            self.write_local("[mapcheck] this room has no charted area - stand "
                             "in a rated room first.", "#cc6666")
            return
        name = self._area_name(area_id)
        issues = 0
        self.write_local(f"[mapcheck] auditing '{name}' (#{area_id})...",
                         "#88aacc")

        # same-direction collisions (with adjudication verdict)
        for d, t, froms in self.mapdb.same_dir_collisions(area_id):
            if self._is_irregular(t, *froms):
                continue        # known chaos-realm geometry, not a fault
            issues += 1
            rd = REVERSE_DIR.get(d)
            rev = self.mapdb.get_exit(t, rd) if rd else None
            winner = rev["to_vnum"] if rev else None
            if d in self.CARDINAL_DIRS and winner in froms:
                losers = [f for f in froms if f != winner]
                verdict = (f"#{t} {rd}->#{winner} confirms #{winner}; "
                           f"re-chart {losers}")
            else:
                verdict = "ambiguous (reverse exit doesn't resolve it)"
            self.write_local(
                f"  COLLISION {d}->#{t} from {sorted(froms)} - {verdict}",
                "#ff6666")

        # dupe-target exits (same room, 2+ dirs -> one room)
        for fv, tv, rows in self.mapdb.dupe_target_exits(area_id):
            if self._is_irregular(fv, tv):
                continue
            issues += 1
            dirs = ",".join(r["direction"] for r in rows)
            self.write_local(f"  DUPE #{fv}: {dirs} all -> #{tv}", "#ff6666")

        # reverse contradictions (informational; collisions above name the fix)
        rc = self.mapdb.reverse_contradictions(area_id)
        for a, d, b, c in rc:
            if self._is_irregular(a, b, c):
                continue
            issues += 1
            self.write_local(
                f"  REVERSE #{a} {d}->#{b}, but #{b} {REVERSE_DIR.get(d)}->#{c}",
                "#ffaa44")

        # unrated in-area frontier rooms
        unrated = sorted({r["to_vnum"]
                          for r in self.mapdb.unrated_frontier(area_id)})
        if unrated:
            issues += len(unrated)
            self.write_local(
                f"  UNRATED rooms linked from the area: {unrated} "
                "(Explore walks to + rates these)", "#ffaa44")

        # non-cardinal open stubs (manual review)
        nc = sorted(f"#{r['from_vnum']} {r['direction']}"
                    for r in self.mapdb.stubs_in_area(area_id)
                    if r["direction"] not in self.CARDINAL_DIRS)
        if nc:
            issues += len(nc)
            self.write_local(f"  NON-CARDINAL stubs (manual): {', '.join(nc)}",
                             "#ffaa44")

        self.write_local(
            f"[mapcheck] '{name}': {issues} issue(s) found."
            if issues else f"[mapcheck] '{name}': clean.",
            "#66cc66" if not issues else "#cc9933")

    def cmd_explore(self, arg):
        a = arg.strip().lower()
        if a in ("off", "stop", "halt"):
            if self._explore_on:
                self._explore_stop("stopped")
            else:
                self.write_local("Explore is not running.", "#cc9933")
            return
        if self._explore_on:
            n = self._explore_stub_count()
            self.write_local(
                f"[explore] running '{self._explore_area_name}' - "
                f"{n} stub(s) left. Explore off to stop.", "#cc9933")
            return
        bits = a.split()
        if bits[:1] == ["fence"]:
            # `Explore fence <dir>...`: never take these exits from THIS room
            # (like Hunt's Fence) - not probed, not routed through.
            v = self._sql_cur_vnum
            dirs = bits[1:]
            here = ([e["direction"] for e in self.mapdb.iter_exits(v)]
                    if v is not None and self.mapdb is not None else [])
            bad = [d for d in dirs if d not in here]
            if not dirs or bad:
                self.write_local(
                    "Usage: Explore fence <dir> [<dir>...] - exits of this "
                    f"room. Here: {', '.join(here) or '(none charted)'}",
                    "#cc6666")
                return
            self._explore_start(fence={(v, d) for d in dirs})
            return
        self._explore_start()

    def _explore_stub_count(self):
        """Open stubs Explore will actually auto-probe: cardinal/ordinal only,
        not yet tried. Non-directional stubs are reported separately, so they
        don't keep this count (and the 'complete' check) above zero."""
        if self.mapdb is None or self._explore_area_id is None:
            return 0
        return sum(1 for r in self.mapdb.stubs_in_area(self._explore_area_id)
                   if r["direction"] in self.CARDINAL_DIRS
                   and (r["from_vnum"], r["direction"]) not in self._explore_tried
                   and (r["from_vnum"], r["direction"]) not in self._explore_fence)

    def _explore_start(self, fence=None, _deadline=None):
        if self.map_backend != "sqlite" or self.mapdb is None:
            self.write_local("[explore] needs the sqlite map backend.",
                             "#cc6666")
            return
        v = self._sql_cur_vnum
        if v is None:
            self.write_local("[explore] location unknown - move a room, then "
                             "Explore.", "#cc6666")
            return
        area_id = self._bot_area_of(v)
        if area_id is None and not self.mapdb.has_room(v):
            # Not on the map yet. Charting charts (and rates) the room you
            # stand in, so turn it on and retry until the room lands.
            now = time.time()
            if _deadline is None:
                self._explore_pre_chart = not self._sql_charting
                if self._explore_pre_chart:
                    self.sql_set_chart_mode(True)
                self.write_local("[explore] charting this room first...",
                                 "#66cc66")
                _deadline = now + RATING_TIMEOUT + 1
            if now < _deadline:
                self.root.after(500, lambda: self._explore_start(fence,
                                                                 _deadline))
                return
        we_charted = _deadline is not None and self._explore_pre_chart
        if area_id is None:
            if we_charted:
                self.sql_set_chart_mode(False)
            self.write_local("[explore] this room has no charted area - can't "
                             "scope. Chart it first (on the overland: "
                             "Mapoverland <name>).", "#cc6666")
            return
        self._explore_on = True
        self._explore_area_id = area_id
        self._explore_area_name = self._area_name(area_id)
        self._explore_tried = set()
        self._explore_fence = set(fence or ())
        self._explore_recharted = set()
        self._explore_flagged = set()
        self._explore_rated_tried = set()
        self._explore_rating = None
        self._explore_rate_back = None
        self._explore_plan = []
        self._explore_target = None
        self._explore_travel = False
        self._explore_travel_dest = None
        self._explore_travel_wait = 0
        self._explore_phase = "explore"     # plain Explore: no bootstrap
        self._explore_return_to = v          # walk back to the entrance when done
        self._explore_simple = False
        self._explore_start_n = self._explore_stub_count()
        # auto-enter charting (the only mode that writes the map)
        self._explore_entered_chart = we_charted or not self._sql_charting
        if not self._sql_charting:
            self.sql_set_chart_mode(True)
        self.write_local(
            f"[explore] auto-charting '{self._explore_area_name}' - "
            f"{self._explore_start_n} open stub(s) (cardinal/ordinal only). "
            "Walks + probes each via the chart gate, then returns to this room. "
            "Explore off to stop. (Pauses in combat unless Toggle "
            "ignorecombat; stops on deadman; "
            "supervise it.)", "#66cc66")
        if self._explore_fence:
            self.write_local(
                "[explore] fenced off from this room: "
                + ", ".join(sorted(d for _, d in self._explore_fence))
                + " - never probed or walked through.", "#66cc66")
        self._explore_audit_fix()       # correct any mischarts up front
        self._explore_flag_review()     # surface non-cardinal stubs up front
        self._explore_reschedule(0.6)

    def _explore_stop(self, why=""):
        left = self._explore_stub_count()
        done = max(0, self._explore_start_n - left)
        self._explore_on = False
        self._explore_plan = []
        self._explore_target = None
        self._explore_recharted = set()
        self._explore_flagged = set()
        self._explore_rated_tried = set()
        self._explore_rating = None
        self._explore_rate_back = None
        self._explore_travel = False
        if self._explore_job:
            self.root.after_cancel(self._explore_job)
            self._explore_job = None
        # Whole plans are handed to the chart gate at once now, so a stop can
        # leave many Explore moves queued behind it - drop them, or they'd
        # keep walking after "stopped". (sql_set_chart_mode(False) also clears
        # the buffer, but the restore below doesn't always turn charting off.)
        if self._sql_chart_buf:
            n = len(self._sql_chart_buf)
            self._sql_chart_buf.clear()
            self._sql_chart_dbg(f"explore stop - dropped {n} queued move(s)")
        # Restore the charting state we started in. We turn charting OFF during
        # travel/return legs, so simply match the entry state: entered_chart
        # means we armed it (restore following); otherwise the user had it on
        # (re-arm it). Covers a mid-travel/return stop, not just a clean finish.
        if self._explore_entered_chart and self._sql_charting:
            self.sql_set_chart_mode(False)     # we armed it - restore following
        elif not self._explore_entered_chart and not self._sql_charting:
            self.sql_set_chart_mode(True)      # user had it on - re-arm it
        self._explore_entered_chart = False
        self.write_local(
            f"[explore] {why or 'off'} - charted {done} stub(s), "
            f"{left} left in '{self._explore_area_name}'.", "#aa88cc")

    def _explore_reschedule(self, secs):
        if self._explore_job:
            self.root.after_cancel(self._explore_job)
        self._explore_job = self.root.after(
            int(secs * 1000), self._explore_tick)

    def _explore_gate_idle(self):
        """True when the charting gate has drained the last move and is ready
        for the next - empty buffer, open gate, no pending no-BAD timer."""
        return (self._sql_gate_open and not self._sql_chart_buf
                and self._sql_gate_job is None)

    def _explore_next_stub(self):
        """Nearest reachable, unprobed stub in the area: (edges_to_it, row).
        Marks an unreachable stub tried so it isn't recomputed forever. Only
        cardinal/ordinal stubs are auto-probed; up/down/enter/out and special
        exits are left for manual review (see _explore_flag_review)."""
        cur = self._sql_cur_vnum
        # ONE shortest-path tree for the whole area, then pick the nearest
        # eligible stub by precomputed hop count - was a find_path (Dijkstra)
        # PER stub, which on a big 8-way grid ran tens of thousands of SQL
        # queries on the UI thread each pass and froze the client.
        dist, prev = self.mapdb.paths_from(cur, self._explore_fence)
        best = None
        best_d = None
        for row in self.mapdb.stubs_in_area(self._explore_area_id):
            if row["direction"] not in self.CARDINAL_DIRS:
                continue
            key = (row["from_vnum"], row["direction"])
            if key in self._explore_tried or key in self._explore_fence:
                continue
            fv = row["from_vnum"]
            d = 0 if fv == cur else dist.get(fv)
            if d is None:
                self._explore_tried.add(key)   # can't get there - skip it
                continue
            if best_d is None or d < best_d:
                best_d, best = d, row
        if best is None:
            return None
        fv = best["from_vnum"]
        edges = [] if fv == cur else self.mapdb.reconstruct_path(prev, cur, fv)
        return (edges, best)

    def _explore_restub(self, key, why):
        """Re-stub one mischarted edge so Explore re-walks it. Bounded by
        _explore_recharted (an edge that re-resolves the same way is corrected
        once, not forever). Returns 1 if it acted, else 0."""
        if key in self._explore_recharted:
            return 0
        self.mapdb.unlink_exit(*key)
        self._explore_recharted.add(key)
        self._explore_tried.discard(key)   # re-open for probing
        self.write_local(
            f"[explore] ERROR #{key[0]} {key[1]} - re-charting ({why})",
            "#ff6666")
        return 1

    def _explore_flag(self, keys, msg):
        """Report an unfixable inconsistency once (keyed on its exits)."""
        keys = list(keys)
        if all(k in self._explore_flagged for k in keys):
            return
        self._explore_flagged.update(keys)
        self.write_local(f"[explore] REVIEW {msg}", "#ffaa44")

    def _is_irregular(self, *vnums):
        """True if any of these rooms is a known map-audit exception (see
        mud.json): deliberately non-Euclidean Chaos geometry, or a stateful
        room like the Silicon Wraiths lift whose exits change with a button.
        Their asymmetry is real, so an audit finding involving one is not a
        fault - and acting on it is actively harmful:
        the w->1745 collision resolves to 1791, so Explore's auto-fix would
        re-stub 1744's west exit even though the mud states 1744 {w:1745}."""
        return any(v in self.irregular_rooms for v in vnums if v is not None)

    def _explore_audit_fix(self):
        """Detect & correct the maze mischarts Explore can adjudicate from
        room-ids + exit topology alone (short descs are never consulted):
          - two+ exits from ONE room to the same target (dupe_target_exits)
          - two+ rooms reaching one target via the SAME direction, where the
            target's reverse exit names the rightful owner (same_dir_collisions)
        The loser edge is re-stubbed for re-walking; ambiguous cases are
        flagged. Returns the number of edges re-stubbed (new stubs to walk)."""
        fixed = 0
        # (1) same room, two+ exits -> one target
        for from_v, to_v, rows in \
                self.mapdb.dupe_target_exits(self._explore_area_id):
            if self._is_irregular(from_v, to_v):
                continue        # real mud geometry - never "repair" it
            dirs = ",".join(r["direction"] for r in rows)
            cardinals = [r for r in rows
                         if r["direction"] in self.CARDINAL_DIRS]
            # only two+ plain compass exits is the unambiguous, re-walkable
            # mischart; a compass + special/enter to one room is ambiguous.
            if len(cardinals) >= 2:
                acted = sum(self._explore_restub(
                    (r["from_vnum"], r["direction"]),
                    f"also reaches #{to_v} via {dirs} from #{from_v}")
                    for r in cardinals)
                fixed += acted
                if acted:
                    continue
            self._explore_flag(
                [(r["from_vnum"], r["direction"]) for r in rows],
                f"#{from_v}: {dirs} all -> #{to_v} (can't auto-fix by hand)")
        # (2) two+ rooms reach one target via the same direction
        for d, to_v, froms in \
                self.mapdb.same_dir_collisions(self._explore_area_id):
            if self._is_irregular(to_v, *froms):
                continue        # real mud geometry - never "repair" it
            rd = REVERSE_DIR.get(d)
            rev = self.mapdb.get_exit(to_v, rd) if rd else None
            winner = rev["to_vnum"] if rev else None
            if d in self.CARDINAL_DIRS and winner in froms:
                # the target's reverse exit names the rightful owner; the
                # others charted the wrong room - re-stub them.
                acted = sum(self._explore_restub(
                    (f, d), f"#{to_v} {rd}->#{winner}, not #{f}")
                    for f in froms if f != winner)
                fixed += acted
                if acted:
                    continue
            self._explore_flag(
                [(f, d) for f in froms],
                f"{d}->#{to_v} claimed by {sorted(froms)} "
                "(reverse exit doesn't say which - resolve by hand)")
        return fixed

    def _explore_flag_review(self):
        """Report open stubs Explore won't auto-probe (up/down/enter/out and
        other non-cardinal exits), each one once, so they can be charted by
        hand. Returns the number newly flagged."""
        review = [r for r in self.mapdb.stubs_in_area(self._explore_area_id)
                  if r["direction"] not in self.CARDINAL_DIRS
                  and (r["from_vnum"], r["direction"])
                  not in self._explore_flagged]
        for r in review:
            self._explore_flagged.add((r["from_vnum"], r["direction"]))
        if review:
            dirs = ", ".join(f"#{r['from_vnum']} {r['direction']}"
                             for r in review)
            self.write_local(
                f"[explore] REVIEW: {len(review)} non-directional stub(s) "
                f"skipped - {dirs}", "#ffaa44")
        return len(review)

    def _explore_pick_frontier(self):
        """Nearest reachable unrated room (area_id NULL) hanging off an in-area
        room, that we haven't already walked to and rated. Returns
        (edges_to_it, vnum) or None. Unreachable ones are marked tried.

        Only rooms reached via a CARDINAL inbound edge are pursued: a one-way
        special exit (e.g. 'leave' into a foreign area) could strand us with no
        compass move back, so those are left for manual rating."""
        cur = self._sql_cur_vnum
        # ONE shortest-path tree, nearest candidate by precomputed hop count -
        # same shape as _explore_next_stub (was a find_path per candidate).
        dist, prev = self.mapdb.paths_from(cur, self._explore_fence)
        best = None
        best_d = None
        seen = set()
        for r in self.mapdb.unrated_frontier(self._explore_area_id):
            t = r["to_vnum"]
            if r["direction"] not in self.CARDINAL_DIRS:
                continue
            if (r["from_vnum"], r["direction"]) in self._explore_fence:
                continue
            if t in self._explore_rated_tried or t in seen:
                continue
            seen.add(t)
            d = 0 if t == cur else dist.get(t)
            if d is None:
                self._explore_rated_tried.add(t)    # can't reach it - skip
                continue
            if best_d is None or d < best_d:
                best_d, best = d, t
        if best is None:
            return None
        edges = [] if best == cur else self.mapdb.reconstruct_path(
            prev, cur, best)
        return (edges, best)

    def _explore_begin_rating(self, fr):
        """Walk to an unrated room (charting off, fast) so we can rate it; if
        we're already standing in it, rate now."""
        edges, t = fr
        self._explore_rating = t
        # remember how to back out if it rates foreign (reverse of the final,
        # cardinal entry edge - pick_frontier guarantees it's a compass move).
        self._explore_rate_back = (REVERSE_DIR.get(edges[-1]["direction"])
                                   if edges else None)
        if edges:
            self._explore_travel = True
            self._explore_travel_dest = t        # verified on arrival
            self._explore_travel_wait = 0
            if self._sql_charting:
                self.sql_set_chart_mode(False, announce=False)
            self._explore_plan = [c for e in edges for c in self._edge_cmds(e)]
            self.write_local(
                f"[explore] unrated #{t} - walking there to rate it "
                f"({len(self._explore_plan)} hop(s))", "#6699cc")
            self._explore_reschedule(0.2)
        else:
            self.write_local(f"[explore] rating unrated #{t} in place",
                             "#6699cc")
            self.sql_send_rating()
            self._explore_reschedule(0.6)

    def _explore_finish_rating(self):
        """A walked-to rating settled. If the room rated into THIS area it was a
        hole - it folds in and its stubs become reachable; otherwise it's a
        neighbour or an overland border (rated area-less, 'Caution is Advised')
        and we leave it. Either way we never re-rate it this run."""
        t = self._explore_rating
        self._explore_rating = None
        self._explore_rated_tried.add(t)
        room = self.mapdb.get_room(t)
        area = room["area_id"] if room else None
        if area == self._explore_area_id:
            self.write_local(
                f"[explore] rated #{t} into '{self._explore_area_name}' - "
                "folded in, its stubs are now in scope", "#66cc66")
            if not self._sql_charting:
                self.sql_set_chart_mode(True, announce=False)
        else:
            why = ("overland (Caution is Advised)" if self._sql_rate_overland
                   else f"in area #{area}" if area else "still unrated")
            # retreat the way we came (a travel leg, so charting stays off and
            # re-arms on arrival) - never strand in a foreign room.
            if self._explore_rate_back and self._sql_cur_vnum == t:
                self._explore_travel = True
                self._explore_plan = [self._explore_rate_back]
            self.write_local(
                f"[explore] #{t} is {why} - not part of "
                f"'{self._explore_area_name}', backing out", "#aa88cc")
        self._explore_rate_back = None

    def _explore_tick(self):
        self._explore_job = None
        if not self._explore_on:
            return
        if not (self.conn and self.conn.alive):
            self._explore_stop("disconnected"); return
        if self.deadman_tripped:
            self._explore_stop("deadman tripped"); return
        if not self._sql_charting and not self._explore_travel \
                and self._explore_rating is None \
                and self._explore_phase != "return":
            self._explore_stop("charting turned off"); return  # user toggled off
        if self.in_combat and not self.chart_ignore_combat:
            self._explore_reschedule(1.0); return   # never walk off mid-fight
        if self._sql_cur_vnum is None or not self._explore_gate_idle():
            self._explore_reschedule(0.4); return   # let the gate settle
        # feed the current run (combat-checked above)
        if self._explore_plan:
            if self._sql_charting:
                # Gated plan: hand ALL of it to the chart gate in one go. The
                # gate already paces one move per room packet and holds during
                # combat - drip-feeding one hop per tick only added ~0.4s of
                # dead tick latency on top of every hop. _explore_stop drops
                # anything still queued if the run is interrupted.
                while self._explore_plan:
                    self.send_line(self._explore_plan.pop(0))
            else:
                # Ungated travel leg (charting off): a small burst per tick
                # instead of one hop per 0.4s - the server queues moves, and
                # arrival is verified by vnum before anything charts or rates,
                # so a burst can't cause a stale-position mischart.
                for _ in range(self._EXPLORE_TRAVEL_BURST):
                    if not self._explore_plan:
                        break
                    self.send_line(self._explore_plan.pop(0))
            self._explore_reschedule(0.4); return
        # plan drained -> phase logic (chartwalk adds bootstrap + return)
        if self._explore_phase == "bootstrap":
            self._chartwalk_bootstrap_done(); return
        if self._explore_phase == "return":
            self._chartwalk_report("done")
            self._explore_stop("returned to start"); return
        # explore phase: the stub we were probing is now charted-or-failed
        if self._explore_target:
            self._explore_tried.add(self._explore_target)
            self._explore_target = None
        # A charting-off travel leg just finished. Before doing anything that
        # charts from this room (probe) or rates it, WAIT for the DDD to confirm
        # we actually reached the room we walked to - else a ~1s-late packet
        # leaves cur_vnum stale and we mischart/misrate from the wrong room.
        if self._explore_travel:
            dest = self._explore_travel_dest
            if dest is not None and self._sql_cur_vnum != dest:
                self._explore_travel_wait += 1
                if self._explore_travel_wait < 8:    # ~3s for the packet to land
                    self._explore_reschedule(0.4); return
                self.write_local(
                    f"[explore] travel expected #{dest} but at "
                    f"#{self._sql_cur_vnum} - recomputing from here", "#cc9933")
            self._explore_travel = False
            self._explore_travel_dest = None
            self._explore_travel_wait = 0
            if self._explore_rating is not None:
                if self._sql_cur_vnum == self._explore_rating:
                    self.sql_send_rating()           # rate the room we walked to
                    self._explore_reschedule(0.6); return
                # never reached it - abandon this rating, don't rate a wrong room
                self._explore_rated_tried.add(self._explore_rating)
                self._explore_rating = None
                self._explore_rate_back = None
                self._explore_reschedule(0.3); return
            if not self._sql_charting:
                self.sql_set_chart_mode(True, announce=False)
            self._explore_reschedule(0.4)           # next tick re-runs next_stub
            return
        # An on-demand rating is in flight: wait only for it to RESOLVE, then
        # classify (folded into this area vs foreign/overland) and move on. Gate
        # on _sql_rating_pending alone - that clears the instant sql_finish_room
        # sets the area. (_sql_rating_active lingers up to RATING_TIMEOUT=5s just
        # to swallow the trailing 'Monster class range' lines; waiting on it made
        # Explore sit idle for ~5s after the area was already known.)
        if self._explore_rating is not None:
            if self._sql_rating_pending:
                self._explore_reschedule(0.4); return
            self._explore_finish_rating()
            self._explore_reschedule(0.2); return
        nxt = self._explore_next_stub()
        if nxt is None:
            # Out of cardinal stubs - before declaring done: (1) sweep for
            # adjudicable mischarts, (2) walk to any unrated room and rate it
            # (folds in genuine holes; overland borders rate area-less and are
            # left). Either yields new work, so loop instead of finishing.
            if self._explore_audit_fix():
                self._explore_reschedule(0.2); return
            fr = self._explore_pick_frontier()
            if fr is not None:
                self._explore_begin_rating(fr); return
            self._explore_flag_review()             # surface non-cardinal stubs
            if self._explore_return_to is not None:
                self._chartwalk_begin_return()      # walk home + report
            else:
                self._explore_stop(f"'{self._explore_area_name}' complete")
            return
        edges, row = nxt
        if len(edges) > self._EXPLORE_FAR_HOPS:
            # Far jump across a mostly-mapped region: drop charting and fast-walk
            # there, then verify arrival before re-arming + probing (so we never
            # chart an edge from a stale room - the desync that mangled the map).
            self._explore_travel = True
            self._explore_travel_dest = row["from_vnum"]
            self._explore_travel_wait = 0
            if self._sql_charting:
                self.sql_set_chart_mode(False, announce=False)
            self._explore_plan = [c for e in edges for c in self._edge_cmds(e)]
            self.write_local(
                f"[explore] travel -> #{row['from_vnum']} (charting off, "
                f"{len(self._explore_plan)} hop(s))", "#6699cc")
            self._explore_reschedule(0.2)
            return
        # Near stub (<=2 hops, incl current room): keep charting ON and feed the
        # walk + probe as ONE gated plan. Each move waits for its room packet, so
        # the probe's from-room is always confirmed - no stale-position mischart.
        if not self._sql_charting:
            self.sql_set_chart_mode(True, announce=False)
        self._explore_target = (row["from_vnum"], row["direction"])
        plan = [c for e in edges for c in self._edge_cmds(e)]   # walk (gated)
        plan.extend(self._edge_cmds(row))                       # then probe
        self._explore_plan = plan
        where = (f"-> #{row['from_vnum']} {row['direction']}" if not edges
                 else f"~> #{row['from_vnum']} {row['direction']} "
                 f"({len(edges)} hop(s), gated)")
        self.write_local(
            f"[explore] {where} ({self._explore_stub_count()} left)", "#6699cc")
        self._explore_reschedule(0.2)

    # ------------------------------------------------ queue pump
    def poll_queue(self):
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind in ("line", "prompt"):
                    _, spans, clean = item
                    swallowed = (kind == "line") and (
                        self._powers_capture(clean)
                        or self._cstats_capture(clean)
                        or (self.sql_rating_capture(clean)
                            if self.map_backend == "sqlite"
                            else self.rating_capture(clean)))
                    gagged = swallowed or (
                        (kind == "line") and (self.is_gagged(clean)
                                              or self.ignore_line(clean)
                                              or self._goods_swallows(clean)))
                    if not gagged:
                        self.write_spans(
                            highlight_spans(spans, clean, self.highlights)
                            if self.highlights else spans,
                            newline=(kind == "line"))
                    if self.log_file:
                        if not swallowed:
                            self.log_file.write(
                                clean + ("\n" if kind == "line" else ""))
                        else:
                            # rating burst is swallowed from the display; tee it
                            # (AREA NAME / 'Caution is Advised [Mud]' / class
                            # range) so the log shows the ground-truth that
                            # drives area_id + rate-on-demand. 'RATE ' prefix
                            # keeps it filterable.
                            self.log_file.write("RATE " + clean + "\n")
                    if kind == "line" and not swallowed:
                        self.capture_statline(clean)
                        if self.guild.lower() == "necromancers":
                            self.necro_scan_line(clean)
                            if self._reagents_target is not None:
                                self._reagents_have.update(
                                    necro.parse_reagents_line(clean))
                        elif self.guild.lower() == "bladesingers":
                            self.blade_scan_line(clean)
                        elif self.guild.lower() == "changelings":
                            self.changeling_scan_line(clean)
                        elif self.guild.lower() == "elementals":
                            self.elemental_scan_line(clean)
                        elif self.guild.lower() == "angels":
                            self.angel_scan_line(clean)
                        elif self.guild.lower() == "gentech":
                            self.gentech_scan_line(clean)
                        elif self.guild.lower() == "cyborgs":
                            upd = cyborg.parse_prompt(clean)
                            if upd:
                                self._pool_guild_update(
                                    upd, self.cyborg, cyborg.status_line,
                                    "_cyborg_line")
                        elif self.guild.lower() == "fremen":
                            upd = fremen.parse_prompt(clean)
                            if upd:
                                self._pool_guild_update(
                                    upd, self.fremen, fremen.status_line,
                                    "_fremen_line")
                        elif self.guild.lower() == "monks":
                            self.monk_scan_line(clean)
                        elif self.guild.lower() == "juggernauts":
                            upd = juggernaut.parse_prompt(clean)
                            if upd:
                                self._jugger_update(upd)
                        elif self.guild.lower() == "mages":
                            upd = mage.parse_prompt(clean)
                            if upd:
                                self._mage_update(upd)
                        elif self.guild.lower() == "knights":
                            upd = knight.parse_line(clean)
                            if upd:
                                self._knight_update(upd)
                        elif self.guild.lower() == "druids":
                            upd = druid.parse_gs(clean)
                            if upd:
                                self._druid_update(upd)
                        elif self.guild.lower() == "warders":
                            self.warder_scan_line(clean)
                        elif self.guild.lower() == "shamans":
                            self.wilds_scan_line(clean)
                            self._shaman_skills_line(clean)
                            self._shaman_bar_line(clean)
                        elif self.guild.lower() == "wizard":
                            wiz = self._wizmap()
                            if wiz is not None \
                                    and self.map_backend == "sqlite":
                                wiz.on_line(self, clean)
                        elif self.guild.lower() == "vikings":
                            self.viking_scan_line(clean)
                            self._vtradeprices_scan_line(clean)
                            self._bands_scan_line(clean)
                            self._caps_scan_line(clean)
                            self._missionlist_scan_line(clean)
                            self._vnlist_scan_line(clean)
                            self._herds_scan_line(clean)
                            self._goods_scan_line(clean)
                        self._bab_resolve(clean)
                        self._satchel_scan_line(clean)
                        if clean.startswith("-~["):
                            if craft.scan_line(self.craft_state["text"],
                                               clean):
                                self._craft_dirty = True
                        elif clean.startswith("You ") and self._kill_pending:
                            killlog.scan_line(self._kill_pending, clean)
                        self.track_combat_line(clean)
                        self._vocab_refused(clean)
                        self._ascended_scan_line(clean)
                        if self.map_backend == "sqlite":
                            self.vscan_scan_line(clean)
                            self._glance_scan_line(clean)
                        else:
                            self._mapfind_scan_line(clean)
                        self._merc_scan_line(clean)
                        self._field_scan_line(clean)
                        self._warfields_chat_line(clean)
                        if (self._bot_on or self._run_on or self._chaossea_on
                                or self._cube_on):
                            self._scan_pwho(clean)       # seed party whitelist
                            self._resume_scan_line(clean)  # post-kill hold
                        self._hunt_note_no_target(clean)
                        if self._bot_on and self._bot_waiting_room \
                                and not self.in_combat:
                            self._bot_scan_markers(spans, clean)
                        if self._chaossea_on and self._chaossea_waiting_room \
                                and not self.in_combat:
                            self._chaossea_scan_markers(spans, clean)
                        if self._chaossea_on and self._chaossea_examine_pending:
                            self._chaossea_examine_scan_line(clean)
                        if self._chaossea_on and self._chaossea_fin == "opening":
                            self._chaossea_fin_scan_line(clean)
                        if self._run_precheck:
                            self._run_precheck_scan_line(clean)
                        elif self._run_on:
                            # Unlike Bot/Chaossea, Run must keep buffering
                            # room text even while self.in_combat reads
                            # True - that flag can be stale (left set from
                            # a fight abandoned in a previous room), which
                            # would otherwise silently drop the very
                            # 'attacking you!' line _run_room_attackers
                            # needs to catch on room entry.
                            self._run_scan_markers(spans, clean)
                        if self._macro_on:
                            self._macro_scan_line(clean)
                        if self.markers_debug:
                            self._report_line_markers(spans, clean)
                        self.maybe_handshake(clean)
                        self.check_auth_failure(clean)
                        self.check_triggers(clean)
                        if self._cube_on:
                            self._cube_scan_line(clean)
                        self.call_hook("on_line", clean)
                    if kind == "prompt":
                        if self.guild.lower() == "changelings":
                            self.changeling_scan_line(clean)
                        if self._bot_on:
                            self._bot_on_prompt()
                        if self._run_on:
                            self._run_on_prompt()
                        if self._chaossea_on:
                            if self._chaossea_examine_pending:
                                self._chaossea_finish_examine()
                            else:
                                self._chaossea_on_prompt()
                elif kind == "mip":
                    self.handle_mip(item[1], item[2])
                elif kind == "gmcp":
                    self.handle_gmcp(item[1])
                elif kind == "status":
                    self.set_status(item[1])
                elif kind == "event":
                    self.handle_event(item[1])
                elif kind == "maploaded":
                    self.on_maploaded(item[1], item[2])
        except queue.Empty:
            pass
        self.root.after(30, self.poll_queue)

    def on_maploaded(self, tmap, extra):
        if tmap is None:
            self.write_local(f"[map] {extra}", "#cc6666")
            return
        self.tmap = tmap
        self.speedruns = extra
        self.locator = mapdata.Locator(self.tmap)
        self.load_landmarks()
        patched = sum(1 for r in tmap.rooms.values() if r.patched)
        self.write_local(
            f"[map] {len(self.tmap.rooms)} rooms "
            f"({patched} from patches), "
            f"{len(self.speedruns)} speedruns, "
            f"{len(self.landmarks)} landmarks loaded.", "#66cc66")
        for e in tmap.patch_errors:
            self.write_local(f"[map] patch: {e}", "#cc9933")
        self.map_locate()

    def maybe_handshake(self, clean):
        if self.mip_sent or not self.mip_enabled:
            return
        if "elcome" in clean:
            self.conn.send(f"3klient {self.mip_pin:05d}~Po1.01")
            self.mip_sent = True
            self.write_local(f"[MIP handshake sent, pin "
                             f"{self.mip_pin}]", "#557755")

    GMCP_MSG_RE = re.compile(r"^\s*([A-Za-z][\w.]*)\s*(.*)$", re.S)

    # Roots we subscribe to. A root pulls every package beneath it; the
    # server reports the real surface back in Core.Supported.
    #
    # EVERY package with a gmcp_* handler needs its root here or the handler
    # is dead code - Guild.State shipped subscribed to nothing and silently
    # never fired. test_gmcp_feeds::RootsCoverHandlersTest guards that now.
    # Room is subscribed deliberately AHEAD of any handler, so Room.Info /
    # Room.Map / Room.Contents land in #log and #raw for the BAD/DDD
    # comparison without yet changing behaviour.
    # "Merc 1" subscribes the mud's five Merc.* packages. They were OFFERED
    # and not subscribed in every capture to date - logs/20260922_)marten.txt
    # line 13 lists all five under "GMCP offered but not subscribed" - which
    # is why BBC, the MIP mercenary feed, had no GMCP replacement and
    # _merc_lines has rendered nothing since MIP went on 2026-09-15. marten
    # fights alongside a hired merc (Eris) all session, so the block is not
    # decoration. Their PAYLOADS are still uncaptured: subscribing is what
    # makes a capture possible, and nothing maps BBC's 24 positional fields
    # onto them until one exists. Unhandled packages dispatch to nothing and
    # are silent, so this cannot misfire in the meantime.
    # "Craft 1" is subscribed ahead of any handler, for a #gmcpraw capture of
    # the rebuilt 3s crafting system (2026-11-16).
    GMCP_ROOTS = ("Char 1", "Comm 1", "Mud 1", "Guild 1", "Room 1", "Merc 1",
                  "Craft 1")

    # GMCP package -> the MIP tags it FULLY replaces. Both transports run at
    # once on 3s (confirmed 2026-08-30), so without this every chat line
    # would render twice. Listed only where GMCP carries everything the tag
    # did: Char.Vitals is deliberately absent, because FFF also carries the
    # guild pools, enemy, round and the login/setup triggering - GMCP only
    # refines hp/sp there, so FFF must keep running.
    #
    # The hand-off happens on the package's FIRST PACKET, never on
    # Core.Supported saying we are subscribed. Subscribed does not mean it
    # will ever arrive: Mud.Status was subscribed in two captures and sent
    # 2 packets in 4.6 min in one, but ZERO in 38.6 min in the other.
    # Retiring a MIP tag on subscription alone therefore trades a working
    # feed for one that may never come - which is how uptime/reboot went to
    # "?" on the first live run. Waiting for real data costs at most one
    # duplicated line at the moment of hand-over.
    GMCP_SUPERSEDES = {
        "Comm.Channel.Text": ("CAA", "BAB", "BAG"),
        "Mud.Status": ("AAF", "AAC"),
        # BAD only, NOT DDD - but for a reason that has EXPIRED. DDD was
        # kept on MIP because the mud sends nothing in reply to look/glance,
        # and glance is the Bot/Chaossea room-refresh command whose DDD
        # reply was the only "the room displayed" signal those bots had
        # (2026-08-31: 11 glances, 13 DDDs dropped as superseded, room_ready
        # never flipped, the bot glance-spammed until stopped). MIP is gone
        # since 2026-09-15, so there is no DDD to supersede OR to keep:
        # gmcp_room_info synthesizes both halves now. This entry is left
        # alone because retiring a tag nothing sends is a no-op, and it is
        # the cheap way back if MIP ever returns.
        #
        # STILL OPEN: the glance signal itself. Room.Info fires on MOVEMENT
        # only, so the bots' in-place room refresh has no GMCP replacement
        # (Room.Refresh is documented but dead on 3s).
        "Room.Info": ("BAD",),
    }

    # Guild.State field -> the vitals key it feeds, per guild. Keyed by the
    # packet's own `guild` field (singular: "bladesinger", not the client's
    # plural "bladesingers"). Guild.State is guild-specific by nature - there
    # is no shared schema - so this grows one capture at a time.
    #
    # Bladesinger: nekra is the prompt's NE pool, sokra its SO, matching the
    # FFF E/F/G/H fields the bars already read. ADDITIVE, like Char.Vitals:
    # FFF still carries enemy, round and the login/setup triggering, so it
    # keeps running and Guild.State only sharpens the pools.
    GMCP_GUILD_POOLS = {
        "bladesinger": {"nekra": "gp1", "nekra_max": "gp1max",
                        "sokra": "gp2", "sokra_max": "gp2max"},
    }

    # The first packets after every connect are kept so `#raw login` can
    # save the login snapshot, which arrives before anything can be typed.
    GMCP_LOGIN_KEEP = 5000
    _gmcp_login_buf = None

    def _gmcp_subscribe(self):
        """The server offered option 201 and we accepted. Announce ourselves
        and subscribe. Only "Char 1" for now - encumbrance is a Char.Vitals
        field and MIP carries no equivalent, which is the whole reason GMCP
        is wired up at all. Roots pull every package beneath them."""
        if not self.conn:
            return
        self._gmcp_login_buf = []
        self.conn.send_gmcp('Core.Hello { "client": "katmud", '
                            '"version": "1.0" }')
        roots = ", ".join('"' + r + '"' for r in self.GMCP_ROOTS)
        self.conn.send_gmcp("Core.Supports.Set [" + roots + "]")
        self.write_local("[GMCP on, subscribed to " + ", ".join(
            r.split()[0] for r in self.GMCP_ROOTS) + "]", "#557755")

    def handle_gmcp(self, msg):
        """One GMCP message: a package name, then an optional JSON body.

        Dispatches to gmcp_<package_lowercased_with_underscores>. A
        malformed or unexpected body must never take the connection down -
        this runs on every packet - hence the guards."""
        buf = self._gmcp_login_buf
        if isinstance(buf, list) and len(buf) < self.GMCP_LOGIN_KEEP:
            buf.append(msg)
        if self.gmcpraw:
            self.gmcpraw_buf.append(msg)
            self.write_local("GMCP> " + msg, "#55aacc")
        if self.log_file:
            try:
                self.log_file.write("GMCP " + msg + "\n")
            except (OSError, ValueError):
                pass
        m = self.GMCP_MSG_RE.match(msg or "")
        if not m:
            return
        pkg, body = m.group(1), m.group(2).strip()
        try:
            data = json.loads(body) if body else None
        except ValueError:
            return
        if self._room_refresh_at is not None and pkg.startswith("Room."):
            ms = int((time.monotonic() - self._room_refresh_at) * 1000)
            self._room_refresh_seen.append(pkg)
            # The body matters as much as the arrival: Room.Contents and
            # Room.Map have no gmcp_* handler, so nothing else would print
            # them and the probe would answer "a packet came back" when the
            # question is what is in it.
            self.write_local(f"[roomrefresh +{ms}ms {pkg}] "
                             + (body[:400] or "(no body)"), "#55aacc")
        handler = getattr(self, "gmcp_" + pkg.replace(".", "_").lower(), None)
        if handler:
            handler(data)
            # Note this fires for a #roomrefresh reply too, so the first probe
            # of a session hands BAD over to Room.Info. That is deliberate:
            # the rule is "retire on real data, never on Core.Supported", and
            # a reply IS real data - proof the package arrives.
            self._gmcp_take_over(pkg)
        self.call_hook("on_gmcp", pkg, data)

    def gmcp_core_supported(self, data):
        """The server's list of packages and whether we are subscribed (1)
        or not (0). Informational only - subscription does NOT retire a MIP
        tag, because a subscribed package may never send anything (see
        GMCP_SUPERSEDES). Surfaced so a missing package is visible."""
        if not isinstance(data, dict):
            return
        # The whole surface, not just the superseded three. The warning below
        # fires only for packages in GMCP_SUPERSEDES, so a login said nothing
        # at all about Room.* - and the surface MOVES: the Aug 31 captures
        # list 18 packages with no Guild.Settlement/Trade/Voyage/Fleet/
        # Market/Livestock/City/Roster, yet all eight arrived on Sep 3. There
        # is no substitute for reading the current one.
        self._gmcp_supported = dict(data)
        on = sorted(k for k, v in data.items() if v)
        off = sorted(k for k, v in data.items() if not v)
        if not on:
            # 3s sends one all-zero Core.Supported at the password prompt and
            # the real one after character login. Reporting the first in full
            # announced "MIP keeps those feeds" a line before GMCP took them
            # over - a false alarm, so say it briefly and wait for the real
            # one. Still said out loud: an all-zero surface AFTER login would
            # be a genuine fault and must not be silent.
            self.write_local("[GMCP: nothing subscribed yet]", "#888888")
            return
        self.write_local("[GMCP subscribed: " + ", ".join(on) + "]",
                         "#557755")
        if off:
            self.write_local("[GMCP offered but not subscribed: "
                             + ", ".join(off) + "]", "#888888")
        want = set(self.GMCP_SUPERSEDES)
        missing = sorted(p for p in want if not data.get(p))
        if missing:
            self.write_local("[GMCP: not subscribed to " + ", ".join(missing)
                             + " - MIP keeps those feeds]", "#cc9933")

    def _gmcp_take_over(self, pkg):
        """Hand the MIP tags this package replaces over to GMCP, once, on
        real data arriving."""
        tags = self.GMCP_SUPERSEDES.get(pkg)
        if not tags:
            return
        new = set(tags) - self._gmcp_superseded
        if not new:
            return
        self._gmcp_superseded |= new
        self.write_local("[GMCP now owns: " + ", ".join(sorted(new)) + "]",
                         "#557755")

    # #roomrefresh probe. Room.Refresh is the one package the CLIENT sends
    # (docs/gmcp/gmcp.txt): it re-sends Room.Info/Room.Contents/Room.Map for
    # the room you are standing in, whether or not anything changed - a GMCP
    # 'look'. Nothing about it has been seen on this wire yet, so this is a
    # read-only probe, not a feature: it answers whether Room.Contents really
    # comes back (port.md files it as entry-ONLY, which if wrong retires the
    # whole glance apparatus), how long the round trip is, and whether a
    # rate-limited request is dropped in silence.
    ROOM_REFRESH_PKGS = {"info": "Room.Info", "contents": "Room.Contents",
                         "map": "Room.Map"}
    # Long enough for any plausible round trip, short enough that the
    # no-charting window (see gmcp_room_info) barely outlives the request.
    # Closed by tick(), so the real window is this plus up to a second.
    ROOM_REFRESH_TIMEOUT = 2.0

    def cmd_roomrefresh(self, arg):
        """#roomrefresh [info|contents|map ...] - ask for the Room packages
        again and report what comes back, with latency. Charts nothing."""
        if not (self.conn and self.conn.alive):
            self.write_local("#roomrefresh: not connected.", "#cc6666")
            return
        if not self.gmcp_on:
            self.write_local("#roomrefresh: GMCP is off - 'Toggle gmcp', "
                             "then reconnect.", "#cc6666")
            return
        want = []
        for word in arg.replace(",", " ").split():
            key = word.strip().lower()
            if key.startswith("room."):
                key = key[5:]
            pkg = self.ROOM_REFRESH_PKGS.get(key)
            if not pkg:
                self.write_local("#roomrefresh: unknown package %r - use "
                                 "info, contents or map." % word, "#cc6666")
                return
            want.append(pkg)
        if self._room_refresh_at is not None:
            self._room_refresh_expire(force=True)
        payload = "Room.Refresh"
        if want:
            payload += " " + json.dumps({"packages": want})
        self._room_refresh_at = time.monotonic()
        self._room_refresh_seen = []
        self._room_refresh_info_due = not want or "Room.Info" in want
        if not self.conn.send_gmcp(payload):
            self._room_refresh_at = None
            self._room_refresh_info_due = False
            self.write_local("#roomrefresh: send failed.", "#cc6666")
            return
        self.write_local("[roomrefresh sent: " + payload + "]", "#55aacc")

    def _room_refresh_expire(self, force=False):
        """Close the probe window and report. Called every tick; the
        no-reply case is the point, since that is what a dropped
        rate-limited request looks like."""
        if self._room_refresh_at is None:
            return
        if not force and (time.monotonic() - self._room_refresh_at
                          < self.ROOM_REFRESH_TIMEOUT):
            return
        seen, self._room_refresh_seen = self._room_refresh_seen, []
        self._room_refresh_at = None
        self._room_refresh_info_due = False
        if seen:
            self.write_local("[roomrefresh: replied with " + ", ".join(seen)
                             + "]", "#55aacc")
        else:
            self.write_local("[roomrefresh: NO reply within %gs - dropped "
                             "silently]" % self.ROOM_REFRESH_TIMEOUT,
                             "#cc9933")

    def gmcp_char_vitals(self, data):
        """hp/sp and encumbrance. ADDITIVE - FFF still owns everything else,
        so this only sharpens what FFF already writes. The win beyond enc is
        maxhp/maxsp: FFF never sends them, so vitals_max is a high-water
        guess there and a max that DROPS (lost equipment, a drained level)
        can never be seen. Here it is stated outright."""
        if not isinstance(data, dict):
            return
        # See _login_setup: this is the 3s trigger for it, because FFF -
        # which used to be - no longer arrives at all.
        self._login_setup()
        upd, dirty = {}, False
        for key in ("hp", "sp"):
            v = data.get(key)
            if isinstance(v, (int, float)):
                upd[key] = v
        for src, dst in (("maxhp", "hp"), ("maxsp", "sp")):
            v = data.get(src)
            if isinstance(v, (int, float)):
                # Record it as STATED even when unchanged - that is what
                # stops the high-water guess raising it again on the next
                # overmax reading.
                self._gmcp_max_keys.add(dst)
                if self.vitals_max.get(dst) != v:
                    self.vitals_max[dst] = v
                    dirty = True
        if upd:
            self.vitals.update(upd)
        if dirty:
            self._maxes_dirty = True
        enc = data.get("enc")
        if isinstance(enc, (int, float)) and enc != self.enc:
            self.enc = enc
            self.show_status()
        # The on_vitals hook, which fired from ONE place - the FFF handler
        # (mip_vitals_composite). katmud_scripts.on_vitals is where BOTH
        # psummon rules and the elemental evoke-age live, so with MIP gone
        # none of them ran at all on 3s and psummon simply stopped firing.
        #
        # NOT a per-round packet: Char.Vitals only arrives when hp/sp/enc
        # change, so gmcp_char_combat fires the hook too (see there).
        #
        # NOTE Char.Vitals arrives BEFORE Char.Combat in every capture, so
        # `enemycond` is one packet stale at hook time. Harmless - rule 1
        # needs ticks >= 5 - but it is why the two are not interchangeable.
        # A copy, like the FFF site: a live reference would let a script
        # mutate client state by accident.
        self.call_hook("on_vitals", dict(self.vitals))
        if upd or dirty:
            self.update_vitals()

    @staticmethod
    def _fmt_duration(secs):
        """Seconds -> '8d3h' / '3h05m' / '45m'. blade.fmt_secs tops out at
        hours and would render an 8-day uptime as '195h41m'."""
        secs = int(secs)
        d, rem = divmod(secs, 86400)
        h, _ = divmod(rem, 3600)
        if d:
            return str(d) + "d" + str(h) + "h"
        return blade.fmt_secs(secs)

    # Room ids the viking guild map COLLAPSES - one id standing for many
    # genuinely different rooms. sql_on_bad detects the biome by sniffing the
    # raw BAD string for the [50960] prefix, so a synthesized string has to
    # carry it too, and every collapsed id has to synthesize the same prefix
    # or the map charts one room with several identities.
    #
    # 50960 is the overland biome, known from MIP. 50961 is new, and only
    # GMCP could have shown it: in logs/gmcp_20260831_211329.log a single
    # walk reports 50960 under five terrain names (Dense northern forest,
    # Rugged mountain terrain, Rolling hills, Windswept plains, Frozen
    # tundra) and 50961 under three DIFFERENT city entrances - Eiriksby,
    # Hafrfjord and Imaird. Charting 50961 would have produced one room with
    # exits into three separate cities. Every other Midgard id in that walk
    # (50943 Great Hall, 50947 vestibule, 50950 courtyard, 50951 training
    # grounds, 50957 outer gate) carries exactly one name and charts fine.
    VIKING_COLLAPSED_VNUMS = (50960, 50961)
    VIKING_BIOME_VNUM = 50960

    def gmcp_room_info(self, data):
        """Rooms and exits, replacing BAD + DDD.

        Rather than reimplement any mapping logic, this rebuilds the two MIP
        strings and feeds them to the existing handlers. sql_reconcile_chart
        and sql_follow_* are the subtlest code in the project and they work;
        Room.Info is a strict superset of what those strings carry, so the
        synthesis is lossless and only the QUALITY of the input changes, not
        the format. Measured on logs/din-20260830.log, that quality is better
        in three ways:

          * completeness - 22 Room.Info against 15 BAD over the same walk,
            i.e. MIP silently dropped 32% of rooms during fast movement;
          * no phantom rooms - `look`/`glance` emits a lone DDD on MIP but
            nothing at all here, so "did I actually move?" stops being a
            guess (this is what the glance/skip-debt workarounds exist for);
          * no packet on a failed move ("You cannot go west.").

        num matched the BAD vnum in every paired case and the exit sets were
        identical in all 15, so this is a like-for-like swap.

        `area` and the exits' destination vnums are captured but NOT consumed
        yet - they are new data with no MIP equivalent and each deserves its
        own change.
        """
        if not isinstance(data, dict):
            return
        n = data.get("num")
        self._gmcp_room_num = n if isinstance(n, int) and n > 0 else None
        self._gmcp_here = self._gmcp_room_num
        wiz = self._wizmap()
        if wiz is not None and wiz.on_room_info(self, data) is True:
            return                      # num 0: waits for the path line
        num = data.get("num")
        if not isinstance(num, int) or num <= 0:
            # 0 is not a room id. The live map already carries one orphan
            # "A dark room" charted as vnum 0 with a stray u->1920 edge, and
            # `isinstance(0, int)` is True - so without this the same junk
            # row gets recreated the moment the mud reports num 0 (dark rooms
            # appear to withhold their id, like Da Void does).
            #
            # But we DID move: free-running charting must not credit the next
            # room to the room before this one (A -n-> dark -n-> B charting
            # A n B). Forget where we are until a numbered room re-pins it.
            if self.map_backend == "sqlite" and self._sql_charting \
                    and self._sql_chart_move is None \
                    and not (self._explore_on or self._agent_on):
                self._sql_cur_vnum = None
                self.__dict__.setdefault("_sql_sent", deque()).clear()
            return
        name = str(data.get("name") or "")
        exits = data.get("exits") or {}
        if not isinstance(exits, dict):
            exits = {}
        dirs = list(exits.keys())

        # New data, stored for later stages - deliberately unused here.
        # "Unknown" is a REAL value meaning "not inside a named area" (realm
        # overland), not missing data: across 35 rooms the db knew an area
        # for, GMCP agreed every time and never said Unknown where the db had
        # one. It maps to NULL, never to an area literally called "Unknown".
        # Room.Info ALWAYS precedes Room.Contents (9/9, strictly paired in
        # logs/gmcp_20260920_203053.log), so clearing here means a room that
        # sends no Contents cannot inherit the last room's scenery.
        self._gmcp_room_items = set()
        self._gmcp_room_monsters = {}
        self._gmcp_room_mob_names = {}
        self._gmcp_room_seen = False
        self._gmcp_room_player = False
        area = data.get("area")
        self.gmcp_room_area = None if area in (None, "Unknown") else str(area)
        self._wilds_area(self.gmcp_room_area)
        self.gmcp_exit_dests = {d: v for d, v in exits.items()
                                if isinstance(v, int) and v}
        # The room being left, for _sql_from_exits (destination per exit).
        self._gmcp_prev_room = getattr(self, "_gmcp_room_exits", None)
        self._gmcp_room_exits = (num, dict(exits))

        if self._room_refresh_info_due:
            # Solicited by #roomrefresh. The chart path rests on "a Room.Info
            # means you moved, full stop" (docs/gmcp/port.md), and a refresh
            # reply carries no field saying otherwise - feeding it to
            # sql_on_bad could lay an edge from the previous room, or a
            # self-loop. Cost of guessing wrong this way is one dropped room
            # that the next move recovers; the other way it is map damage.
            #
            # Cleared by the FIRST Room.Info rather than by the window
            # closing, so suppression lasts the round trip and not the full
            # timeout: a real move inside the window loses BAD (superseded)
            # as well as this, and two quick steps would lose both rooms.
            self._room_refresh_info_due = False
            self.write_local("[roomrefresh Room.Info num=%d %r area=%r "
                             "exits=%s - NOT charted]"
                             % (num, name, area,
                                exits if exits else "{}"), "#55aacc")
            return

        self._cube_on_room(num, name, exits)

        # sql_on_bad reads the biome flag straight off the string's prefix,
        # and decides whether to chart from it - so the prefix must survive.
        prefix = ("[%d]" % self.VIKING_BIOME_VNUM
                  if num in self.VIKING_COLLAPSED_VNUMS else "")
        bad = "%s%s (%s) [%d]~%d" % (prefix, name, ",".join(dirs), num, num)
        self.mip_room(bad, None)        # dispatches to sql_on_bad on sqlite
        # BOTH halves, since 2026-09-20. This used to synthesize only BAD,
        # because the live MIP DDD still arrived and doing both would run
        # the follow/chart path twice per move. MIP is gone (port.md
        # 2026-09-15, wire-proven), so that DDD never comes
        # again - and sql_on_ddd is reachable ONLY from mip_exits, while
        # sql_follow_ddd is the ONLY setter of _sql_cur_vnum. Synthesizing
        # just BAD therefore left the mapper with no location authority at
        # all: sql_follow_bad refreshes the room NAME and nothing else, so
        # '@' froze in following mode, and sql_reconcile_chart - which
        # early-returns until it holds BOTH packets - never charted a room.
        #
        # Order matters: BAD first. sql_reconcile_chart's first branch reads
        # "a DDD with no BAD pending" as an in-place glance refresh and
        # RELEASES THE GATE, so emitting DDD first would trip that on every
        # real move. 3s sent BAD before DDD on the wire; this keeps it.
        #
        # Routed through mip_exits (not sql_on_ddd directly) so it crosses
        # the same map_backend guard mip_room does.
        # dirs + [num], not "join(dirs) + ~num": an exitless room (a dark
        # room reports none) would otherwise synthesize a leading-tilde
        # "~280". Both parse the same, but the clean form is what a real
        # DDD looked like, and the vnum is the whole point here - dropping
        # the packet because a room has no exits would freeze '@' again.
        # Room.Info lands BEFORE Room.Contents and the room text, so it must
        # not release the bots' room wait (see _bot_on_room_packet).
        self._gmcp_info_feed = True
        try:
            self.mip_exits("~".join(dirs + [str(num)]), None)
        finally:
            self._gmcp_info_feed = False

    # The room title a glance prints with DISPLAY_ROOMID on:
    # "Layer one of the Sea of Chaos (w,e,out,n) [60494]" - on a move it is
    # followed by the minimap on the same line, so only the start anchors.
    GLANCE_TITLE_RE = re.compile(r"^\S.*?\s\(([^)]*)\)\s\[(\d+)\](?:\s|$)")

    def _glance_scan_line(self, clean):
        """A glance's room title stands in for the DDD it used to get.

        MIP answered every glance with a lone DDD, and every bot's "show me
        the room again" recovery waits on that packet. GMCP sends Room.Info
        on ENTRY only, so a glance now gets no packet at all and Chaossea
        glanced forever at its start room (logs/normal-20260923.log, 9
        glances, 0 Room.Info). The title line carries the same exits + vnum,
        so it is fed to mip_exits exactly as that lone DDD was - DDD only, no
        BAD, which is what sql_reconcile_chart reads as an in-place refresh.

        Only while a glance is outstanding: on a move Room.Info has already
        synthesized the DDD, and a second one from the text would be a
        phantom room packet (and would eat Chaossea's burst skip debt)."""
        due = getattr(self, "_glance_due", None)
        if due is None:
            return
        if time.time() - due > 5.0:
            self._glance_due = None
            return
        m = self.GLANCE_TITLE_RE.match(clean)
        if not m:
            return
        vid = m.group(2)
        wiz = self._wizmap() if vid == "0" else None
        if wiz is not None:
            # In a wizard's own area [0] stands for the made-up id of the
            # room we're in (katmud_lib/wizmap.py).
            self._glance_due = None
            cur = wiz.current_id(self)
            if not isinstance(cur, int):
                return
            vid = str(cur)
        self._glance_due = None
        dirs = [d.strip() for d in m.group(1).split(",") if d.strip()]
        self.mip_exits("~".join(dirs + [vid]), None)

    def gmcp_room_contents(self, data):
        """What is in the room, SPLIT into monsters and items.

        The win is the split. A bladesinger's Blood Eagle rite leaves
        "A ritual scene depicting a <mob>, spread by the Blood Eagle."
        behind, and that line renders in the MOB-LINE SLOT - italic, exactly
        like a mob - so no marker can tell them apart (which is why
        _chaossea_scan_markers carries an explicit text filter). Live
        2026-09-20 the Run bot sent `kill recruit` at one three times.

        GMCP just says so. Captured verbatim in
        logs/gmcp_20260920_203053.log, a room holding 5 recruits, 2 guards
        and 2 scenes:

            {"type":"monster","count":5,"name":"A giant elite recruit in training"}
            {"type":"item",   "count":1,"name":"A ritual scene depicting a ..."}

        ENTRY-ONLY (9 Room.Info / 9 Room.Contents, strictly paired, never
        one alone) - so the sets go stale as mobs die. That is fine for the
        way _run_match_mob_line uses them: it rejects known ITEMS, and
        scenery does not change while you stand in a room. A monster
        WHITELIST would not survive the same staleness - a mob wandering in
        after entry would become invisible.

        Counts are stored but not yet read by anything; they are free here
        and the obvious next use.
        """
        self._gmcp_room_items = set()
        self._gmcp_room_monsters = {}
        self._gmcp_room_mob_names = {}
        self._gmcp_room_player = False
        # Taken once: a Contents with no Room.Info before it (a refused
        # step on the 6th plane) must not count as another visit.
        spawn_vnum, self._gmcp_room_num = self._gmcp_room_num, None
        # counts every Contents frame, so a Room.Refresh answer is visible
        self._gmcp_contents_seq = getattr(self, "_gmcp_contents_seq", 0) + 1
        self._gmcp_room_partial = False
        if not isinstance(data, dict):
            return
        # The server marks a list it cut short, and pages a long one
        # (the 3s admins' Lera roominfo.lua).
        trunc, pages = data.get("truncated"), data.get("pages")
        self._gmcp_room_partial = bool(
            (isinstance(trunc, int) and trunc != 0)
            or (isinstance(pages, int) and pages > 1))
        # Separate from the dicts on purpose: once every mob in the room is
        # dead, gmcp_room_death drains _gmcp_room_mob_names to empty - which
        # is otherwise indistinguishable from "this mud sends no
        # Room.Contents at all", and that is EXACTLY the room the
        # damage-line-as-mob bug happened in.
        self._gmcp_room_seen = True
        items = data.get("items")
        if not isinstance(items, list):
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip().lower()
            if not name:
                continue
            if it.get("type") == "monster":
                n = it.get("count")
                self._gmcp_room_monsters[name] = n if isinstance(n, int) else 1
                # Keyed lowercase (Room.Death's casing has been seen to
                # differ - "Giant ant" vs "Giant Ant"), but the bot prints
                # the name, so the original spelling is kept alongside.
                self._gmcp_room_mob_names[name] = str(it.get("name")).strip()
            elif it.get("type") == "item":
                self._gmcp_room_items.add(name)
            # Another player, outright. This packet releases Run's room
            # wait BEFORE the room text lands, and the underlined player
            # line in that text was the only player signal - so a tick in
            # the gap attacked mobs other players were fighting. Same party
            # rule as the underline check.
            elif it.get("type") == "player" and \
                    not self._line_is_party(str(it.get("name"))):
                self._gmcp_room_player = True
        if spawn_vnum is not None and not self._gmcp_room_partial:
            self._spawn_observe(spawn_vnum)
        self._wilds_find_contents(items)
        # THE ROOM HAS LANDED. 3s sends no telnet GA, so `prompt` events
        # (protocol.py:412) never fire and _run_on_prompt never runs - which
        # silently turned run_move_ms from a ceiling into the PACE, 1.3s a
        # step. These packets arrive BEFORE the room text and carry the mob
        # list outright, so there is nothing left to wait for.
        #
        # Only for a wait a MOVEMENT started: the post-kill re-scan calls
        # _run_step_sent() too, and no Room.Contents will ever come for it
        # (entry-only), so it keeps the timer.
        if (getattr(self, "_run_on", False)
                and getattr(self, "_run_waiting_room", False)
                and getattr(self, "_run_expect_room", False)):
            self._run_on_prompt()
        # Same for Bot/Hunt/Fence: the mob list is right here, so the room
        # is decided now rather than on italic lines that have not arrived.
        # The names double as mob lines for the kill keyword.
        if (getattr(self, "_bot_on", False) and not self._bot_homing
                and self._bot_waiting_room and not self._bot_room_ready):
            # ASSIGN, not add: the previous room's late text can land
            # after the move and set the flag for this one.
            names = [n for n in self._gmcp_room_mob_names.values()
                     if self._bot_wants(n)]
            self._bot_room_mob = bool(names)
            self._bot_mob_lines = names
            self._bot_room_displayed("contents")
        # Cube decides the room as soon as its mobs are known. A Contents
        # with the step still pending had no Room.Info before it: the move
        # went nowhere (the 6th plane's fake exits) - that direction loops.
        if getattr(self, "_cube_on", False):
            # `Cube find <word>`: stop on her BEFORE any fight logic - the
            # aggro wait would otherwise `kill` a listed NPC after 5s.
            want = getattr(self, "_cube_find", None)
            hit = isinstance(want, str) and want and next(
                (n for n in self._gmcp_room_mob_names.values()
                 if want in n.lower()), None)
            if hit:
                here = self._cube_last[0] if self._cube_last else "?"
                self._cube_stop(f"found '{hit}' at [{here}]")
                play_sound(self.setting("tell_sound", "beep"))
                return
            p = self._cube_pending
            if p:
                self._cube_load().learn(p[0], p[1], p[0])
                self._cube_save()
                self._cube_pending = None
            self._cube_reschedule(0)

    def gmcp_room_death(self, data):
        """A mob died here - decrement the Room.Contents count.

        Room.Contents is ENTRY-ONLY, so the moment its counts are used as a
        mob SOURCE they go stale with the first kill. Room.Death is the one
        thing that fixes that without another look, because it carries the
        SAME long name form Room.Contents uses ("A giant elite recruit in
        training") - which is exactly the name form the KILL TEXT does not
        use (see _is_post_mortem, where that mismatch is why Room.Death
        cannot be the post-mortem signal).

        Deliberately does NOT end a fight: it arrives BEFORE the killing
        round's trailing damage line, so clearing in_combat here would be
        undone one line later, exactly as the kill text already is.
        """
        if not isinstance(data, dict):
            return
        name = str(data.get("name") or "").strip().lower()
        if not name:
            return
        if data.get("npc"):
            self._kill_start(str(data["name"]).strip(),
                             str(data.get("killer") or ""))
        n = self._gmcp_room_monsters.get(name)
        if n is None:
            return          # never counted it (walked in mid-fight, etc.)
        if n > 1:
            self._gmcp_room_monsters[name] = n - 1
        else:
            self._gmcp_room_monsters.pop(name, None)
            db = self._spawn_db()
            if db is not None and self._gmcp_here is not None:
                try:
                    db.spawn_gone(self._gmcp_here, name, time.time())
                except sqlite3.Error:
                    pass

    def _spawn_db(self):
        return self.mapdb if self.map_backend == "sqlite" else None

    def _spawn_observe(self, vnum):
        """Record this room's entry snapshot in spawn memory (mapsql
        spawn_obs). Our own merc/thrall/undead and party are left out -
        Room.Contents types them as monsters."""
        db = self._spawn_db()
        if db is None:
            return
        mobs = {}
        for low, count in self._gmcp_room_monsters.items():
            display = self._gmcp_room_mob_names.get(low, low)
            if self._bot_name_hostile(display):
                mobs[low] = (display, count)
        try:
            db.spawn_observe(vnum, mobs, time.time())
        except sqlite3.Error:
            pass

    def gmcp_guild_state(self, data):
        """Guild pools, and the blur/portal recharge at full precision.

        Guild.State is a delta feed after its first full:1 packet, so this
        merges rather than replaces - self.vitals.update does that naturally.

        The pools (bladesinger NE/SO) are ADDITIVE over FFF, same reasoning
        as Char.Vitals: FFF still owns enemy, round and the login/setup
        triggering. The gain is stated maxima instead of high-water guesses.

        The bigger win is `reset`. The auto-blur kickoff currently decides on
        the INTEGER percent scraped from the "B:n/m (pct)" hpbar text, and
        one percent of the blur cycle is 13.5 rounds - so the kickoff could
        land most of a blur's duration late. GMCP sends the same quantity as
        an exact 2/27-per-round value. Charge counts n/m are NOT in GMCP, so
        the hpbar stays the source for those; this only sharpens the pct."""
        if not isinstance(data, dict):
            return
        # Guild.State carries a THIRD shape for elementals: `defs`, the
        # defensive states (dissipate/barrier/siphon/diffuse/wave/engulf/
        # eshield). A delta like the rest, so merge.
        defs = data.get("defs")
        if isinstance(defs, dict) and self.guild.lower() == "elementals":
            self.elem_defs.update(defs)
            self.update_info()
            self._refresh_elem_win()
        # Necromancers ride Guild.State too, with their own field names.
        # repower_pct is WIRE-CONFIRMED to be the prompt's r% (capture
        # 2026-09-03: repower_pct 47 at log line 667, the prompt at line 718
        # reads r47%), so it feeds the same self.vars["reset"] - but live,
        # instead of only when the player happens to see a prompt.
        if self.guild.lower() == "necromancers":
            self._necro_gmcp_state(data)
        # Angel `spec` is Consecration, the prompt's C: (equal at every
        # change in logs/killtimer-20261002.log). A reservoir, not a timer:
        # fills to 100 unused, drains while consecrating, refills on cease.
        spec = data.get("spec")
        if self.guild.lower() == "angels" and isinstance(spec, (int, float)):
            self.vitals_max["consecration"] = 100
            if self.vitals.get("consecration") != spec:
                self.vitals["consecration"] = spec
                self.update_vitals()
        # Angel `specroom` names the consecrated room while the wellspring
        # is up and reads "None" once it is gone (killtimer-20261002.log,
        # killtimer-20261214-115801.log).
        room = data.get("specroom")
        if self.guild.lower() == "angels" and isinstance(room, str):
            self.angel_consecrating = room != "None"
            if not self.angel_consecrating:
                self._cease_sent = False
            self._angel_consecrate_tick()
        # Angel `transfigurations` is the whole shown list on every change.
        tf = data.get("transfigurations")
        if self.guild.lower() == "angels" and isinstance(tf, str):
            self.angel_transfigs = angel.parse_transfigs(tf)
            side = angel.side_of(self.angel_transfigs)
            if side and side != self.angel_side:
                self.angel_side = side
                self.set_setting("angel_side", side,
                                 scope=self._routine_scope())
            self.update_info()
        if self.guild.lower() == "gentech":
            self._gentech_gmcp(data)
        if self.guild.lower() == "cyborgs":
            self._pool_guild_update(cyborg.parse_gmcp(data), self.cyborg,
                                    cyborg.status_line, "_cyborg_line")
        if self.guild.lower() == "fremen":
            self._pool_guild_update(fremen.parse_gmcp(data), self.fremen,
                                    fremen.status_line, "_fremen_line")
        if self.guild.lower() == "monks":
            self._monk_gmcp(data)
        if self.guild.lower() == "juggernauts" and isinstance(data, dict):
            self._jugger_update(juggernaut.parse_gmcp(data))
        if self.guild.lower() == "mages" and isinstance(data, dict):
            self._mage_update(mage.parse_gmcp(data))
        if self.guild.lower() == "knights" and isinstance(data, dict):
            self._knight_update(knight.parse_gmcp(data))
        if self.guild.lower() == "druids" and isinstance(data, dict):
            self._druid_update(druid.parse_gmcp(data))
        if self.guild.lower() == "changelings":
            self._changeling_update(changeling.parse_gmcp(data))
        if self.guild.lower() == "shamans":
            self._shaman_update(shaman.parse_state(data))
        # Guild.State is also the Viking STFX carrier (fx.stfx), so it goes
        # through the viking path too - which no-ops for every other guild.
        self._viking_gmcp("Guild.State", data)
        pools = self.GMCP_GUILD_POOLS.get(str(data.get("guild") or "").lower())
        if pools:
            upd = {}
            for src, dst in pools.items():
                v = data.get(src)
                if isinstance(v, (int, float)):
                    upd[dst] = v
            if upd:
                self.vitals.update(upd)
                for f in ("gp1", "gp2"):
                    if f in upd and upd[f] > self.vitals_max.get(f, 0):
                        self.vitals_max[f] = upd[f]
                        self._maxes_dirty = True
                self.update_vitals()
        for src, attr in (("reset", "blur_reset_pct"),
                          ("portal_reset", "portal_reset_pct")):
            v = data.get(src)
            if isinstance(v, (int, float)):
                setattr(self, attr, float(v))
        # Bladesinger spendable GXP, stated outright - replaces deriving it
        # from the prompt's G2N/G2N%, which can't parse a negative G2N and
        # snaps to a wildly wrong level as G2N nears zero.
        if str(data.get("guild") or "").lower() == "bladesinger":
            for src, attr in (("gxp", "_blade_gmcp_gxp"),
                              ("gtnl", "_blade_gmcp_gtnl")):
                v = data.get(src)
                if isinstance(v, int):
                    setattr(self, attr, v)
            gxp = getattr(self, "_blade_gmcp_gxp", None)
            gtnl = getattr(self, "_blade_gmcp_gtnl", None)
            if gxp is not None and gxp != self.blade_available:
                self.blade_available = gxp
                if gtnl is not None:
                    self.blade_glvl = blade.glvl_from_gmcp(gxp, gtnl)
                self._refresh_blade_win()
                if self.tracked:
                    self.update_info()

    def gmcp_guild_systems(self, data):
        """Gentech tactical_secs (the GXP boost) and stabilize_secs (time
        until GenEff/TechEff stop being locked at 100%)."""
        if self.guild.lower() == "gentech":
            self._gentech_gmcp(data)

    def gmcp_guild_progress(self, data):
        """Gentech rested_secs - the rested-GXP bonus time left."""
        if self.guild.lower() == "gentech":
            self._gentech_gmcp(data)

    def _gentech_gmcp(self, data):
        """Merge a Gentech GMCP delta into self.gentech. GMCP is the
        authority for every field it carries, GenEff/TechEff included."""
        if not isinstance(data, dict):
            return
        for f in gentech.GMCP_FIELDS:
            v = data.get(f)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                self.gentech[f] = v
        for src, dst in gentech.GMCP_EFF_FIELDS.items():
            v = data.get(src)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                self.gentech[dst] = v
        self._gentech_refresh()

    def _gentech_refresh(self):
        """Redraw only when the visible line changes - these packets come
        every 2s (the Viking lag lesson, 2026-08-04)."""
        line = gentech.status_line(self.gentech)
        if line != self._gentech_line:
            self._gentech_line = line
            self.update_info()
        bar = gentech.status_bar_line(self.gentech)
        if bar != self._gentech_bar:
            self._gentech_bar = bar
            self.show_status()

    def _monk_gmcp(self, data):
        """Monk Guild.State / Guild.Info. Chi and Peace currents are GMCP's
        (Chi ticks out of combat, where no prompt prints); Chi's max is
        the prompt's alone, and Peace has no known max at all."""
        if not isinstance(data, dict):
            return
        pools = {}
        for src, dst in (("chi_points", "gp1"), ("peace", "gp2")):
            v = data.get(src)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                pools[dst] = v
        self._monk_pools(pools)
        upd = {}
        for src, dst in (("combat_method", "method"), ("chi_focus", "focus"),
                         ("peace_level", "peace_level")):
            if isinstance(data.get(src), str):
                upd[dst] = data[src]
        for src, dst in (("ancient_energy_reset", "ae_pct"),
                         ("gxp_to_spend", "gxp_spend")):
            v = data.get(src)
            if isinstance(v, int) and not isinstance(v, bool):
                upd[dst] = v
        self._monk_update(upd)

    def _monk_pools(self, upd):
        """gp1/gp2 currents (+ a stated gp1max). Peace's scale is the
        high-water mark - _raise_seen_max - since no max is known."""
        dirty = False
        for f in ("gp1", "gp2"):
            if f in upd and self.vitals.get(f) != upd[f]:
                self.vitals[f] = upd[f]
                dirty = True
        if "gp1max" in upd and self.vitals_max.get("gp1") != upd["gp1max"]:
            self.vitals_max["gp1"] = upd["gp1max"]
            self._maxes_dirty = dirty = True
        if "gp2" in upd:
            before = self.vitals_max.get("gp2")
            self._raise_seen_max({"gp2": upd["gp2"]})
            dirty = dirty or self.vitals_max.get("gp2") != before
        if dirty:
            self.update_vitals()

    def _monk_update(self, upd):
        """Merge status fields. The status line goes on the bar under the
        hpbars; only the peace text stays in the info pane.
        Each redraws only when its visible text changes."""
        old_peace = self.monk.get("peace_level")
        self.monk.update(upd)
        line = monk.status_line(self.monk)
        if line != self._monk_line:
            self._monk_line = line
            self.show_status()
        if self.monk.get("peace_level") != old_peace:
            self.update_info()

    def _angel_status(self):
        """GXP to the next station and Soul Charge on the bar under the
        hpbars, in place of the connection text."""
        parts = []
        if self.angel_gxp is not None:
            nxt = (f" to station {self.angel_glvl + 1}"
                   if self.angel_glvl else "")
            parts.append(f"GXP: {self.angel_gxp:.2f}%{nxt}")
        if self.angel_soul is not None:
            parts.append(f"Soul Charge: {self.angel_soul:g}%")
        line = "    ".join(parts)
        if line != self._angel_line:
            self._angel_line = line
            self.show_status()

    def _jugger_update(self, upd):
        """Juggernaut prompt / Guild.State / Guild.Info fields: Stim and
        Heat on the gp1/gp2 bars, the rest on the status line."""
        self._pct_guild_update(upd, self.jugger, juggernaut.status_line,
                               "_jugger_line")

    def _mage_update(self, upd):
        """Mage prompt / Guild.State fields: Umbra and Concentration on
        the gp1/gp2 bars, the rest on the status line."""
        self._pct_guild_update(upd, self.mage, mage.status_line,
                               "_mage_line")

    def _knight_update(self, upd):
        """Knight prompt / gs / Guild.State fields: Stamina (gp1, its own
        max), Strain (gp2, a %), the mount's stamina, and the status line."""
        upd = dict(upd)
        dirty = False
        for key in ("gp1", "gp1max", "mount", "mountmax"):
            if key in upd:
                v = upd.pop(key)
                if self.vitals.get(key) != v:
                    self.vitals[key] = v
                    dirty = True
        if "gp2" in upd:
            v = upd.pop("gp2")
            if self.vitals.get("gp2") != v or self.vitals_max.get("gp2") != 100:
                self.vitals["gp2"] = v
                self.vitals_max["gp2"] = 100
                dirty = True
        if dirty:
            self.update_vitals()
        self.knight.update(upd)
        line = knight.status_line(self.knight)
        if line != self._knight_line:
            self._knight_line = line
            self.show_status()

    def gmcp_guild_lingers(self, data):
        """Druid maintained spells: the whole list every round, so it
        replaces; an empty list clears it."""
        if self.guild.lower() == "druids":
            lingers = druid.parse_lingers(data)
            if lingers is not None:
                self._druid_update({"lingers": lingers})

    def gmcp_guild_queue(self, data):
        """Druid cast queue: its length and the queued spell names."""
        if self.guild.lower() == "druids":
            upd = druid.parse_queue(data)
            if upd:
                self._druid_update(upd)

    def _druid_update(self, upd):
        """Druid gs / Guild.State fields: Will (gp1; its max only from gs)
        on the bar, the rest on the status line."""
        upd = dict(upd)
        dirty = False
        # The bar's max is vitals["gp1max"] when set (update_vitals), so the
        # stated gs max lives there and outranks the seen_max high-water.
        for key in ("gp1", "gp1max"):
            if key in upd:
                v = upd.pop(key)
                if self.vitals.get(key) != v:
                    self.vitals[key] = v
                    dirty = True
        if dirty:
            self.update_vitals()
        self.druid.update(upd)
        line = druid.status_line(self.druid)
        if line != self._druid_line:
            self._druid_line = line
            self.show_status()

    def gmcp_guild_leyline(self, data):
        """Shaman ley discord, here and realm-wide (see shaman.py)."""
        if isinstance(data, dict) and self.guild.lower() == "shamans":
            self._shaman_update(shaman.parse_leyline(data))
            self._wilds_check_label(data.get("here_label"))

    def gmcp_guild_skills(self, data):
        """Shaman category GXP + trained levels for Track (shaman.py)."""
        if not (isinstance(data, dict) and self.guild.lower() == "shamans"):
            return
        upd = shaman.skills_gmcp(data)
        if any(self.shaman_cats.get(k) != v for k, v in upd.items()):
            self.shaman_cats.update(upd)
            if self.tracked:
                self.update_info()

    def _shaman_skills_line(self, clean):
        """Read a `shskills` table: levels + next cost per skill, and each
        category's GXP from its header."""
        got = shaman.parse_skills_line(clean)
        if not got:
            return
        if got[0] == "cat":
            self._shaman_cat = got[1]
            cat = dict(self.shaman_cats.get(got[1]) or {})
            cat["gxp"] = got[2]
            self.shaman_cats[got[1]] = cat
        elif self._shaman_cat:
            _, name, lvl, _mx, cost, note = got
            self.shaman_skills[name.lower()] = {
                "cat": self._shaman_cat, "lvl": lvl, "cost": cost,
                "note": note}
            if name.lower() in self.tracked:
                self.update_info()

    def _shaman_bar_line(self, clean):
        """Vis and Vis Maior (gp2) off the shsethp bar, with their real
        maxes - GMCP carries no Vis max and no Vis Maior at all."""
        upd = shaman.parse_bar(clean)
        if not upd:
            return
        changed = False
        for f in ("gp1", "gp2"):
            if f not in upd:
                continue
            top = upd[f + "max"]
            if self.vitals_max.get(f) != top:
                self.vitals_max[f] = top
                self._maxes_dirty = True
                changed = True
            if (self.vitals.get(f) != upd[f]
                    or self.vitals.get(f + "max") != top):
                self.vitals[f] = upd[f]
                self.vitals[f + "max"] = top
                changed = True
        if changed:
            self.update_vitals()

    def _shaman_update(self, upd):
        """Vis (gp1) and Vis Maior (gp2) on the bar; the rest on the status
        line. Their maxes come stated on the first (`full`) Guild.State,
        else gp1's is high-watered."""
        upd = dict(upd)
        changed = False
        for f in ("gp1", "gp2"):
            top = upd.pop(f + "max", None)
            if top is not None:
                self._gmcp_max_keys.add(f)      # stated: no high-water guess
                if self.vitals_max.get(f) != top:
                    self.vitals_max[f] = top
                    self._maxes_dirty = True
                    changed = True
                if self.vitals.get(f + "max") != top:
                    self.vitals[f + "max"] = top
                    changed = True
        if "gp2" in upd:
            v = upd.pop("gp2")
            if self.vitals.get("gp2") != v:
                self.vitals["gp2"] = v
                changed = True
        if changed:
            self.update_vitals()
        if "gp1" in upd:
            v = upd.pop("gp1")
            before = self.vitals_max.get("gp1")
            self._raise_seen_max({"gp1": v})
            if (self.vitals.get("gp1") != v
                    or self.vitals_max.get("gp1") != before):
                self.vitals["gp1"] = v
                self.update_vitals()
        self.shaman.update(upd)
        line = shaman.status_line(self.shaman)
        if line != self._shaman_line:
            self._shaman_line = line
            self.show_status()

    # ------------------------------------------------ shaman wilds
    # Dead reckoning on the 25x25 `shmap` grid - the wilds send no map
    # feed and report one room id for every cell. Facts + evidence in
    # katmud_lib/wilds.py. One step at a time, each confirmed by its room
    # line: since 2026-11-28 the mud may drop room output for a burst of
    # moves in one round, so a sent-all-at-once path could lose count.
    WILDS_PEND_S = 5.0          # a move with no room line by then is dropped
    WILDS_STEP_S = 4.0          # walker gives up waiting for a room line
    WILDS_GATHER_S = 2.0        # pause after shgather before moving on
    WILDS_COOLDOWN_S = 3 * 3600  # shgather cooldown per cell (help file)

    def _wilds_grid(self):
        g = self._wilds_grid_cache
        if g is None:
            g, _err = paths.load_json(paths.shaman_wilds_file(self.mud),
                                      default={})
            self._wilds_grid_cache = g = g or {}
        return g.get("grid")

    def _wilds_area(self, area):
        on = (area == wilds.WILDS_AREA and self.guild.lower() == "shamans")
        if on == self._wilds_on:
            return
        self._wilds_on = on
        self._wilds_pend = []
        if not on:
            self._wilds_pos = self._wilds_last = None
            if self._wilds_route or self._wilds_sweep is not None:
                self._wilds_stop("[wilds] left the wilds - stopped.")

    def _wilds_on_send(self, cmd):
        if not self._wilds_on:
            return
        d = wilds.move_dir(cmd)
        if d:
            self._wilds_pend.append((d, time.time()))
        elif cmd.strip().lower() == "shgather" and self._wilds_pos:
            # An empty gather starts the cooldown too (wire-proven).
            self._wilds_picked[self._wilds_pos] = time.time()

    def _wilds_set_pos(self, pos):
        self._wilds_last, self._wilds_pos = self._wilds_pos, pos
        if self._wilds_find and pos:
            self._wilds_find_seen.add(pos)

    def wilds_scan_line(self, clean):
        got = self._wilds_shmap.feed(clean)
        if got:
            self._wilds_fix(*got)
            return
        if not self._wilds_on:
            return
        now = time.time()
        self._wilds_pend = [p for p in self._wilds_pend
                            if now - p[1] < self.WILDS_PEND_S]
        m = wilds.ROOM_RE.match(clean)
        if m:
            d = self._wilds_pend.pop(0)[0] if self._wilds_pend else None
            grid = self._wilds_grid()
            if m.group(1) == wilds.HALL_NAME and grid:
                self._wilds_set_pos(wilds.hall(grid))
                self._wilds_pend = []
            elif d and self._wilds_pos:
                self._wilds_set_pos(wilds.step(self._wilds_pos, d))
            if d and self._wilds_route and self._wilds_job is not None:
                self._wilds_route.pop(0)
                self._wilds_next()
            return
        if wilds.REFUSED_RE.match(clean):
            if self._wilds_pend:
                self._wilds_pend.pop(0)
            if self._wilds_route:
                self._wilds_stop("[wilds] a move was refused - stopped. "
                                 "Type shmap if the map looks wrong.")
            return
        if self._wilds_sweep is not None and wilds.POUCH_FULL_RE.search(clean):
            self._wilds_stop("[wilds] herb pouch full - sweep stopped.")

    def _wilds_fix(self, rows, you, seed):
        """A complete shmap went by: refresh the grid, pin the position."""
        cached = self._wilds_grid_cache if self._wilds_grid() else None
        new = wilds.merge_shmap(cached, rows, you, seed)
        if not cached or cached.get("seed") != seed:
            self._wilds_grid_cache = new
            paths.save_json(paths.shaman_wilds_file(self.mud), new)
            self.write_local(f"[wilds] map saved (seed {seed}).", "#8899aa")
        if you is not None and self._wilds_on:
            self._wilds_set_pos(you)
            self._wilds_pend = []
            self.write_local(f"[wilds] position fixed at {you[0]},{you[1]}.",
                             "#8899aa")

    def _wilds_check_label(self, label):
        """Guild.Leyline here_label is the 5x5 block you stand in. A
        mismatch with BOTH this cell and the last one = lost count."""
        if not (self._wilds_on and self._wilds_pos and isinstance(label, str)
                and label.startswith(wilds.WILDS_AREA)):
            return
        m = wilds.LABEL_RE.search(label)
        if not m:
            return
        b = (int(m.group(1)), int(m.group(2)))
        if b in {wilds.block(p) for p in (self._wilds_pos, self._wilds_last)
                 if p}:
            return
        self._wilds_pos = self._wilds_last = None
        self._wilds_stop(None)
        self.write_local(f"[wilds] lost track of your position (ley block "
                         f"{b[0]},{b[1]}) - type shmap to re-fix.", "#cc9933")

    def wilds_go(self, arg):
        """`Go x,y` / `Go hall` inside the wilds. True if handled."""
        if not self._wilds_on:
            return False
        a = arg.strip().lower()
        grid = self._wilds_grid()
        if a == "hall":
            goal = wilds.hall(grid) if grid else None
        else:
            m = self._GO_COORD_RE.match(a)
            if not m:
                return False
            goal = (int(m.group(1)), int(m.group(2)))
        if not grid or goal is None:
            self.write_local("[wilds] no map yet - type shmap.", "#cc9933")
            return True
        self._wilds_stop(None)
        self._wilds_walk(goal)
        return True

    def _wilds_walk(self, goal, on_done=None):
        grid, pos = self._wilds_grid(), self._wilds_pos
        if pos is None:
            self.write_local("[wilds] position unknown - type shmap.",
                             "#cc9933")
            return
        if not wilds.passable(grid, goal):
            self.write_local(f"[wilds] {goal[0]},{goal[1]} is lake or off "
                             "the map.", "#cc6666")
            return
        moves = wilds.path(grid, pos, goal)
        if moves is None:
            self.write_local(f"[wilds] no path to {goal[0]},{goal[1]}.",
                             "#cc6666")
            return
        self._wilds_route, self._wilds_done = moves, on_done
        if moves and on_done is None:
            self.write_local(f"[wilds: {len(moves)} steps to "
                             f"{goal[0]},{goal[1]}]", "#aa88cc")
        self._wilds_next()

    def _wilds_cancel_job(self):
        if self._wilds_job is not None:
            self.root.after_cancel(self._wilds_job)
            self._wilds_job = None

    def _wilds_next(self):
        """Send the next step, or finish. Each step waits for its room
        line (wilds_scan_line calls back here) or times out."""
        self._wilds_cancel_job()
        if not self._wilds_route:
            cb, self._wilds_done = self._wilds_done, None
            if cb:
                cb()
            else:
                self.write_local("[wilds] arrived.", "#aa88cc")
            return
        if self.deadman_tripped or not self.conn:
            self._wilds_stop("[wilds] stopped (deadman / disconnected).")
            return
        self._wilds_job = self.root.after(int(self.WILDS_STEP_S * 1000),
                                          self._wilds_step_timeout)
        self.send_line(self._wilds_route[0])

    def _wilds_step_timeout(self):
        self._wilds_job = None
        self._wilds_pos = self._wilds_last = None
        self._wilds_stop("[wilds] no room line for a step - position "
                         "unknown, type shmap.")

    def _wilds_stop(self, msg):
        self._wilds_cancel_job()
        self._wilds_route, self._wilds_done = [], None
        self._wilds_sweep = None
        self._wilds_find = None
        if msg:
            self.write_local(msg, "#cc9933")

    def _wilds_sweep_next(self):
        """Walk to the nearest cell not gathered in the last 3 hours."""
        self._wilds_job = None
        if self._wilds_sweep is None:
            return
        grid, pos, now = self._wilds_grid(), self._wilds_pos, time.time()
        if pos is None:
            self._wilds_stop("[wilds] position unknown - sweep stopped, "
                             "type shmap.")
            return
        t = self._wilds_sweep

        def fresh(cell):
            ch = wilds.at(grid, cell)
            return (ch not in ("=", "H") and (not t or ch == t)
                    and now - self._wilds_picked.get(cell, 0)
                    >= self.WILDS_COOLDOWN_S)
        hit = wilds.nearest(grid, pos, fresh)
        if hit is None:
            self._wilds_stop("[wilds] nothing left to gather - sweep done.")
            return
        cell, moves = hit
        self._wilds_route, self._wilds_done = moves, self._wilds_sweep_gather
        self._wilds_next()

    def _wilds_sweep_gather(self):
        self._wilds_job = None
        if self._wilds_sweep is None:
            return
        self.send_line("shgather")
        self._wilds_job = self.root.after(int(self.WILDS_GATHER_S * 1000),
                                          self._wilds_sweep_next)

    # ---- battlefield map: a one-number zone drawn by counting steps ----
    # Every room of a Warfields battlefield reports the same number (Fort
    # Wagner: 62440), so the real map can't hold it. The field is a flat
    # n/s/e/w grid, so the square you stand on is just the steps taken.
    # Driven by the room TITLE LINE, not Room.Info: on the field a third of
    # moves printed the new room with no Room.Info at all (Din's Fort Wagner
    # log, 457 moves / 362 packets). Refusals are plain text.
    FIELD_PEND_S = 5.0      # a sent step with no room by then went nowhere
    FIELD_TITLE_RE = re.compile(
        r"^(?:> )?(\S.*?)\s\(([^)]*)\)\s\[(\d+)\](?:\s|$)")
    FIELD_REFUSED_RE = re.compile(
        r"^(?:> )?(?:You cannot go|.* bars the way) (north|south|east|west)")

    WARFIELDS_CHAT_STARTS = ("[Warfields]:",
                             "The Order of the Unforgotten remembers",
                             "The battle is over.")

    def _warfields_chat_line(self, clean):
        """Copy the Warfields '[Warfields]: ...' battle news, the remembrance
        award and the battle-over line to the chat monitor. Text only (no GMCP channel), and the mud wraps it, so a
        message is joined until it ends a sentence (3 lines at most)."""
        text = clean[2:] if clean.startswith("> ") else clean
        if self._wf_chat is not None:
            self._wf_chat.append(text.strip())
        elif text.startswith(self.WARFIELDS_CHAT_STARTS):
            self._wf_chat = [text.strip()]
        else:
            return
        line = " ".join(p for p in self._wf_chat if p)
        if line[-1:] not in ".!?" and len(self._wf_chat) < 3:
            return
        self._wf_chat = None
        if self.chat_is_gagged(line):
            return
        self._web_record(self._web_chats, line)
        self.write_local(self._chat_ts() + line, "#cc99ee", widget=self.chat)

    def _field_on_send(self, cmd):
        d = wilds.move_dir(cmd)
        if d:
            self._field_pend.append((d, time.time()))

    def _field_scan_line(self, clean):
        m = self.FIELD_REFUSED_RE.match(clean)
        if m:
            d = wilds.move_dir(m.group(1))
            for i, p in enumerate(self._field_pend):
                if p[0] == d:
                    del self._field_pend[i]
                    break
            return
        m = self.FIELD_TITLE_RE.match(clean)
        if m and m.group(3) != "0":
            # [0] is no room number (a wizard's unreleased area prints it on
            # every room): one number + changing names must not read as a
            # battlefield, or it takes over the map pane.
            dirs = [e.strip() for e in m.group(2).split(",") if e.strip()]
            self._field_room(int(m.group(3)), m.group(1), dirs)

    def _field_room(self, num, name, dirs):
        """A room title: start, extend or end the battlefield map. A field
        is recognised by a step that keeps the room number but changes the
        room name; a different number means you left it. A title with no
        step waiting is a look/glance - the square doesn't change."""
        if self._chaossea_on:
            return
        now = time.time()
        pend = [p for p in self._field_pend
                if now - p[1] < self.FIELD_PEND_S]
        last, self._field_last = self._field_last, (num, name, list(dirs))
        # The step this room answers. A bump into a wall that printed no
        # refusal still can't be a step the last room had no exit for.
        d = None
        while pend:
            cand = pend.pop(0)[0]
            if last is None or cand in last[2]:
                d = cand
                break
        self._field_pend = pend
        f = self._field
        if f is not None and num != f["vnum"]:
            self._field = None          # left the field: normal map again
            return
        if f is None:
            if not (last and last[0] == num and last[1] != name and d):
                return
            f = self._field = {"vnum": num, "pos": (0, 0),
                               "rooms": {(0, 0): (last[1], last[2])}}
        if d:
            dx, dy = MapPane.DIRS[d]
            f["pos"] = (f["pos"][0] + dx, f["pos"][1] + dy)
        f["rooms"][f["pos"]] = (name, list(dirs))
        self._field_render()

    def _field_render(self):
        f = self._field
        cx, cy = f["pos"]
        payload = {}
        for (x, y), (name, exits) in f["rooms"].items():
            stubs = [e for e in exits if e in MapPane.DIRS
                     and (x + MapPane.DIRS[e][0], y + MapPane.DIRS[e][1])
                     not in f["rooms"]]
            payload[(x - cx, y - cy)] = {
                "rid": name, "exits": exits, "stubs": stubs,
                "here": (x, y) == f["pos"], "collide": False,
                "house": False, "new": False}
        self.map.set_graph(
            payload, area=self.gmcp_room_area or "", coder="",
            status=f"battlefield - {len(f['rooms'])} squares (step count)",
            mapping=False)

    # The mud's own colour names (its `colours` list) -> ANSI code. Their
    # "hi"/bold forms (e.g. 34;1) are the bright 90s in our palette.
    HL_COLORS = {
        "black": 30, "red": 31, "green": 32, "brown": 33, "blue": 34,
        "magenta": 35, "cyan": 36, "grey": 37,
        "hiblack": 90, "hired": 91, "higreen": 92, "yellow": 93,
        "hiblue": 94, "himagenta": 95, "hicyan": 96, "white": 97,
    }

    def cmd_highlight(self, arg):
        """`Highlight` lists | `Highlight <text> <color>` colours <text>
        wherever it appears (the LAST word is the colour: a mud colour name
        or #rrggbb) | `Highlight <text> off` removes it."""
        words = arg.split()
        if not words:
            items = self.cascade.get("highlights", []) or []
            if not items:
                self.write_local("[highlight] none set.", "#cc9933")
            for h in items:
                self.write_local(f"  {h.get('pattern')}  {h.get('color')}",
                                 h.get("color") or "#8899aa")
            return
        if len(words) < 2:
            self.write_local("Usage: Highlight <text> <color> | Highlight "
                             "<text> off | Highlight (list). Colors: "
                             + " ".join(self.HL_COLORS) + " or #rrggbb",
                             "#cc6666")
            return
        text, word = " ".join(words[:-1]), words[-1].lower()
        pattern = re.escape(text)
        if word == "off":
            scope = self.cascade.source_of("highlights", pattern)
            if scope is None:
                self.write_local(f"[highlight] '{text}' isn't highlighted.",
                                 "#cc9933")
                return
            err = self.cascade.delete_entry(scope, "highlights", pattern)
            self.load_layers()
            self.write_local(err or f"[highlight] '{text}' removed.",
                             "#cc6666" if err else "#8899aa")
            return
        if word in self.HL_COLORS:
            color = ANSI_COLORS[self.HL_COLORS[word]]
        elif re.fullmatch(r"#[0-9a-f]{6}", word):
            color = word
        else:
            self.write_local(f"[highlight] unknown color '{word}'. Colors: "
                             + " ".join(self.HL_COLORS) + " or #rrggbb",
                             "#cc6666")
            return
        err = self.cascade.save_entry("character", "highlights", None,
                                      {"pattern": pattern, "color": color})
        self.load_layers()
        self.write_local(err or f"[highlight] '{text}' -> {word}",
                         "#cc6666" if err else color)

    def cmd_find(self, arg):
        """`Find <text>` | `Find resume` | `Find off`: walk until a mob or
        item name contains <text> - the Shaman Wilds cell by cell, anywhere
        else every charted room of the area you stand in."""
        a = arg.strip()
        low = a.lower()
        if low in ("off", "stop"):
            self._wilds_stop("[find] stopped." if self._wilds_find else None)
            self._find_map_stop("[find] stopped." if self._find_map else None)
            return
        if not a:
            self.write_local("Usage: Find <text> | Find resume | Find off",
                             "#cc6666")
            return
        if low == "resume":
            if not self._wilds_find_last:
                self.write_local("[find] nothing to resume.", "#cc9933")
                return
            want = self._wilds_find_last
        else:
            want = low
        if not self._wilds_on:
            self._find_map_start(want, low == "resume")
            return
        if not self._wilds_grid() \
                or self._wilds_pos is None:
            self.write_local("[find] works in the Shaman Wilds with a known "
                             "position (type shmap).", "#cc9933")
            return
        self._wilds_stop(None)
        if low != "resume":
            self._wilds_find_seen = set()
        self._wilds_find = self._wilds_find_last = want
        self._wilds_find_seen.add(self._wilds_pos)
        self.write_local(f"[find] searching the wilds for '{want}' - "
                         "Find off to stop.", "#aa88cc")
        self._wilds_find_next()

    def _wilds_find_next(self):
        """Walk to the nearest cell this Find has not searched yet."""
        self._wilds_job = None
        if not self._wilds_find:
            return
        grid, pos = self._wilds_grid(), self._wilds_pos
        if pos is None:
            self._wilds_stop("[find] position unknown - stopped, type shmap.")
            return
        hit = wilds.nearest(grid, pos,
                            lambda cell: cell not in self._wilds_find_seen)
        if hit is None:
            self._wilds_stop(f"[find] searched every cell - no more "
                             f"'{self._wilds_find}'.")
            return
        self._wilds_route, self._wilds_done = hit[1], self._wilds_find_next
        self._wilds_next()

    def _wilds_find_contents(self, items):
        """Room.Contents arrives on every step: check it for Find."""
        want = self._wilds_find or self._find_map
        if want:
            name = wilds.find_hit(items, want)
            if name:
                self._wilds_find_hit(name)

    def _wilds_find_hit(self, name):
        self._wilds_stop(None)
        self._find_map_stop(None)
        self.write_local(f"[find] FOUND: {name}  (Find resume for the next)",
                         "#ffcc44")
        play_sound(self.setting("tell_sound", "beep"))
        self._push_ntfy_tell(f"[{self.character}] find: {name}")

    # ---- Find off the wilds: every charted room of the area you're in ----
    FIND_STEP_S = 4.0       # a step with no room change by then went nowhere
    FIND_PACE_S = 0.3       # move, wait this, next move

    def _find_map_start(self, want, resume):
        if self.map_backend != "sqlite" or self.mapdb is None:
            self.write_local("[find] needs the sqlite map backend.", "#cc6666")
            return
        v = self._sql_cur_vnum
        area = self._bot_area_of(v)
        if area is None:
            self.write_local("[find] location unknown or this room has no "
                             "charted area - move a room, then Find.",
                             "#cc9933")
            return
        self._find_map_stop(None)
        if not resume or area != self._find_map_area:
            self._find_map_seen, self._find_map_blocked = set(), set()
        self._find_map_area = area
        self._find_map = self._wilds_find_last = want
        self._find_map_seen.add(v)
        flat = " (flat: no up/down)" if self.hunt_flat else ""
        self.write_local(f"[find] searching '{self._area_name(area)}' for "
                         f"'{want}'{flat} - Find off to stop.", "#aa88cc")
        self._find_map_tick()

    def _find_map_stop(self, msg):
        if self._find_map_job is not None:
            self.root.after_cancel(self._find_map_job)
            self._find_map_job = None
        self._find_map = None
        self._find_map_from = self._find_map_edge = None
        if msg:
            self.write_local(msg, "#cc9933")

    def _find_map_after(self, secs):
        self._find_map_job = self.root.after(int(secs * 1000),
                                             self._find_map_tick)

    def _find_map_tick(self):
        """Move, wait FIND_PACE_S, repeat - but the next move is only
        planned once the map shows you arrived, so it never sends a move
        meant for the room you haven't reached yet."""
        self._find_map_job = None
        if not self._find_map:
            return
        if self.deadman_tripped or not (self.conn and self.conn.alive):
            self._find_map_stop("[find] stopped (deadman / disconnected).")
            return
        if self.in_combat and not self.chart_ignore_combat:
            self._find_map_after(1.0)
            return
        cur = self._sql_cur_vnum
        if self._bot_area_of(cur) != self._find_map_area:
            self._find_map_stop(f"[find] left "
                                f"'{self._area_name(self._find_map_area)}' "
                                "- stopped.")
            return
        if self._find_map_from is not None:
            frm, sent = self._find_map_from
            if cur == frm:
                if time.time() - sent < self.FIND_STEP_S:
                    self._find_map_after(self.FIND_PACE_S)
                    return
                self._find_map_blocked.add(self._find_map_edge)
            else:
                self._find_map_seen.add(cur)
            self._find_map_from = None
        e = self._find_map_step(cur)
        if e is None:
            self._find_map_stop(
                f"[find] searched every reachable room of "
                f"'{self._area_name(self._find_map_area)}' - no more "
                f"'{self._find_map}'.")
            return
        self._find_map_from = (cur, time.time())
        self._find_map_edge = (cur, e["direction"])
        for c in self._edge_cmds(e):
            self.send_line(c)
        self._find_map_after(self.FIND_PACE_S)

    def _find_map_step(self, cur):
        """First exit toward the nearest unsearched room of the area, or
        None. Same exit rules as Hunt: charted, untimed, inside the area,
        and cardinal/ordinal only under Toggle flat."""
        prev = {cur: None}
        q = deque([cur])
        while q:
            u = q.popleft()
            if u not in self._find_map_seen:
                while prev[u][0] != cur:
                    u = prev[u][0]
                return prev[u][1]
            for e in self.mapdb.iter_exits(u):
                to = e["to_vnum"]
                if (to is None or to in prev or e["wait_seconds"]
                        or (u, e["direction"]) in self._find_map_blocked
                        or (self.hunt_flat
                            and e["direction"] not in self.CARDINAL_DIRS)
                        or self._bot_area_of(to) != self._find_map_area):
                    continue
                prev[to] = (u, e)
                q.append(to)
        return None

    def cmd_wilds(self, arg):
        """`Wilds` status | `Wilds gather [terrain]` | `Wilds stop`."""
        a = arg.strip().lower().split()
        if a and a[0] == "stop":
            self._wilds_stop("[wilds] stopped.")
            return
        if a and a[0] == "reset":
            self._wilds_picked = {}
            self.write_local("[wilds] gather cooldowns forgotten - Wilds "
                             "gather will sweep every cell again.", "#aa88cc")
            return
        grid, pos = self._wilds_grid(), self._wilds_pos
        if a and a[0] == "gather":
            t = ""
            if len(a) > 1:
                t = wilds.terrain_code(a[1])
                if t is None:
                    self.write_local("Usage: Wilds gather [forest|hills|"
                                     "mountains|plain|river]", "#cc6666")
                    return
            if not self._wilds_on or not grid or pos is None:
                self.write_local("[wilds] need to be in the wilds with a "
                                 "known position (type shmap).", "#cc9933")
                return
            self._wilds_stop(None)
            self._wilds_sweep = t
            self.write_local("[wilds] gathering %s - Wilds stop to end."
                             % (wilds.TERRAIN[t] if t else "everywhere"),
                             "#aa88cc")
            self._wilds_sweep_next()
            return
        if a:
            self.write_local("Usage: Wilds | Wilds gather [terrain] | "
                             "Wilds stop | Wilds reset   "
                             "(walk: Go x,y / Go hall)",
                             "#cc6666")
            return
        if not self._wilds_on:
            self.write_local("[wilds] not in the Shaman Wilds.", "#8899aa")
        elif pos is None or not grid:
            self.write_local("[wilds] position unknown - type shmap.",
                             "#cc9933")
        else:
            now = time.time()
            fresh = sum(1 for t in self._wilds_picked.values()
                        if now - t < self.WILDS_COOLDOWN_S)
            ch = wilds.at(grid, pos)
            self.write_local(f"[wilds] at {pos[0]},{pos[1]} "
                             f"({wilds.TERRAIN.get(ch, '?')}), "
                             f"{fresh} cell(s) on gather cooldown.",
                             "#aa88cc")

    def _pool_guild_update(self, upd, state, render, line_attr):
        """A guild whose gp1/gp2 come with STATED maxima (gp1max/gp2max in
        self.vitals, which update_vitals prefers over the seen_max
        high-water), and whose other fields make the status line."""
        upd = dict(upd)
        dirty = False
        for k in ("gp1", "gp1max", "gp2", "gp2max"):
            if k in upd:
                v = upd.pop(k)
                if self.vitals.get(k) != v:
                    self.vitals[k] = v
                    dirty = True
        if dirty:
            self.update_vitals()
        state.update(upd)
        line = render(state)
        if line != getattr(self, line_attr):
            setattr(self, line_attr, line)
            self.show_status()

    def _pct_guild_update(self, upd, state, render, line_attr):
        """A guild whose gp1/gp2 are percentages (bars out of 100) and
        whose other fields make a status line under the bars."""
        upd = dict(upd)
        dirty = False
        for f in ("gp1", "gp2"):
            if f in upd:
                v = upd.pop(f)
                if self.vitals.get(f) != v or self.vitals_max.get(f) != 100:
                    self.vitals[f] = v
                    self.vitals_max[f] = 100
                    dirty = True
        if dirty:
            self.update_vitals()
        state.update(upd)
        line = render(state)
        if line != getattr(self, line_attr):
            setattr(self, line_attr, line)
            self.show_status()

    def monk_scan_line(self, clean):
        """The prompt (Chi max, AE count) and the `gs` readout (method and
        focus before Guild.Info first sends them)."""
        upd = monk.parse_prompt(clean)
        if upd is None:
            upd = monk.parse_gs(clean)
        if not upd:
            return
        self._monk_pools({k: upd.pop(k) for k in ("gp1", "gp1max", "gp2")
                          if k in upd})
        self._monk_update(upd)

    def _warder_gmcp(self, data):
        """Warder Guild.Info, a delta feed: next_reset (the STS % of the
        prompt), pwards on change, gxp every round. `boils` is documented
        in `gh gmcp` but never seen on the wire - taken if it arrives."""
        upd = {}
        v = data.get("next_reset")
        if isinstance(v, int) and not isinstance(v, bool):
            upd["reset_pct"] = v
        if isinstance(data.get("pwards"), str):
            upd["wards"] = data["pwards"]
        gxp = data.get("gxp")
        if isinstance(gxp, dict):
            v = gxp.get("to_spend")
            if isinstance(v, int) and not isinstance(v, bool):
                upd["gxp_spend"] = v
            v = gxp.get("total")
            if isinstance(v, int) and not isinstance(v, bool):
                prev = self.warder.get("gxp_total")
                if prev is not None and v != prev:
                    upd["gxp_last"] = v - prev
                upd["gxp_total"] = v
        boils = data.get("boils")
        if isinstance(boils, dict):
            for src, dst in (("current", "boils"), ("max", "boils_max")):
                v = boils.get(src)
                if isinstance(v, int) and not isinstance(v, bool):
                    upd[dst] = v
        self._warder_update(upd)

    def warder_scan_line(self, clean):
        """The prompt (STS count, Void/Block/wards) and `gs`/`score` (STS
        max, Favor/Boil count)."""
        upd = warder.parse_prompt(clean)
        if upd is None:
            upd = warder.parse_gs(clean)
        if upd:
            self._warder_update(upd)

    def _warder_update(self, upd):
        """STS -> the gp1 bar, Favor/Boil -> the gp2 bar (warders have no
        GP1/GP2 of their own). A stated max wins; until one arrives the
        scale is the high-water mark. The status line redraws only when
        its text changes."""
        dirty = False
        for src, f in (("sts", "gp1"), ("boils", "gp2")):
            if src in upd and self.vitals.get(f) != upd[src]:
                self.vitals[f] = upd[src]
                dirty = True
            if src + "_max" in upd:
                if self.vitals_max.get(f) != upd[src + "_max"]:
                    self.vitals_max[f] = upd[src + "_max"]
                    self._maxes_dirty = dirty = True
            elif src in upd and src + "_max" not in self.warder:
                before = self.vitals_max.get(f)
                self._raise_seen_max({f: upd[src]})
                dirty = dirty or self.vitals_max.get(f) != before
        if dirty:
            self.update_vitals()
        self.warder.update(upd)
        line = warder.status_line(self.warder)
        if line != self._warder_line:
            self._warder_line = line
            self.show_status()

    # --- Viking guild feed over GMCP -----------------------------------
    # Undeclared and undocumented: none of these packages appears in
    # Core.Supported or gmcp.txt, but all of them stream (captured
    # 2026-09-03). They carry the same feeds as MIP's BBE tag, as JSON.
    # viking.gmcp_bbe_* rebuilds the BBE strings the tabs already parse -
    # see the SYNTHESIZE, DON'T REIMPLEMENT note there - so the renderers
    # are untouched and only the keys GMCP can supply LOSSLESSLY move.
    def gmcp_guild_extra(self, data):
        """Elemental ability state: charges, resolve/prism damage types,
        the equipollent toggle and the panic settings.

        A DELTA feed - `full: 1` marks a snapshot and later packets carry
        only what changed (94 full against 94 in one capture), so merge,
        never replace. Half the package's traffic is a mud-side debug
        stub, `{"full": 1, "guild": "elemental", "test": "test"}`, which
        must not land in the state."""
        if not isinstance(data, dict) or self.guild.lower() != "elementals":
            return
        upd = {k: v for k, v in data.items()
               if k not in elemental.EXTRA_SKIP}
        if not upd:
            return
        self.elem_extra.update(upd)
        # Consistency = the gp2 bar, which rode MIP's FFF G field until MIP
        # was removed mud-side. This is its only replacement. It is a
        # PERCENTAGE - the prompt prints "C:100" with no denominator - so
        # the max is the constant 100 and must never be high-watered: the
        # live range is 95-100, and a first sample of 95 would scale a 95-max
        # bar to read full. The fractions in muds/3s/guilds/elementals.json
        # (lethal at 0, amber at 70%) only mean what they say against 100.
        #
        # Guarded on CHANGE: consistency is 100 in all 44 real packets of
        # that capture, and an unguarded redraw per packet is precisely
        # the Viking MIP lag of 2026-08-04 (13 tabs, 41% of wall).
        cons = upd.get("consistency")
        if isinstance(cons, (int, float)) and not isinstance(cons, bool):
            dirty = False
            if self.vitals.get("gp2") != cons:
                self.vitals["gp2"] = cons
                dirty = True
            if self.vitals_max.get("gp2") != 100:
                self.vitals_max["gp2"] = 100
                self._maxes_dirty = dirty = True
            if dirty:
                self.update_vitals()
        self.update_info()
        self._refresh_elem_win()

    def gmcp_guild_info(self, data):
        """Elemental guild energy. Only link_energy is rendered - it is a
        second death condition (see elemental.info_lines); the rest is
        currency bookkeeping. Vikings send Guild.Info too, as
        {guild, age}, hence the guild gate."""
        if isinstance(data, dict) and self.guild.lower() == "vikings":
            camp = data.get("campaign")
            if isinstance(camp, dict):
                # War campaign: march_eta = secs to the host's next tile,
                # counted down client-side like the voyage arrival.
                self._viking_campaign.update(camp)
                eta = camp.get("march_eta")
                if isinstance(eta, (int, float)):
                    self._campaign_due = (time.time() + eta if eta > 0
                                          else None)
                self.update_info()
            self._viking_gmcp("Guild.Info", data)
            return
        # Angel `gxp` = % to the next station (gs's GXP:, unrounded). It
        # moves every packet, so redraw only when the shown 2dp changes.
        # `soul` = Soul Charge, sent alone or alongside gxp (2026-10-10).
        if isinstance(data, dict) and self.guild.lower() == "angels":
            gxp = data.get("gxp")
            if isinstance(gxp, (int, float)) and \
                    round(gxp, 2) != self.angel_gxp:
                self.angel_gxp = round(gxp, 2)
                self.update_info()
            soul = data.get("soul")
            if isinstance(soul, (int, float)):
                self.angel_soul = soul
            # `essence` = current Essence (gp1), `body_hp` = current
            # Possession Health (gp2), in and out of combat (seen
            # 2026-12-14). Both maxima stay the prompt's.
            dirty = False
            for key, f in (("essence", "gp1"), ("body_hp", "gp2")):
                v = data.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool) \
                        and self.vitals.get(f) != v:
                    self.vitals[f] = v
                    dirty = True
            if dirty:
                self.update_vitals()
            self._angel_status()
            return
        if isinstance(data, dict) and self.guild.lower() == "monks":
            self._monk_gmcp(data)
            return
        if isinstance(data, dict) and self.guild.lower() == "juggernauts":
            self._jugger_update(juggernaut.parse_gmcp(data))
            return
        if isinstance(data, dict) and self.guild.lower() == "warders":
            self._warder_gmcp(data)
            return
        if isinstance(data, dict) and self.guild.lower() == "changelings":
            self._changeling_update(changeling.parse_gmcp(data))
            return
        if not isinstance(data, dict) or self.guild.lower() != "elementals":
            return
        upd = {k: v for k, v in data.items()
               if k not in elemental.EXTRA_SKIP}
        if not upd:
            return
        self.elem_info.update(upd)
        # Energy = the gp1 bar, the second pool orphaned when MIP went (FFF
        # E). A DELTA feed - the last packet of logs/gmcp_20260922_204710.log
        # is {reset, guild, energy} only - so guard the key rather than
        # assume a full packet. _raise_seen_max bootstraps the scale for the
        # window before the first prompt states the real maximum; gp1 is
        # deliberately NOT registered in _gmcp_max_keys, or that bootstrap
        # could never happen.
        nrg = upd.get("energy")
        if isinstance(nrg, (int, float)) and not isinstance(nrg, bool):
            self._raise_seen_max({"gp1": nrg})
            if self.vitals.get("gp1") != nrg:
                self.vitals["gp1"] = nrg
                self.update_vitals()
        self.update_info()
        self._refresh_elem_win()

    # --- Necromancer guild feed over GMCP ------------------------------
    # Undeclared, like the Viking packages: Core.Supported lists only
    # Guild.Extra/Info/State for a necro, yet Guild.Powers, Guild.Combat,
    # Guild.Undead and Guild.Kills all stream (capture 2026-09-03). Nothing
    # here is superseded - necros have NO guild MIP tag, so this is additive
    # by construction. What it retires is the TYPED round-trips: `powers`,
    # the `gs` reagent counts and the `inv` corpse count.
    def _necro_gmcp_state(self, data):
        """Guild.State for necromancers: the repower cycle, NP and reagents.

        A delta feed - most packets carry one or two fields - so every read
        is conditional and nothing is cleared by absence."""
        pct = data.get("repower_pct")
        if isinstance(pct, int):
            self.vars["reset"] = pct
            # No _necro_autostatus() here: repower_pct cannot change worth,
            # protection or veil, so the auto-commands have nothing to act
            # on. Those fields' own packets (below) trigger them.
            self.necro_status = necro.format_status_bar(self.vars)
            self.show_status()
            self.update_info()
        # The 2026-11 feed (logs/gmcp_login_20261126_015425.log) carries the
        # Status fields MIP's hpbar used to - their only source on 3s now
        # that MIP is gone and the text prompt may not be on.
        status = False
        if isinstance(data.get("worth"), int):
            self.vars["worth"] = data["worth"]
            status = True
        for k in ("protection", "veil"):
            if isinstance(data.get(k), int):
                self.vars[k] = bool(data[k])
                status = True
        if isinstance(data.get("teleports"), int):
            self.vars["tport"] = (f"{data['teleports']}/"
                                  f"{data.get('teleports_max', '?')}")
            status = True
        if isinstance(data.get("glamors"), int):
            self.vars["glamor_left"] = data["glamors"]
            if isinstance(data.get("glamors_max"), int):
                self.vars["glamor_max"] = data["glamors_max"]
            status = True
        if status:
            self._necro_autostatus()
            self.necro_status = necro.format_status_bar(self.vars)
            self.show_status()
            self.update_info()
        npmax = data.get("np_max")
        if isinstance(npmax, int):
            self._gmcp_max_keys.add("gp1")      # stated: no high-water guess
            if self.vitals_max.get("gp1") != npmax:
                self.vitals_max["gp1"] = npmax
                self._maxes_dirty = True
        np = data.get("np")
        if isinstance(np, int):
            self.vitals["gp1"] = np
            if (np > self.vitals_max.get("gp1", 0)
                    and "gp1" not in self._gmcp_max_keys):
                self.vitals_max["gp1"] = np
                self._maxes_dirty = True
        if isinstance(np, int) or isinstance(npmax, int):
            self.update_vitals()
        reagents = necro.gmcp_reagents(data.get("reagents"))
        if reagents:
            changed = False
            for name, val in reagents.items():
                if self.necro_counts.get(name) != val:
                    self.necro_counts[name] = val
                    if name in self.tracked:
                        changed = True
            # Deliberately NOT fed into the `Reagents` restock. That
            # command clears _reagents_have, sends `gs` and buys
            # target-have on a timer; a second writer whose trigger is
            # unknown (ONE reagents packet in a 30-tick capture) could
            # overwrite the fresh gs counts with staler ones and spend
            # money on the difference. `gs` stays its only source.
            if changed:
                self.update_info()

    def gmcp_guild_powers(self, data):
        """Memorized powers, live - the whole point of this port.

        PAGINATED (4 pages in the capture), same shape as the Viking sweeps:
        page 1 carries the scalars and no rows, pages 2..n carry the rows.
        Buffered and published only when the last page lands, because
        _necro_powers_apply reads absence as "depleted to 0" - so a
        half-arrived sweep would zero every power not yet sent.

        Sweeps arrive unprompted every 4 repower_pct ticks (5 sweeps in the
        capture, `powers` typed only twice), and they track casts: `dream`
        ran 890 -> 888 -> 886 -> 883 -> 881 across them. That is what
        replaced the per-cast POWER_FIRE estimator, which only ever covered
        drain and dream and is now deleted."""
        if not isinstance(data, dict) or self.guild.lower() != "necromancers":
            return
        page, pages = data.get("page"), data.get("pages")
        if not isinstance(page, int) or not isinstance(pages, int):
            return
        if page == 1:
            self._necro_gmcp_sweep = {}
        if self._necro_gmcp_sweep is None:
            return          # joined mid-sweep: wait for the next page 1
        self._necro_gmcp_sweep.update(necro.gmcp_powers(data.get("memorized")))
        if page >= pages:
            cap = self._necro_gmcp_sweep
            self._necro_gmcp_sweep = None
            self._necro_powers_apply(cap)

    def gmcp_guild_undead(self, data):
        """Corpses carried. The same number as the `inv` footer's trailing
        `Nc` and the prompt's `NP[..|Nc]` (capture: Guild.Undead corpses 1
        against `Encumberance [368/2000|18%|  1c]`), but pushed on change
        instead of waiting for the player to type `inv`."""
        if not isinstance(data, dict) or self.guild.lower() != "necromancers":
            return
        # The raised follower. 3s lists it in Room.Contents as a plain
        # monster ("Zcorl the Grimare") and Fence killed one, so its name is
        # kept for _bot_name_hostile. Wire (logs/gmcp_20261126_024458.log):
        # "A grimare" when raised, "Zcorl (grimare)" once named. Gone on
        # follower_state "none", or a full snapshot that names no follower.
        name = data.get("follower_name")
        if isinstance(name, str) and name.strip():
            shown = re.sub(r"\s*\(.*\)\s*$", "", name).strip()
            self._necro_follower = shown.lower()
            self.vars["follower"] = shown
            self.update_info()
        elif data.get("follower_state") == "none" or data.get("full"):
            self._necro_follower = ""
            self.vars.pop("follower", None)
            self.vars.pop("follower_corpses", None)
            self.update_info()
        fc = data.get("follower_corpses")
        if isinstance(fc, int) and self.vars.get("follower_corpses") != fc:
            self.vars["follower_corpses"] = fc
            self.update_info()
        n = data.get("corpses")
        if isinstance(n, int) and self.necro_counts.get("corpses") != n:
            self.necro_counts["corpses"] = n
            self.vars["corpses"] = n
            self.update_info()

    def gmcp_guild_fleet(self, data):
        self._viking_gmcp("Guild.Fleet", data)

    def gmcp_guild_trade(self, data):
        before = self.viking_state.get("CIDLE")
        self._viking_gmcp("Guild.Trade", data)
        if isinstance(data, dict) and self.guild.lower() == "vikings":
            if self.viking_state.get("CIDLE") != before:
                self.update_info()

    def gmcp_guild_voyage(self, data):
        self._viking_gmcp("Guild.Voyage", data)

    def gmcp_guild_city(self, data):
        self._viking_gmcp("Guild.City", data)
        if isinstance(data, dict) and self.guild.lower() == "vikings":
            if "cdtime" in data:
                self._cart_cd_sync(data, time.time())
                self.update_info()

    def _cart_cd_sync(self, data, now):
        """Guild.City `cdtime` = seconds left on the trade cart cooldown.
        Re-sent every push (~22s), so each one re-syncs the end time; a 0
        ends the countdown if the client clock has not already."""
        cd = data.get("cdtime")
        if not isinstance(cd, (int, float)):
            return
        if cd > 0:
            self._cart_cd_until = now + cd
        elif self._cart_cd_until is not None:
            self._cart_cd_end()

    def _cart_cd_end(self):
        self._cart_cd_until = None
        if self._cart_idle_count():
            bar = "/" * 60
            self.write_local("", "#ffcc44")
            self.write_local(bar, "#ffcc44")
            self.write_local("CART READY: trade cart cooldown over", "#ffcc44")
            self.write_local(bar, "#ffcc44")
            self.write_local("", "#ffcc44")
            play_sound(self.setting("tell_sound", "beep"))
        self.update_info()

    def _cart_tick(self, now):
        if self._cart_cd_until is not None and now >= self._cart_cd_until:
            self._cart_cd_end()

    def _cart_idle_count(self):
        """Idle carts, read from the same CIDLE the Trade tab draws; None
        until the Trade feed has sent it."""
        if "CIDLE" not in self.viking_state:
            return None
        return len(viking.split_entries(self.viking_state["CIDLE"]))

    def _cart_status_text(self, now):
        if self._cart_cd_until is not None:
            return self._fmt_dur(self._cart_cd_until - now)
        idle = self._cart_idle_count()
        if idle is None:
            return "?"
        return "Ready" if idle else "All busy"

    def gmcp_guild_settlement(self, data):
        self._viking_gmcp("Guild.Settlement", data)

    def gmcp_guild_livestock(self, data):
        self._viking_gmcp("Guild.Livestock", data)

    def gmcp_guild_roster(self, data):
        self._viking_gmcp("Guild.Roster", data)

    def gmcp_guild_tradegoods(self, data):
        self._viking_gmcp("Guild.TradeGoods", data)

    def gmcp_guild_warehouse(self, data):
        self._viking_gmcp("Guild.Warehouse", data)

    def gmcp_guild_citybuildings(self, data):
        self._viking_gmcp("Guild.CityBuildings", data)

    def gmcp_guild_map(self, data):
        """Guild.Map: the Viking biome map, its wall grids and the
        player's position on it.

        Three SEPARATE 8-page sweeps arrive under this one package - one
        each for `terrain` (VMR), `east` (MEE) and `south` (MES) - and
        they do not agree on which pages carry rows: terrain runs pages
        1-7, east and south run 2-8, and south's last page is short
        because MES has one row fewer than MEE by design. So the row
        INDEX comes from arrival order within the sweep, never from the
        page number.

        `w`, `h` and `pos` arrive on whichever page happens to carry them
        - never the same one - so VMAPH ('cols|rows|x|y') is rebuilt from
        the value already in viking_state each time a piece of it shows
        up. `pos` alone arrives on its own packet as the player walks."""
        if not isinstance(data, dict) or self.guild.lower() != "vikings":
            return
        self._viking_gmcp("Guild.Map", data)
        dims = self._viking_map_dims
        if not dims:
            # A reconnect clears the buffer but viking_state keeps the
            # last VMAPH, so the grid size is recovered from it and a lone
            # `pos` packet can still move the marker before the next full
            # sweep arrives.
            cols, rows, px, py = viking.parse_vmaph(
                self.viking_state.get("VMAPH", ""))
            if cols and rows:
                dims.update(w=cols, h=rows, x=px, y=py)
        for f in ("w", "h"):
            if isinstance(data.get(f), int):
                dims[f] = data[f]
        pos = data.get("pos")
        if isinstance(pos, dict):
            dims["x"], dims["y"] = pos.get("x"), pos.get("y")
        if all(dims.get(f) is not None for f in ("w", "h", "x", "y")):
            self._viking_gmcp_apply({"VMAPH": "%s|%s|%s|%s" % (
                dims["w"], dims["h"], dims["x"], dims["y"])})
            # Inside a settlement `pos` is (-1,-1): a sentinel meaning "not
            # on the map", not a cell, so it must not overwrite where we
            # know we are (see viking_walk_to).
            if all(isinstance(dims[f], int) for f in ("x", "y", "w", "h"))                     and 0 <= dims["x"] < dims["w"]                     and 0 <= dims["y"] < dims["h"]:
                self._viking_last_cell = (dims["x"], dims["y"])
            # mip_viking fires this from its own VMAPH branch; the GMCP
            # path had no equivalent, so every _viking_after_position wait
            # (VN's leg gating, and Go's fallback) ran to its timeout.
            self._viking_pos_fire()

    def _viking_gmcp(self, pkg, data):
        """One Viking GMCP package -> synthesized BBE keys.

        The list feeds are PAGINATED - `page` of `pages`, two or three
        records each - so a sweep is buffered and published whole. Half-drawn
        sweeps would make the Raids tab flicker between two ships and six
        on every pass, and a sweep that never finishes must not half-replace
        a key that MIP is no longer feeding."""
        if not isinstance(data, dict) or self.guild.lower() != "vikings":
            return
        if pkg == "Guild.State" and isinstance(data.get("gline1"), str):
            # The Fury gauge and the Chain counter never had a BBE key of
            # their own - they came off the FFF hpbar1 I-field, which went
            # with MIP. gline1 is that same string, so fury_chain still
            # does the trimming. Gated on the rendered text because
            # update_info redraws the whole pane and gline1 rides every
            # combat packet (17 of 56 in logs/gmcp_20260922_075812.log).
            line = viking.fury_chain(data["gline1"])
            if line != self.last_deltas:
                self.last_deltas = line
                self.update_info()
        enc = data.get("encounter") if pkg == "Guild.State" else None
        if isinstance(enc, dict):
            # The round count. FFF's round field died with MIP, and the
            # `You hit X N times` line is a paid per-character perk Normal
            # lacks, so nothing counted and every recent kill read 0
            # (logs/normal-20260925.log). encounter is the guild's own
            # fight counter; active:0 is its fight-over.
            if enc.get("active") and isinstance(enc.get("rounds"), int):
                self._rounds_watch(enc["rounds"], "Guild.State encounter",
                                   data)
                self.rounds = enc["rounds"]
            elif not enc.get("active"):
                self._stash_rounds()
        if pkg == "Guild.Voyage" and ("voyage" in data
                                      or "voyage_meta" in data):
            # Since 2026-10-09 the record is split: `voyage` carries the
            # numbers, `voyage_meta` the names (ship, contract,
            # paused_type) in a different packet. VOYAGE is one record,
            # so it is rebuilt from the last of both.
            for k in ("voyage", "voyage_meta"):
                if isinstance(data.get(k), dict):
                    self._viking_voyage.update(data[k])
            data = dict(data, voyage=dict(self._viking_voyage))
            # next_move_in now rides only a queue or a sweep, not every
            # ~4s, so the arrival countdown runs off a deadline.
            nxt = (data.get("voyage") or {}).get("next_move_in")
            if isinstance(nxt, (int, float)):
                self._voyage_due = time.time() + nxt if nxt > 0 else None
        # The rotating roster and landmark list name their window on the
        # sweep's first page and send the rows on later ones.
        for k in ("hird_from", "landmark_chunk"):
            if k in data:
                self._viking_gmcp_window[k] = data[k]
            elif k in self._viking_gmcp_window:
                data = dict(data, **{k: self._viking_gmcp_window[k]})
        upd = viking.gmcp_bbe_values(pkg, data)
        rows = viking.gmcp_bbe_rows(pkg, data)
        page, pages = data.get("page"), data.get("pages")
        if isinstance(page, int) and isinstance(pages, int) and pages > 1:
            buf = self._viking_gmcp_sweep.get(pkg, {}) if page > 1 else {}
            for key, rs in rows.items():
                buf.setdefault(key, []).extend(rs)
            if page < pages:
                self._viking_gmcp_sweep[pkg] = buf
                self._viking_gmcp_apply(upd)   # scalars need no sweep
                return
            self._viking_gmcp_sweep.pop(pkg, None)
            rows = buf
        for key, rs in rows.items():
            store = self._viking_gmcp_rows.setdefault(key, {})
            if not rs:                  # an explicit empty list, e.g. cidle []
                store.clear()
            # Replace only the groups this sweep carried. SHIPS and ROUTES
            # arrive whole (group ""), so the sweep replaces the key; the
            # livestock market arrives ONE LINEAGE at a time, so replacing
            # everything would leave LMARKET holding a single lineage.
            for group in {g for g, _i, _r in rs}:
                store[group] = {}
            for group, ident, rec in rs:
                store[group][ident] = rec
            fmt = viking.INDEXED_ROW_KEYS.get(key)
            if fmt:
                # These feeds are one state KEY PER ROW (VMR00.., MEE00..,
                # CPT00.., VCR00..), not one joined value. Row number is
                # position in the sorted buffer, because the page a sweep
                # starts on differs between the Guild.Map fields.
                for i, ident in enumerate(sorted(
                        k for grp in store.values() for k in grp)):
                    for grp in store.values():
                        if ident in grp:
                            upd[fmt % i] = grp[ident]
                            break
            else:
                upd[key] = viking.join_rows(key, store)
        self._viking_gmcp_apply(upd)

    def _viking_gmcp_apply(self, upd):
        """Merge synthesized keys into viking_state exactly as mip_viking
        would, and retire the MIP key on the first packet that carries it -
        the same "retire on real data, never on a declaration" rule the
        rest of the port uses."""
        if not upd:
            return
        new = set(upd) - self._viking_gmcp_keys
        if new:
            self._viking_gmcp_keys |= new
            self.write_local("[GMCP now owns viking " + ", ".join(sorted(new))
                             + "]", "#557755")
        # Track lines read the GXP pools + daler; redraw only on a real
        # change (the gxp page resends unchanged values).
        track_keys = ("VIS", "KAP", "SOE", "AUD", "DALER")
        track_dirty = bool(self.tracked) and any(
            k in upd and upd[k] != self.viking_state.get(k)
            for k in track_keys)
        self.viking_state.update(upd)
        if track_dirty:
            self.update_info()
        vit = viking.vitals_from_state(upd)
        if vit:
            self.vitals.update(vit)
            self.update_vitals()
        if "STFX" in upd or "DALER" in upd:
            self.viking_spells = viking.active_spells(self.viking_state)
            self.show_status()
        self._refresh_voyage_line(upd)
        self._refresh_settler_line(upd)
        if "SHIPS" in upd:
            self._ships_at = time.time()
            self._refresh_raid_line(time.time())
        if self.viking_win is not None and self.viking_win.winfo_exists():
            self.viking_win.update_state(self.viking_state, upd)

    def _refresh_voyage_line(self, upd):
        """Redraw the info pane when the voyage summary actually changes.

        Gated on `upd` (the delta) and then on the rendered text, because
        update_info rebuilds the whole pane: the VOYAGE record arrives
        every ~4s and most of its fields don't reach this line."""
        if not any(k in upd for k in viking.VOYAGE_LINE_KEYS):
            return
        line = self._voyage_text(time.time())
        # getattr default, not self._voyage_line: a #hotswap into code
        # that adds an __init__ attribute must not raise here.
        if line != getattr(self, "_voyage_line", None):
            self._voyage_line = line
            self.update_info()

    def _raid_text(self, now):
        at = getattr(self, "_ships_at", None)
        return viking.raid_line(self.viking_state,
                                elapsed=now - at if at else 0)

    def _refresh_raid_line(self, now):
        """Redraw the info pane when the raid line's text changes: on a
        SHIPS sweep, and from the tick as its countdowns run down."""
        line = self._raid_text(now)
        if line != getattr(self, "_raid_line", None):
            self._raid_line = line
            self.update_info()

    def _refresh_settler_line(self, upd):
        """Redraw the info pane when the edict/settler-action line's text
        changes - same gating as the voyage line."""
        if not any(k in upd for k in viking.SETTLER_LINE_KEYS):
            return
        line = viking.settler_line(self.viking_state)
        if line != getattr(self, "_settler_line", None):
            self._settler_line = line
            self.update_info()

    def _voyage_text(self, now):
        due = getattr(self, "_voyage_due", None)
        left = max(0, int(due - now)) if due else None
        return viking.voyage_line(self.viking_state, next_in=left)

    def _stash_rounds(self, enemy=None):
        """A fight is over: zero the counter, keeping the count for the pane.

        The mud sends its fight-over packet BEFORE the killing-blow text -
        106 of 106 fight ends in logs/din-20260909.log, 2 to 8 lines ahead of
        it - so every handler here runs before track_combat_line records the
        kill. Zeroing in place made the recent-kills pane read
        "The Aurothon Guardian (0)" for a ~400-round fight, while the topbar's
        live readout (which reads self.rounds during the fight) stayed right
        (reported live 2026-09-11).

        Never stash a zero. Two transports end a fight - Char.Combat's empty
        snapshot and FFF's `K~~` - and which one lands first is not something
        the kill line can know, so whichever clears first keeps the real
        number and the other's zero-over-zero cannot clobber it.
        """
        if self.rounds:
            self._rounds_at_end = self.rounds
            enemy = self.vitals.get("enemy") if enemy is None else enemy
            self._carry_rounds(enemy, self.rounds)
            self._stash_enemy = str(enemy or "").strip().lower()
            self._stash_at = time.time()
        self.rounds = 0

    # A fight this long is remembered when you walk away from it.
    CARRY_MIN_ROUNDS = 10

    def _carry_rounds(self, enemy, n):
        """A fight with `enemy` stopped after n rounds. Leaving the room
        ends it as far as the mud is concerned, and the next visit starts
        again from round 1, so a fight of CARRY_MIN_ROUNDS or more (or one
        already remembered) is added to _round_carry[name] for
        shown_rounds and the kill record. By name only: Char.Combat carries
        no mob id, so same-named mobs share it.

        This runs for a KILL too (the fight-over packet lands 2-8 lines
        before the kill text); the kill line pops it again. Skipped for the
        mob that just died, should its kill text have come first."""
        # 3s: Char.Combat resumes the count itself on the way back in, so
        # carrying it as well would double it (2026-12-14). 3k still needs it.
        if getattr(self, "_gmcp_rounds", False) is True:
            return
        key = str(enemy or "").strip().lower()
        if len(key) < 2 or not n:
            return
        if key not in self._round_carry and n < self.CARRY_MIN_ROUNDS:
            return
        if key == self._last_kill_name and \
                time.time() - self._last_kill_at <= self.POSTMORTEM_S:
            return
        self._round_carry[key] = self._round_carry.get(key, 0) + n

    def shown_rounds(self):
        """The topbar's count: this fight plus any remembered earlier ones
        on the same mob. self.rounds alone is what psummon reads."""
        key = str(self.vitals.get("enemy") or "").strip().lower()
        return self._round_carry.get(key, 0) + self.rounds

    def gmcp_char_combat(self, data):
        """Char.Combat ends every fight with one empty snapshot (attacker "",
        target "", rounds 0). That is an explicit end-of-combat marker MIP
        never had, and it is the fix for a long-standing psummon leak.

        self.rounds is zeroed in exactly ONE place otherwise: a kill-text
        match. Every other way a fight can end - you flee, you outrun it, it
        wanders off, someone else kills it - leaves the counter stale at
        whatever it reached. The next incidental fight then begins at
        "round 12 against a 100% enemy", and katmud_scripts rule 1
        (rounds >= 5 and a fresh enemy) fires a psummon on its FIRST round.
        That is the sprint-home-past-an-aggro-mob case: a wasted usage and a
        portal abandoned in a corridor.

        Deliberately does NOT touch in_combat. Char.Combat reports who is
        attacking YOU, so a passive mob you are killing may never appear in
        it at all - clearing in_combat here could end a fight that is still
        going. Zeroing rounds is safe in the other direction: the worst case
        is that a psummon is delayed by a few rounds, never wrongly fired.

        SINCE 2026-09-20 it also FEEDS THE ENEMY BAR. That bar reads
        vitals["enemy"] + vitals["enemycond"], whose only source was FFF's
        K and L fields (protocol.py COMPOSITE_TEXT/NUMERIC) - and FFF died
        with MIP, so the bar sat empty for every fight. gmcp.txt states
        attacker_hp is a health PERCENTAGE, which is exactly what
        update_vitals wants (bar.set(enemycond, 100)).

        `rounds` is taken ONLY as a last resort (since 2026-09-25): no FFF,
        no `numbers`-perk damage line, not a viking. Assigning rounds
        wholesale from the mud is why efdd1b0, e556a16 and 8a918b3 each
        failed to stop the same psummon misfire - but psummon now counts
        observed CHANGES (katmud_scripts _ticks), so the value itself no
        longer drives it.

        KNOWN NARROWING: this reports who is attacking YOU, so a passive mob
        you kill that never fights back produces no packet and no bar.
        Room.Contents carries monster health but only when your skills would
        show it in the look text, so it is not a fallback.

        KNOWN THRASH, deliberately accepted: two mobs on you alternate in
        `attacker`, so the enemy-change reset below re-zeroes the count each
        time it flips and rule 1 (rounds >= 5) may never fire in a multi-mob
        fight. FFF's single K field had the same shape, so this is not a
        regression - and it errs the way this handler already prefers: a
        psummon delayed, never one wrongly fired."""
        if not isinstance(data, dict):
            return
        if not str(data.get("attacker") or ""):
            # Same snapshot re-arms the elementals' once-per-fight evoke.
            self.call_hook("evoke_age_rearm")
            self._stash_rounds()
            self._party_fight = False
            self._combat_start_fired = False
            self._combat_if_fired = set()
            # Now that this handler POPULATES the bar it is the only thing
            # that empties it again - without this the bar sticks on a dead
            # mob until the next fight overwrites it.
            self.vitals["enemy"] = ""
            self.vitals.pop("enemycond", None)
            self.update_vitals()
            self.update_info()
            return
        if str(data.get("target") or "") != "you":
            # Party fight: target is whoever the mob is hitting (the tank,
            # full title), attacker/attacker_hp is still the mob you are
            # fighting (logs/gmcp_20261007_003114.log). Feed the bar only -
            # whether these frames ever arrive for a fight you are NOT in is
            # unobserved, so they do not arm in_combat or touch rounds.
            # They DO start the kill recorder's fight clock and let the
            # gentech hpbar count rounds: with the
            # mob on a companion, nothing else says a fight is on.
            self._party_fight = True
            self.vitals["enemy"] = str(data["attacker"])
            hp = data.get("attacker_hp")
            if isinstance(hp, (int, float)):
                self.vitals["enemycond"] = hp
            self.update_vitals()
            self.update_info()
            return
        attacker = str(data["attacker"])
        if attacker != str(self.vitals.get("enemy") or ""):
            # A different enemy is a different fight, so the old fight's
            # round count must not carry into it. This is a REGRESSION
            # GUARD, not bookkeeping: back-to-back aggro sends no clear
            # packet at all, and katmud_scripts rule 1 (rounds >= 5 and a
            # fresh enemy) then fires a psummon on round ONE. The FFF
            # handler guarded exactly this; the guard has to live on
            # whichever transport supplies `enemy`.
            self._carry_rounds(self.vitals.get("enemy"), self.rounds)
            self.rounds = self._rounds_at_end = 0
        # The round count of last resort. Without FFF
        # (3s) and without the paid `numbers` perk's damage line, nothing
        # else counts rounds, and every kill read 0. This is the
        # ATTACKER's fight duration, not yours - accepted because there is
        # no better source. Vikings have one (Guild.State.encounter, see
        # _viking_gmcp), so they keep it; so does gentech (the hpbar prints
        # once a round, gentech_scan_line). psummon is safe either way: it
        # counts CHANGES of self.rounds, never its value.
        # SINCE 2026-12-14 this is THE count on 3s, over the `numbers` perk
        # line and the gentech hpbar: the mud now keeps
        # your place on a mob when you leave and come back, so it is the
        # better count - and _carry_rounds stands down for it.
        r = data.get("rounds")
        if isinstance(r, int) and not isinstance(r, bool):
            self._gmcp_rounds = True
            if not self._fff_combat and self.guild.lower() != "vikings":
                self.rounds = r
        self.vitals["enemy"] = attacker
        hp = data.get("attacker_hp")
        if isinstance(hp, (int, float)):
            self.vitals["enemycond"] = hp
        # ARM the fight. Set only, never cleared here (see the empty branch
        # above) - and that asymmetry is the whole point, not a loophole:
        # a passive mob you are killing may never appear in Char.Combat at
        # all, so CLEARING on its say-so could end a live fight, while
        # SETTING is unconditionally safe - if something is attacking you,
        # you are in a fight.
        #
        # Worth it because in_combat otherwise waits for YOUR first damage
        # line - and DAMAGE_RE matches the mud's AGGREGATED once-per-round
        # "You hit X N times for M damage.", so it cannot flip until a full
        # round has resolved, whoever is tanking. The Run
        # bot re-pokes `kill <target>` every settle (1.5s) until in_combat
        # flips, inside a 4s engage grace - so the mud answered
        # "GEE, what are we fighting then?" twice for every mob
        # (live 2026-09-20). Char.Combat lands before that first damage
        # line, which removes the second re-poke; the first is deliberate,
        # in case the kill whiffed on a keyword.
        #
        # AFTER the enemy-change reset above, never before: a new fight
        # zeroes the round count and only then arms combat.
        self.in_combat = True
        # ...and it is a heartbeat for _combat_stale_check, for the same
        # reason. Not every character gets the aggregated damage line: the
        # Viking in logs/normal-20260923.log fought a whole Sea of Chaos
        # fight with ZERO of them against 92 Char.Combat packets, so the
        # stale check released a live fight 53 times, once a round.
        self._last_damage_t = time.time()
        # The per-round beat for on_vitals (psummon, evoke age). Char.Vitals
        # is a CHANGE feed: logs/din-20261010.log has 112 Char.Combat
        # packets against 6 Char.Vitals, none inside a fight - Cerberus ran
        # to round 50 at a constant HP and the psummon rules were never
        # evaluated. This packet arrives every round something is attacking
        # you and stops when the fight does.
        self.call_hook("on_vitals", dict(self.vitals))
        # The only round beat on 3s (no FFF, no damage line without the
        # numbers perk) - so `Combat if` never fired there. Once-per-fight
        # is kept by _combat_if_fired, so the other beats calling it too
        # is harmless.
        self._try_combat_if()
        self.update_vitals()
        self.update_info()

    def gmcp_mud_status(self, data):
        """Replaces AAF (uptime) and AAC (reboot eta). MIP sent these
        pre-formatted; GMCP sends raw seconds, so format them here to keep
        the topbar reading the same. `lag` is deliberately ignored - the
        mudlag readout is unwanted."""
        if not isinstance(data, dict):
            return
        up = data.get("uptime")
        if isinstance(up, (int, float)):
            self.uptime = self._fmt_duration(up)
        left = data.get("reboot_left")
        if isinstance(left, (int, float)):
            self.reboot_eta = self._fmt_duration(left)

    def gmcp_comm_channel_text(self, data):
        """Replaces CAA (chat), BAB (tell) and BAG (social) at once.

        Strictly better than the three MIP handlers it retires: the payload
        is structured rather than ~-split, and direction is an explicit
        `outgoing` flag instead of BAB's empty-vs-nonempty FLAG convention -
        which BAG could not express at all, so mip_social had to guess
        direction from whether the text began with "you ". `prefix` is the
        mud's own rendering ("Din@3k tells you:", "Call <Gossip>:"), so the
        sentence no longer has to be reassembled here."""
        if not isinstance(data, dict):
            return
        chan = str(data.get("channel") or "?")
        text = str(data.get("text") or "")
        talker = str(data.get("talker") or "")
        prefix = str(data.get("prefix") or "")
        outgoing = bool(data.get("outgoing"))
        if self.is_ignored(talker):
            return
        if prefix:
            line = (prefix + " " + text).strip()
        elif talker:
            line = "[" + chan + "] " + talker + ": " + text
        else:
            line = "[" + chan + "] " + text
        if self.chat_is_gagged(line) or self.chat_is_gagged(text):
            return
        if chan == "tell":
            if not outgoing:
                play_sound(self.setting("tell_sound", "beep"))
                self._push_ntfy_tell(line)
            self._web_tells.append({"t": time.time(), "line": line,
                                    "incoming": not outgoing})
            colour = "#ffdd88"
        else:
            self._web_record(self._web_chats, line)
            colour = "#cc99ee"
        self.write_local(self._chat_ts() + line, colour, widget=self.chat)

    def handle_event(self, ev):
        if ev == "CONNECTED":
            self.connected_at = time.time()
            self.set_status(f"connected to {self.host}:{self.port} "
                            f"as {self.display_name}")
            self.write_local(f"*** Connected to {self.host}:"
                             f"{self.port} ***", "#66cc66")
            if self.character:
                self.send_line(self.character, manual=True)
            self.call_hook("on_connect")
        elif ev == "DISCONNECTED":
            self.stat1 = self.stat2 = ""
            self.viking_spells = ""
            self._round_carry = {}      # remembered fights end with the session
            self._gmcp_rounds = False
            self._vocab_save()
            self.set_status("disconnected")
            self.write_local("*** Disconnected ***", "#cc6666")
        elif ev == "GMCP_ON":
            self._gmcp_subscribe()
        elif ev == "ECHO_OFF":
            self.echo_on = False
            self.entry.configure(show="*")
            if not self.password_sent:
                pw, prompted = self.get_login_password()
                if pw:
                    self.password_sent = True
                    self._pending_store_pw = pw if prompted else None
                    self.conn.send(pw)
                    self.write_local("[password sent]", "#557755")
        elif ev == "ECHO_ON":
            self.echo_on = True
            self.entry.configure(show="")

    # ------------------------------------------------ MIP dispatch
    def handle_mip(self, tag, data):
        if self.mipraw:
            entry = f"{tag} {data}"
            self.mipraw_buf.append(entry)
            self.write_local("MIP> " + entry, "#55aacc")
        # When a full session log is open, tee MIP packets into it inline
        # with the text (they're stripped from the display stream, so they
        # would otherwise never reach the log). The "MIP " prefix keeps them
        # distinguishable - filter back out with a grep on '^MIP '.
        if self.log_file:
            try:
                self.log_file.write(f"MIP {tag} {data}\n")
            except (OSError, ValueError):
                pass
        if tag in self._gmcp_superseded:
            # GMCP owns this feed now. Still teed to #mipraw and the log
            # above so the two can be compared live, but handling it as well
            # would double-render every line.
            return
        decl = self.mip_registry.get(tag)
        if decl:
            handler = getattr(self, "mip_" +
                              decl.get("handler", ""), None)
            if handler:
                handler(data, decl)
            else:
                self.last_unknown_mip = (f"{tag} -> unknown handler "
                                         f"{decl.get('handler')!r}")
                self.update_info()
        # Known-but-uninteresting tags: no handler wanted, and no point
        # nagging about them in the info pane either. HAB is 3k's per-noun
        # room-description feed (one packet per noun on every look, fixed
        # "exa #N/search #N" menu template) - display furniture for a
        # hyperlinking client, nothing the display needs.
        elif tag not in ("AAA", "AAB", "AAD", "HAB"):
            self.last_unknown_mip = f"{tag} {data[:48]}"
            self.update_info()
        self.call_hook("on_mip", tag, data)

    # --- handler implementations (names referenced by mud.json) ---
    def _login_setup(self):
        """Per-login setup, fired by the first VITALS PACKET of a session.

        Lived inside mip_vitals_composite until 2026-09-20, which meant it
        was gated on an FFF packet - and FFF died with MIP on 3s
        (2026-09-15), so NONE of this had run since. `confirm_login` was
        reachable from nowhere else at all. What stopped:

          * a prompted password is never STORED ("store on success"), so
            you are re-prompted every login;
          * the priming `hp` never sends, and nothing backfills it (GMCP
            only sends a package when its value CHANGES, and the
            blur/portal charge counts n/m are text-only in the hpbar);
          * setup_commands never runs -> no room-marker asets, no
            DISPLAY_ROOMID. That is the mapper's and the bots' own input:
            `look_monster italics` is the structural way to tell a mob
            from a Blood Eagle ritual scene, and its absence is why that
            had to be worked around through Room.Contents instead;
          * login_commands (guild init) never runs.

        The FOURTH casualty of this shape - a CALL reachable only from
        FFF, like in_combat (a flag) and the on_vitals hook. None of the
        three are FIELDS, which is why a field-by-field audit of FFF
        missed all of them.

        Called from BOTH vitals handlers: FFF for 3k (still MIP-only,
        no GMCP at all) and Char.Vitals for 3s. Idempotent by the two
        flags, so whichever arrives first wins and the other is a no-op -
        which is also what makes it safe on a mud running both.

        Char.Vitals is the right GMCP trigger because it is the direct
        analogue of the FFF packet this replaces, and it cannot exist
        before there is a character in the world.
        """
        if not self._logged_in:
            self.confirm_login()
        if self.guild_login_sent:
            return
        self.guild_login_sent = True
        # Mud-wide setup first (asets, DISPLAY_ROOMID) so the room
        # markers + mapping work before anything guild-specific runs.
        if self.setup_commands:
            self.write_local(f"[{self.mud} setup: "
                             f"{len(self.setup_commands)} "
                             "command(s)]", "#557755")
            for c in self.setup_commands:
                self.send_line(c, manual=True)
        self._powers_request()      # eternal powers for the info pane
        if self.login_commands:
            self.write_local(f"[guild init: "
                             f"{len(self.login_commands)} "
                             "command(s)]", "#557755")
            for c in self.login_commands:
                self.send_line(c, manual=True)
        self._send_on_activate()

    def mip_vitals_composite(self, data, _decl):
        self._login_setup()
        upd = parse_composite(data)
        prev_enemy = str(self.vitals.get("enemy") or "")
        if self.guild.lower() == "changelings":
            # The FFF E field (parsed as gp1 by the global map) is really LIVE
            # Stamina - route it to gp2 so the Stamina bar tracks every round
            # AND its regen between fights. Protoplasm (gp1) has no FFF field;
            # it comes from the prompt (changeling.parse_prompt), so drop any
            # stray gp1 here. E is a 0-100% value, so its max is 100.
            if "gp1" in upd:
                upd["gp2"] = upd.pop("gp1")
                upd["gp2max"] = 100.0
            upd.pop("gp1max", None)
        self.vitals.update(upd)
        self._raise_seen_max(upd)
        if "enemy" in upd:
            self._fff_enemy = str(upd["enemy"] or "")
        elif ("enemycond" in upd and not self.vitals.get("enemy")
              and len(self._fff_enemy) > 1):
            # The kill line blanked vitals["enemy"], but the mud's K never
            # changed: a same-named next mob in the room attacks with no K
            # resent (FFF is delta), just `N~27~L~100`. An L only comes with
            # a live mob, so it restores the name; a bare N must not.
            self.vitals["enemy"] = upd["enemy"] = self._fff_enemy
        if self.guild.lower() == "necromancers" and "gp2" in upd:
            # 3k necros have no 2nd guild pool; the FFF G field (parsed as gp2)
            # carries the guild RESET % instead. 3k sends no hpbar1 I-field
            # (unlike 3s), so this is the always-on source for reset%.
            self.vars["reset"] = upd["gp2"]
            self.update_info()
        if "enemy" in upd and str(upd["enemy"] or "") != prev_enemy:
            # A different enemy (or none) is a different fight, so the old
            # fight's round count must not carry into it. Nothing else does
            # this: self.vitals is updated above, so the round branch below
            # already sees the NEW enemy and its guard can't tell a fight-end
            # N~0 from a stray one - the captured kill packet
            # `N~0~K~~` therefore left self.rounds stale, as did walking away
            # (K~~ alone, 3 of 109 fight-ends) and back-to-back aggro (no
            # clear packet at all). The next fight's first packet carries K
            # and L but no N, so on_vitals read the old count against a
            # 100% enemy and katmud_scripts rule 1 fired a psummon on round
            # one. gmcp_char_combat closed the same leak on the GMCP side
            # only; FFF is the transport that always runs.
            if len(str(upd["enemy"] or "")) > 1:
                # A new fight inherits neither the count nor the stash: a mob
                # killed before a single round ticks must read 0, not the
                # previous fight's total.
                self._carry_rounds(prev_enemy, self.rounds)
                self.rounds = self._rounds_at_end = 0
            else:
                self._stash_rounds(prev_enemy)
        if "round" in upd:
            self._fff_combat = True
            # Only let a round tick touch rounds/in_combat if we actually
            # have a tracked enemy - some classes emit a bare round/N update
            # outside of any fight (bladesinger post-kill revalrie, viking
            # vrest), which would otherwise (a) re-arm in_combat with no
            # "enemy" packet ever following to clear it again (the K field
            # is the sole authority for ending a fight - see _run_tick), and
            # (b) bleed that mechanic's own round count into self.rounds,
            # inflating the NEXT fight's displayed/recorded round count
            # since it's never reset to 0 except by a kill-text match.
            if len(self.vitals.get("enemy", "") or "") > 1:
                self._rounds_watch(upd["round"], "FFF round=%r" % (
                    upd.get("round"),), data)
                self.rounds = upd["round"]
                self.in_combat = True
                self._try_combat_if()
        if "enemy" in upd:
            self._fff_combat = True
            if len(upd["enemy"]) > 1:
                self.in_combat = True
                self.check_required_fields()
            else:
                self.in_combat = False
                self.vitals["enemy"] = ""
                self.vitals.pop("enemycond", None)
                self._combat_start_fired = False
                self._combat_if_fired = set()
        if self.guild.lower() == "bards" and "hpbar2" in upd:
            # J carries the song being performed plus its countdown, and it
            # ticks on J-ONLY packets too - so parse it out here rather than
            # inside the hpbar1 branch below, or the song timer would freeze
            # between I packets. The redraw is left to that branch (or to the
            # J-only elif) so a combined I~...~J packet repaints just once.
            self.bard_status = bard.parse_status(
                strip_mip_colors(upd["hpbar2"]).strip())
        if "hpbar1" in upd and upd["hpbar1"].strip():
            stripped = strip_mip_colors(upd["hpbar1"]).strip()
            guild = self.guild.lower()
            if guild == "necromancers":
                # The necro hpbar1 is the guild Status text, not a delta -
                # route it to the Status parser, not parse_deltas (which
                # would dump the whole string into last_deltas).
                self._necro_hpbar_mip(stripped)
            elif guild == "gentech":
                # Gentech's hpbar1 (I) and hpbar2 (J) are guild status text;
                # both stay in self.vitals and are rendered directly in the
                # info pane (_render_gentech_hpbar). Not deltas.
                pass
            elif guild == "bards":
                # Bard I-field is the active-effect list (buff -> rounds left),
                # not deltas. Rebuild wholesale, then top up anything low or
                # lapsed. See _bard_maintain.
                self.bard_effects = bard.parse_effects(stripped)
                self._bard_maintain()
            elif guild == "changelings":
                # Changeling I-field (Flux/Density/FF/form) -> the status bar
                # under the hpbars; the info pane still gets the bioplast count.
                self.changeling_status = stripped
                self.show_status()
            elif guild == "vikings":
                # Not deltas either: the I-field is the resource readout,
                # and H/S/V/R of it are already the graphic hpbars.
                self.last_deltas = viking.fury_chain(stripped)
                self.vitals.update(viking.parse_hpbar(upd["hpbar1"]))
            else:
                self.last_deltas = self.parse_deltas(stripped)
            self.update_info()
        elif self.guild.lower() in ("changelings", "bards") and \
                "hpbar2" in upd:
            # J-only packet (changeling bioplast count, or the bard song
            # countdown) - refresh the info pane so it tracks immediately.
            self.update_info()
        self.update_vitals()
        self.call_hook("on_vitals", dict(self.vitals))

    def mip_room(self, data, _decl):
        if self.map_backend == "sqlite":
            self.sql_on_bad(data)
            return
        raw_room = data.strip()
        m = re.match(r"^(.*?)\s*\(([^)]*)\)~(\d+)\s*$", raw_room)
        if m:
            self.room = m.group(1)
            self.room_vnum = int(m.group(3))
            self.exits = [e.strip() for e in m.group(2).split(",")
                          if e.strip()]
            self.map.update_room(room=self.room, exits=self.exits)
        else:
            self.room = raw_room
            self.room_vnum = None
            self.map.update_room(room=self.room)
        self.map_locate(vnum=self.room_vnum)
        self._last_move = None      # consumed
        self.update_info()

    def mip_exits(self, data, _decl):
        if self.map_backend == "sqlite":
            self.sql_on_ddd(data)
            return
        parts = [p for p in re.split(r"[~ ]+", data.strip()) if p]
        if parts and parts[-1].isdigit():
            self.room_vnum = int(parts[-1])
            parts = parts[:-1]
        if parts:
            self.exits = parts
            self.map.update_room(exits=parts)
        self.update_info()

    def mip_uptime(self, data, _decl):
        self.uptime = data.strip()

    def mip_reboot_eta(self, data, _decl):
        self.reboot_eta = data.strip()

    def mip_mudlag(self, data, _decl):
        self.mudlag = data.strip()

    def _chat_ts(self):
        """[HH:MM:SS] prefix for the chat/tell pane only."""
        return time.strftime("[%H:%M:%S] ")

    def mip_chat(self, data, _decl):
        parts = data.split("~")
        chan = parts[0] if parts else "?"
        text = parts[-1] if parts else data
        # CAA = chan~Chan~talker~text, e.g. "shout~Shout~Pest~Pest shouts: hi"
        if len(parts) > 3 and self.is_ignored(parts[2]):
            return
        line = f"[{chan}] {text}"
        if self.chat_is_gagged(line):
            return
        self._web_record(self._web_chats, line)
        self.write_local(self._chat_ts() + line, "#cc99ee", widget=self.chat)

    def mip_tell(self, data, _decl):
        """BAB payload = FLAG~NAME~TEXT. Confirmed via two real two-party
        captures (logs/mip_20260620_171046.log) against the plain-text lines
        bracketing each: empty FLAG is an INCOMING tell (NAME = who told
        you, e.g. "~Horyd~I wish..." alongside plain "Horyd tells you: I
        wish..."); a non-empty FLAG (e.g. "x") is the echo of your own
        OUTGOING tell (NAME = who you told, e.g. "x~Horyd~me too..."
        alongside plain "You tell Horyd: me too..."). A same-name self-tell
        capture earlier looked consistent with the OPPOSITE mapping too
        (its two packets had no name-based way to confirm which was which) -
        trust this asymmetric data over that one."""
        parts = data.split("~")
        flag = parts[0] if parts else ""
        name = parts[1] if len(parts) > 2 else "?"
        text = parts[-1] if parts else data
        if self.chat_is_gagged(text):
            return
        # NAME "you" is the echo half of an OUTGOING EMOTE - the mud emits
        # two packets for one, "x~Kedrimond~you scream, ..." plus
        # "~you~scream, ...". It is never a tell, and dropping it here
        # restores a 1:1 packet-to-plain-line alignment for the queue.
        if name.strip().lower() == "you":
            return
        # Everything else is EITHER a tell, an emote, or an afk reply, and
        # the packets are identical - "~Lena~no" (a tell) and
        # "~Lena~nogs at you." (an emote) differ only in content. Only the
        # plain line that follows can tell them apart, and packets arrive
        # in BURSTS ahead of those lines, so they queue rather than
        # occupying one slot: a second packet used to evict the first and
        # render it as a tell, complete with the notification sound.
        # Text is kept from the PACKET because the mud wraps plain lines.
        # getattr, not a bare read: #hotswap swaps the class without
        # re-running __init__, so a session started before this feature
        # existed has no queue yet - same reason _sz_restore uses one.
        if getattr(self, "_bab_queue", None) is None:
            self._bab_queue = []
        self._bab_queue.append((flag, name, text))
        while len(self._bab_queue) > self.BAB_QUEUE_MAX:
            # Plain lines have stopped arriving (all gagged?). Show the
            # oldest rather than drop it - losing a real tell is worse
            # than an emote reaching the monitor.
            f, nm, tx = self._bab_queue.pop(0)
            self._render_tell(nm, tx, incoming=not f)

    def _render_tell(self, name, text, incoming=True):
        # Filtered here, not in mip_tell: an ignored player's packet must
        # still be queued and consumed by its plain line, or _bab_resolve
        # pairs the next tell's line with the wrong packet.
        if self.is_ignored(name):
            return
        line =(f"{name} tells you: {text}" if incoming
                else f"You tell {name}: {text}")
        if incoming:
            play_sound(self.setting("tell_sound", "beep"))
            self._push_ntfy_tell(line)
        self._web_tells.append({"t": time.time(), "line": line,
                                "incoming": incoming})
        self.write_local(self._chat_ts() + line, "#ffdd88", widget=self.chat)

    def _bab_resolve(self, clean):
        """Classify the OLDEST queued BAB packet against this plain line.

        Only the tell forms are distinctive, so they are matched
        positively and everything else on this channel is dropped:

          "<name> tells you: ..."  -> incoming tell   (monitor + sound)
          "You tell <name>: ..."   -> your own echo   (monitor, no sound)
          "From afar, ..."         -> emote           dropped
          "<name> ..."             -> emote, or an afk reply
                                      ("Kedrimond is afk: ...")  dropped
          "you ..."                -> your own emote  dropped

        A dropped one still shows in the main pane as ordinary mud output,
        so nothing is lost and nothing is doubled.

        Anything matching none of those isn't ours - a wrapped
        continuation line, or unrelated output - so leave the queue be."""
        if not getattr(self, "_bab_queue", None):
            return
        flag, name, text = self._bab_queue[0]
        low = clean.strip().lower()
        nm = name.strip().lower()
        if low.startswith(f"{nm} tells you:"):
            self._bab_queue.pop(0)
            self._render_tell(name, text)
        elif low.startswith(f"you tell {nm}:"):
            self._bab_queue.pop(0)
            self._render_tell(name, text, incoming=False)
        elif (low.startswith("from afar,") or low.startswith("you ")
                or low.startswith(nm + " ")):
            self._bab_queue.pop(0)      # emote or afk reply: not a tell

    def _push_ntfy_tell(self, line):
        """Fire-and-forget push for an incoming tell only (spec:
        docs/superpowers/specs/2026-06-21-web-dashboard-design.md) - the
        phone-dashboard scenario this exists for is a wiz "bot check"
        landing while the user is away from the PC. Must never block the
        Tk main thread: urlopen is synchronous, so the actual request runs
        on a daemon thread, not here."""
        topic = self.setting("ntfy_topic", None)
        if not topic:
            return
        threading.Thread(target=self._post_ntfy, args=(topic, line),
                         daemon=True).start()

    @staticmethod
    def _post_ntfy(topic, text):
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{topic}",
                data=text.encode("utf-8"), method="POST")
            urllib.request.urlopen(req, timeout=3).close()
        except Exception:
            pass    # a network blip must never matter to the caller

    def mip_social(self, data, _decl):
        """BAG payload = FLAG~NAME~TEXT (social emotes, vendor/NPC
        transaction text, and unnamed narrated events all ride this tag).
        Unlike BAB's tell, FLAG does not track direction consistently here
        (confirmed against 5 real examples, logs/mip_20260620_202329.log +
        historical captures) - but a text-shape rule fits all of them: if
        TEXT already starts with "you " it's a self-contained sentence from
        your own perspective (just capitalize it), otherwise NAME is the
        missing subject and needs prepending:
          "~Normal~nods to you."        -> "Normal nods to you."
          "x~Orain~shoos you out..."    -> "Orain shoos you out..."
          "x~Orain~you greet Orain..."  -> "You greet Orain..."
          "~~Everything slowly fades.." -> "Everything slowly fades.."
        (last one has no NAME at all - shown as-is)."""
        parts = data.split("~")
        name = parts[1] if len(parts) > 2 else (parts[0] if parts else "")
        text = parts[-1] if parts else data
        if self.is_ignored(name) or self.chat_is_gagged(text):
            return
        if text[:4].lower() == "you ":
            line = "You" + text[3:]
        elif name:
            line = f"{name} {text}"
        else:
            line = text
        self._web_record(self._web_chats, line)
        self.write_local(self._chat_ts() + line, "#aabb88", widget=self.chat)

    def mip_caption(self, data, _decl):
        self.root.title(f"KatMUD \u2014 {data.strip()}")

    def mip_reboot_notice(self, _data, _decl):
        self.write_local("*** MUD reports REBOOT ***", "#ff6666")
        self.write_local("*** MUD reports REBOOT ***", "#ff6666",
                         widget=self.chat)

    MERC_INT_FIELDS = (
        "hp", "hpmax", "stamina", "staminamax", "ap", "apmax",
        "target_hp_pct", "stamina_regen", "ap_regen", "perm_level",
        "perm_xp", "perm_xp_next", "inst_level", "inst_xp", "inst_xp_next",
        "cost_per_round", "funds", "spent")
    MERC_FIELDS = (
        "hp", "hpmax", "stamina", "staminamax", "ap", "apmax", "name",
        "target_hp_pct", "stamina_regen", "ap_regen", "perm_level",
        "perm_xp", "perm_xp_next", "inst_level", "inst_xp", "inst_xp_next",
        "cost_per_round", "damage_type", "following", "funds", "spent",
        "target_name", "abilities")

    def mip_mercenary(self, data, _decl):
        """Mercenary system feed (mud-wide BBC tag, ~/supporting docs/
        mercenaries.txt): 24 tilde-delimited positional fields, resent every
        combat round. Not guild-specific - any character can hire a merc."""
        parts = data.split("~")
        raw = dict(zip(self.MERC_FIELDS, parts))
        merc = {}
        for key in self.MERC_INT_FIELDS:
            try:
                merc[key] = int(raw.get(key, ""))
            except ValueError:
                pass
        merc["name"] = raw.get("name", "").strip()
        merc["target_name"] = raw.get("target_name", "").strip()
        merc["damage_type"] = strip_mip_colors(
            raw.get("damage_type", "")).strip()
        merc["abilities"] = strip_mip_colors(
            raw.get("abilities", "")).strip()
        merc["following"] = raw.get("following") == "1"
        if not merc["name"]:
            return
        self.merc_state = merc
        self.update_info()

    # ---- Mercenary over GMCP (BBC died with MIP) ------------------------
    # Captured 2026-09-23 (logs/normal-20260923.log, merc Eris). Merc.Vitals
    # is a delta feed - stam/ap every packet, hp and target only when they
    # change; its maxima and Merc.Info (levels, dtype, follow, cost) arrive
    # in the LOGIN burst only, so the mud's own per-round text line keeps
    # them current after that (see _merc_scan_line).
    def _merc_merge(self, data, fields):
        if not isinstance(data, dict) or not data.get("merc"):
            return
        m = self.merc_state
        if m.get("name") != str(data["merc"]):
            m = self.merc_state = {"name": str(data["merc"])}
        for src, dst in fields:
            if src in data:
                m[dst] = data[src]
        self.update_info()

    def gmcp_merc_vitals(self, data):
        self._merc_merge(data, (
            ("hp", "hp"), ("stam", "stamina"), ("ap", "ap"),
            ("hp_max", "hpmax"), ("stam_max", "staminamax"),
            ("ap_max", "apmax"),
            ("target", "target_name"), ("target_hp", "target_hp_pct")))
        if isinstance(data, dict) and "abils" in data:
            self.merc_state["abilities"] = str(data["abils"]).strip()

    def gmcp_merc_info(self, data):
        # `cost` IS BBC's cost_per_round (9/rd
        # in game, 9 on the wire). GAME FACT: it rises with PL (persistent
        # level, survives reboots) and IL (instance level, 0 each reboot,
        # caps at 30), so it is a live value, not a constant.
        self._merc_merge(data, (
            ("dtype", "damage_type"), ("cost", "cost_per_round"),
            ("perm_level", "perm_level"), ("inst_level", "inst_level")))
        if isinstance(data, dict) and "follow" in data and self.merc_state:
            self.merc_state["following"] = bool(data["follow"])

    def gmcp_merc_stats(self, data):
        self._merc_merge(data, (
            ("fund", "funds"), ("spent_total", "spent"),
            ("perm_xp", "perm_xp"), ("inst_xp", "inst_xp")))

    # "[Eris] HP[16200/27250] Stamina[1650/3814] AP[1088/1898]
    #  PL:[96(23297/121651)] IL:[13(1012/2704)] Abilities [Bandage(8)]" -
    # printed every round, and wrapped by the mud mid-number ("23297/" then
    # "121651)]..."), so a head line is held until IL:[...)] is complete.
    MERC_LINE_HEAD_RE = re.compile(r"^\[([^\]]+)\] HP\[\d+/\d+\]")
    MERC_LINE_RE = re.compile(
        r"^\[(?P<name>[^\]]+)\] HP\[(?P<hp>\d+)/(?P<hpmax>\d+)\]\s*"
        r"Stamina\[(?P<stamina>\d+)/(?P<staminamax>\d+)\]\s*"
        r"AP\[(?P<ap>\d+)/(?P<apmax>\d+)\]\s*"
        r"PL:\[(?P<perm_level>\d+)\((?P<perm_xp>\d+)/(?P<perm_xp_next>\d+)\)\]\s*"
        r"IL:\[(?P<inst_level>\d+)\((?P<inst_xp>\d+)/(?P<inst_xp_next>\d+)\)\]"
        r"\s*(?P<abilities>.*)$")

    def _merc_scan_line(self, clean):
        held = getattr(self, "_merc_line_held", "")
        if held:
            clean = held + clean
            self._merc_line_held = ""
        elif not self.MERC_LINE_HEAD_RE.match(clean):
            return
        m = self.MERC_LINE_RE.match(clean)
        if not m:
            # still wrapped - hold one more line, never more than that
            if not held:
                self._merc_line_held = clean
            return
        name = m.group("name")
        if self.merc_state.get("name") != name:
            self.merc_state = {"name": name}
        for k, v in m.groupdict().items():
            if k == "name":
                continue
            if k == "abilities":
                self.merc_state[k] = v.strip()
            else:
                self.merc_state[k] = int(v)
        self.update_info()

    def mip_viking(self, data, _decl):
        """All Viking guild feeds arrive under the BBE tag as KEY^^VALUE
        pairs, chunked across packets - so merge by key into one running
        state dict and refresh the status window if it's open."""
        t_start = time.perf_counter() if self.vperf else 0.0
        upd = viking.parse_bbe(data)
        if self._viking_gmcp_keys:
            # base_key, because a long value arrives as SHIPS_1of3 and a
            # plain-name test would let every piece through.
            upd = {k: v for k, v in upd.items()
                   if viking.base_key(k) not in self._viking_gmcp_keys}
        if not upd:
            return
        viking.reassemble_chunks(self.viking_state, upd)
        viking.accumulate_colony(self.viking_state, upd)
        for k in [k for k in upd if k in self._viking_gmcp_keys]:
            # reassemble_chunks emits a completed KEY into upd, so a push
            # that was already in flight when GMCP took the key over would
            # land here after the filter above.
            upd.pop(k)
        if not upd:
            return
        if "LONGSHIP" in upd:
            # The voyage fleet roster spans several packets (2026-08-03)
            # and the MUD rotates the order it pushes them in, so merge
            # by ship id rather than appending chunks.
            upd["LONGSHIP"] = viking.merge_longship(
                self.viking_state, upd["LONGSHIP"])
        if "TGOODS" in upd:
            # TGOODS outgrew one packet (2026-07 trade expansion) and
            # arrives in pieces; merge by hold id, not last-chunk-wins.
            upd["TGOODS"] = viking.merge_tgoods(
                self.viking_state.get("TGOODS", ""), upd["TGOODS"])
        if "VMAPL" in upd:
            # VMAPL also spans several packets (6 chunks seen 2026-07-17,
            # only the tail's mentor_jarl survived); merge by POI
            # identity, not last-chunk-wins.
            upd["VMAPL"] = viking.merge_vmapl(
                self.viking_state.get("VMAPL", ""), upd["VMAPL"])
        self.viking_state.update(upd)
        if "VMAPH" in upd:
            # A grid the cache was not saved at means the map was redrawn;
            # cached rows are indexed by row number and would be garbage, so
            # drop every wall row and let the feed resend them.
            cols, rows, px, py = viking.parse_vmaph(upd["VMAPH"])
            # Inside a settlement the mud sends (-1,-1): a sentinel, not a
            # position, so it must not overwrite where we know we are.
            if px is not None and 0 <= px < cols and 0 <= py < rows:
                self._viking_last_cell = (px, py)
            if self._viking_map_dims not in (None, (cols, rows)):
                for k in [k for k in self.viking_state
                          if k[:3] in ("MEE", "MES")]:
                    self.viking_state.pop(k, None)
                self._viking_map_dims = self._viking_map_saved = None
            self._viking_pos_fire()
        changed = {k: v for k, v in upd.items() if k[:3] in ("MEE", "MES")}
        if changed:
            self._save_viking_map(changed)
        vit = viking.vitals_from_state(upd)
        if vit:
            self.vitals.update(vit)
            self.update_vitals()
        if "STFX" in upd or "DALER" in upd:
            self.viking_spells = viking.active_spells(self.viking_state)
            self.show_status()
        self._refresh_voyage_line(upd)
        self._refresh_settler_line(upd)
        if "SHIPS" in upd:
            self._ships_at = time.time()
            self._refresh_raid_line(time.time())
        if not self.vperf:
            if self.viking_win is not None and \
                    self.viking_win.winfo_exists():
                self.viking_win.update_state(self.viking_state, upd)
            return
        t_merge = time.perf_counter()
        perf = {}
        if self.viking_win is not None and \
                self.viking_win.winfo_exists():
            self.viking_win.update_state(self.viking_state, upd, perf)
        self._vperf_record(upd, t_start, t_merge, perf)

    def _vperf_record(self, upd, t_start, t_merge, perf):
        """#vperf accounting: add one BBE packet to the rolling window and
        report every 5s. Splits the two candidate costs - everything
        before the tabs (parse_bbe, reassemble_chunks, the merge_*
        helpers, plus the vitals/show_status refreshes) vs the
        status-window renders - and breaks the renders down per tab, so a
        single window says both how often the feed fires and where the
        time inside it actually goes."""
        now = time.perf_counter()
        s = self.vperf_stats
        s["pkts"] = s.get("pkts", 0) + 1
        s["frag"] = s.get("frag", 0) + sum(
            1 for k in upd if viking._FRAG_RE.match(k))
        s["merge_ms"] = s.get("merge_ms", 0.0) + (t_merge - t_start) * 1000
        s["render_ms"] = s.get("render_ms", 0.0) + (now - t_merge) * 1000
        tabs = s.setdefault("tabs", {})
        for name, ms in perf.items():
            tabs[name] = tabs.get(name, 0.0) + ms
        s.setdefault("t0", now)
        span = now - s["t0"]
        if span < 5.0:
            return
        top = sorted(tabs.items(), key=lambda kv: -kv[1])[:5]
        # Growth check: if the merged value behind a tab keeps climbing,
        # the cost is accumulation, not packet rate.
        sizes = " ".join(
            "%s=%d" % (k, len(self.viking_state.get(k, "")))
            for k in ("CPB", "TGOODS", "VMAPL", "LONGSHIP"))
        busy = s["merge_ms"] + s["render_ms"]
        self.write_local(
            "[vperf] %.1fs: %d BBE pkts (%d frag, %.1f/s) | merge %.0fms"
            " render %.0fms = %.0f%% of wall | %s | keys=%d %s" % (
                span, s["pkts"], s["frag"], s["pkts"] / span,
                s["merge_ms"], s["render_ms"], 100.0 * busy / (span * 1000),
                " ".join("%s %.0f" % (n, ms) for n, ms in top),
                len(self.viking_state), sizes),
            "#cc8855")
        self.vperf_stats = {}

    def _viking_raise_with_main(self, event=None):
        """Anchor every popup to the main window: when the main window
        gains focus (the user clicked it), lift each open popup too so they
        surface together. lift() doesn't move keyboard focus, so the main
        window stays active. Bound once in build_ui, so any new popup is
        covered without registering it."""
        if event is not None and event.widget is not self.root:
            return                      # ignore child-widget focus churn
        for win in self.root.winfo_children():
            try:
                if isinstance(win, tk.Toplevel) and \
                        win.state() == "normal":
                    win.lift()
            except tk.TclError:
                pass

    def _track_popup(self, win, key):
        """Every popup reopens at its last size and place (per character,
        as `<key>_geometry`) and saves it when it goes away - closed by
        any route, or with the client quitting."""
        saved = self._win_state(key + "_geometry")
        if saved:
            try:
                win.geometry(saved)
            except tk.TclError:
                pass
        last = {}

        def moved(event):
            if event.widget is win:
                try:
                    if win.state() == "normal":   # not while minimized
                        last["g"] = win.geometry()
                except tk.TclError:
                    pass

        def gone(event):
            if event.widget is win and last:
                try:
                    self._save_win_state(**{key + "_geometry": last["g"]})
                except (OSError, ValueError):
                    pass

        win.bind("<Configure>", moved, add="+")
        win.bind("<Destroy>", gone, add="+")

    def open_help_window(self):
        """Detached, scrollable panel showing the same HELP_TEXT that
        `#help` prints - one source, two views."""
        if self.help_win is not None and self.help_win.winfo_exists():
            self.help_win.deiconify()
            self.help_win.lift()
            return
        win = tk.Toplevel(self.root)
        win.title("KatMUD Command Help")
        win.configure(bg="#0c0c12")
        win.geometry("760x780")
        self._track_popup(win, "help")
        txt = tk.Text(win, bg="#101014", fg="#cccccc", wrap="none",
                      font=self.small_font, padx=8, pady=6,
                      insertbackground="#cccccc")
        ysb = tk.Scrollbar(win, orient="vertical", command=txt.yview)
        xsb = tk.Scrollbar(win, orient="horizontal", command=txt.xview)
        txt.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        xsb.pack(side="bottom", fill="x")
        ysb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.insert("1.0", HELP_TEXT)
        txt.configure(state="disabled")
        win.protocol("WM_DELETE_WINDOW",
                     lambda: (win.destroy(),
                              setattr(self, "help_win", None)))
        self.help_win = win

    def _refresh_elem_win(self):
        if self.elem_win is not None and self.elem_win.winfo_exists():
            self.elem_win.update_state(self.elem_score, self.elem_info,
                                       self.elem_extra, self.elem_defs)

    def open_elemental_status(self):
        if self.elem_win is not None and self.elem_win.winfo_exists():
            self.elem_win.deiconify()
            self.elem_win.lift()
            self._refresh_elem_win()
            return
        self.elem_win = elemental.ElementalStatus(
            self.root,
            fonts={"mono": self.small_font, "mono_bold": self.small_bold},
            on_close=self._elem_closed,
            geometry=self._win_state("elemental_geometry"),
            topmost=self._win_state("elemental_topmost"))
        self._track_popup(self.elem_win, "elemental")
        self._refresh_elem_win()
        self._save_win_state(elemental_open=True)

    def _elem_closed(self):
        # _closed() calls this before destroy(), so geometry is still valid.
        try:
            if self.elem_win is not None and self.elem_win.winfo_exists():
                self._save_win_state(
                    elemental_geometry=self.elem_win.geometry(),
                    elemental_topmost=bool(self.elem_win.topmost_var.get()),
                    elemental_open=False)
        except (OSError, ValueError, tk.TclError):
            pass
        self.elem_win = None

    def _refresh_blade_win(self):
        if self.blade_win is not None and self.blade_win.winfo_exists():
            self.blade_win.update_state(self.blade_skills,
                                        self.blade_available,
                                        self.blade_glvl,
                                        self.blade_total_spent)

    def open_bladesinger_status(self):
        if self.blade_win is not None and self.blade_win.winfo_exists():
            self.blade_win.deiconify()
            self.blade_win.lift()
            self._refresh_blade_win()
            return
        self.blade_win = blade.BladeStatus(
            self.root,
            fonts={"mono": self.small_font, "mono_bold": self.small_bold},
            on_close=self._blade_closed,
            geometry=self._win_state("bladesinger_geometry"),
            topmost=self._win_state("bladesinger_topmost"))
        self._track_popup(self.blade_win, "bladesinger")
        self._refresh_blade_win()
        self._save_win_state(bladesinger_open=True)

    def _blade_closed(self):
        # _closed() calls this before destroy(), so geometry is still valid.
        try:
            if self.blade_win is not None and self.blade_win.winfo_exists():
                self._save_win_state(
                    bladesinger_geometry=self.blade_win.geometry(),
                    bladesinger_topmost=bool(
                        self.blade_win.topmost_var.get()),
                    bladesinger_open=False)
        except (OSError, ValueError, tk.TclError):
            pass
        self.blade_win = None

    # ---- kill recorder: one line per kill in logs/kills.tsv (killlog.py) ----
    KILLS_FILE = os.path.join(paths.LOGS_DIR, "kills.tsv")

    def _kill_start(self, mob, killer):
        cls = ""
        try:
            rows = [r for r in self.mapdb.mobs_by_name(mob)
                    if r["name"].lower() == mob.lower()
                    and r["class"] is not None]
            if len({r["class"] for r in rows}) == 1:    # unambiguous only
                cls = rows[0]["class"]
        except Exception:
            pass        # no map db, or an older schema: the class is optional
        killlog.start(self._kill_pending, time.time(), mob, killer,
                      self.rounds or self._rounds_at_end,
                      mine=killer.lower() == str(self.character).lower(),
                      mud=self.mud, character=self.character,
                      area=self.gmcp_room_area or "",
                      vnum=self.room_vnum or "", xp=self._xp_jump or "",
                      secs=self._fight_secs() or "",
                      **{"class": cls})
        self._xp_jump = 0

    def _fight_tick(self, now):
        """Arm the fight clock on the first tick in combat; when combat ends
        keep its length a few seconds, in case Room.Death lands after."""
        if self.in_combat or self._party_fight:
            if self._fight_t0 is None:
                self._fight_t0 = now
        elif self._fight_t0 is not None:
            self._fight_end = (round(now - self._fight_t0), now)
            self._fight_t0 = None

    def _fight_secs(self):
        """Seconds this kill's fight took, or None if no fight was timed.
        The clock restarts at the death, so back-to-back aggro (no gap out
        of combat) times each kill from the one before it."""
        now = time.time()
        if self._fight_t0 is not None:
            secs = round(now - self._fight_t0)
            self._fight_t0 = now
            return secs
        end = self._fight_end
        self._fight_end = None
        if end and now - end[1] <= killlog.HOLD_S:
            return end[0]
        return None

    def gmcp_char_xp(self, data):
        """Only the total is used. The kill award is one packet, sent just
        before Room.Death, and dwarfs the per-round trickle around it - so
        the biggest single gain since the last kill is that kill's XP."""
        xp = data.get("xp") if isinstance(data, dict) else None
        if not isinstance(xp, (int, float)):
            return
        if self._xp_seen is not None:
            self._xp_jump = max(self._xp_jump, xp - self._xp_seen)
        self._xp_seen = xp

    def _kill_flush(self):
        recs = killlog.due(self._kill_pending, time.time())
        if recs:
            try:
                killlog.write(self.KILLS_FILE, recs)
            except OSError as e:
                self.write_local(f"[kills] could not write: {e}", "#cc6666")
            if self.kill_win is not None and self.kill_win.winfo_exists():
                self.kill_win.refresh()

    def cmd_kills(self, arg):
        """`#kills` this character's statistics; `#kills all` everyone's;
        `#kills mobs [name]` kills grouped by mob and payout."""
        recs = killlog.read(self.KILLS_FILE)
        word, _, rest = arg.strip().partition(" ")
        if word.lower() == "best":
            self.open_kill_tracker(rest.strip().lower() == "all")
            return
        if word.lower() == "mobs":
            lines = killlog.summary(recs, rest.strip())
        else:
            lines = killlog.report(
                recs, None if word.lower() == "all" else self.character)
        if not lines:
            self.write_local("[kills] nothing recorded for that yet.",
                             "#55aacc")
            return
        for ln in lines:
            self.write_local(ln)

    def open_kill_tracker(self, everyone=False):
        """`#kills best [all]`: best XP a kill by area, this mud only."""
        if self.kill_win is not None and self.kill_win.winfo_exists():
            self.kill_win.destroy()     # reopen: `all` may have changed

        def load():
            return [r for r in killlog.read(self.KILLS_FILE)
                    if r.get("mud") == str(self.mud) and (
                        everyone or r.get("character", "").lower()
                        == str(self.character).lower())]

        self.kill_win = killwin.KillTracker(
            self.root, load, lambda vnum: self.start_go(str(vnum)),
            fonts={"mono": self.small_font, "mono_bold": self.small_bold},
            on_close=self._kill_tracker_closed,
            topmost=self._win_state("kills_topmost"))
        self._track_popup(self.kill_win, "kills")

    def _kill_tracker_closed(self):
        try:
            if self.kill_win is not None and self.kill_win.winfo_exists():
                self._save_win_state(
                    kills_topmost=bool(self.kill_win.topmost_var.get()))
        except (OSError, ValueError, tk.TclError):
            pass
        self.kill_win = None

    # ---- crafting: any guild, wherever the mud sends Craft.* (craft.py) ----
    def _craft_feed(self, pkg, data):
        prev = craft.snapshot(self.craft_state)
        if craft.merge(self.craft_state, pkg, data):
            self._craft_dirty = True
            for key, msg in craft.packet_alerts(
                    prev, craft.snapshot(self.craft_state)):
                self._craft_alert(key, msg)

    def gmcp_craft_statedata(self, data):
        self._craft_feed("Craft.Statedata", data)

    def gmcp_craft_infodata(self, data):
        self._craft_feed("Craft.Infodata", data)

    def gmcp_craft_skills(self, data):
        self._craft_feed("Craft.Skills", data)

    def gmcp_craft_jobs(self, data):
        self._craft_feed("Craft.Jobs", data)

    def gmcp_craft_structures(self, data):
        self._craft_feed("Craft.Structures", data)

    def _craft_alert(self, key, msg):
        alerts = self.setting("craft_alerts") or {}
        if not alerts.get(key, True):
            return
        self.write_local("[craft] " + msg, "#ffcc44")
        if alerts.get("csound", False):
            play_sound(self.setting("tell_sound", "beep"))

    def _toggle_craft_alert(self, key):
        alerts = dict(self.setting("craft_alerts") or {})
        alerts[key] = not alerts.get(key, key != "csound")
        self.set_setting("craft_alerts", alerts)
        self.write_local(f"[{key} {'on' if alerts[key] else 'off'}]",
                         "#44aaff")

    def _craft_tick(self):
        """Once a second: build-finished alerts off `due`, and the panel.
        Packets only merge state; the panel redraws here, and only when its
        lines differ, so a burst of Craft.* costs the text window nothing."""
        for key, msg in craft.due_alerts(self.craft_state,
                                         self._craft_announced, time.time()):
            self._craft_alert(key, msg)
        if self.craft_win is not None and self.craft_win.winfo_exists():
            self.craft_win.update_state(self.craft_state)
        if self._craft_dirty:
            # logs/craft_snapshot.tsv: the same state as rows, for the
            # crafting spreadsheet. At most once a second, only on a change.
            self._craft_dirty = False
            try:
                craft.write_snapshot(
                    self.CRAFT_SNAPSHOT,
                    craft.snapshot_rows(self.craft_state, time.time(),
                                        self.character))
            except OSError:
                pass        # e.g. the spreadsheet has the file locked

    CRAFT_SNAPSHOT = os.path.join(paths.LOGS_DIR, "craft_snapshot.tsv")

    def open_craft_status(self):
        if self.craft_win is not None and self.craft_win.winfo_exists():
            self.craft_win.deiconify()
            self.craft_win.lift()
            return
        self.craft_win = craft.CraftStatus(
            self.root,
            fonts={"mono": self.small_font, "mono_bold": self.small_bold},
            on_close=self._craft_closed,
            geometry=self._win_state("craft_geometry"),
            topmost=self._win_state("craft_topmost"),
            all_realms=self._win_state("craft_all_realms"))
        self._track_popup(self.craft_win, "craft")
        self.craft_win.update_state(self.craft_state)
        if self._viking_focus_bind is None:     # shared with the Viking window
            self._viking_focus_bind = self.root.bind(
                "<FocusIn>", self._viking_raise_with_main, add="+")
        self._save_win_state(craft_open=True)

    def _craft_closed(self):
        try:
            if self.craft_win is not None and self.craft_win.winfo_exists():
                self._save_win_state(
                    craft_geometry=self.craft_win.geometry(),
                    craft_topmost=bool(self.craft_win.topmost_var.get()),
                    craft_all_realms=bool(
                        self.craft_win.all_realms_var.get()),
                    craft_open=False)
        except (OSError, ValueError, tk.TclError):
            pass
        self.craft_win = None

    def open_viking_status(self):
        if self.viking_win is not None and \
                self.viking_win.winfo_exists():
            self.viking_win.deiconify()
            self.viking_win.lift()
            # re-read: a window open across a #hotswap or a settings edit
            # still held the old (or no) never-raid list
            self.viking_win.raid_never = tuple(
                self.setting("raid_never") or ())
            self.viking_win.update_state(self.viking_state)
            return
        self.viking_win = viking.VikingStatus(
            self.root,
            fonts={"mono": self.small_font, "mono_bold": self.small_bold},
            on_close=self._viking_closed,
            walk_cb=self.viking_walk_to,
            geometry=self._win_state("viking_geometry"),
            hold_goods=self.setting("trade_hold_goods"),
            topmost=self._win_state("viking_topmost"),
            raid_never=self.setting("raid_never"),
            goods_rules={
                "sell_pct": self.setting("trade_sell_pct"),
                "band_pct": self.setting("trade_band_pct"),
                "midgard_margin": self.setting("trade_midgard_margin")})
        self._track_popup(self.viking_win, "viking")
        if getattr(self, "_vtrade_bands", None):
            self.viking_win.set_bands(self._vtrade_bands)
        self.viking_win.raid_caps = getattr(self, "_raid_caps", {})
        self.viking_win.update_state(self.viking_state)
        if self.viking_skills:          # restore the last-read skill costs
            self.viking_win.set_vskills(self.viking_skills)
        if self._viking_focus_bind is None:
            self._viking_focus_bind = self.root.bind(
                "<FocusIn>", self._viking_raise_with_main, add="+")
        self._save_win_state(viking_open=True)

    def _viking_closed(self):
        # _closed() calls this before destroy(), so geometry is still valid.
        try:
            if self.viking_win is not None and \
                    self.viking_win.winfo_exists():
                self._save_win_state(
                    viking_geometry=self.viking_win.geometry(),
                    viking_topmost=bool(self.viking_win.topmost_var.get()),
                    viking_open=False)
        except tk.TclError:
            pass
        # The <FocusIn> binding stays: the Crafting panel shares it, and the
        # handler does nothing once no status window is open.
        self.viking_win = None

    # ------------------------------------------- viking map navigation
    def _load_viking_map(self):
        """Seed viking_state with the cached MEE/MES wall grid.

        The grid is guild-wide and static, but arrives one row per BBE
        packet, so for the first ~2 minutes of a session most of it is
        missing - and a missing row reads as solid wall, which made `Go`
        answer "no path to (37,7)" for Hafrfjord (2026-09-02). Seeding from
        disk means the walls are there before the first packet; the live
        feed then overwrites each row as it arrives through the ordinary
        state.update path, so a redrawn map self-corrects within one sweep.

        Only walls are cached. NOT VMAPL: merge_vmapl keys entries by
        (type, name) and deliberately never resets, which is safe in memory
        because the state dies at exit - on disk a renamed or moved village
        would live in the file forever with no way to age out."""
        if self.guild.lower() != "vikings":
            return
        data, err = paths.load_json(paths.viking_map_file(self.mud))
        if err or not isinstance(data, dict):
            return
        cols, rows = data.get("cols"), data.get("rows")
        if not (isinstance(cols, int) and isinstance(rows, int)):
            return
        walls = {k: v for k, v in data.items()
                 if k[:3] in ("MEE", "MES") and isinstance(v, str) and v}
        self._viking_map_dims = (cols, rows)
        self._viking_map_saved = walls
        self.viking_state.update(walls)

    def _save_viking_map(self, changed):
        """Write the wall grid once it is complete and differs from what we
        loaded. Called from the BBE hot path with just the rows that arrived
        in this packet, so the usual case - a row we already have on disk -
        costs a couple of dict lookups and nothing else."""
        if self._viking_map_saved is not None and all(
                self._viking_map_saved.get(k) == v
                for k, v in changed.items()):
            return                      # nothing new since the last write
        cols, rows, _px, _py = viking.parse_vmaph(
            self.viking_state.get("VMAPH", ""))
        if cols <= 0 or rows <= 0:
            return
        if viking.wall_rows_missing(self.viking_state, rows):
            return
        walls = viking.wall_rows(self.viking_state, rows)
        if walls == self._viking_map_saved and                 self._viking_map_dims == (cols, rows):
            return
        data = {"cols": cols, "rows": rows}
        data.update(walls)
        try:
            paths.save_json(paths.viking_map_file(self.mud), data)
        except OSError as e:
            self.write_local(f"[viking nav] map cache save failed: {e}",
                             "#cc6666")
            return
        self._viking_map_dims = (cols, rows)
        self._viking_map_saved = walls

    def _viking_after_position(self, cb, settle=0.2, timeout_ms=3000):
        """Run cb once a FRESH guild-map position has arrived: the next
        VMAPH packet at least `settle` seconds after arming (so a packet
        already in flight from before the last move/leave doesn't fire it on
        a stale cell). A fallback timer runs cb regardless after timeout_ms,
        so a VN leg can't hang if no VMAPH comes. Inside a lineage city the
        guild map sends no VMAPH, so after a `leave` the next one is reliably
        the post-leave cell - the position VN must path the next leg from."""
        if self._viking_pos_job:
            self.root.after_cancel(self._viking_pos_job)
        self._viking_pos_cb = cb
        self._viking_pos_armed = time.time()
        self._viking_pos_job = self.root.after(
            timeout_ms, self._viking_pos_timeout)
        self._viking_pos_settle = settle

    def _viking_pos_fire(self):
        """A VMAPH arrived: run the pending position callback if one is armed
        and the settle window has passed."""
        if not self._viking_pos_cb:
            return
        if time.time() - self._viking_pos_armed < \
                getattr(self, "_viking_pos_settle", 0.6):
            return                       # too soon - likely an in-flight pkt
        cb = self._viking_pos_cb
        self._viking_pos_cb = None
        if self._viking_pos_job:
            self.root.after_cancel(self._viking_pos_job)
            self._viking_pos_job = None
        cb()

    def _viking_pos_timeout(self):
        self._viking_pos_job = None
        cb = self._viking_pos_cb
        self._viking_pos_cb = None
        if cb:
            cb()

    def viking_walk_to(self, gx, gy, on_done=None, retry=True):
        """Pathfind from the current map position to cell (gx, gy) over
        the MEE/MES graph and send the n/s/e/w moves. Used by both
        click-to-move and #go on the guild map. on_done (if given) fires
        once the walk reaches the cell - the hook VN uses to chain enter /
        fetch after arrival. It does NOT fire if the walk can't start
        (no path / position unknown), so a botched leg halts the errand
        rather than blundering on.

        retry=False marks the one re-attempt an off-map position schedules,
        so waiting for a position can never loop."""
        graph = viking.build_graph(self.viking_state)
        if not graph:
            self.write_local("[viking nav] no map loaded - enable "
                             "'vtoggle mip_map'.", "#cc6666")
            return
        cols, rows, mee, mes, player = graph
        if player[0] is None:
            self.write_local("[viking nav] position unknown.", "#cc6666")
            return
        if not (0 <= player[0] < cols and 0 <= player[1] < rows):
            # Inside a lineage city the map sends pos (-1,-1) / active 0,
            # and the real cell only lands a round or two after `leave`.
            # Pathfinding from an off-grid start used to raise IndexError
            # (_neighbors reads mes[-1][-1], and MES's last row is the one
            # the MUD never sends) straight out of the Tk callback - so
            # `Go` right after leaving vanished with no message at all
            # (2026-09-17).
            #
            # GAME FACT: the biome is only ever walked
            # settlement to settlement - leave the guildhall, Go, enter, do
            # the missions, leave, Go again. So the cell the last `Go` was
            # aimed at IS where you are standing when the next one is typed,
            # and waiting for the mud to confirm it buys nothing. Trust it
            # and walk. A real on-map packet always overwrites it, so the
            # assumption only ever covers the gap the mud leaves.
            if self._viking_last_cell:
                player = self._viking_last_cell
                self.write_local(
                    f"[viking nav] no position yet - assuming "
                    f"{player[0]},{player[1]} (where the last Go went).",
                    "#8899aa")
            elif retry:
                self._viking_after_position(
                    lambda: self.viking_walk_to(gx, gy, on_done,
                                                retry=False))
                return
            else:
                self.write_local("[viking nav] not on the guild map yet - "
                                 "try again in a moment.", "#cc9933")
                return
        if not (0 <= gx < cols and 0 <= gy < rows):
            self.write_local("[viking nav] target off the map.",
                             "#cc6666")
            return
        # An absent wall row reads as solid wall, so pathfinding a partial
        # grid returns a confident, wrong "no path" (2026-09-02). With the
        # cache seeded this only fires on a mud's very first session.
        missing = viking.wall_rows_missing(self.viking_state, rows)
        if missing:
            self.write_local(f"[viking nav] guild map still loading "
                             f"({missing} wall rows to go) - try again in "
                             f"a moment.", "#cc9933")
            return
        moves = viking.pathfind(cols, rows, mee, mes, player, (gx, gy))
        if moves is None:
            self.write_local(f"[viking nav] no path to ({gx},{gy}).",
                             "#cc6666")
            return
        self.cancel_walk(quiet=True)        # clears any old _walk_done_cb
        if not moves:
            self.write_local("[viking nav] already there.", "#aa88cc")
            if on_done:
                on_done()
            return
        self.walk = moves
        self._viking_last_cell = (gx, gy)
        self._walk_done_cb = on_done        # set AFTER cancel_walk wipes it
        self.write_local(f"[viking map: {len(moves)} steps to "
                         f"({gx},{gy})]", "#aa88cc")
        self._walk_step()

    # `Go 35,17` / `Go 35 17` - a guild-map cell, not a landmark name.
    _GO_COORD_RE = re.compile(r"^\s*(\d{1,3})\s*[, ]\s*(\d{1,3})\s*$")

    def viking_go(self, name, on_done=None):
        """Resolve a destination against the guild map and walk there.
        Returns True if it handled the request; on_done fires on arrival.

        Two forms. A NAME is resolved against the live VMAPL POIs - and
        since 2026-09-15 the mud sends no VMAPL over GMCP at all, so that
        half is dead until it does (see docs/gmcp/port.md). A pair of
        COORDINATES needs no POI feed: pathfinding runs on the MEE/MES
        wall grid and the live `Guild.Map.pos`, both of which arrive, so
        `Go 35,17` works where `Go midgard` cannot."""
        if self.guild.lower() != "vikings":
            return False
        m = self._GO_COORD_RE.match(name or "")
        if m:
            self.viking_walk_to(int(m.group(1)), int(m.group(2)),
                                on_done=on_done)
            return True
        marks = viking.map_landmarks(self.viking_state)
        if not marks:
            return False
        key = name.lower()
        hit = marks.get(key)
        if not hit:
            cands = [k for k in marks if k.startswith(key)]
            if len(cands) == 1:
                hit = marks[cands[0]]
        if not hit:
            return False
        self.viking_walk_to(hit[0], hit[1], on_done=on_done)
        return True

    def cmd_vn(self, arg):
        """`VN <id> <start> <destination>` - run one Viking newbie fetch
        errand end to end. <start>/<destination> are guild-map landmarks
        (the lineage-city POIs from the live VMAPL feed). Sequence:

            leave; vmission newbie accept <id>
            Go <start>; enter; vmission newbie fetch; leave
            Go <destination>; enter; vmission newbie submit; leave
            vmission newbie

        The two `Go` legs walk the guild map asynchronously, so the enter/
        fetch and enter/submit steps are chained on the walk's arrival
        callback rather than sent up front (which would race ahead of the
        paced moves). Each `Go` is also gated on a fresh guild-map position
        after its preceding `leave` - leaving a lineage city repositions you
        on the map, and pathing before that arrives walks from a stale cell
        (the bug where leg two wandered to midgard). A leg that can't be
        walked aborts the errand."""
        if self.guild.lower() != "vikings":
            self.write_local("VN is a Vikings guild command.", "#cc9933")
            return
        bits = arg.split()
        if len(bits) != 3:
            self.write_local("Usage: VN <id> <start> <destination>",
                             "#cc6666")
            return
        mid, start, dest = bits

        def at_dest():
            for c in ("enter", "vmission newbie submit", "leave",
                      "vmission newbie"):
                self.send_line(c)
            self.write_local(f"[VN {mid}: submitted at {dest}]", "#66cc66")

        def go_dest():
            if not self.viking_go(dest, on_done=at_dest):
                self.write_local(f"[VN aborted: no guild-map landmark "
                                 f"'{dest}']", "#cc6666")

        def at_start():
            for c in ("enter", "vmission newbie fetch", "leave"):
                self.send_line(c)
            self.write_local(f"[VN {mid}: fetched at {start}, awaiting map "
                             f"to head to {dest}]", "#aa88cc")
            self._viking_after_position(go_dest)

        self.send_line("leave")
        self.send_line(f"vmission newbie accept {mid}")
        self.write_local(f"[VN {mid}: accepted, heading to {start}]",
                         "#aa88cc")
        # First leg: you're already on the guild map (the leg-two midgard bug
        # was specifically pathing before the post-city-leave position
        # arrived), so path it straight away.
        if not self.viking_go(start, on_done=at_start):
            self.write_local(f"[VN aborted: no guild-map landmark "
                             f"'{start}']", "#cc6666")

    # ---- Necromancer Track tracker (see necro.py) ----------------------
    def _tracked_key(self):
        g = self.guild.lower() or "none"
        return f"tracked_{self.mud.lower()}_{g}"

    def _save_tracked(self):
        self.set_setting(self._tracked_key(), self.tracked)

    # Per mud AND guild, like Track: the rule commands are guild powers,
    # and the character file is shared by 3s/3k and across a Gswap.
    def _upkeep_key(self):
        return f"upkeep_{self.mud.lower()}_{self.guild.lower() or 'none'}"

    def _panic_key(self):
        return f"panic_{self.mud.lower()}_{self.guild.lower() or 'none'}"

    def _load_upkeep_panic(self):
        """Upkeep = a list of per-vital rules; Panic = {triggers, cmd}.
        Before the split, Panic's key held the Upkeep list: a list there
        moves to Upkeep unchanged (still firing as before), once."""
        old = self.setting(self._panic_key())
        if isinstance(old, list):
            up = list(self.setting(self._upkeep_key(), []) or []) + old
            self.set_setting(self._upkeep_key(), up)
            self.set_setting(self._panic_key(), {})
            old = {}
        self.upkeep_rules = list(self.setting(self._upkeep_key(), [])
                                 or [])
        old = old if isinstance(old, dict) else {}
        self.panic = {"triggers": list(old.get("triggers") or []),
                      "cmd": str(old.get("cmd") or ""),
                      "reverse": bool(old.get("reverse"))}

    def _vital_bar(self, vital):
        """The guild bar spec for a rule's cur key ('gp1' -> Druid Will)."""
        return vital_names(self.vitals_cfg).get(vital) or {}

    def _vital_name(self, vital):
        """A rule's vital as the guild calls it: 'will', 'seid', 'hp'."""
        label = str(self._vital_bar(vital).get("label") or vital).lower()
        return label if " " not in label else vital

    def _rule_text(self, rule):
        return rule_label(rule, self._vital_name(rule["vital"]))

    def _rule_due(self, rule):
        return upkeep_due(rule, self.vitals, self.vitals_max,
                          self._vital_bar(rule["vital"]).get("max"))

    def _check_vital_rule(self, rule, tag):
        """Refuse a rule the client can't watch yet; True when it can."""
        if self.vitals.get(rule["vital"]) is None:
            self.write_local(f"[{tag}] no {self._vital_name(rule['vital'])}"
                             " reading yet - not added", "#cc6666")
            return False
        if rule["pct"] and not (
                self.vitals.get(self._vital_bar(rule["vital"]).get("max")
                                or rule["vital"] + "max")
                or self.vitals_max.get(rule["vital"])):
            self.write_local(f"[{tag}] {self._vital_name(rule['vital'])} "
                             "max not known yet - use a number, or retry "
                             "once it shows", "#cc6666")
            return False
        return True

    def cmd_upkeep(self, arg):
        """`Upkeep` lists + shows an example, `Upkeep remove <vital>
        [threshold]` removes one, `Upkeep off` clears all, `Upkeep <vital>
        off` clears that vital's rules, `Upkeep <vital> [<|>]<n>[%]
        <cmd>[/<cmd>...] [combat|always]` adds a rule. <vital> is hp/sp/
        gp1/gp2 or the guild's own bar name (seid, will, consecration)."""
        words = arg.split()
        names = vital_names(self.vitals_cfg)
        if not words:
            if not self.upkeep_rules:
                self.write_local("[upkeep] no rules", "#8899aa")
            for r in self.upkeep_rules:
                self.write_local("[upkeep] %s -> %s (%s)" % (
                    self._rule_text(r), r["cmd"], r.get("when", "always")),
                    "#8899aa")
            self.write_local(
                "[upkeep] e.g. Upkeep hp 99% rejuvenate  |  Upkeep gp1 >80% "
                "meditate combat  |  Upkeep sp 300 a/(b c)  |  "
                "Upkeep remove hp [99%]", "#8899aa")
            self._say_vital_names("upkeep")
            return
        if words[0].lower() == "remove":
            kept = self._rule_remove(self.upkeep_rules, words[1:], "upkeep")
            if kept is not None:
                self.upkeep_rules = kept
                self.set_setting(self._upkeep_key(), kept)
            return
        if words == ["off"] or (len(words) == 2 and words[1] == "off"):
            v = None
            if len(words) == 2:
                if words[0].lower() not in names:
                    self._say_vital_names("upkeep", "#cc6666")
                    return
                v = names[words[0].lower()]["cur"].lower()
            self.upkeep_rules = [r for r in self.upkeep_rules
                                 if v is not None and r["vital"] != v]
            self.set_setting(self._upkeep_key(), self.upkeep_rules)
            self.write_local("[upkeep] %s rules cleared" % (
                words[0].lower() if v else "all"), "#66cc66")
            return
        try:
            rule = parse_upkeep(arg, names)
        except ValueError as e:
            self.write_local(f"[upkeep] {e}. Usage: Upkeep hp 99% rejuvenate"
                             " | Upkeep gp1 >80% meditate", "#cc6666")
            return
        if not self._check_vital_rule(rule, "upkeep"):
            return
        self.upkeep_rules.append(rule)
        self.set_setting(self._upkeep_key(), self.upkeep_rules)
        self.write_local("[upkeep] added: %s -> %s (%s)" % (
            self._rule_text(rule), rule["cmd"], rule["when"]), "#66cc66")

    def _say_vital_names(self, tag, color="#8899aa"):
        bars = [str(b.get("label") or b["cur"]).lower()
                for b in self.vitals_cfg
                if not b.get("enemy") and b.get("cur")]
        self.write_local(f"[{tag}] vitals: " + " ".join(bars)
                         + " (or hp/sp/gp1/gp2)", color)

    def _rule_remove(self, rules, words, tag):
        """`remove hp` takes hp's only rule; with several, a threshold
        (`remove hp 99%`, `remove gp1 >80%`) picks one. No sign matches
        either direction. Returns the kept rules, or None if nothing
        changed."""
        cap = tag.capitalize()
        if not words or len(words) > 2:
            self.write_local(f"[{tag}] usage: {cap} remove hp [99%]",
                             "#cc6666")
            return None
        names = vital_names(self.vitals_cfg)
        typed = words[0].lower()
        v = names[typed]["cur"].lower() if typed in names else typed
        hits = [r for r in rules if r["vital"] == v]
        if len(words) == 2:
            t = words[1]
            op = t[0] if t[:1] in ("<", ">") else None
            m = _THRESH_RE.match(t[1:] if op else t)
            if not m:
                self.write_local(f"[{tag}] bad threshold '{t}'", "#cc6666")
                return None
            val, pct = float(m.group(1)), bool(m.group(2))
            hits = [r for r in hits if r["value"] == val and r["pct"] == pct
                    and (op is None or r["op"] == op)]
        if not hits:
            self.write_local(f"[{tag}] no matching {typed} rule", "#cc6666")
            return None
        if len({rule_label(r) for r in hits}) > 1:
            self.write_local("[%s] %d %s rules - say which: %s" % (
                tag, len(hits), typed, ", ".join(
                    f"{cap} remove " + self._rule_text(r) for r in hits)),
                "#cc6666")
            return None
        for r in hits:
            self.write_local("[%s] removed: %s%s" % (
                tag, self._rule_text(r),
                " -> " + r["cmd"] if r.get("cmd") else ""), "#66cc66")
        return [r for r in rules if r not in hits]

    def cmd_panic(self, arg):
        """`Panic <vital> [<|>]<n>[%]` adds a trigger, `Panic <command>`
        sets the ONE escape every trigger sends (a/(b c) chains work),
        `Panic` lists, `Panic remove <vital> [threshold]`, `Panic <vital>
        off`, `Panic off` clears triggers and escape. Combat only."""
        words = arg.split()
        names = vital_names(self.vitals_cfg)
        p = self.panic
        if not words:
            if not p["triggers"]:
                self.write_local("[panic] no triggers", "#8899aa")
            for t in p["triggers"]:
                self.write_local("[panic] trigger: " + self._rule_text(t),
                                 "#8899aa")
            self.write_local("[panic] escape: " + (p["cmd"] or "NOT SET"),
                             "#8899aa" if p["cmd"] or p.get("reverse")
                             else "#cc6666")
            if p.get("reverse"):
                self.write_local(
                    "[panic] reverse: ON - each fight's escape is the way "
                    "back (this fight: %s)" % (
                        getattr(self, "_panic_live", "") or "none found"),
                    "#8899aa")
            self.write_local(
                "[panic] e.g. Panic sp 300  |  Panic gp2 <10%  |  Panic "
                "consecration >90%  |  Panic out  |  Panic reverse [off]  |"
                "  Panic remove sp",
                "#8899aa")
            self._say_vital_names("panic")
            return
        w0 = words[0].lower()
        if w0 == "remove":
            kept = self._rule_remove(p["triggers"], words[1:], "panic")
            if kept is not None:
                p["triggers"] = kept
                self.set_setting(self._panic_key(), dict(p))
            return
        if words == ["off"]:
            self.panic = {"triggers": [], "cmd": "", "reverse": False}
            self.set_setting(self._panic_key(), dict(self.panic))
            self.write_local("[panic] triggers, escape and reverse cleared",
                             "#66cc66")
            return
        if w0 == "reverse" and words[1:] in ([], ["on"], ["off"]):
            p["reverse"] = words[1:] != ["off"]
            self.set_setting(self._panic_key(), dict(p))
            self.write_local(
                "[panic] reverse %s" % (
                    "ON: at the start of each fight the escape becomes the "
                    "way back to the room you came from (fallback: %s)"
                    % (p["cmd"] or "none") if p["reverse"] else "off"),
                "#66cc66")
            return
        if w0 in names and len(words) == 2 and words[1] == "off":
            v = names[w0]["cur"].lower()
            p["triggers"] = [t for t in p["triggers"] if t["vital"] != v]
            self.set_setting(self._panic_key(), dict(p))
            self.write_local(f"[panic] {w0} triggers cleared", "#66cc66")
            return
        if w0 in names:
            try:
                trig = parse_trigger(arg, names)
            except ValueError as e:
                self.write_local(f"[panic] {e}. Usage: Panic sp 300 | "
                                 "Panic out", "#cc6666")
                return
            if not self._check_vital_rule(trig, "panic"):
                return
            p["triggers"].append(trig)
            self.set_setting(self._panic_key(), dict(p))
            self.write_local("[panic] added trigger: %s -> %s" % (
                self._rule_text(trig), p["cmd"] or "NO ESCAPE SET"),
                "#66cc66")
            if not p["cmd"]:
                self.write_local("[panic] set the escape: Panic <command>"
                                 " (e.g. Panic out)", "#cc6666")
            return
        cmd = arg.strip()
        if not all(upkeep_cmds({"cmd": cmd})):
            self.write_local("[panic] empty command between the /s",
                             "#cc6666")
            return
        p["cmd"] = cmd
        self.set_setting(self._panic_key(), dict(p))
        self.write_local("[panic] escape set: %s (%d trigger%s)" % (
            cmd, len(p["triggers"]), "" if len(p["triggers"]) == 1 else "s"),
            "#66cc66")

    def _vital_rules_check(self, now=None):
        """Runs on every vitals update and on the 1s tick, so a rule reacts
        to whichever vitals source arrives first. Panic before Upkeep: the
        escape goes out first. Not manual: deadman still blocks both."""
        if not (self.conn and self.conn.alive):
            return
        now = time.time() if now is None else now
        self._panic_fire(now)
        self._upkeep_fire(now)

    def _upkeep_fire(self, now):
        """A rule sends the moment a NEW reading of its vital is past the
        threshold (this runs on every hpbar redraw), and re-sends once a
        second while the reading sits unchanged - other packets redraw the
        bar too and must not spam it. Anytime unless the rule says
        'combat'; never in a death room (dead, nothing to heal)."""
        if self.room_vnum is not None and \
                self.room_vnum in (self.setting("death_rooms", []) or []):
            return
        # Not "_upkeep_last": a #hotswap'd session holds bare times there.
        last = self.__dict__.setdefault("_upkeep_sent", {})
        for r in getattr(self, "upkeep_rules", None) or ():
            key = (r["vital"], r["op"], r["value"], r["pct"], r["cmd"])
            t, seen = last.get(key, (0, None))
            reading = self.vitals.get(r["vital"])
            if now - t < 1.0 and reading == seen:
                continue
            if r.get("when", "always") == "combat" and not self.in_combat:
                continue
            if self._rule_due(r):
                last[key] = (now, reading)
                for cmd in upkeep_cmds(r):
                    # Ungated: the charting gate holds through a fight and
                    # then drips its queue out, so a queued heal arrives
                    # long after it mattered (live 2026-12-19).
                    self.send_line(cmd, gated=False)

    def _panic_fire(self, now):
        """In combat, while ANY trigger is past its threshold, send the one
        escape at most once a second. The first send of an episode stops
        every automation (a bot would walk back in), prints a red line and
        chimes. After that it only resends when a combat round lands AFTER
        the last send (the escape failed, or the mob followed): off GMCP
        the combat flag lingers ~6s after you leave, and a blind repeat of
        `west` would walk you through rooms. No room check - 3k may have no
        vnum. The episode ends when no trigger is due or combat ends."""
        st = self.__dict__.setdefault("_panic_state", {})
        trig = (getattr(self, "panic", None) or {}).get("triggers") or ()
        due = [t for t in trig if self._rule_due(t)] \
            if self.in_combat else []
        if not due:
            st.clear()
            return
        if st:
            if now - st["last"] < 1.0 or \
                    getattr(self, "_last_damage_t", 0.0) <= st["last"]:
                return
        else:
            self._stop_all_automation("panic")
            t = due[0]
            self.write_local("[PANIC] %s %g %s%g%s -> %s" % (
                self._vital_name(t["vital"]), self.vitals.get(t["vital"]),
                t["op"], t["value"], "%" if t["pct"] else "",
                self._panic_escape() or "NO ESCAPE SET (Panic <command>)"),
                "#ff4444")
            play_sound("beep")
        st["last"] = now
        esc = self._panic_escape()
        for cmd in upkeep_cmds({"cmd": esc}) if esc else ():
            self.send_line(cmd, gated=False)    # see _upkeep_fire

    def _panic_escape(self):
        """This fight's reverse escape when Panic reverse found one, else
        the fixed `Panic <command>`."""
        live = getattr(self, "_panic_live", "")
        p = getattr(self, "panic", None) or {}
        return live if p.get("reverse") and live else p.get("cmd", "")

    def _note_exit_taken(self, cmd):
        """Called on every send: a command naming an exit of the room being
        left is a move - remember the exit and that room for Panic
        reverse. Anything else (k guard, glance) leaves it alone."""
        c = cmd.strip().lower()
        if c and c in [str(e).lower() for e in (self.exits or ())]:
            self._exit_taken = c
            self._exit_from = self.room_vnum

    def _way_back(self):
        """(commands, why) to get back where the last move came from, or
        (None, None). Numbered rooms (3s): the map's exit to that room
        (with its setup command, e.g. open door), else Room.Info's exit
        whose destination it is. Same number or none (Sea of Chaos, dark
        rooms, 3k): the reverse of the exit taken if this room has it,
        else the first exit listed."""
        cur = self.room_vnum
        frm = getattr(self, "_exit_from", None)
        if cur is not None and frm is not None and cur != frm:
            e = self.mapdb.exit_to(cur, frm) if self.mapdb is not None \
                else None
            if e is not None and not e["wait_seconds"]:
                return self._edge_cmds(e), "back to %s" % frm
            for d, v in (getattr(self, "gmcp_exit_dests", None)
                         or {}).items():
                if v == frm:
                    return [d], "back to %s" % frm
        exits = [str(e) for e in (self.exits or ())]
        last = getattr(self, "_exit_taken", None)
        rev = REVERSE_EXITS.get(last or "")
        if rev and rev in exits:
            return [rev], "reverse of %s" % last
        if exits:
            return [exits[0]], "an exit here"
        return None, None

    def _panic_reverse_arm(self):
        """Start of a fight: with Panic reverse on, set this fight's escape
        to the way back and say what it is."""
        self._panic_live = ""
        p = getattr(self, "panic", None) or {}
        if not p.get("reverse"):
            return
        cmds, why = self._way_back()
        if cmds:
            self._panic_live = "/".join(cmds)
            self.write_local("[panic] escape this fight: %s (%s)" % (
                self._panic_live, why), "#cc9933")
        else:
            self.write_local("[panic] no way back known - escape this "
                             "fight: %s" % (p.get("cmd") or "NONE"),
                             "#cc6666")

    def cmd_track(self, arg):
        """`Track` lists tracked items; `Track <name> [low]` starts/updates
        one (low = highlight dim-red when the count drops below it). <name>
        may be multi-word (a reagent like 'black pearls'); a trailing
        integer is the threshold. Necro counts come from GMCP (Guild.Powers
        / Guild.State.reagents / Guild.Undead) when it is on, and from the
        typed `powers`/`gs`/`inv` readouts otherwise."""
        blade_guild = self.guild.lower() == "bladesingers"
        viking_guild = self.guild.lower() == "vikings"
        shaman_guild = self.guild.lower() == "shamans"
        bits = arg.split()
        if not bits:
            if not self.tracked:
                eg = ("Track soul aegis" if blade_guild
                      else "Track odruna" if viking_guild
                      else "Track visus spiritualis" if shaman_guild
                      else "Track drain 30")
                self.write_local(f"Tracking nothing. Track <name> [low] "
                                 f"- e.g. {eg}", "#cc9933")
                return
            self.write_local("Tracking:")
            if blade_guild:
                self.write_local(f"  (spendable GXP: "
                                 f"{blade.fmt_gxp(self.blade_available)})")
            for name in sorted(self.tracked):
                if viking_guild:
                    self.write_local("  " + viking.track_line(
                        self.viking_skills, self.viking_state, name)[0])
                    continue
                if shaman_guild:
                    self.write_local("  " + shaman.track_line(
                        self.shaman_skills, self.shaman_cats, name)[0])
                    continue
                if blade_guild:
                    cost = self.blade_skill_costs.get(name)
                    if cost is None and name not in self.blade_skill_costs:
                        self.write_local(f"  {name}: ? (read `skills`)")
                    elif cost is None:
                        self.write_local(f"  {name}: maxed")
                    elif self.blade_available is None:
                        self.write_local(
                            f"  {name}: cost {blade.fmt_gxp(cost)}")
                    else:
                        need = cost - self.blade_available
                        self.write_local(
                            f"  {name}: " + ("READY" if need <= 0
                            else f"need {blade.fmt_gxp(need)}")
                            + f" ({blade.fmt_gxp(cost)})")
                    continue
                low = self.tracked[name]
                val = self.necro_counts.get(name)
                self.write_local(
                    f"  {name}: {'?' if val is None else val}"
                    + (f"  (low {low})" if low is not None else ""))
            return
        low = None
        if bits[-1].lstrip("-").isdigit():
            low = int(bits[-1])
            bits = bits[:-1]
        name = " ".join(bits).lower()
        if not name:
            self.write_local("Usage: Track <name> [low]", "#cc6666")
            return
        self.tracked[name] = low
        self._save_tracked()
        self.write_local(
            f"[tracking {name}" + (f", low {low}" if low is not None
                                   else "") + "]", "#66cc66")
        self.update_info()

    def cmd_untrack(self, arg):
        name = arg.strip().lower()
        if name == "all" and "all" not in self.tracked:
            n = len(self.tracked)
            self.tracked.clear()
            self._save_tracked()
            self.write_local(f"[untracked all {n} items]", "#aa88cc")
            self.update_info()
        elif name in self.tracked:
            del self.tracked[name]
            self._save_tracked()
            self.write_local(f"[untracked {name}]", "#aa88cc")
            self.update_info()
        else:
            self.write_local(f"Not tracking '{name}'.", "#cc9933")

    # ---- Reagents restock (Necromancer) --------------------------------
    _REAGENTS_TARGET = {"3s": 1999}  # buy each reagent up to this; 999 elsewhere
    _REAGENTS_SKIP = {"bloodmoss"}  # not bought via the shop

    def cmd_reagents(self, arg):
        """Necromancer: `gs`, then buy each reagent up to a target (default
        1999 on 3s, 999 on 3k; override `Reagents <n>`), skipping bloodmoss.
        Buy amounts come from the FRESH gs counts captured into
        self._reagents_have."""
        if self.guild.lower() != "necromancers":
            self.write_local("Reagents is a Necromancer command.", "#cc9933")
            return
        a = arg.strip()
        target = self._REAGENTS_TARGET.get(self.mud, 999)
        if a:
            if not a.isdigit():
                self.write_local("Usage: Reagents [target]  (e.g. Reagents "
                                 "999)", "#cc6666")
                return
            target = int(a)
        self._reagents_have = {}
        self._reagents_target = target
        self.send_line("gs")
        self.write_local(f"[reagents] reading gs, restocking to {target} "
                         "(skipping bloodmoss)...", "#88cc88")
        delay = self.setting("reagents_delay_ms", 1200)
        self.root.after(int(delay), self._reagents_finish)

    def _reagents_finish(self):
        target = self._reagents_target
        self._reagents_target = None        # stop capturing
        if target is None:
            return
        have = self._reagents_have
        if not have:
            self.write_local("[reagents] no gs reagent lines seen - try a "
                             "longer reagents_delay_ms.", "#cc9933")
            return
        bought = 0
        for name in sorted(have):
            if name in self._REAGENTS_SKIP:
                continue
            need = target - have[name]
            if need > 0:
                self.send_line(f"buy {need} {name}")
                bought += 1
        if bought:
            self.write_local(f"[reagents] bought {bought} reagent type(s) "
                             f"toward {target}; gs to verify.", "#88cc88")
        else:
            self.write_local(f"[reagents] all reagents already at {target}+.",
                             "#88cc88")

    _NECRO_AUTO_COOLDOWN = 20      # seconds between repeats of an auto-command

    def _necro_prompt(self, p):
        """Apply a parsed status prompt: feed the vitals bars (NP especially -
        FFF rarely sends gp1), stash the Status fields in self.vars, expose
        the corpse count to the tracker, then run the auto-commands."""
        if not p:
            return
        for src, dst in (("np", "gp1"), ("npmax", "gp1max"),
                         ("hp", "hp"), ("hpmax", "hpmax"),
                         ("sp", "sp"), ("spmax", "spmax")):
            if src in p:
                self.vitals[dst] = p[src]
        if self.vitals.get("gp1", 0) > self.vitals_max.get("gp1", 0):
            self.vitals_max["gp1"] = self.vitals["gp1"]
            self._maxes_dirty = True
        self.update_vitals()
        for k in ("worth", "protection", "veil", "reset", "circle",
                  "corpses"):
            if k in p:
                self.vars[k] = p[k]
        if "corpses" in p:
            self.necro_counts["corpses"] = p["corpses"]
        if "circle" in p:
            tp = necro.tier_progress(p["circle"])
            if tp:
                self.vars["tier"] = tp
            else:
                self.vars.pop("tier", None)
        self._necro_autostatus()
        self.necro_status = necro.format_status_bar(self.vars)
        self.show_status()
        self.update_info()

    def _necro_hpbar_mip(self, stripped):
        """The FFF hpbar I-field (always-on MIP): worth / protection /
        circle(+tier) / glamor / tport. This is what lets the Status block
        work WITHOUT piping the text hpbar to the main window. reset%,
        corpses and veil are NOT in this feed (text prompt only). Caller
        runs update_info."""
        p = necro.parse_hpbar(stripped)
        if self.mud == "3k":
            n = necro.hpbar_corpses(stripped)
            if n is not None:
                self.vars["corpses"] = self.necro_counts["corpses"] = n
        for k in ("worth", "protection", "circle", "glamor", "glamor_pct",
                  "glamor_left", "glamor_max", "tport"):
            if k in p:
                self.vars[k] = p[k]
        # The glamor slot holds EITHER a running glamor or the usage pool,
        # never both, so whichever pair is absent this push is now stale -
        # drop it. Otherwise an expired `{furious:2%}` would leave `glamor`
        # sitting there forever next to the fresh `Blaz:8/9`.
        if "glamor" in p:
            self.vars.pop("glamor_left", None)
            self.vars.pop("glamor_max", None)
        elif "glamor_left" in p:
            self.vars.pop("glamor", None)
            self.vars.pop("glamor_pct", None)
        if "circle" in p:
            tp = necro.tier_progress(p["circle"])
            if tp:
                self.vars["tier"] = tp
            else:
                self.vars.pop("tier", None)
        self._necro_autostatus()
        self.necro_status = necro.format_status_bar(self.vars)
        self.show_status()

    def _necro_autostatus(self):
        """Edge-triggered guild upkeep: re-send the fix command when a Status
        field is bad, no more than once per cooldown (so a command that
        didn't take - no reagents, etc. - retries but never spams). Gated by
        the `necroguard` Toggle; respects deadman (manual=False) so it stays
        quiet while the player is idle/away."""
        if not self.necro_guard or self.guild.lower() != "necromancers":
            return
        v = self.vars
        self._necro_auto("worth", v.get("worth", 125) < 125, "con 100")
        self._necro_auto("prot", v.get("protection", True) is False,
                         "protection")
        self._necro_auto("veil", v.get("veil", True) is False, "veil")

    def _necro_auto(self, key, bad, cmd):
        if not bad:
            self._necro_auto_last.pop(key, None)   # cleared: re-fire on relapse
            return
        now = time.time()
        if now - self._necro_auto_last.get(key, 0) >= self._NECRO_AUTO_COOLDOWN:
            self._necro_auto_last[key] = now
            self.write_local(f"[necroguard: {cmd}]", "#8888aa")
            self.send_line(cmd)

    def _raise_seen_max(self, upd):
        """Raise the high-water guess for any pool that just read higher
        than we have seen - EXCEPT where GMCP has stated the real maximum,
        which is authoritative. Overmax readings are normal (an
        elemental's corpse drain), so without that exception every drain
        would permanently inflate the bar's scale."""
        for f in ("hp", "sp", "gp1", "gp2"):
            if f in self._gmcp_max_keys:
                continue
            if f in upd and upd[f] > self.vitals_max.get(f, 0):
                self.vitals_max[f] = upd[f]
                self._maxes_dirty = True

    def _angel_consecrate_tick(self):
        """Angel Consecration on autopilot. `consecrate` ONCE when Essence
        drops under consecrate_essence_below_pct while Consecration is over
        consecrate_min_consecration; it re-arms only once Essence is back
        over the line, so a refused consecrate is not spammed. While it is
        up, `cease` once the hpbar pools are full - the wellspring drains
        Consecration and gives nothing back after that."""
        if self.guild.lower() != "angels":
            return
        below = float(self.setting("consecrate_essence_below_pct", 30) or 0)
        cur = self.vitals.get("gp1")
        top = self.vitals.get("gp1max") or self.vitals_max.get("gp1", 0)
        ess = 100.0 * cur / top if cur is not None and top else None
        if ess is not None and ess >= below:
            self._consec_sent = False
        if getattr(self, "angel_consecrating", False):
            if not getattr(self, "_cease_sent", False) \
                    and self._angel_topped_up():
                self._cease_sent = True
                self._cease_sent_at = time.time()
                self.send_line("cease")
            return
        cons = self.vitals.get("consecration")
        need = float(self.setting("consecrate_min_consecration", 95))
        if (below > 0 and ess is not None and ess < below
                and cons is not None and cons > need
                and not getattr(self, "_consec_sent", False)):
            self._consec_sent = True
            self.send_line("consecrate")

    def cmd_consecrate(self, arg):
        """`Consecrate` shows the auto-consecrate threshold, `Consecrate
        <pct>` sets the Essence % it fires under, `Consecrate off` = 0.
        Saved to the role layer like Corpse/Combat."""
        if self.guild.lower() != "angels":
            self.write_local("[consecrate] angels only.", "#cc6666")
            return
        key = "consecrate_essence_below_pct"
        a = arg.strip().lower()
        if not a:
            pct = float(self.setting(key, 30) or 0)
            need = float(self.setting("consecrate_min_consecration", 95))
            if pct <= 0:
                self.write_local("[consecrate] auto-consecrate is off. "
                                 "'Consecrate <pct>' turns it on.", "#cc99ee")
            else:
                self.write_local(
                    f"[consecrate] fires below {pct:g}% Essence when "
                    f"Consecration is over {need:g}%.", "#cc99ee")
            return
        if a == "off":
            pct = 0
        else:
            try:
                pct = int(a)
            except ValueError:
                pct = -1
            if not 0 <= pct <= 100:
                self.write_local("[consecrate] usage: Consecrate [<0-100> "
                                 "| off]", "#cc6666")
                return
        err = self.cascade.save_entry(self._routine_scope(), "settings",
                                      key, pct)
        if err:
            self.write_local(f"[consecrate] {err}", "#cc6666")
            return
        where = self.cascade.label_for(self._routine_scope())
        self.write_local(
            f"[consecrate] auto-consecrate off ({where})." if pct == 0 else
            f"[consecrate] fires below {pct}% Essence ({where}).", "#cc99ee")

    def _angel_topped_up(self):
        """HP, Essence and Possession at max - what the wellspring refills.
        Not SP: it is not on the hpbar. An unknown or 0 max (corporeal
        Possession is 0/0) doesn't block."""
        for f in ("hp", "gp1", "gp2"):
            cur = self.vitals.get(f)
            top = self.vitals.get(f + "max") or self.vitals_max.get(f, 0)
            if cur is not None and top and cur < top:
                return False
        return True

    def _angel_cease_hold(self):
        """Bots never walk away from a draining wellspring: send `cease`
        once and hold until GMCP says it is gone (next round, ~2s), with a
        10s net so a lost reply can't stall the bot."""
        if not getattr(self, "angel_consecrating", False):
            return False
        if not getattr(self, "_cease_sent", False):
            self._cease_sent = True
            self._cease_sent_at = time.time()
            self.send_line("cease")
            self.write_local("[bot] ceasing consecration before moving on",
                             "#888899")
        return time.time() - self._cease_sent_at < 10

    def angel_scan_line(self, clean):
        """Essence and Possession Health off the prompt - their only source.

        Both maxima are ASSIGNED, never high-watered: possession max is the
        current body's health, so it moves with every new body and drops to
        0 when corporeal."""
        glvl = angel.parse_score_glvl(clean)
        if glvl is not None:
            if glvl != self.angel_glvl:
                self.angel_glvl = glvl
                self.set_setting("angel_glvl", glvl,
                                 scope=self._routine_scope())
                self.update_info()
            return
        upd = angel.parse_prompt(clean)
        if upd is None:
            return
        dirty = False
        for f in ("gp1", "gp2"):
            if self.vitals.get(f) != upd[f]:
                self.vitals[f] = upd[f]
                dirty = True
            if self.vitals_max.get(f) != upd[f + "max"]:
                self.vitals_max[f] = upd[f + "max"]
                self._maxes_dirty = True
                dirty = True
        if dirty:
            self.update_vitals()

    def gentech_scan_line(self, clean):
        """PU/SPU off the hpbar (their only source - GMCP sends neither),
        plus the seed values GMCP has not sent yet this login. Both maxima
        are stated (SPU max = PU max / 2, a game fact), never high-watered."""
        hp = gentech.parse_hpbar(clean)
        if hp is None:
            self._gentech_seed(gentech.parse_hpbar_eff(clean))
            return
        # The hpbar prints once a combat round (and on `hp`, hence the
        # fight check), so it is the round count when no perk line is.
        # A solo fight on 3s is Char.Combat's to count; a party fight is
        # not (it gives no count of YOUR rounds with the mob on a companion).
        gmcp = getattr(self, "_gmcp_rounds", False) is True
        if ((self.in_combat or self._party_fight) and not self._fff_combat
                and not self._dmg_line_seen
                and not (gmcp and not self._party_fight)):
            self._rounds_watch(self.rounds + 1, "gentech hpbar", clean)
            self.rounds += 1
        dirty = False
        for f in ("gp1", "gp2"):
            if self.vitals.get(f) != hp[f]:
                self.vitals[f] = hp[f]
                dirty = True
            if self.vitals_max.get(f) != hp[f + "max"]:
                self.vitals_max[f] = hp[f + "max"]
                self._maxes_dirty = dirty = True
        if dirty:
            self.update_vitals()
        self._gentech_seed(hp)

    def _gentech_seed(self, upd):
        """Text values fill only what GMCP has not supplied this login;
        once a field is held, GMCP alone moves it. Bias, TS and Lgxp exist
        only on the hpbar, so they always follow it."""
        changed = False
        for k in ("cpc", "geneff", "techeff"):
            if k in upd and k not in self.gentech:
                self.gentech[k] = upd[k]
                changed = True
        for k in ("bias_off", "bias_def", "ts", "ts_max", "ts_pct", "lgxp"):
            if k in upd and self.gentech.get(k) != upd[k]:
                self.gentech[k] = upd[k]
                changed = True
        if changed:
            self._gentech_refresh()

    def elemental_scan_line(self, clean):
        """Watch the prompt's NEG: line for lapsed elemental negation.

        Negation is the guild's endgame defence and it fails SILENTLY -
        the prompt simply prints a shorter list. The line arrives on every
        prompt (129 times in one captured session), so this reports only
        on CHANGE; a steady state, healthy or not, stays quiet."""
        # First, and with its own return: the prompt's NRG:cur/max is the
        # ONLY source for max Energy anywhere on the wire, GMCP included.
        # The `!=` is load-bearing, NOT a lazy `>`: the high-water guess
        # that carries the bar until this line arrives can overshoot (see
        # _raise_seen_max), and only a stated max can pull it back down.
        mx = elemental.parse_energy_max(clean)
        if mx is not None:
            if self.vitals_max.get("gp1") != mx:
                self.vitals_max["gp1"] = mx
                self._maxes_dirty = True
                self.update_vitals()
            return
        if elemental.scrape_score(self.elem_score, clean):
            # `guild score` / `skills` is the ONLY complete skill table:
            # GMCP's Guild.State sweep truncates at 32 of 48 fields and
            # omits Cohesion entirely.
            self._refresh_elem_win()
            return
        active = elemental.parse_negation(clean)
        if active is None:
            return
        gaps = elemental.negation_gaps(active)
        if gaps == self._elem_negation:
            return
        # None is "not seen yet", which is NOT the same as "was fine":
        # recovery is only worth announcing if a gap was actually
        # reported, or the first healthy prompt of every session would
        # claim to have fixed something.
        prev = self._elem_negation
        self._elem_negation = gaps
        if gaps:
            self.write_local("[negation DOWN against "
                             + elemental.describe_gaps(gaps) + "]",
                             "#cc3333")
        elif prev:
            self.write_local("[negation restored - all 10 types]",
                             "#557755")

    def changeling_scan_line(self, clean):
        """Update changeling state from a text line: the status prompt (PP/ST
        carry Protoplasm=gp1 / Stamina=gp2, which the FFF feed mis-delivers -
        see changeling.py + the gp1/gp2 drop in mip_vitals_composite) or the
        `forms` table (per-form familiarity, for attack-form selection). Only
        runs for changelings; no-op on any other line."""
        upd = changeling.parse_prompt(clean)
        if upd:
            self.vitals.update(upd)
            self._raise_seen_max(upd)
            self.update_vitals()
            self._changeling_update(changeling.parse_prompt_status(clean))
            return
        form = changeling.parse_gs_form(clean)
        if form:
            self._changeling_update({"form": form})
            return
        rows = changeling.parse_forms_line(clean)
        if rows:
            for name, fam, nxt in rows:
                self.changeling_forms[name.lower()] = {
                    "name": name, "fam": fam, "next": nxt}
            return
        m = changeling.FORMS_POINTS.search(clean)
        if m:
            self.changeling_form_points = int(m.group(1))
            return
        bk = changeling.parse_best_kill(clean)
        if bk is not None:
            self.changeling_best_kill = bk

    def _changeling_update(self, upd):
        """GMCP stamina -> the gp2 bar (it keeps ticking through regen,
        unlike the prompt); bioplasts -> the info pane; form/flux/ff/chaos
        -> the status line, redrawn only when its text changes."""
        if not upd:
            return
        st = upd.pop("stamina", None)
        if st is not None and self.vitals.get("gp2") != st:
            self.vitals["gp2"], self.vitals["gp2max"] = st, 100.0
            self.update_vitals()
        bp = upd.get("bioplasts")
        self.changeling.update(upd)
        if bp is not None:
            self.update_info()
        line = changeling.status_line(self.changeling)
        if line != self.changeling_status:
            self.changeling_status = line
            self.show_status()

    def _necro_powers_apply(self, cap):
        """A COMPLETE memorized-powers readout -> necro_counts.

        Complete is the precondition: a power that has run dry drops out of
        the table entirely, so absence is the only way 0 is ever reported.
        Applied to tracked powers only, because `cap` cannot distinguish
        "depleted" from "never memorized" for the other ~20."""
        changed = False
        for name in self.tracked:
            if name in necro.NECRO_POWERS:       # depleted -> absent -> 0
                new = cap.get(name, 0)
                if self.necro_counts.get(name) != new:
                    self.necro_counts[name] = new
                    changed = True
        self.necro_counts.update(cap)
        if changed:
            self.update_info()

    def necro_scan_line(self, clean):
        """Update necro state from a text line: the status prompt (vitals +
        Status fields + auto-commands), the `powers` table block (bracketed
        by its header/footer so a power that drops out is zeroed), or a gs
        reagent line. Only runs for necromancers; only touches update_info
        when something relevant changed."""
        if necro.is_prompt(clean):
            self._necro_prompt(necro.parse_prompt(clean))
            return
        if self.mud == "3k":
            sec = necro.parse_inv_footer_3k(clean)
            if sec:
                name, n = sec
                if name == "Encumberance":
                    self.vars["corpses"] = n
                elif name != "Smuggling":
                    self.vars["follower"] = name
                    self.vars["follower_corpses"] = n
                self.update_info()
        inv = necro.parse_inv_line(clean)
        if inv:
            changed = False
            for name, val in inv.items():
                if self.necro_counts.get(name) != val:
                    self.necro_counts[name] = val
                    if name in self.tracked:
                        changed = True
            if changed:
                self.update_info()
            return
        changed = False
        if necro.POWERS_HEADER in clean:
            self._necro_powers_capture = {}
            return
        if self._necro_powers_capture is not None:
            if necro.POWERS_FOOTER in clean:
                cap = self._necro_powers_capture
                self._necro_powers_capture = None
                self._necro_powers_apply(cap)
                return
            self._necro_powers_capture.update(necro.parse_powers_line(clean))
            return
        for name, val in necro.parse_reagents_line(clean).items():
            if self.necro_counts.get(name) != val:
                self.necro_counts[name] = val
                if name in self.tracked:
                    changed = True
        if changed:
            self.update_info()

    # ---- Bladesinger skill-GXP tracker (see blade.py) ------------------
    def blade_scan_line(self, clean):
        """Watch the `skills` readout (skill->cost rows + Total GXP) and the
        prompt G2N line. Keeps blade_skill_costs and a LIVE blade_available
        (spendable GXP) so a tracked skill can show GXP-still-needed."""
        refresh = False
        # Ordered capture of the WHOLE `skills` tree for the detached panel.
        # Bracketed by the readout's own header/footer, so a skill that
        # drops out of a fresh read cannot linger from the previous one.
        if blade.SKILLS_HEADER in clean:
            self._blade_skills_capture = []
        elif self._blade_skills_capture is not None:
            if blade.SKILLS_FOOTER in clean:
                self.blade_skills = self._blade_skills_capture
                self._blade_skills_capture = None
                self.blade_total_spent = blade.parse_total_spent(clean)
                self._refresh_blade_win()
            else:
                row = blade.parse_skill_row(clean)
                if row:
                    self._blade_skills_capture.append(row)
        sk = blade.parse_skill_line(clean)
        if sk:
            name, cost = sk
            if self.blade_skill_costs.get(name) != cost:
                self.blade_skill_costs[name] = cost
                if name in self.tracked:
                    refresh = True
        g = blade.parse_g2n(clean)
        if getattr(self, "_blade_gmcp_gxp", None) is not None:
            pass    # GMCP Guild.State states it exactly (gmcp_guild_state)
        elif g:
            avail = blade.available_gxp(*g)
            got = blade.glvl_from_g2n(*g)
            if got:
                self.blade_glvl = got[0]
            if avail is not None and avail != self.blade_available:
                self.blade_available = avail
                self._refresh_blade_win()   # READY/need tracks live GXP
                if self.tracked:
                    refresh = True
        else:
            # The "Total GXP:" box line is a fallback when no live G2N yet.
            tg = blade.parse_total_gxp(clean)
            if tg is not None and self.blade_available is None:
                self.blade_available = tg
                if self.tracked:
                    refresh = True
        if refresh:
            self.update_info()

    # ---- Viking GXP skill-cost capture (see viking.parse_vskills) -------
    def cmd_vskills(self, _arg=""):
        """`Vskills`: send `vskills` to the MUD and READ (not swallow) its
        output to refresh the Skills tab's per-skill training costs. Only the
        4 GXP pools + Daler stream live over GMCP; the skill list updates only
        on demand here, so we don't scan it on every line."""
        if self.guild.lower() != "vikings":
            self.write_local("[vskills] only available on a Viking.",
                             "#cc9933")
            return
        self._vskills_capture = True
        self._vskills_lines = []
        self.send_line("vskills")
        self.write_local("[vskills] reading skill costs...", "#55aacc")

    def _vskills_finish(self):
        data = viking.parse_vskills(self._vskills_lines)
        self._vskills_capture = False
        self._vskills_lines = []
        if not data.get("trees"):
            self.write_local("[vskills] no skills parsed (unexpected "
                             "format?).", "#cc9933")
            return
        self.viking_skills = data
        n = sum(len(t["skills"]) for t in data["trees"])
        self.write_local(
            f"[vskills] loaded {n} skill(s) in {len(data['trees'])} "
            "tree(s) - see the Skills tab.", "#66cc66")
        if self.viking_win is not None and self.viking_win.winfo_exists():
            self.viking_win.set_vskills(data)
        if self.tracked:
            self.update_info()

    # ---- Viking settlement list (see viking.parse_settlements) ----------
    def cmd_vsettlements(self, _arg=""):
        """`Vsettlements`: send `settlements` and read the reply into the
        POI table that `Go <name>` resolves against.

        MIP's VMAPL used to push those names; no GMCP package carries it,
        so the table is seeded from the last VMAPL captures and would
        otherwise never learn a settlement founded after them. This is the
        one command that refreshes it - the same on-demand read `Vskills`
        does for skill costs."""
        if self.guild.lower() != "vikings":
            self.write_local("[settlements] only available on a Viking.",
                             "#cc9933")
            return
        self._vsettle_capture = True
        self._vsettle_lines = []
        self.send_line("settlements")
        self.write_local("[settlements] reading the settlement list...",
                         "#55aacc")

    def _vsettle_finish(self):
        read = viking.parse_settlements(self._vsettle_lines)
        self._vsettle_capture = False
        self._vsettle_lines = []
        if not read:
            self.write_local("[settlements] nothing parsed (unexpected "
                             "format?) - the POI table is unchanged.",
                             "#cc9933")
            return
        before = set(viking.WORLD_POIS)
        viking.merge_settlements(read)
        added = sorted(set(viking.WORLD_POIS) - before)
        gone = sorted(before - set(viking.WORLD_POIS))
        self.write_local(
            f"[settlements] {len(read)} settlement(s) loaded - Go <name> "
            "now resolves them.", "#66cc66")
        if added:
            self.write_local("  new: " + ", ".join(added), "#66cc66")
        if gone:
            self.write_local("  gone: " + ", ".join(gone), "#cc9933")

    # ---- Viking mushroom-pouch trim (see viking.parse_vpouch) ----------
    def cmd_pouchtrim(self, _arg=""):
        """`Pouchtrim`: send `vpouch`, read it, then discard all but one
        of every T1 and T2 mushroom. T3+ is never touched."""
        if self.guild.lower() != "vikings":
            self.write_local("[pouchtrim] only available on a Viking.",
                             "#cc9933")
            return
        self._vpouch_capture = True
        self._vpouch_lines = []
        self.send_line("vpouch")
        self.write_local("[pouchtrim] reading the pouch...", "#55aacc")

    def _vpouch_finish(self):
        rows = viking.parse_vpouch(self._vpouch_lines)
        self._vpouch_capture = False
        self._vpouch_lines = []
        if not rows:
            self.write_local("[pouchtrim] nothing parsed (unexpected "
                             "format?) - nothing discarded.", "#cc9933")
            return
        # The tier is explicit so a bare name can never hit another tier's
        # copy of the same mushroom (the readout lists T2 before T1).
        cmds = [f"vpouch discard {name.lower()} t{tier}"
                for name, tier, count in rows if tier in (1, 2)
                for _ in range(count - 1)]
        if not cmds:
            self.write_local("[pouchtrim] no T1/T2 extras to discard.",
                             "#66cc66")
            return
        self.write_local(f"[pouchtrim] discarding {len(cmds)} extra T1/T2 "
                         "mushroom(s).", "#66cc66")
        for c in cmds + ["vpouch"]:
            self.send_line(c)

    def cmd_satchel(self, _arg=""):
        """`Satchel`: send `stashlist`, read it, then combine every five
        same-quality fragments into essences and essences into hearts,
        pulling only what combines, one `sta` per quality."""
        self._satchel_lines = []
        self.send_line("stashlist")
        self.write_local("[satchel] reading the satchel...", "#55aacc")

    def _satchel_scan_line(self, clean):
        if self._satchel_lines is None:
            return
        self._satchel_lines.append(clean)
        if "items in your satchel" not in clean \
                and len(self._satchel_lines) < 200:
            return
        counts = satchel.parse_stashlist(self._satchel_lines)
        self._satchel_lines = None
        if not counts:
            self.write_local("[satchel] nothing parsed (unexpected "
                             "format?) - nothing combined.", "#cc9933")
            return
        cmds, essences, hearts = satchel.plan(counts)
        if not cmds:
            self.write_local("[satchel] nothing to combine.", "#66cc66")
            return
        self.write_local(f"[satchel] making {essences} essence(s) and "
                         f"{hearts} heart(s) in {len(cmds)} commands.",
                         "#66cc66")
        for c in cmds:
            self.send_line(c)

    # ---- Viking livestock buyer (see viking.tagged_market_rows) ---------
    def cmd_herds(self, _arg=""):
        """`Herds`: read every lineage's livestock market in turn and buy
        all of every row carrying a {tag}. No cap or daler checks - the
        game refuses a buy with no room, counting animals on the road."""
        if self.guild.lower() != "vikings":
            self.write_local("[herds] only available on a Viking.",
                             "#cc9933")
            return
        self._herds_queue = list(viking.LIVESTOCK_MARKETS)
        self._herds_lines = []
        self._herds_sent = 0
        self.write_local("[herds] reading 13 livestock markets...",
                         "#55aacc")
        self.send_line(f"vlivestock market {self._herds_queue[0]}")

    def _herds_scan_line(self, clean):
        if not self._herds_queue:
            return
        self._herds_lines.append(clean)
        # Every market ends on its buy-help line; the cap is the backstop
        # for a reply that never shows one.
        if "Use vlivestock buy" not in clean \
                and len(self._herds_lines) < 80:
            return
        lineage = self._herds_queue.pop(0)
        for slot, qty, _tag in viking.tagged_market_rows(self._herds_lines):
            self.send_line(f"vlivestock buy {lineage} {slot} {qty}")
            self._herds_sent += 1
        self._herds_lines = []
        if self._herds_queue:
            self.send_line(f"vlivestock market {self._herds_queue[0]}")
            return
        self._herds_queue = None
        self.write_local(f"[herds] done - {self._herds_sent} buy(s) sent "
                         "for tagged rows.", "#66cc66")

    def viking_scan_line(self, clean):
        """While a `Vskills`, `Vsettlements` or `Pouchtrim` read is armed,
        accumulate the readout lines and finalize on the footer (or a safety
        line cap), then parse. Lines are still displayed normally - capture
        only reads them."""
        if self._vpouch_capture:
            self._vpouch_lines.append(clean)
            if "Total:" in clean or len(self._vpouch_lines) > 200:
                self._vpouch_finish()
            return
        if self._vsettle_capture:
            self._vsettle_lines.append(clean)
            # The list ends on its closing border; the cap is the backstop
            # for a reply that never shows one.
            if (len(self._vsettle_lines) > 6
                    and set(clean.strip()) <= set("-~* ")
                    and len(clean.strip()) > 20)                     or len(self._vsettle_lines) > 400:
                self._vsettle_finish()
            return
        if not self._vskills_capture:
            return
        self._vskills_lines.append(clean)
        if "Trees:" in clean or len(self._vskills_lines) > 120:
            self._vskills_finish()

    # ---- Viking mission-board read + best-pick advisor (Missionlist) ----
    def cmd_missionlist(self, arg=""):
        """`Missionlist`: send `vtrade prices` to get current market
        prices, then `vtrade stock` to get a trustworthy warehouse reading
        (the live WSTOCK/mip_trade_goods feed has been seen out of sync
        with actual stock), then `vmission list` to read the global
        mission board, then recommend which missions to accept for the
        highest total NET daler (reward minus the market value of the
        goods delivered) without exceeding stock or the remaining daily
        quota. `Missionlist top5` ignores the remaining quota (e.g. at
        5/5) and recommends the best 5 anyway - for testing or planning
        the next refresh."""
        if self.guild.lower() != "vikings":
            self.write_local("Missionlist is a Vikings guild command.",
                             "#cc9933")
            return
        arg = arg.strip().lower()
        if arg not in ("", "top5"):
            self.write_local(f"[missionlist] unknown arg '{arg}' - only "
                             "'top5' is recognized.", "#cc6666")
            return
        self._missionlist_top5 = arg == "top5"
        self._start_vtradeprices(self._missionlist_read_stock,
                                 "missionlist")

    def _start_vtradeprices(self, next_step, tag):
        """Send `vtrade prices` and arm its capture; `next_step` runs once
        the readout has been parsed (see _vtradeprices_scan_line). Shared
        first step of both Missionlist and VNlist (`tag` labels the status
        line accordingly)."""
        self._vtradeprices_capture = True
        self._vtradeprices_lines = []
        self._vtradeprices_next = next_step
        self.send_line("vtrade prices")
        self.write_local(f"[{tag}] reading market prices...", "#55aacc")

    def _vtradeprices_scan_line(self, clean):
        """While a `vtrade prices` capture is armed, accumulate the
        readout lines and finalize on the first border line after at
        least one price line (the table has no unique footer), or a
        safety line cap. Lines are still displayed normally."""
        if not self._vtradeprices_capture:
            return
        self._vtradeprices_lines.append(clean)
        seen_prices = bool(viking.parse_vtrade_prices(
            self._vtradeprices_lines))
        done = (seen_prices
                and not viking.VTRADE_PRICE_RE.match(clean)) \
            or len(self._vtradeprices_lines) > 60
        if not done:
            return
        self._vtrade_prices = viking.parse_vtrade_prices(
            self._vtradeprices_lines)
        self._vtradeprices_capture = False
        self._vtradeprices_lines = []
        next_step, self._vtradeprices_next = self._vtradeprices_next, None
        if next_step:
            next_step()

    def _bands_scan_line(self, clean):
        """Price bands for the Goods tab's sell/wait rules, from any
        `vtrade prices` table (typed or sent by Missionlist) and from any
        good's market overview ('[band 50-124]'). Each read refreshes only
        the goods it shows; the rest keep their last reading."""
        good = viking.parse_overview_good(clean)
        if good:
            self._overview_good = good
            return
        if getattr(self, "_overview_good", None):
            band = viking.parse_overview_band(clean)
            if band:
                self._store_bands({self._overview_good: band})
                self._overview_good = None
                return
        if "Current Market Prices" in clean:
            self._bands_lines = [clean]
            return
        lines = getattr(self, "_bands_lines", None)
        if lines is None:
            return
        lines.append(clean)
        if viking.VTRADE_BAND_RE.match(clean):
            return
        # the table has no footer: it ends on the first non-price line
        # after a price line
        if len(lines) <= 60 and not any(
                viking.VTRADE_BAND_RE.match(ln) for ln in lines):
            return
        self._bands_lines = None
        self._store_bands({g: b[1:] for g, b in
                           viking.parse_vtrade_bands(lines).items()})

    def _caps_scan_line(self, clean):
        """The per-good caps for the raid ranking, from any `vtrade stock`
        readout (typed or sent by Missionlist). Each readout replaces them
        all, so a cap taken off is dropped."""
        if "Warehouse Stock" in clean:
            self._caps_lines = []
            return
        if getattr(self, "_caps_lines", None) is None:   # also: #hotswap
            return
        self._caps_lines.append(clean)
        if "Daler:" not in clean:
            if len(self._caps_lines) > 80:      # not a stock readout after all
                self._caps_lines = None
            return
        self._raid_caps = viking.parse_vtrade_caps(self._caps_lines)
        self._caps_lines = None
        if self.viking_win is not None and self.viking_win.winfo_exists():
            self.viking_win.set_raid_caps(self._raid_caps)

    def _store_bands(self, new):
        """{good: (min, max)} -> the saved per-good bands, stamped now."""
        if not new:
            return
        now = time.time()
        self._vtrade_bands.update(
            {g: (lo, hi, now) for g, (lo, hi) in new.items()})
        try:
            paths.save_json(paths.viking_bands_file(self.mud),
                            {g: list(b) for g, b in
                             self._vtrade_bands.items()})
        except OSError as e:
            self.write_local(f"[goods] band save failed: {e}", "#cc6666")
        if self.viking_win is not None and self.viking_win.winfo_exists():
            self.viking_win.set_bands(self._vtrade_bands)

    def _load_viking_bands(self):
        """The saved bands, so the Goods tab has them from login on."""
        self._vtrade_bands = {}
        if self.guild.lower() != "vikings":
            return
        data, err = paths.load_json(paths.viking_bands_file(self.mud))
        if err or not isinstance(data, dict):
            return
        for g, b in data.items():
            if isinstance(b, list) and len(b) == 3 and                     all(isinstance(x, (int, float)) for x in b):
                self._vtrade_bands[g] = tuple(b)

    # ---- Goods button: fresh prices from `vtrade goods`, best sells ----
    # The mud stopped sending Guild.TradeGoods (none since 2026-11-15), so
    # TGOODS is rebuilt from the 14 `vtrade goods <city>` tables, pulled
    # fresh every time and hidden. It is replaced wholesale, never merged:
    # an old price is worse than none.
    GOODS_PULL_MS = 8000        # the whole pull, at most
    GOODS_IDLE_MS = 2500        # quiet after the last table line

    def cmd_goods(self, _arg=""):
        """The Goods button: read every hold's prices (and the bands, off
        `vtrade prices`), then open the best-sells popup."""
        if self.guild.lower() != "vikings":
            self.write_local("[goods] only available on a Viking.",
                             "#cc9933")
            return
        self._goods_pulling = True
        self._goods_hold = None
        self._goods_done = set()
        self._goods_pulled = {}
        self._goods_timer_restart(self.GOODS_PULL_MS)
        self.write_local(f"[goods] reading prices from all "
                         f"{len(viking.HOLD_CITIES)} settlements...",
                         "#55aacc")
        echo, self.echo_on = self.echo_on, False
        try:
            self.send_line("vtrade prices", gated=False)
            for city in viking.HOLD_CITIES.values():
                self.send_line(f"vtrade goods {viking.city_word(city)}",
                               gated=False)
        finally:
            self.echo_on = echo

    def _goods_timer_restart(self, ms):
        job = getattr(self, "_goods_job", None)
        if job is not None:
            self.root.after_cancel(job)
        self._goods_job = self.root.after(ms, self._goods_finish)

    def _goods_swallows(self, clean):
        """A table line while the Goods pull runs: hidden, not shown."""
        return self._goods_pulling and clean.startswith("-~*")

    def _goods_scan_line(self, clean):
        if not self._goods_swallows(clean):
            return
        hid = viking.goods_header_hold(clean)
        if hid is not None:
            self._goods_hold = hid
        hid = self._goods_hold
        if hid is None:
            return
        row = viking.parse_goods_row(clean)
        if row:
            self._goods_pulled.setdefault(hid, {})[row[0]] = row[1:]
        elif viking.GOODS_FOOTER in clean:
            self._goods_done.add(hid)
            self._goods_hold = None
            if len(self._goods_done) == len(viking.HOLD_CITIES):
                self._goods_finish()
                return
        self._goods_timer_restart(self.GOODS_IDLE_MS)

    def _goods_finish(self):
        if not self._goods_pulling:
            return
        self._goods_pulling = False
        job, self._goods_job = getattr(self, "_goods_job", None), None
        if job is not None:
            self.root.after_cancel(job)
        tgoods = viking.goods_tgoods(self._goods_pulled)
        self.viking_state["TGOODS"] = tgoods
        if self.viking_win is not None and self.viking_win.winfo_exists():
            self.viking_win.update_state(self.viking_state,
                                         {"TGOODS": tgoods})
        if not self._goods_pulled:
            self.write_local("[goods] no market prices came back from "
                             "`vtrade goods` - nothing to show.", "#cc6666")
            return
        self._goods_popup()

    def _goods_popup(self):
        """Best sells off the fresh prices (viking.popup_sections, the
        same sections as the Goods tab's All view).
        Deals, Not optimal and Best at Midgard rows are buttons that
        dispatch the cart and close the popup; Holding back is shown for
        reference."""
        old = getattr(self, "_goods_win", None)
        if old is not None and old.winfo_exists():
            old.destroy()
        sell_pct = self.setting("trade_sell_pct") or viking.SELL_PCT_MAX
        band_pct = self.setting("trade_band_pct") or viking.SELL_BAND_PCT
        sec = viking.popup_sections(
            self.viking_state, self._vtrade_bands,
            self.setting("trade_hold_goods") or viking.DEFAULT_HOLD_GOODS,
            sell_pct, band_pct,
            self.setting("trade_midgard_margin")
            or viking.MIDGARD_MARGIN_PCT)
        bg = "#0c0c12"
        win = tk.Toplevel(self.root)
        win.title("Goods")
        win.configure(bg=bg)
        self._track_popup(win, "goods")
        self._goods_win = win

        def label(text, fg, bold=False):
            tk.Label(win, text=text, bg=bg, fg=fg, anchor="w",
                     justify="left",
                     font=self.small_bold if bold else self.small_font
                     ).pack(fill="x", padx=8)

        def send(cmd):
            # a click is the player at the keyboard: reset/release deadman
            # the same way Enter does (on_enter).
            self.last_manual = time.time()
            if self.deadman_tripped:
                self.deadman_tripped = False
                self.write_local("*** Deadman released ***", "#66cc66")
            self.send_line(cmd, manual=True)
            win.destroy()

        def rows(title, note, items, act):
            label(title + note, "#d79030", bold=True)
            if not items:
                label("  Nothing.", "#888899")
            for r in items:
                text = viking.goods_popup_label(r)
                if act:
                    btn = tk.Button(win, text=text, anchor="w",
                                    font=self.small_font, bg="#222236",
                                    fg="#cccccc", relief="flat")
                    btn.configure(command=lambda c=viking.dispatch_command(r):
                                  send(c))
                    btn.pack(fill="x", padx=8, pady=1)
                else:
                    label("  " + text, "#cccccc")
                if r.get("reason") or r.get("alt"):
                    label("      " + (r.get("reason") or
                                      f"for standing - {r['alt'][0]} pays "
                                      f"{r['alt'][1] - r['daler']:,} more"),
                          "#888899")

        deals = sec["deals"]
        label(f"Best sells   {sum(r['daler'] for r in deals):,} daler on "
              f"the table   ({len(self._goods_pulled)}/"
              f"{len(viking.HOLD_CITIES)} holds priced, sales of "
              f"{viking.POPUP_MIN_DALER:,}+ daler only)", "#cccccc", True)
        if not self._vtrade_bands:
            label("Bands unknown - nothing qualifies as a deal",
                  "#cc9933")
        rows("Deals", f"   (>={sell_pct}% of max, band >={band_pct}%)",
             deals, True)
        if sec["not_optimal"]:
            rows("Not optimal", "   (sells, but misses a Deal rule)",
                 sec["not_optimal"], True)
        if sec["standing"]:
            note = viking.standing_note(self.viking_state,
                                        viking.STANDING_HOLD)
            rows(f"Best at {viking.HOLD_NAMES[viking.STANDING_HOLD]}",
                 "   for standing" + (f" · {note}" if note else ""),
                 sec["standing"], True)
        if sec["held"]:
            rows("Holding back", "   (setting: trade_hold_goods)",
                 sec["held"], False)

    def _missionlist_read_stock(self):
        """Step 2 of Missionlist: read the warehouse via `vtrade stock`."""
        self._vtradestock_capture = True
        self._vtradestock_lines = []
        self.send_line("vtrade stock")
        self.write_local("[missionlist] reading warehouse stock...",
                         "#55aacc")

    def _vtradestock_finish(self):
        self._vtrade_stock = viking.parse_vtrade_stock(
            self._vtradestock_lines)
        self._vtradestock_capture = False
        self._vtradestock_lines = []
        self._missionlist_capture = True
        self._missionlist_lines = []
        self.send_line("vmission list")
        self.write_local("[missionlist] reading the mission board...",
                         "#55aacc")

    def _missionlist_finish(self):
        missions, used, maxq = viking.parse_mission_board(
            self._missionlist_lines)
        self._missionlist_capture = False
        self._missionlist_saw_board = False
        self._missionlist_lines = []
        if not missions:
            self.write_local("[missionlist] no missions parsed (unexpected "
                             "format?).", "#cc9933")
            return
        if self._missionlist_top5:
            remaining, left_txt = 5, "top5 override"
        else:
            remaining = max(0, maxq - used)
            left_txt = f"{remaining} left"
        if remaining == 0:
            self._mission_picks = []
            self.update_info()
            self.write_local(
                f"[missionlist] quota {used}/{maxq} - none left until "
                "refresh (use `Missionlist top5` to see picks anyway).",
                "#cc9933")
            return
        prices = {**self._vtrade_prices,
                  **viking.best_sell_prices(self.viking_state)}
        for m in missions:
            m["net"] = m["daler"] - viking.goods_value(
                m["requirements"], prices)
        viking.apply_rep_weights(missions,
                                 self.setting("mission_rep_weights"))
        stock = self._vtrade_stock
        chosen, net, rep = viking.best_mission_picks(
            missions, stock, remaining)
        self._mission_picks = sorted(chosen, key=lambda m: -m["net"])
        self.update_info()
        if not chosen:
            self.write_local(
                f"[missionlist] quota {used}/{maxq} ({left_txt}) - "
                "no mission is fully covered by current stock (or none "
                "pays more than its goods are worth).", "#cc9933")
            return
        self.write_local(
            f"[missionlist] quota {used}/{maxq} ({left_txt}) - best "
            f"{len(chosen)}-mission pick: {net} net daler + {rep} rep "
            "- see the info pane.", "#66cc66")

    def _mission_fulfilled(self, mid):
        """A `vmission fulfill <id>` was just sent (see MISSION_FULFILL_RE
        in _raw_send) - drop that mission from the info-pane recommendation
        if it's one of ours."""
        before = len(self._mission_picks)
        self._mission_picks = [m for m in self._mission_picks
                               if m["id"] != mid]
        if len(self._mission_picks) != before:
            self.update_info()

    def _missionlist_scan_line(self, clean):
        """While a `Missionlist` read is armed, accumulate the `vtrade
        stock` readout first (finalizing on its footer Daler: line, then
        chaining into `vmission list`), then the `vmission list` readout
        (finalizing on its footer Quota: line), each with a safety line
        cap, then parse + recommend. Lines are still displayed normally -
        capture only reads them.

        `vmission list` (and `vmission newbie`) may now prepend the newbie
        errand board before the 'Global Mission Board' section. We ignore all
        lines until that banner appears so `_missionlist_lines` only ever
        contains the regular mission board - identical to the old output."""
        if self._vtradestock_capture:
            self._vtradestock_lines.append(clean)
            if "Daler:" in clean or len(self._vtradestock_lines) > 60:
                self._vtradestock_finish()
            return
        if not self._missionlist_capture:
            return
        if not self._missionlist_saw_board:
            if "Global Mission Board" in clean:
                self._missionlist_saw_board = True
                self._missionlist_lines.append(clean)
            return
        self._missionlist_lines.append(clean)
        # Cap sized for the post-trade-expansion board (~40 missions x ~7
        # lines observed 2026-07-09); the old 200 cut the capture off
        # before the Quota: footer.
        if "Quota:" in clean or len(self._missionlist_lines) > 600:
            self._missionlist_saw_board = False
            self._missionlist_finish()

    # ---- Viking newbie-errand board read + best-pick advisor (VNlist) --
    def cmd_vnlist(self, arg):
        """`VNlist [metric]`: send `vtrade prices` then `vmission newbie`
        and read the newbie errand board, then recommend the
        highest-`metric` errands up to the remaining daily quota. `metric`
        is 'daler' (default - the NET value: daler plus the market value
        of the goods awarded) or one of the trade goods newbie errands pay
        out in (see viking.NEWBIE_METRICS) - unlike Missionlist's paid
        missions, newbie errands cost no warehouse goods to accept, so
        there's nothing to conflict over and no stock to read first. Add
        'top5' (e.g. `VNlist top5`, `VNlist iron top5`) to ignore the
        remaining quota and recommend the best 5 anyway."""
        if self.guild.lower() != "vikings":
            self.write_local("VNlist is a Vikings guild command.",
                             "#cc9933")
            return
        words = arg.strip().lower().split()
        top5 = "top5" in words
        words = [w for w in words if w != "top5"]
        metric = words[0] if words else "daler"
        if metric == "clear":
            self._newbie_picks = []
            self.update_info()
            self.write_local("[vnlist] cleared the newbie errand picks.",
                             "#ffcc44")
            return
        if metric not in viking.NEWBIE_METRICS:
            self.write_local(
                f"[vnlist] unknown metric '{metric}' - one of "
                f"{', '.join(viking.NEWBIE_METRICS)}, plus optional "
                "'top5'.", "#cc6666")
            return
        self._vnlist_metric = metric
        self._vnlist_top5 = top5
        self._start_vtradeprices(self._vnlist_read_board, "vnlist")

    def _vnlist_read_board(self):
        """Step 2 of VNlist: read the newbie errand board."""
        self._vnlist_capture = True
        self._vnlist_lines = []
        self.send_line("vmission newbie")
        self.write_local("[vnlist] reading the newbie errand board...",
                         "#55aacc")

    def _vnlist_finish(self):
        missions, used, maxq = viking.parse_newbie_board(self._vnlist_lines)
        self._vnlist_capture = False
        self._vnlist_lines = []
        if not missions:
            self.write_local("[vnlist] no newbie errands parsed "
                             "(unexpected format?).", "#cc9933")
            return
        if self._vnlist_top5:
            remaining, left_txt = 5, "top5 override"
        else:
            remaining = max(0, maxq - used)
            left_txt = f"{remaining} left"
        if remaining == 0:
            self._newbie_picks = []
            self.update_info()
            self.write_local(
                f"[vnlist] quota {used}/{maxq} - none left until "
                "refresh (use `VNlist top5` to see picks anyway).",
                "#cc9933")
            return
        prices = {**self._vtrade_prices,
                  **viking.best_sell_prices(self.viking_state)}
        for m in missions:
            m["net"] = m["daler"] + viking.goods_value(
                m["goods"], prices)
        metric = self._vnlist_metric
        chosen, total_metric, total_daler = viking.best_newbie_picks(
            missions, remaining, metric)
        self._newbie_picks = chosen
        self.update_info()
        if not chosen:
            self.write_local(f"[vnlist] quota {used}/{maxq} ({left_txt}) "
                             "- no newbie errands available.", "#cc9933")
            return
        metric_txt = (f"{total_metric} net daler" if metric == "daler" else
                      f"{total_metric} {metric} + {total_daler} daler")
        self.write_local(
            f"[vnlist] quota {used}/{maxq} ({left_txt}) - best "
            f"{len(chosen)}-errand pick by {metric}: {metric_txt} - see "
            "the info pane.", "#66cc66")

    def _newbie_fulfilled(self, mid):
        """A `vmission newbie accept <id>` was just sent (see
        NEWBIE_ACCEPT_RE in _raw_send) - drop that errand from the
        info-pane recommendation if it's one of ours."""
        before = len(self._newbie_picks)
        self._newbie_picks = [m for m in self._newbie_picks
                              if m["id"] != mid]
        if len(self._newbie_picks) != before:
            self.update_info()

    def _vnlist_scan_line(self, clean):
        """While a `VNlist` read is armed, accumulate the `vmission
        newbie` readout lines and finalize on the footer Quota: line (or
        a safety line cap - the newbie board runs much longer than the
        paid mission board), then parse + recommend. Lines are still
        displayed normally - capture only reads them."""
        if not self._vnlist_capture:
            return
        self._vnlist_lines.append(clean)
        if "Quota:" in clean or len(self._vnlist_lines) > 1000:
            self._vnlist_finish()

    def cmd_mob(self, arg):
        """`Scan` -> DB count; `Scan area` -> mobs scanned in this room's
        area; `Scan <word>` -> the full saved scan of the mob(s) in this
        room (see mobdb.room_scans for how <word> narrows)."""
        if self.mapdb is None:
            self.write_local("[mob] sqlite map backend not loaded.",
                             "#cc6666")
            return
        q = arg.strip()
        if not q:
            self.write_local(f"[mob] {self.mapdb.mob_count()} mobs in the "
                             "database. Scan <mob> / Scan area.", "#55aacc")
            return
        area = self._scan_area()
        if q.lower() == "area":
            self._scan_list_area(area)
            return
        if not getattr(self, "_gmcp_room_seen", False):
            self.write_local("[mob] no room mob list from GMCP yet - step "
                             "out and back in.", "#cc9933")
            return
        # _gmcp_room_monsters, not _gmcp_room_mob_names: Room.Death drains
        # only the former, so a dead mob drops out of it.
        room = list(getattr(self, "_gmcp_room_monsters", {}))
        found = mobdb.room_scans(self.mapdb.scanned_mobs(area), room, q)
        if not found:
            self.write_local(f"[mob] no scanned mob in this room matches "
                             f"'{q}'.", "#cc9933")
            self._scan_list_area(area)
            return
        for r in found:
            for i, line in enumerate(mobdb.format_scan(r)):
                self.write_local(line, "#ccccff" if i == 0 else "#8899aa")

    def _scan_area(self):
        """This room's area name: the map's (what vscan saves are filed
        under), else GMCP Room.Info's, else None."""
        name = self._area_name(self._bot_area_of(self._sql_cur_vnum))
        if name != "?":
            return name
        return getattr(self, "gmcp_room_area", None) or None

    def _scan_list_area(self, area):
        if not area:
            self.write_local("[mob] this room's area is unknown.", "#cc9933")
            return
        rows = self.mapdb.scanned_mobs(area)
        if not rows:
            self.write_local(f"[mob] nothing scanned in {area} yet.",
                             "#cc9933")
            return
        self.write_local(f"[mob] {len(rows)} scanned in {area}:")
        for r in rows:
            cls = r["class"]
            self.write_local(
                f"  {r['name']}"
                + (f"  {r['race']}" if r["race"] else "")
                + (f"  class {cls:,}" if isinstance(cls, int) else "")
                + ("  aggr" if r["aggressive"] else "")
                + (f"  [{r['vnum']}]" if r["vnum"] is not None else ""))

    # ---- Mob database (vscan1 capture, see mobdb.py) -------------------
    def vscan_scan_line(self, clean):
        """Accumulate a vscan1 `[[ ... ]]` box and finalize it into the mob
        DB when it ends (the Miscellaneous 'Peaceable:' line). Non-box lines
        clear the buffer, so help `[[ ... ]]` boxes (no Peaceable) are
        dropped harmlessly."""
        inner = mobdb.box_inner(clean)
        if inner is None:
            self._vscan_buf = []
            return
        self._vscan_buf.append(clean)
        if len(self._vscan_buf) > 80:            # runaway guard
            self._vscan_buf = self._vscan_buf[-80:]
        if inner.startswith("Peaceable:"):
            buf, self._vscan_buf = self._vscan_buf, []
            self._vscan_finalize(buf)

    def _vscan_finalize(self, box):
        mob = mobdb.parse_vscan(box)
        if not mob:                              # not a mob box (e.g. help)
            return
        if self.mapdb is None:
            return
        area_id, area_name, coder = None, "", ""
        v = self._sql_cur_vnum
        if v is not None:
            row = self.mapdb.get_room(v)
            if row is not None and row["area_id"] is not None:
                area_id = row["area_id"]
                a = self.mapdb.conn.execute(
                    "SELECT name, author FROM areas WHERE area_id=?",
                    (area_id,)).fetchone()
                if a:
                    area_name, coder = a["name"], (a["author"] or "")
        if not area_name:
            self.write_local(
                f"[mob] '{mob['name']}' scanned but area unknown - rate the "
                "room (move/#map rate) then re-scan to file it.", "#cc9933")
            return
        added = self.mapdb.upsert_mob(
            mob, area_id, area_name, self.character,
            time.strftime("%Y-%m-%d %H:%M:%S"), vnum=v)
        self.write_local(
            f"[mob {'added' if added else 'updated'}: {mob['name']} @ "
            f"{area_name}"
            + (f" [{coder}]" if coder else "")
            + f"  (db {self.mapdb.mob_count()})]", "#66cc66")

    # --- field self-diagnosis (spec 5.1) ---
    def check_required_fields(self):
        """Guild layers declare required statline fields, e.g.
          "mip_required": [{"field": "blur_portal", "within": 30,
                            "hint": "set hpbar format to include
                                     B:/P:"}]
        If the field never appears within N seconds of combat
        activity, raise a ONE-TIME warning in the info pane."""
        reqs = self.cascade.get("mip_required", []) or []
        if not reqs:
            return
        now = time.time()
        if not hasattr(self, "_combat_seen_at"):
            self._combat_seen_at = now
        for r in reqs:
            field = r.get("field", "")
            within = r.get("within", 30)
            if not field or field in self._warned_fields:
                continue
            have = bool(getattr(self, field, None)) or \
                field in self.vars or field in self.vitals
            if have:
                self._warned_fields.add(field)   # satisfied: stop
                continue
            if now - self._combat_seen_at > within:
                hint = r.get("hint", "check mud-side hpbar settings")
                self.status_note(field,
                                 f"MIP field '{field}' never seen - "
                                 f"{hint}")

    # ------------------------------------------------ 1-second tick
    @staticmethod
    def fmt_mmss(seconds):
        seconds = int(seconds)
        if seconds >= 3600:
            return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:" \
                   f"{seconds % 60:02d}"
        return f"{seconds // 60}:{seconds % 60:02d}"

    # ------------------------------------------------ reminders
    # A persistent, cross-mud/cross-character timer. Reminders live in a
    # single shared reminders.json (see paths.REMINDERS_FILE); set one on
    # any character and it fires in whatever client is open when it comes
    # due - surviving logins, character switches and relaunches. Each tick
    # claims due reminders atomically (update_json re-reads fresh, so only
    # the one client that actually removes a reminder announces it; no
    # double-fire across simultaneously-open clients).
    _DUR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([smh])", re.I)

    @staticmethod
    def _parse_duration(text):
        """'5m', '30s', '2h', '1h30m', or a bare number (minutes) ->
        seconds. Decimals are allowed ('3.67' = 3m40s, '1.5h').
        Returns (seconds, rest_of_text) or (None, None)."""
        text = text.strip()
        m = re.match(r"(\d+(?:\.\d+)?)(?![smh\d:.])", text)
        if m:                                  # bare number = minutes
            secs = int(round(float(m.group(1)) * 60))
            if secs <= 0:
                return None, None
            return secs, text[m.end():].strip()
        total, i, mult = 0.0, 0, {"s": 1, "m": 60, "h": 3600}
        for tok in MudClient._DUR_RE.finditer(text):
            if tok.start() != i:               # non-duration char hit
                break
            total += float(tok.group(1)) * mult[tok.group(2).lower()]
            i = tok.end()
        secs = int(round(total))
        if secs <= 0:
            return None, None
        return secs, text[i:].strip()

    @staticmethod
    def _fmt_dur(secs):
        secs = int(round(secs))
        if secs < 0:
            secs = 0
        d, rem = divmod(secs, 86400)
        h, rem = divmod(rem, 3600)
        m, s = divmod(rem, 60)
        if d:
            return f"{d}d{h:02d}h"
        if h:
            return f"{h}h{m:02d}m"
        if m:
            return f"{m}m{s:02d}s"
        return f"{s}s"

    def _reminder_cmd(self, arg, list_only=False):
        arg = arg.strip()
        if list_only or not arg or arg.lower() == "list":
            self._reminder_list()
            return
        low = arg.lower()
        if low == "clear" or low == "clear all" or low == "clearall":
            n = [0]

            def wipe(d):
                n[0] = len(d.get("reminders", []))
                d["reminders"] = []
            paths.update_json(paths.REMINDERS_FILE, wipe,
                              {"reminders": [], "next_id": 1})
            self._reminders_mtime = None
            self.write_local(f"[reminder] cleared {n[0]} reminder(s).",
                             "#ffcc44")
            return
        if low in ("clear expired", "clearexpired"):
            gone = [0]

            def drop_expired(d):
                keep = [r for r in d.get("reminders", [])
                        if not r.get("expired_at")]
                gone[0] = len(d.get("reminders", [])) - len(keep)
                d["reminders"] = keep
            paths.update_json(paths.REMINDERS_FILE, drop_expired,
                              {"reminders": [], "next_id": 1})
            self._reminders_mtime = None
            self.write_local(f"[reminder] cleared {gone[0]} expired.",
                             "#ffcc44")
            return
        m = re.match(r"(?:clear|del|delete|cancel|rm)\s+(\d+)$", low)
        if m:
            rid = int(m.group(1))
            hit = [False]

            def drop(d):
                keep = [r for r in d.get("reminders", [])
                        if r.get("id") != rid]
                hit[0] = len(keep) != len(d.get("reminders", []))
                d["reminders"] = keep
            paths.update_json(paths.REMINDERS_FILE, drop,
                              {"reminders": [], "next_id": 1})
            self._reminders_mtime = None
            self.write_local(
                f"[reminder] {'removed' if hit[0] else 'no'} #{rid}.",
                "#ffcc44")
            return

        repeat = 0
        if low.startswith("every "):
            arg = arg[6:].strip()
        secs, text = self._parse_duration(arg)
        if secs is None:
            self.write_local(
                "Usage: Reminder <time> <text>   (e.g. Reminder 5m buff "
                "wore off, Reminder 3.67 = 3m40s, Reminder 1h30m reboot "
                "soon).  "
                "Reminder every <time> <text> repeats.  "
                "Reminder = list, Reminder clear [<id>|all|expired].",
                "#cc6666")
            return
        if low.startswith("every "):
            repeat = secs
        if not text:
            text = "(reminder)"
        due = time.time() + secs
        new = [None]

        def add(d):
            rid = d.get("next_id", 1)
            d["next_id"] = rid + 1
            rec = {"id": rid, "due": due, "set_at": time.time(),
                   "text": text, "set_by": self.character, "mud": self.mud}
            if repeat:
                rec["repeat"] = repeat
            d.setdefault("reminders", []).append(rec)
            new[0] = rid
        paths.update_json(paths.REMINDERS_FILE, add,
                          {"reminders": [], "next_id": 1})
        self._reminders_mtime = None
        rpt = f", repeating every {self._fmt_dur(secs)}" if repeat else ""
        self.write_local(
            f"[reminder #{new[0]}] in {self._fmt_dur(secs)}{rpt}: {text}",
            "#ffcc44")

    def _reminder_list(self):
        data, err = paths.load_json(paths.REMINDERS_FILE,
                                    {"reminders": [], "next_id": 1})
        if err:
            self.write_local(f"[reminder] {err}", "#cc6666")
            return
        rems = sorted(data.get("reminders", []),
                      key=lambda r: (1 if r.get("expired_at") else 0,
                                     r.get("due", 0)))
        if not rems:
            self.write_local("[reminder] none set.", "#ffcc44")
            return
        now = time.time()
        self.write_local("Reminders (shared across all characters):",
                         "#ffcc44")
        for r in rems:
            rpt = (f" (every {self._fmt_dur(r['repeat'])})"
                   if r.get("repeat") else "")
            by = r.get("set_by", "")
            tag = f" [{by}]" if by and by != self.character else ""
            when = (f"expired {self._fmt_dur(now - r['expired_at'])} ago"
                    if r.get("expired_at")
                    else f"in {self._fmt_dur(r.get('due', 0) - now)}")
            self.write_local(
                f"  #{r.get('id')}  {when}{rpt}{tag}: "
                f"{r.get('text', '')}", "#ffcc44")

    _LAST_SEEN_EVERY = 60      # seconds between last_seen refreshes
    _EXPIRED_KEEP = 3600       # a fired reminder stays visible this long

    def _reminder_age(self, r, now):
        """'set 2d ago, due 31h ago' - as much of it as the record supports.
        Reminders written before set_at existed simply omit that half."""
        parts = []
        sa = r.get("set_at")
        if isinstance(sa, (int, float)):
            parts.append("set %s ago" % self._fmt_dur(now - sa))
        parts.append("due %s ago" % self._fmt_dur(now - r.get("due", now)))
        return ", ".join(parts)

    def _announce_missed(self, missed, now):
        """The block for reminders that came due while EVERY client was
        closed. Shown once, on the first poll of a session (which lands
        just after connect, since connect() runs a second before the first
        tick). They are already claimed and removed by then, exactly like
        any other fired reminder - the block is the only notice, by
        request."""
        self.write_local("Reminders missed while you were away:", "#ffcc44")
        for r in sorted(missed, key=lambda x: x.get("due", 0)):
            by = r.get("set_by", "")
            tag = f"  [{by}]" if by and by != self.character else ""
            self.write_local(
                f"  #{r.get('id')}  {r.get('text', '')}"
                f"   ({self._reminder_age(r, now)}){tag}", "#ffcc44")

    def _touch_last_seen(self, now):
        """Record that a client was alive. Written at most every
        _LAST_SEEN_EVERY seconds: the file is shared, and rewriting it once
        a second would be pointless I/O. The cost of the coarseness is that
        a reminder due in the last minute before a crash may be reported as
        missed rather than fired - the harmless direction."""
        if now - self._last_seen_written < self._LAST_SEEN_EVERY:
            return
        self._last_seen_written = now

        def stamp(d):
            d["last_seen"] = now
        paths.update_json(paths.REMINDERS_FILE, stamp,
                          {"reminders": [], "next_id": 1})
        self._reminders_mtime = None       # our own write; re-read next tick

    def _reminders_set_cache(self, rems):
        """Adopt a fresh reminder list. The tick only redraws the pane while
        the list is non-empty, so the change TO empty (cleared on another
        client, or the last expired one purged) must redraw here or the old
        line stays on screen indefinitely."""
        was = bool(self._reminders_cache)
        self._reminders_cache = rems
        if was and not rems:
            self.update_info()

    def _poll_reminders(self, now):
        try:
            mtime = os.path.getmtime(paths.REMINDERS_FILE)
        except OSError:
            return                              # no reminders.json yet
        first = self._reminders_first_poll
        if first:
            data, err = paths.load_json(
                paths.REMINDERS_FILE, {"reminders": [], "next_id": 1})
            self._last_seen_at_start = (
                None if err else data.get("last_seen"))
            self._reminders_first_poll = False
        if mtime != self._reminders_mtime:
            data, err = paths.load_json(
                paths.REMINDERS_FILE, {"reminders": [], "next_id": 1})
            if err:
                return                          # leave a hand-edit alone
            self._reminders_set_cache(data.get("reminders", []))
            self._reminders_mtime = mtime
        # An expired entry satisfies `due <= now` for the whole hour it is
        # retained, so it must be excluded here or the claim pass - and its
        # file write - would run on every one-second tick until it is purged.
        due_now = any(r.get("due", 0) <= now and not r.get("expired_at")
                      for r in self._reminders_cache)
        purge_due = any(
            r.get("expired_at")
            and now - r["expired_at"] >= self._EXPIRED_KEEP
            for r in self._reminders_cache)
        if not due_now and not purge_due:
            return
        fired = []
        # Whether a reminder LAPSED while every client was shut has to be
        # decided in here, not after: a missed one is dropped outright
        # (it gets the login list instead of a pane entry,
        # by design), while a normal fire is retained as expired.
        seen_at_start = self._last_seen_at_start
        can_miss = first and isinstance(seen_at_start, (int, float))

        def claim(d):
            keep = []
            for r in d.get("reminders", []):
                if r.get("expired_at"):
                    if now - r["expired_at"] < self._EXPIRED_KEEP:
                        keep.append(r)      # still within its hour
                    continue                # otherwise: purged
                if r.get("due", 0) <= now:
                    fired.append(r)
                    if r.get("repeat"):         # reschedule repeaters
                        nxt = dict(r)
                        nxt["due"] = now + r["repeat"]
                        keep.append(nxt)
                    elif not (can_miss and r.get("due", 0) > seen_at_start):
                        # Fired with a client watching: keep it on the list,
                        # marked, so a banner that scrolled past in a combat
                        # window is still recoverable for an hour.
                        done = dict(r)
                        done["expired_at"] = now
                        keep.append(done)
                else:
                    keep.append(r)
            d["reminders"] = keep
        paths.update_json(paths.REMINDERS_FILE, claim,
                          {"reminders": [], "next_id": 1})
        # refresh the cache to the post-fire state and adopt our own write's
        # mtime - so the info-pane display drops fired (non-repeat) reminders
        # immediately instead of showing them until the next external change.
        data, err = paths.load_json(
            paths.REMINDERS_FILE, {"reminders": [], "next_id": 1})
        if not err:
            self._reminders_set_cache(data.get("reminders", []))
        try:
            self._reminders_mtime = os.path.getmtime(paths.REMINDERS_FILE)
        except OSError:
            self._reminders_mtime = None
        # A reminder is MISSED only if it came due after the last moment a
        # client was known to be alive - i.e. while everything was closed.
        # Without a last_seen (a first run, or a hand-cleared file) nothing
        # can be called missed, so they all announce normally.
        # Only the FIRST poll can discover a miss: a later fire happened
        # with this client running, by definition. Classifying on every poll
        # would also misfire, since last_seen is up to a minute stale.
        seen = self._last_seen_at_start
        missed = ([r for r in fired if r.get("due", 0) > seen]
                  if first and isinstance(seen, (int, float)) else [])
        if missed:
            self._announce_missed(missed, now)
        for r in fired:
            if r not in missed:
                self._announce_reminder(r)

    def _announce_reminder(self, r):
        txt = r.get("text", "(reminder)")
        by = r.get("set_by", "")
        tag = f" [set on {by}]" if by and by != self.character else ""
        # Make it loud: blank line, a full bar of slashes, the message, the
        # bar again, then a trailing blank line.
        bar = "/" * 60
        self.write_local("", "#ffcc44")
        self.write_local(bar, "#ffcc44")
        self.write_local(f"REMINDER{tag}: {txt}", "#ffcc44")
        self.write_local(bar, "#ffcc44")
        self.write_local("", "#ffcc44")
        play_sound(self.setting("tell_sound", "beep"))

    # Attributes added after a build shipped, and the shape a dict must
    # have. #hotswap swaps the class but never re-runs __init__, so a
    # session started on an older build is missing the new ones - and a
    # dict whose SHAPE changed is present but WRONG, which is worse.
    _HOTSWAP_DEFAULTS = (
        ("powers", dict), ("_bab_queue", list), ("_necro_follower", str),
        ("taken", lambda: {"rounds": 0, "damage": 0}),
        ("_cstats_prev", lambda: None), ("_cstats_pending", lambda: False),
        ("_cstats_sent_at", lambda: 0.0),
        ("_powers_pending", lambda: False), ("_powers_seen_row", lambda: False),
        ("_powers_polled_at", lambda: 0.0), ("_powers_sent_at", lambda: 0.0),
        ("_sz_restore", lambda: None), ("_sz_restore_at", lambda: 0.0),
        ("_sz_noted_at", lambda: None), ("_dmg_burst", lambda: False),
        ("_map_debug", lambda: False), ("_rounds_at_end", lambda: 0),
        ("_round_carry", dict), ("_stash_enemy", lambda: ""),
        ("_stash_at", lambda: 0.0),
        # Added 2026-09-20 with _combat_stale_check. The read site guards
        # with getattr too, but this list is the project's answer to
        # "guarding each read site individually kept missing the next one".
        ("_last_damage_t", lambda: 0.0),
        ("_dmg_line_seen", lambda: False),
        ("_gmcp_rounds", lambda: False),
        ("_last_kill_name", str), ("_last_kill_at", lambda: 0.0),
        ("_gmcp_room_items", set), ("_gmcp_room_monsters", dict),
        ("_gmcp_room_mob_names", dict),
        ("_gmcp_room_seen", lambda: False),
        ("_glance_due", lambda: None), ("_merc_line_held", str),
        ("_mapfind_due", lambda: None),
        ("_chaossea_floor_wants", list),
        # Added 2026-09-15 with the Guild.Map handler. Without it a
        # hotswapped instance raises on the first `pos` packet, and an
        # exception in the packet loop stops tick being rescheduled -
        # which looks exactly like a frozen client.
        ("_viking_map_dims", dict), ("_viking_last_cell", lambda: None),
        ("_vsettle_capture", lambda: False), ("_vsettle_lines", list),
        ("_vpouch_capture", lambda: False), ("_vpouch_lines", list),
        ("_satchel_lines", lambda: None),
        ("_herds_queue", lambda: None), ("_herds_lines", list),
        ("_herds_sent", int),
        ("craft_win", lambda: None), ("craft_state", craft.new_state),
        ("_craft_announced", set), ("_kill_pending", list),
        ("_craft_dirty", lambda: False),
        ("_xp_seen", lambda: None), ("_xp_jump", int),
        ("kill_win", lambda: None), ("_fight_t0", lambda: None),
        ("_fight_end", lambda: None), ("_party_fight", lambda: False),
        ("_last_tick_error", lambda: None),
        ("_cart_cd_until", lambda: None),
        ("_viking_voyage", dict), ("_voyage_due", lambda: None),
        ("_viking_campaign", dict), ("_campaign_due", lambda: None),
        ("_viking_gmcp_window", dict),
        ("_bands_lines", lambda: None), ("_vtrade_bands", dict),
        ("_goods_pulling", lambda: False), ("_goods_hold", lambda: None),
        ("_goods_done", set), ("_goods_pulled", dict),
        ("_goods_job", lambda: None), ("_goods_win", lambda: None),
        ("_settler_line", lambda: None),
        ("_ships_at", lambda: None), ("_raid_line", lambda: None),
        ("_cube_on", lambda: False), ("_cube_job", lambda: None),
        ("_cube_map", lambda: None), ("_cube_last", lambda: None),
        ("_cube_pending", lambda: None), ("_cube_fought", lambda: False),
        ("_cube_combat_end", float), ("_cube_arrived", float),
        ("_cube_fight_t0", float), ("_cube_wait_t0", lambda: None),
        ("_cube_swung", lambda: False), ("_cube_portals", set),
        ("_cube_ends", set),
        ("_cube_goal", lambda: None), ("_cube_why", str),
        ("_cube_find", lambda: None), ("_cube_seen", set),
        ("_wilds_find", lambda: None), ("_wilds_find_last", lambda: None),
        ("_wilds_find_seen", set),
        ("_find_map", lambda: None), ("_find_map_area", lambda: None),
        ("_find_map_seen", set), ("_find_map_blocked", set),
        ("_find_map_from", lambda: None), ("_find_map_edge", lambda: None),
        ("_find_map_job", lambda: None), ("_sql_virtual", set),
        ("_bot_battle", lambda: False),
        ("_field", lambda: None), ("_field_last", lambda: None),
        ("_field_pend", list), ("_wf_chat", lambda: None),
        ("_overview_good", lambda: None),
        ("gentech", dict), ("_gentech_line", str), ("_gentech_bar", str),
        ("cyborg", dict), ("_cyborg_line", str),
        ("fremen", dict), ("_fremen_line", str),
        ("monk", dict), ("_monk_line", str),
        ("angel_soul", lambda: None), ("_angel_line", str),
        ("jugger", dict), ("_jugger_line", str),
        ("mage", dict), ("_mage_line", str),
        ("knight", dict), ("_knight_line", str),
        ("druid", dict), ("_druid_line", str),
        ("warder", dict), ("_warder_line", str),
        ("shaman", dict), ("_shaman_line", str),
        ("shaman_skills", dict), ("shaman_cats", dict),
        ("_shaman_cat", lambda: None),
        ("_wilds_on", lambda: False), ("_wilds_pos", lambda: None),
        ("_wilds_last", lambda: None), ("_wilds_pend", list),
        ("_wilds_picked", dict), ("_wilds_grid_cache", lambda: None),
        ("_wilds_shmap", wilds.ShmapReader), ("_wilds_route", list),
        ("_wilds_done", lambda: None), ("_wilds_job", lambda: None),
        ("_wilds_sweep", lambda: None),
        ("changeling", dict),
        ("highlights", list),
    )

    def _hotswap_fixups(self):
        """Heal an instance carried across a #hotswap from an older build.

        Runs from tick, so the repair happens within a second rather than
        the first packet raising in the loop - and an exception in the
        packet loop stops it being rescheduled, which looks exactly like
        a frozen client (live 2026-09-07). Guarding each read site
        individually kept missing the next new attribute; doing it once,
        here, does not."""
        for name, factory in self._HOTSWAP_DEFAULTS:
            if not hasattr(self, name):
                setattr(self, name, factory())
        # #dmg buckets were re-keyed portals/noportals -> with/without.
        # Carry the counts over rather than zeroing someone's session.
        d = getattr(self, "dmg", None)
        if isinstance(d, dict) and "with" not in d:
            self.dmg = {"with": d.get("portals")
                        or dict(rounds=0, hits=0, damage=0),
                        "without": d.get("noportals")
                        or dict(rounds=0, hits=0, damage=0)}

    def tick(self):
        """The one-second heartbeat, and the only thing that reschedules it.

        The body is wrapped because EVERY caller below is unguarded and a
        single throw used to end the heartbeat for the rest of the session
        - deadman, reminders, the status bar and webstate all stop, with no
        traceback anywhere, because katmud.pyw has no console for stderr to
        land in. `_poll_webcmd` and `_write_webstate` each already carried
        their own guard and their comments say exactly this; the guard just
        belongs one level up, around all of it.

        The reschedule is in `finally`, so the heartbeat survives whatever
        happened, and the traceback goes to logs/crash.log so the next
        occurrence is diagnosable instead of being inferred from which
        timestamps on disk stopped moving."""
        try:
            self._tick_body()
        except Exception:
            self._log_tick_failure()
        finally:
            self.root.after(1000, self.tick)

    def _log_tick_failure(self):
        import traceback
        tb = traceback.format_exc()
        try:
            with open(paths.CRASH_LOG, "a", encoding="utf-8") as f:
                f.write("katmud tick error %s profile=%s\n"
                        % (time.strftime("%Y-%m-%d %H:%M:%S"),
                           self.profile_id))
                f.write(tb + "\n")
        except OSError:
            pass
        # Say it once per distinct failure rather than once a second: a
        # tick that throws every second would otherwise bury the screen.
        # Keyed on the exception, not the whole traceback - the same fault
        # reached by a slightly different path is still the same fault.
        last = tb.strip().splitlines()[-1] if tb.strip() else "?"
        if last != getattr(self, "_last_tick_error", None):
            self._last_tick_error = last
            self.write_local(
                "!! tick error (heartbeat kept alive, see logs/crash.log): "
                + last, "#cc6666")

    def _tick_body(self):
        self._hotswap_fixups()
        self._poll_webcmd()
        self._room_refresh_expire()
        # Before anything that gates on in_combat: the bots reschedule
        # themselves, so a flag released here is acted on by their next
        # tick rather than a second later.
        self._combat_stale_check()
        # Cooldowns count down locally from a stored ready-at, so this is
        # only to catch a power fired outside the client (or by someone
        # else's action) drifting the list out of date.
        if self.conn and self.conn.alive and self._powers_due():
            self._powers_request()
        now = time.time()
        idle = now - self.last_sent
        manual_idle = now - self.last_manual
        dm_limit = self.deadman_minutes * 60 \
            if self.deadman_minutes else 0

        if dm_limit and manual_idle > dm_limit and \
                not self.deadman_tripped:
            self.deadman_tripped = True
            self.write_local(
                f"*** DEADMAN TRIPPED ({self.deadman_minutes}m no "
                "keyboard) - outgoing traffic BLOCKED. Type anything "
                "to release. ***", "#ff5555")

        eta = self.reboot_eta
        # "d" covers GMCP's compact "2d13h"; "day" covers whatever
        # preformatted string MIP's AAC sent. Without the "d" test a
        # two-day eta reads as imminent and goes red.
        close = (eta not in ("", "?")
                 and "day" not in eta and "d" not in eta)
        self.tb["uptime"].configure(
            text=f"up {self.uptime}  reboot in {eta}",
            fg="#cc6666" if close else "#99aacc")
        self.tb["reboot"].configure(text="")
        ex = " ".join(self.exits) if self.exits else "-"
        self.tb["room"].configure(text=f"{self.room} [{ex}]")
        self.tb["rounds"].configure(
            text=f"rnd {self.shown_rounds()}" + (" *" if self.in_combat
                                         else ""))
        self.tb["idle"].configure(text=f"idle {self.fmt_mmss(idle)}")
        if not dm_limit:
            self.tb["deadman"].configure(text="DM off", fg="#777788")
        elif self.deadman_tripped:
            self.tb["deadman"].configure(text="DM TRIPPED",
                                         fg="#ff5555")
        else:
            self.tb["deadman"].configure(
                text=f"DM {self.fmt_mmss(dm_limit - manual_idle)}",
                fg="#66cc66")
        self._poll_reminders(now)
        self._vital_rules_check(now)
        if self.map_backend == "sqlite":
            self._sql_stale_move_check(now)
        self._touch_last_seen(now)
        self._cart_tick(now)
        self._craft_tick()
        self._fight_tick(now)
        self._kill_flush()
        # hasattr: a window opened before a #hotswap is the old class.
        if self.viking_win is not None and \
                self.viking_win.winfo_exists() and \
                hasattr(self.viking_win, "tick_builds"):
            self.viking_win.tick_builds()
        if self.guild.lower() == "vikings":
            self._refresh_raid_line(now)
        due = getattr(self, "_voyage_due", None)
        cdue = getattr(self, "_campaign_due", None)
        if self._reminders_cache or self._cart_cd_until is not None or \
                (due and now < due + 2) or (cdue and now < cdue + 2):
            # keep the info-pane countdowns live
            self.update_info()
        self._write_webstate(now)
        self.call_hook("on_tick")

    def _poll_webcmd(self):
        """Phone/web dashboard (spec: docs/superpowers/specs/
        2026-06-21-web-dashboard-design.md): a command submitted from the
        dashboard goes through the exact same path as a keystroke
        (on_enter, below) - last_manual reset, deadman released, then
        process_input(manual=True) - so it counts as attention the same
        way the PC keyboard does."""
        try:
            text = paths.claim_webcmd(self.profile_id)
        except Exception:
            return
        if not text:
            return
        self.last_manual = time.time()
        if self.deadman_tripped:
            self.deadman_tripped = False
            self.write_local("*** Deadman released ***", "#66cc66")
        try:
            self.process_input(text, manual=True)
        except Exception:
            # process_input is the most exception-prone call in this file
            # (aliases, speedwalks, triggers, MIP handlers on arbitrary
            # text) and this is the first line of tick(), which ends with
            # root.after(1000, self.tick) - an uncaught throw here would
            # propagate out of tick() and permanently stop the heartbeat
            # (deadman, reminders, status bar, webstate all freeze), which
            # is exactly the away-from-keyboard failure this feature exists
            # to prevent. The deadman is already released above - log and
            # surface it instead of silently losing the command.
            self._log_webcmd_failure(text)

    def _log_webcmd_failure(self, text):
        import traceback
        try:
            with open(paths.CRASH_LOG, "a", encoding="utf-8") as f:
                f.write(f"katmud dashboard command error "
                        f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
                        f"profile={self.profile_id} text={text!r}\n")
                f.write(traceback.format_exc() + "\n")
        except OSError:
            pass
        self.write_local(
            f"!! Dashboard command failed: {text!r} (see logs/crash.log)",
            "#cc6666")

    def _write_webstate(self, now):
        """Snapshot this character's dashboard state to disk every tick.
        Wrapped in try/except: tick() ends with root.after(1000, self.tick)
        below, so an unhandled exception here would silently stop the
        deadman timer, reminders, and the status bar forever - far worse
        than one missed dashboard update."""
        dm_limit = self.deadman_minutes * 60 if self.deadman_minutes else 0
        try:
            paths.save_json(paths.webstate_file(self.profile_id), {
                "updated": now,
                "room": self.room,
                "idle_seconds": now - self.last_sent,
                "deadman_tripped": self.deadman_tripped,
                "deadman_seconds_left":
                    (dm_limit - (now - self.last_manual)) if dm_limit
                    else None,
                "vitals": dict(self.vitals),
                "daler": self.viking_state.get("DALER"),
                "output": list(self._web_output),
                "chats": list(self._web_chats),
                "tells": list(self._web_tells),
            })
        except Exception:
            pass

    # ------------------------------------------------ input
    def on_enter(self, _event):
        raw = self.entry.get()
        self.entry.delete(0, "end")
        self.last_manual = time.time()
        if self.deadman_tripped:
            self.deadman_tripped = False
            self.write_local("*** Deadman released ***", "#66cc66")
        if raw == "":
            if self.conn and self.conn.send(""):
                self.last_sent = time.time()
            return
        minc = self.setting("history_min_chars", 0)
        if raw.strip() and self.echo_on and len(raw) > minc:
            if raw in self.history:
                self.history.remove(raw)
            self.history.append(raw)
            self.history = self.history[-200:]
        self.history_pos = None
        if raw.strip() and self.echo_on:
            self._vocab_learn(raw)
        self.process_input(raw, manual=True)

    def _history_match(self, start, step):
        """Index of the next history entry from `start` (exclusive), moving
        by `step` (-1 older / +1 newer), that starts with the active prefix,
        or None if there isn't one. An empty prefix matches everything (the
        original 'cycle all' behavior)."""
        pref = self.history_prefix or ""
        i = start + step
        while 0 <= i < len(self.history):
            if self.history[i].startswith(pref):
                return i
            i += step
        return None

    def history_up(self, _event):
        if not self.history:
            return "break"
        if self.history_pos is None:
            # Begin navigation: anchor on what's typed so far. Up then walks
            # back through only the commands that start with it.
            self.history_prefix = self.entry.get()
            start = len(self.history)
        else:
            start = self.history_pos
        idx = self._history_match(start, -1)
        if idx is not None:
            self.history_pos = idx
            self.entry.delete(0, "end")
            self.entry.insert(0, self.history[idx])
        return "break"

    def history_down(self, _event):
        if self.history_pos is None:
            return "break"
        idx = self._history_match(self.history_pos, +1)
        self.entry.delete(0, "end")
        if idx is None:
            # Past the newest match: drop back to the prefix the user typed
            # and leave history navigation.
            self.history_pos = None
            self.entry.insert(0, self.history_prefix or "")
        else:
            self.history_pos = idx
            self.entry.insert(0, self.history[idx])
        return "break"

    # Capitalised bare-word client commands (process_input runs them as
    # #commands; the dictionary also completes them).
    CLIENT_WORDS = (
        "Go", "Landmark", "Mapfix", "Chart",
        "Maproom", "Maprerate", "Mapnote", "Mapoverland", "Areadetail",
        "Maplink", "Mapunlink", "Mapcheck",
        "Mapwipe", "Toggle", "Toggles",
        "VN", "Track", "Untrack", "Bot",
        "Hunt", "Fence", "Scan", "Gswap", "Run",
        "Reagents", "Explore", "Agent",
        "Reminder", "Reminders", "Corpse", "Combat",
        "Mapfind", "Mapgo", "Mapsync",
        "Vskills", "Missionlist", "VNlist",
        "Chaossea", "Pouchtrim", "Cube", "Satchel",
        "Herds", "Craft", "Wilds", "Find", "Battle", "Highlight",
        "Toguild", "toguild", "Consecrate", "Panic", "Upkeep")

    # ------------------------------------------------ smart dictionary
    def _vocab_path(self):
        return os.path.join(paths.LOGS_DIR, "vocab-%s-%s-%s.json" % (
            paths.safe_name(self.character or "none"),
            paths.safe_name(self.mud), paths.safe_name(self.guild)))

    def _vocab(self):
        # Lazy: #hotswap keeps an old instance that never built one, and a
        # Gswap points it at another guild's file (see _vocab_switch).
        v = getattr(self, "_vocab_obj", None)
        if v is None:
            v = self._vocab_obj = vocab.Vocab.load(self._vocab_path())
        return v

    def _vocab_save(self):
        v = getattr(self, "_vocab_obj", None)
        if v is not None and v.dirty:
            v.save(self._vocab_path())

    def _vocab_fixed(self):
        return (list(self.aliases) + list(self.CLIENT_WORDS)
                + list(self._macro_defs()))

    def _vocab_nouns(self):
        """The room right now, as the words a command would use."""
        out = []
        for raw in self._gmcp_room_mob_names.values():
            k = self._keyword_from_mob_line(raw)
            if k and k not in out:
                out.append(k)
        for item in self._gmcp_room_items:
            w = item.split()[-1].strip(".,") if item.split() else ""
            if w and w not in out:
                out.append(w)
        return out

    def _vocab_learn(self, raw):
        """A typed line (Enter, echo on - never a password)."""
        cmds = [c for c in self.split_commands(raw) if c.strip()]
        v = self._vocab()
        for c in cmds:
            v.learn(c)
        self._vocab_typed, self._vocab_typed_at = cmds, time.time()
        if v.dirty >= 10:
            self._vocab_save()

    NO_REASON_RE = re.compile(r"^There is no reason to '(.+?)' here\.?$")

    def _vocab_refused(self, clean):
        """3s: "There is no reason to 'glnace' here."; 3k: "What?". The
        typed command is forgotten, and its likely fix put in the input line
        (if that's empty) for Enter to send - never sent by itself."""
        typed = getattr(self, "_vocab_typed", None)
        if not typed or time.time() - self._vocab_typed_at > 3:
            return
        m = self.NO_REASON_RE.match(clean)
        if m:
            verb = m.group(1)
        elif clean.strip() == "What?" and len(typed) == 1:
            verb = typed[0].split()[0]
        else:
            return
        cmd = next((c for c in typed if c.split()[0] == verb), None)
        if cmd is None:
            return
        self._vocab_typed = None
        v = self._vocab()
        v.forget(verb)
        fix = v.closest(verb, self._vocab_fixed())
        if not fix:
            return
        retry = fix + cmd.strip()[len(verb):]
        if self.entry.get() == "":
            self.entry.insert(0, retry)
            self.write_local(f"[did you mean: {retry} - Enter sends it]",
                             "#8899aa")
        else:
            self.write_local(f"[did you mean: {retry}]", "#8899aa")

    def complete_input(self, _event=None):
        """Tab: complete the word being typed; Tab again cycles the
        choices. Learned commands first, then aliases/client words; after
        the first word, what's in the room, then what followed it before."""
        text = self.entry.get()
        if not self.echo_on:
            return "break"                  # a password prompt
        if text != getattr(self, "_tab_last", None):
            self._tab_base = text
            self._tab_list = self._vocab().complete(
                text, self._vocab_nouns(), self._vocab_fixed())
            self._tab_i = -1
        if not self._tab_list:
            return "break"
        self._tab_i = (self._tab_i + 1) % len(self._tab_list)
        self._tab_last = self._tab_list[self._tab_i]
        self.entry.delete(0, "end")
        self.entry.insert(0, self._tab_last)
        return "break"

    def split_commands(self, line):
        sep = self.setting("command_separator", ";")
        parts, buf, i = [], [], 0
        while i < len(line):
            if line[i] == sep:
                if i + 1 < len(line) and line[i + 1] == sep:
                    buf.append(sep); i += 2; continue
                parts.append("".join(buf)); buf = []; i += 1
            else:
                buf.append(line[i]); i += 1
        parts.append("".join(buf))
        return [p for p in (s.strip() for s in parts) if p or not parts]

    def process_input(self, raw, depth=0, manual=False, gated=True):
        # gated=False marks a reactive command (trigger / combat reflex) so
        # its sends bypass the charting gate and fire immediately - see
        # send_line. It threads through aliases/speedwalks issued by the
        # trigger so the whole expansion bypasses, not just the first step.
        if depth > 10:
            self.write_local("!! Alias recursion limit hit.", "#cc6666")
            return
        if manual and depth == 0:
            # A real keystroke breaks any trigger feedback loop: reset the
            # runaway guard so suppressed triggers can fire again.
            self._trig_run_pattern = None
            self._trig_run_count = 0
            self._trig_run_warned = False
        if raw.lstrip().startswith("#"):
            self.client_command(raw.strip())
            return
        sep = self.setting("command_separator", ";")
        stripped = raw.lstrip()
        # A leading separator means "the rest is one speedwalk" - true both
        # for a typed line (depth 0) and for an alias whose body IS a
        # speedwalk (e.g. tostaysafe -> ';ru3ede(path)...', depth 1). Without
        # firing here at depth>0, split_commands would eat the leading sep and
        # send the un-expanded blob raw to the MUD.
        if stripped.startswith(sep):
            steps, err = self.expand_speedwalk(stripped[len(sep):])
            if err:
                self.write_local(f"[speedwalk] {err}", "#cc6666")
                return
            if manual and self.walk:
                self.cancel_walk()
            if manual:
                # Combat's triggers stay suppressed (mid-sprint) until this
                # many more rooms have been DDD-confirmed - see
                # sql_follow_ddd and _combat_mid_sprint.
                self._speedwalk_remaining = len(steps)
            for s in steps:
                self.send_line(s, manual=manual, gated=gated)
            self._sql_blast_reset()
            return
        if manual and depth == 0:
            self._speedwalk_remaining = 0
        if manual and self.walk and depth == 0:
            self.cancel_walk()
        cmds = self.split_commands(raw)
        for i, cmd in enumerate(cmds):
            # `#wait <seconds>` inside a command line or alias body: the
            # rest of the line runs after that delay (e.g. testmob:
            # 'uc %1;#wait 0.1;stat %1;#wait 0.1;dest %1'). Re-double the
            # separator so a literal one survives the second split.
            m = re.match(r"#wait\s+(\d+(?:\.\d+)?)\s*$", cmd.strip(), re.I)
            if m:
                rest = sep.join(c.replace(sep, sep + sep)
                                for c in cmds[i + 1:])
                if rest:
                    self.root.after(
                        int(float(m.group(1)) * 1000),
                        lambda b=rest, d=depth + 1, mn=manual, g=gated:
                            self.process_input(b, d, manual=mn, gated=g))
                return
            expanded = self.expand_alias(cmd, depth, manual, gated)
            if expanded is None:
                continue
            self._sz_hook(expanded)
            words = expanded.split()
            # Capitalized `Go` / `Landmark` are the client commands (no #
            # needed); the lowercase forms pass straight through to the
            # MUD, so a MUD `go home` exit never collides with a `home`
            # landmark.
            if words and (words[0] in self.CLIENT_WORDS
                    # a guild "macros" entry (e.g. bladesinger autoregen).
                    # ANY capitalisation, unlike the list above: the name
                    # comes from the user's own config, not this hardcoded
                    # list, and the capital exists there only to keep the
                    # lowercase form free for the MUD (a mud `go home` exit
                    # must not collide with a `home` landmark). Macro names
                    # like 'autoaconly' are far too odd for an area or guild
                    # to want, so the client takes them in every case rather
                    # than silently sending 'autoac' to the MUD, which
                    # answers "What?".
                    or words[0].lower() in self._macro_defs()):
                self.client_command("#" + expanded)
                continue
            # sqlite single-word movement: a charted special exit (mapfix
            # setup/command, e.g. numpad-7 = 'climb over logs') is sent as
            # its command sequence instead of the bare word. Location is
            # tracked from DDD (following mode) or charted behind the gate
            # (charting mode) - both handled in send_line / packet intake -
            # so there is nothing to predict or note here.
            if self.map_backend == "sqlite" and len(words) == 1:
                word = words[0].lower()
                seq, _to, wait = self._sql_move_plan(word)
                if wait and not self._sql_charting:
                    # Timed exit walked by hand (numpad/typed): send the
                    # setup/prereq now, then the move after the delay - so
                    # hitting 8 does 'say rutabega', waits 2s, then 'n'.
                    # (Go avoids wait>0 exits; charting's gate already paces
                    # moves, so only following-mode manual moves need this.)
                    for c in (seq[:-1] if seq else []):
                        self.send_line(c, manual=manual, gated=gated)
                    move = seq[-1] if seq else word
                    self.root.after(
                        int(wait * 1000),
                        lambda m=move, mn=manual, g=gated:
                            self.send_line(m, manual=mn, gated=g))
                    self.write_local(f"[timed exit: '{move}' in {wait}s]",
                                     "#88aacc")
                    continue
                if seq is not None:
                    for c in seq:
                        self.send_line(c, manual=manual, gated=gated)
                    continue
            hooked = self.call_hook("on_command", expanded)
            if hooked is False:
                continue
            if isinstance(hooked, str):
                expanded = hooked
            self.send_line(expanded, manual=manual, gated=gated)

    def expand_alias(self, cmd, depth, manual, gated=True):
        words = cmd.split()
        if not words:
            return cmd
        template = self.aliases.get(words[0])
        if template is None:
            return cmd
        args = words[1:]
        out = template.replace("%*", " ".join(args))
        for n in range(1, 10):
            out = out.replace(f"%{n}",
                              args[n - 1] if n - 1 < len(args) else "")
        self.process_input(out, depth + 1, manual=manual, gated=gated)
        return None

    # ------------------------------------------------ speedwalk
    def expand_speedwalk(self, body):
        """Portal-style speedwalk: the WHOLE line after a leading
        separator. Grammar: [count]letter | [count](literal cmd).
        Letter meanings come from the cascading 'speedwalk' section
        (global.json defaults: nsewud + t=ne v=se z=sw q=nw r=enter
        o=out p=portal l=leave). ';15el8esr(open gate)q' works.
        Returns (commands, None) or (None, error_string)."""
        swmap = {k: v for k, v in
                 (self.cascade.get("speedwalk", {}) or {}).items()
                 if not k.startswith("_") and len(k) == 1}
        out, i, n = [], 0, len(body)
        while i < n:
            ch = body[i]
            if ch.isspace():
                i += 1
                continue
            count = 0
            while i < n and body[i].isdigit():
                count = count * 10 + int(body[i])
                i += 1
            count = min(count, 99) or 1
            if i >= n:
                break                    # trailing bare count: ignore
            ch = body[i]
            if ch == "(":
                j = body.find(")", i + 1)
                if j < 0:
                    return None, "unclosed '(' in speedwalk"
                cmd = body[i + 1:j].strip()
                i = j + 1
            else:
                cmd = swmap.get(ch.lower())
                if cmd is None:
                    return None, (f"'{ch}' not in speedwalk map - "
                                  "add it to the 'speedwalk' section "
                                  "or wrap the command in ()")
                i += 1
            if cmd:
                out.extend([cmd] * count)
        return out, None

    def send_line(self, cmd, manual=False, gated=True):
        if self.deadman_tripped and not manual:
            return
        # CHARTING mode: hold every outgoing command in the gate buffer;
        # _sql_pump releases them one at a time, each waiting for the room
        # packet before the next is sent, so the player can never outrun
        # the map building. Following mode sends straight through.
        #
        # gated=False bypasses the buffer and sends NOW. Reactive commands -
        # a trigger firing on a mob's attack/death, a guild combat reflex -
        # must not wait behind queued exploration moves (the gate also HOLDS
        # during combat, so a gated reaction could stall until the fight
        # ends - exactly the pain when charting through aggro mobs). The
        # gate only exists to pace DELIBERATE player/auto-walker movement,
        # which a reaction isn't. (A reaction that happens to move us, e.g.
        # flee, may leave one edge uncharted; following mode re-pins off the
        # next DDD, and an emergency flee beats a stalled heal.)
        # While Explore/Agent drives, MANUAL input takes the wheel: it must
        # not queue behind the walker's whole plan (which _explore_stop would
        # also drop). The typed command sends NOW, ungated; position re-pins
        # off the next room packet and the audit pass catches a mischart.
        if manual and (self._explore_on or self._agent_on):
            gated = False
        # Free-running charting (2026-12-19): only Explore and the Agent
        # still pace through the gate. Everything else goes out NOW and the
        # move is worked out when its room packet lands (_sql_attribute) -
        # the gate held typed commands in fights ("I can't have the client
        # absorbing my typed commands in a fight").
        if not (self._explore_on or self._agent_on):
            gated = False
        if gated and self.map_backend == "sqlite" and self._sql_charting:
            self._sql_chart_dbg(f"buffered '{cmd.strip()}' "
                                f"(queue now {len(self._sql_chart_buf) + 1}, "
                                f"gate {'open' if self._sql_gate_open else 'SHUT'})")
            self._sql_chart_buf.append((cmd, manual))
            self._sql_pump()
            return
        self._raw_send(cmd, manual)

    def _raw_send(self, cmd, manual=False):
        if self.echo_on:
            self.write_local("> " + cmd, "#777788")
        if self._mission_picks:
            m = MISSION_FULFILL_RE.match(cmd)
            if m:
                self._mission_fulfilled(int(m.group(1)))
        if self._newbie_picks:
            m = NEWBIE_ACCEPT_RE.match(cmd)
            if m:
                self._newbie_fulfilled(int(m.group(1)))
        if self.conn and self.conn.send(cmd):
            if cmd.strip().lower() == str(self.setting(
                    "bot_refresh_command", "glance")).strip().lower():
                self._glance_due = time.time()
            self._last_move = cmd.strip()
            self._note_exit_taken(cmd)
            # Every command that reaches the mud, whatever path sent it
            # (the deadman walk-home calls _raw_send directly), so a room
            # packet can be matched to the move behind it (_sql_attribute).
            if self.map_backend == "sqlite" and self._sql_charting:
                self._sql_note_sent(cmd)
            self.last_sent = time.time()
            self._wilds_on_send(cmd)
            self._field_on_send(cmd)
            if manual:
                self.last_manual = time.time()
            # tt++ map: move the marker now rather than waiting on a room
            # packet that may be slow or never come (3k). No-op on the
            # sqlite backend and for anything that isn't a charted exit.
            self.tin_advance_position(cmd)
        else:
            self.write_local("Not connected. #connect to retry.",
                             "#cc6666")

    # ------------------------------------------------ gags & combat
    def is_gagged(self, clean):
        for _p, rx in self.gags:
            if rx.search(clean):
                return True
        return False

    def chat_is_gagged(self, line):
        """Filter for the chat/tell pane only (party divvy spam, etc.).
        Tested against the composed display line, so a pattern can match
        the channel tag too, e.g. /\\[PARTY\\] Divvy of/."""
        for _p, rx in self.chat_gags:
            if rx.search(line):
                return True
        return False

    def is_ignored(self, name):
        """True for a talker on the #ignore list. Exact name, any case; a
        cross-mud talker arrives as "Name@3k". getattr because a session
        #hotswapped from before this feature has no self.ignores yet."""
        nm = str(name or "").split("@")[0].strip().lower()
        return bool(nm) and nm in (getattr(self, "ignores", None) or ())

    # A chat line names its talker near the start: "Pest shouts:",
    # "[Auction] Pest (frem) :", "-<[ Pest [D95] ]>-:".
    IGNORE_HEAD_SPAN = 40

    def ignore_line(self, clean):
        """Main-pane half of #ignore. Matched on the plain line's own text
        rather than armed by the chat packet, because the order of the two
        is not fixed - on 3s gossip/ctell the line arrives FIRST. A head
        line has an ignored name as a whole word before its first colon;
        the wrapped continuation lines after it are indented."""
        if not getattr(self, "ignores", None):
            return False
        if getattr(self, "_ignore_cont", False):
            if clean[:1].isspace() and clean.strip():
                return True
            self._ignore_cont = False
        # `shout history` and friends prefix each line with "HH:MM ".
        head, colon, _rest = re.sub(r"^\d\d:\d\d ", "",
                                    clean).partition(":")
        if colon and len(head) <= self.IGNORE_HEAD_SPAN and any(
                w in self.ignores
                for w in re.findall(r"[a-z]+", head.lower())):
            self._ignore_cont = True
            return True
        return False

    # TEMPORARY DIAGNOSTIC (2026-08-31) for the viking round-counter bug:
    # rnd has been seen at ~27000 where a real fight is a few hundred. There
    # are three writers - the FFF assignment, the per-damage-line increment
    # and (since 2026-09-25) the viking Guild.State encounter assignment -
    # and this says which one did it. A jump over JUMP cannot
    # come from the increment (it moves by 1), so an alert naming FFF is the
    # assignment misreading a field; one naming the damage line means the
    # climb is gradual and the kill-text reset is not firing. Delete this
    # method and its two callers once the bug is identified.
    ROUNDS_WATCH_JUMP = 50
    ROUNDS_WATCH_CEILING = 500

    def _rounds_watch(self, new_value, source, raw):
        try:
            jump = abs(int(new_value) - int(self.rounds))
        except (TypeError, ValueError):
            jump = 0
        if jump > self.ROUNDS_WATCH_JUMP or (
                new_value and new_value % self.ROUNDS_WATCH_CEILING == 0):
            self.write_local(
                "[rounds] %s -> %s via %s | %r" % (
                    self.rounds, new_value, source, raw), "#cc9933")
            if self.log_file:
                try:
                    self.log_file.write(
                        "ROUNDS %s -> %s via %s | %r\n" % (
                            self.rounds, new_value, source, raw))
                except (OSError, ValueError):
                    pass

    def note_corpse_line(self, clean):
        """Remember that a corpse is lying here.

        The Chaossea deadman fix keyed off self.kills growing, i.e. off the
        killing-blow TEXT matching. It doesn't always: the blow can land
        from a merc or a hirdmadr, or be worded in a way kill_patterns
        don't cover, and then a real kill leaves no trace to react to.
        The corpse itself can't be missed (live 2026-09-07: glanced, saw
        'The skinless, slightly moldy corpse of Abomination.', walked
        out)."""
        pat = self.setting("corpse_line", "")
        if pat:
            if pat.strip().lower() in clean.lower():
                self._corpse_seen = True
        elif CORPSE_LINE_RE.search(clean):
            self._corpse_seen = True

    # Lines of the `(cstats` block. Conservative, like the rating
    # swallow: only these are eaten, so anything interleaved - combat
    # spam, chat - still reaches the screen.
    _CSTATS_LINE_RE = re.compile(
        r"^\s*(?:-+\s*Combat Statistics\s*-+"
        r"|(?:Overall\s+)?Combat Rounds\s*:"
        r"|Damage Taken\s*:|X?GXP?\s|XP (?:Gained|Per Hour|Per Kill)\s*:"
        r"|GXP (?:Gained|Per Hour|Per Kill)\s*:"
        r"|Total Kills\s*:|Top \d+ kills\s*:|Last \d+ kills\s*:"
        r"|Rooms Explored\s*:|Total Time Spent online\s*:"
        r"|[\d,]+\s*:\s)\s*", re.I)
    _CSTATS_TAKEN_RE = re.compile(r"^\s*Damage Taken\s*:\s*([\d,]+)", re.I)
    # anchored so "Overall Combat Rounds:" - a LIFETIME counter - can
    # never be read as the per-boot one it contains.
    _CSTATS_ROUNDS_RE = re.compile(r"^\s*Combat Rounds\s*:\s*([\d,]+)", re.I)
    _CSTATS_END = "total time spent online"
    # Bounded for the same reason the powers poll is: a block whose
    # terminator never arrives must not swallow indefinitely.
    CSTATS_WINDOW_S = 8.0

    def _cstats_capture(self, clean):
        """True = this line belongs to a `(cstats` block we asked for.

        `(cstats` reports Damage Taken and Combat Rounds cumulatively for
        the boot, so consecutive snapshots diff to the damage taken in
        between. A snapshot LOWER than the last means the mud rebooted
        and the counters restarted - re-baseline rather than record a
        negative."""
        if not getattr(self, "_cstats_pending", False):
            return False
        if time.time() - getattr(self, "_cstats_sent_at", 0.0)                 > self.CSTATS_WINDOW_S:
            self._cstats_pending = False
            return False
        if not clean.strip():
            return True                     # blank lines inside the block
        if not self._CSTATS_LINE_RE.match(clean):
            return False                    # not ours; let it through
        m = self._CSTATS_TAKEN_RE.match(clean)
        if m:
            self._cstats_seen_damage = int(m.group(1).replace(",", ""))
        m = self._CSTATS_ROUNDS_RE.match(clean)
        if m:
            self._cstats_seen_rounds = int(m.group(1).replace(",", ""))
        if self._CSTATS_END in clean.lower():
            self._cstats_finish()
        return True

    def _cstats_finish(self):
        self._cstats_pending = False
        dmg = getattr(self, "_cstats_seen_damage", None)
        rnd = getattr(self, "_cstats_seen_rounds", None)
        self._cstats_seen_damage = self._cstats_seen_rounds = None
        if dmg is None or rnd is None:
            return
        snap = {"damage": dmg, "rounds": rnd}
        prev = self._cstats_prev
        self._cstats_prev = snap
        if prev is None:
            return                          # first one is just a baseline
        dd, dr = dmg - prev["damage"], rnd - prev["rounds"]
        if dd < 0 or dr < 0:
            return                          # counters restarted; re-baselined
        self.taken["damage"] += dd
        self.taken["rounds"] += dr

    def _cstats_request(self):
        """Fire the configured `(cstats` at the end of a fight."""
        cmd = str(self.setting("cstats_command", "") or "").strip()
        if not cmd or self._cstats_pending:
            return
        self._cstats_pending = True
        self._cstats_sent_at = time.time()
        self._cstats_seen_damage = self._cstats_seen_rounds = None
        self.send_line(cmd, gated=False)

    # `(powers` row: " 12/16 duplicate item       :   35   1.4D  13.4h ..."
    # The ':' splits name from numbers - names contain spaces, so
    # whitespace cannot. Owned rows leave the last two columns blank.
    _POWER_ROW_RE = re.compile(
        r"^\s*(\d+)\s*/\s*(\d+)\s+(\S.*?)\s*:\s*(\S+)\s+(\S+)\s+(\S+)")
    POWERS_POLL_S = 3600.0
    # How long a poll waits for its table. BOUNDED on purpose: the window
    # used to stay open until a power row appeared, so a table that did
    # not parse swallowed every line for the rest of the session - and
    # blade_scan_line and friends run only on UNSWALLOWED lines, so the
    # hp bars went blank while MIP-driven things carried on (live
    # 2026-09-07). A poll that finds nothing must cost one window, not
    # the session.
    POWERS_WINDOW_S = 8.0
    # The two non-row lines of the table. Recognised explicitly so the
    # window never eats anything it has not identified - a failed poll
    # should cost nothing at all, not 8s of output.
    _POWER_HDR_RE = re.compile(r"^\s*(?:Tier\s+Power|-{3,}\s+-{3,})")

    @staticmethod
    def _power_seconds(field):
        """A CooldR value in seconds, or None if it is not a duration.

        RDY is availability, not a time; `2.0xB` is uses-per-reboot (the
        few powers limited that way rather than by a timer); `--` is a
        power you do not own and have no use count for."""
        m = POWER_DUR_RE.match((field or "").strip())
        if not m:
            return None
        n = float(m.group(1))
        return n * {"s": 1, "m": 60, "h": 3600, "D": 86400,
                    "S": 1}[m.group(2)]

    def _powers_capture(self, clean):
        """Parse one `(powers` row. True = swallow it.

        Parsed whichever way it was asked for, but only SWALLOWED when
        the client polled: if the player typed `(powers` they want to
        read it."""
        if getattr(self, "_powers_pending", False) and (
                time.time() - getattr(self, "_powers_sent_at", 0.0)
                > self.POWERS_WINDOW_S):
            self._powers_pending = False    # never turned up; give it back
            self._powers_seen_row = False
        m = self._POWER_ROW_RE.match(clean)
        if not m:
            if not getattr(self, "_powers_pending", False):
                return False
            # The header and rule arrive BEFORE the first row, so the
            # window cannot close on them - but nothing else is eaten
            # either. Anything unrecognised flows through untouched.
            if self._POWER_HDR_RE.match(clean) or not clean.strip():
                return True
            if not getattr(self, "_powers_seen_row", False):
                return False
            self._powers_pending = False
            self._powers_seen_row = False
            return False
        have, mx, name, _enrg, _cool, left = (
            int(m.group(1)), int(m.group(2)), m.group(3).strip(),
            m.group(4), m.group(5), m.group(6))
        self._powers_seen_row = True
        secs = self._power_seconds(left)
        self.powers[name.lower()] = {
            "have": have, "max": mx,
            "ready": left.strip().upper() == "RDY",
            "ready_at": (time.time() + secs) if secs else None,
        }
        return bool(getattr(self, "_powers_pending", False))

    def _power_remaining(self, p):
        """'RDY', or the time left, recomputed from the stored ready-at so
        it ticks down between polls."""
        if p.get("ready"):
            return "RDY"
        at = p.get("ready_at")
        if not at:
            return "?"
        left = at - time.time()
        if left <= 0:
            return "RDY"
        if left >= 86400:
            return f"{left / 86400:.1f}D"
        if left >= 3600:
            return f"{left / 3600:.1f}h"
        return f"{max(1, round(left / 60))}m"

    def _powers_due(self):
        return (time.time() - getattr(self, "_powers_polled_at", 0.0)
                >= self.POWERS_POLL_S)

    def _powers_request(self):
        cmd = str(self.setting("powers_command", "") or "").strip()
        if not cmd:
            return
        self._powers_pending = True
        self._powers_seen_row = False
        self._powers_polled_at = self._powers_sent_at = time.time()
        self.send_line(cmd, gated=False)

    @staticmethod
    def _power_tag(line):
        """Which colour a `_powers_lines` row takes, or None for the
        heading. Keyed on the ' - RDY' SUFFIX, not on 'RDY' appearing
        anywhere, so a power whose name contained it could not colour
        itself green while on cooldown."""
        if " - " not in line:
            return None
        return "power_rdy" if line.rstrip().endswith(" - RDY") else "power_cd"

    def _tag_powers(self, at, rows):
        """Colour the powers rows just inserted into the info pane.

        Tagged BY POSITION, not by searching the pane text: `at` comes
        from the same list that built the block, so a tag cannot drift
        onto another section that happens to read similarly.

        A method rather than an inline loop so the APPLICATION is
        testable, not just the colour decision - the first version of
        this was silently dropped by a bad edit and every test still
        passed, because they only ever checked _power_tag."""
        for i, row in enumerate(rows):
            tag = self._power_tag(row)
            if tag:
                n = at + i + 1              # tk Text lines are 1-based
                self.info.tag_add(tag, f"{n}.0", f"{n}.end")

    def _powers_lines(self):
        """Info-pane block: the powers you OWN, ready ones first.

        A power you do not own still prints a duration in CooldR - what
        the cooldown would be at tier 1 - so tier is what separates
        "43m left" from "you cannot do this at all"."""
        owned = [(n, p) for n, p in (self.powers or {}).items()
                 if p.get("have")]
        if not owned:
            return []
        # Alphabetical, so a power keeps the same position every time and
        # can be found without reading the list. Ready-vs-cooling is
        # carried by colour, so grouping by it would only move things
        # around as cooldowns expire.
        return ["powers:"] + [f"  {n} - {self._power_remaining(p)}"
                              for n, p in sorted(owned)]

    def _dmg_report(self):
        """`#dmg`. The split rows appear only once the burst has actually
        fired: a character who cannot do it (no portals, or below the
        level eradication needs) would otherwise read the same numbers
        twice under two headings."""
        o = {k: sum(d[k] for d in self.dmg.values())
             for k in ("rounds", "hits", "damage")}
        rows = [("Overall", o)]
        if self.dmg["with"]["rounds"]:
            label = (self.setting("dmg_split_label", "") or "boost").strip()
            rows.append((f"no {label}", self.dmg["without"]))
            rows.append((label, self.dmg["with"]))
        self.write_local(
            f"{'':12}{'Rounds':>10}{'Hits':>10}{'Damage':>15}"
            f"{'DPR':>9}{'DPH':>9}")
        for label, d in rows:
            dpr = d["damage"] / d["rounds"] if d["rounds"] else 0
            dph = d["damage"] / d["hits"] if d["hits"] else 0
            self.write_local(
                f"{label:12}{d['rounds']:>10,}{d['hits']:>10,}"
                f"{d['damage']:>15,}{dpr:>9,.0f}{dph:>9,.0f}")
        t = getattr(self, "taken", None) or {}
        if t.get("rounds"):
            dpr = t["damage"] / t["rounds"]
            self.write_local(
                f"{'Taken':12}{t['rounds']:>10,}{'':>10}"
                f"{t['damage']:>15,}{dpr:>9,.0f}")

    # "You cannot go east." - the MUD refusing a move. Wire-confirmed for
    # every cardinal across the logs (2026-09-17).
    REFUSED_MOVE_RE = re.compile(r"^You cannot go [a-z]+\.$")

    def _note_refused_move(self, clean):
        """A refused move voids the assumed guild-map cell.

        `Go` assumes the last Go's target is where you are standing. That
        holds only if the walk actually got there - and a biome walk that
        headbutts a mountain stops partway, leaving the assumption pointing
        at a settlement you never reached. There is no way to tell how many
        of a burst's moves landed, so the cell is dropped rather than
        corrected: `Go` then waits for the MUD's own position, which is the
        behaviour this feature exists to skip but is never wrong."""
        if not self.REFUSED_MOVE_RE.match(clean):
            return
        self._viking_last_cell = None
        # ...and it was not the move a later room packet should be
        # credited to (free-running charting, _sql_attribute).
        word = clean[len("You cannot go "):-1].lower()
        d = SHORT_DIRS.get(word, word)
        q = self.__dict__.get("_sql_sent")
        for i, (c, _t) in enumerate(q or ()):
            if c == d:
                del q[i]
                break

    def track_combat_line(self, clean):
        self.note_corpse_line(clean)
        self._note_refused_move(clean)
        # The hpbar prints every combat round, for every guild, and is the
        # heartbeat _combat_stale_check reads: only Din has the damage line,
        # and Char.Combat skips rounds where the mob hits the merc.
        if HPBAR_RE.match(clean):
            self._last_damage_t = time.time()
        # The burst line lands BEFORE the round's damage line, never
        # after it, so latching here attributes it to the right round.
        # str(): this runs on EVERY combat line, and the value comes from
        # JSON - a number left in the config must not crash the tracker.
        split = str(self.setting("dmg_split_text", "") or "").strip()
        if split and split.lower() in clean.lower():
            self._dmg_burst = True
        m = DAMAGE_RE.match(clean)
        if m:
            # Only characters with the paid `numbers` perk get this line
            # (both muds; Din has it). Once seen, this count owns
            # self.rounds and Char.Combat's stops writing it.
            self._dmg_line_seen = True
            hits = int(m.group(2))
            dmg = int(m.group(3).replace(",", ""))
            boosted = bool(self.vars.get("portals_active"))                 or getattr(self, "_dmg_burst", False)
            self._dmg_burst = False
            d = self.dmg["with" if boosted else "without"]
            d["rounds"] += 1
            d["hits"] += hits
            d["damage"] += dmg
            if not self._fff_combat and not self._is_post_mortem(m.group(1)):
                # The #dmg tallies above still count it - the damage was
                # really dealt. Only the "a fight is happening" half is
                # skipped for a swing landing on a corpse.
                if getattr(self, "_gmcp_rounds", False) is not True:
                    self._rounds_watch(self.rounds + 1, "damage line", clean)
                    self.rounds += 1        # 3k only - GMCP counts on 3s
                self.in_combat = True
                # The heartbeat _combat_stale_check reads. This branch is
                # the ONLY thing that sets in_combat once FFF is gone, so
                # it is also the only honest "the fight is still going"
                # signal there is.
                self._last_damage_t = time.time()
                self._try_combat_if()
        for _p, rx in self.kill_res:
            km = rx.search(clean)
            if km:
                mob = (km.group(km.re.groups) if km.re.groups
                       else "?").strip()
                # self.rounds is already 0 here whenever the mud's
                # fight-over packet beat the kill text (the normal case) -
                # fall back to what that packet cleared. Consumed, so the
                # next kill cannot read this fight's number.
                # Stamped BEFORE rounds/in_combat are cleared below, so a
                # trailing swing from this same round cannot re-arm them.
                self._last_kill_name = mob.strip().lower()
                self._last_kill_at = time.time()
                # A remembered fight (_carry_rounds) already holds this
                # visit's rounds if the fight-over packet came first. The
                # kill text's name can differ from Char.Combat's ("The
                # Aurothon Guardian"), so fall back to what was just stashed.
                key = self._last_kill_name
                st = self._stash_enemy
                if key not in self._round_carry and st and \
                        (st in key or key in st) and \
                        time.time() - self._stash_at <= self.POSTMORTEM_S:
                    key = st
                carried = self._round_carry.pop(key, None)
                total = (carried + self.rounds if carried is not None
                         else self.rounds or self._rounds_at_end)
                killlog.note_rounds(self._kill_pending, total)
                self.kills.append((mob, total))
                self._rounds_at_end = 0
                self.kills = self.kills[-8:]   # newest 8; oldest rolls off
                if self._run_on:
                    self._run_kills += 1
                self.rounds = 0
                self.in_combat = False
                # Clear the cached enemy name now too, not just in_combat -
                # otherwise a stray post-kill round tick (e.g. a guild's
                # kill-trigger chain casting an ability) can see the still-
                # stale enemy field and re-arm in_combat before the FFF K
                # packet that would normally clear it ever arrives.
                self.vitals["enemy"] = ""
                self.vitals.pop("enemycond", None)
                self._combat_start_fired = False
                self._combat_if_fired = set()
                self.update_info()
                if self._maxes_dirty:
                    self.persist_seen_max()
                if self._our_kill(km):
                    self._fire_corpse(mob)
                # Damage TAKEN: `(cstats` is cumulative for the boot, so
                # a snapshot per fight diffs to that fight's incoming
                # damage. Free to call - an eternal COMMAND, not a power.
                self._cstats_request()
                # A killing blow from ANYONE (merc, hirdmadr, player)
                # ends the fight a Chaossea engage started - mark it
                # fought so the tick takes the kill-landed path even if
                # the kill landed before in_combat ever registered
                # (otherwise the whiff loop keeps poking the corpse).
                if self._chaossea_on and \
                        self._chaossea_pending_loot is not None:
                    self._chaossea_was_fighting = True
                break

    # ---- corpse (on-kill loot) handling --------------------------------
    def _our_kill(self, km):
        """Corpse fires on our own kill, or on 3s our merc's (its GMCP name,
        else global settings merc_names), or a 3s viking's Hirdmadr's while
        Corpse is in solo mode (#party off). A kill pattern with no killer
        group counts as ours."""
        if km.re.groups < 2:
            return True
        who = km.group(1).lower()
        if who == str(self.character).lower():
            return True
        if self.mud != "3s":
            return False
        merc = str((self.merc_state or {}).get("name") or "").lower()
        if merc and who == merc:
            return True
        if who == "hirdmadr" and str(self.guild).lower() == "vikings" \
                and not self.party_on():
            return True
        return who in {str(n).lower()
                       for n in self.setting("merc_names", []) or []}

    def _fire_corpse(self, mob=None):
        """Run the on-kill loot routine: the `party` command when #party is
        on (falling back to `solo` if no party-specific one is set), else
        `solo`. Optionally gated by a Toggle switch (cfg `toggle`, e.g.
        'harvest'). Sent reactively (gated=False) so it bypasses the
        charting gate. %m in the command expands to the victim's name."""
        cfg = self.corpse_cfg
        if not cfg:
            return
        if not cfg.get("on", True):
            return           # `Corpse off` - switched off, string kept
        tog = cfg.get("toggle")
        if tog and not self.trigger_toggles.get(tog, True):
            return                              # routine switched off
        party = self.party_on()
        cmd = cfg.get("party") if party else cfg.get("solo")
        if cmd is None and party:               # no party-specific command:
            cmd = cfg.get("solo")               # reuse solo in a party too
        if not cmd:
            return
        if mob and "%m" in cmd:
            cmd = cmd.replace("%m", mob)
        self.process_input(cmd, gated=False)

    def cmd_corpse(self, arg):
        """`Corpse` / `#corpse` - view or edit the on-kill loot routine.
          Corpse                       show solo/party commands + source
          Corpse <cmds>  | Corpse solo <cmds>   set the solo routine
          Corpse party <cmds>                   set the party routine
          Corpse off | solo off | party off     clear it
        Separate multiple commands with '/' (NOT the ';' command separator,
        which would split the line before this command sees it): e.g.
        `Corpse bury corpse/glance` is stored as `bury corpse;glance`.
        Saved for THIS character, in THIS guild, on THIS mud (the `role`
        layer) - din/bladesinger/3k, din/bladesinger/3s and
        din/necromancer/3k each keep their own, since the commands don't
        even exist on the other mud."""
        arg = arg.strip()
        scope = self._routine_scope()
        low = arg.lower()
        if not arg:
            cfg = self.corpse_cfg
            if not cfg:
                self.write_local(
                    "No corpse routine set. Set one with '/' between "
                    "commands (the ';' separator can't be typed here): e.g. "
                    "Corpse bury corpse/glance. Corpse party <cmds> for a "
                    "party-mode variant.", "#cc9933")
                return
            self.write_local("Corpse routine (on kill):", "#cc99ee")
            for key in ("solo", "party"):
                val = cfg.get(key)
                if val is None and key == "party":
                    self.write_local("  party   (uses solo)")
                    continue
                src = self.cascade.source_of("corpse", key) or "?"
                self.write_local(f"  {key:<7} ({src}) {val!r}")
            tog = cfg.get("toggle")
            if tog:
                state = "on" if self.trigger_toggles.get(tog, True) else "off"
                self.write_local(f"  gated by Toggle {tog} (now {state})")
            if not cfg.get("on", True):
                self.write_local("  SWITCHED OFF ('Corpse on' to re-arm; "
                                 "the commands above are kept).", "#cc9933")
            else:
                self.write_local(
                    f"  fires in {'PARTY' if self.party_on() else 'SOLO'}"
                    " mode right now.")
            return
        # on/off switch the routine WITHOUT losing it - `Corpse off` used
        # to delete, and from the role scope at that, so a routine set in
        # the character layer was reported "cleared" and kept firing.
        # `Corpse clear` is the one that wipes. Mirrors Combat's `on`.
        if low in ("on", "off"):
            err = self.cascade.save_entry(scope, "corpse", "on",
                                          low == "on")
            if err:
                self.write_local(f"[corpse] {err}", "#cc6666")
                return
            self.load_layers()
            self.write_local(
                f"[corpse] routine switched {low}"
                + ("." if low == "on"
                   else " - commands kept; 'Corpse on' to re-arm."),
                "#66cc66" if low == "on" else "#cc9933")
            return
        if low == "presets" or low.split(None, 1)[0] == "preset":
            self._corpse_preset(arg.split(None, 1)[1]
                                if low != "presets" and " " in arg else "")
            return
        # which key?
        key = "solo"
        m = re.match(r"(solo|party)\b\s*(.*)$", arg, re.I)
        if m:
            key = m.group(1).lower()
            arg = m.group(2).strip()
            low = arg.lower()
        if low in ("", "clear", "none"):
            err = self.cascade.delete_entry(scope, "corpse", key)
            if err:
                self.write_local(f"[corpse] {err}", "#cc6666")
                return
            self.load_layers()
            # Deleting only removes it from THIS layer. A routine set
            # before the role scope existed lives in the character layer,
            # where delete_entry is a silent no-op - which is how `Corpse
            # off` used to report success and keep firing. If it survived
            # the delete it was inherited, so suppress it with an empty
            # override at the write scope and say so.
            if (self.corpse_cfg or {}).get(key):
                err = self.cascade.save_entry(scope, "corpse", key, "")
                if err:
                    self.write_local(f"[corpse] {err}", "#cc6666")
                    return
                self.load_layers()
                src = self.cascade.source_of("corpse", key) or "a broader"
                self.write_local(
                    f"[corpse] {key} routine was inherited from {src} "
                    f"scope - overridden as empty here "
                    f"({self.cascade.label_for(scope)}).", "#cc9933")
                return
            self.write_local(f"[corpse] {key} routine cleared "
                             f"({self.cascade.label_for(scope)}).", "#cc99ee")
            return
        # '/' is the in-game separator for this command (';' would have been
        # eaten by split_commands before we got here); store it as the real
        # command separator so the routine runs as multiple commands.
        sep = self.setting("command_separator", ";")
        value = arg.replace("/", sep)
        err = self.cascade.save_entry(scope, "corpse", key, value)
        if err:
            self.write_local(f"[corpse] {err}", "#cc6666")
            return
        self.load_layers()
        self.write_local(f"[corpse] {key} routine set "
                         f"({self.cascade.label_for(scope)}): {value}",
                         "#cc99ee")

    def _corpse_preset(self, arg):
        """`Corpse presets` lists, `Corpse preset <name>` switches the
        routine to a saved one, `Corpse preset save|delete <name>`.
        Stored as corpse.presets {name: {"solo", "party"}} at the routine's
        scope. No party key = party uses solo (written as None on switch,
        which _fire_corpse reads as fall back to solo)."""
        scope = self._routine_scope()
        cfg = self.corpse_cfg or {}
        presets = dict(cfg.get("presets") or {})
        words = arg.split()
        if not words:
            if not presets:
                self.write_local("No corpse presets. 'Corpse preset save "
                                 "<name>' saves the current routine.",
                                 "#cc9933")
            for name, p in sorted(presets.items()):
                active = (p.get("solo", "") == (cfg.get("solo") or "")
                          and p.get("party") == cfg.get("party"))
                party = p.get("party")
                self.write_local(
                    f"  {name}{' (active)' if active else ''}: "
                    f"solo {p.get('solo', '')!r}"
                    + (f", party {party!r}" if party is not None
                       else ", party uses solo"))
            return
        if words[0].lower() in ("save", "delete") and len(words) == 2:
            name = words[1]
            if words[0].lower() == "save":
                p = {"solo": cfg.get("solo") or ""}
                if cfg.get("party") is not None:
                    p["party"] = cfg["party"]
                presets[name] = p
            elif presets.pop(name, None) is None:
                self.write_local(f"No corpse preset '{name}'.", "#cc6666")
                return
            err = self.cascade.save_entry(scope, "corpse", "presets", presets)
            if err:
                self.write_local(f"[corpse] {err}", "#cc6666")
                return
            self.load_layers()
            self.write_local(f"[corpse] preset '{name}' "
                             f"{'saved' if words[0].lower() == 'save' else 'deleted'} "
                             f"({self.cascade.label_for(scope)}).", "#cc99ee")
            return
        if len(words) != 1:
            self.write_local("Usage: Corpse presets | Corpse preset <name> | "
                             "Corpse preset save|delete <name>", "#cc6666")
            return
        name = words[0]
        p = presets.get(name)
        if p is None:
            self.write_local(f"No corpse preset '{name}'. 'Corpse presets' "
                             "lists them.", "#cc6666")
            return
        for key in ("solo", "party"):
            err = self.cascade.save_entry(scope, "corpse", key, p.get(key))
            if err:
                self.write_local(f"[corpse] {err}", "#cc6666")
                return
        self.load_layers()
        self.write_local(f"[corpse] using preset '{name}'.", "#cc99ee")
        if not (self.corpse_cfg or {}).get("on", True):
            self.write_local("  the routine is switched OFF - 'Corpse on' "
                             "to re-arm.", "#cc9933")

    def cmd_mapdebug(self, _arg=""):
        """`#mapdebug` - why the map pane is (not) drawing connectors.

        Replays MapPane.draw_graph's own decision for every exit of every
        cell currently on the pane and reports which branch it takes, so
        a missing line is attributable to real data rather than guessed
        at. Reads self.map.graph - the payload the pane actually holds,
        not a rebuilt one, so it catches a stale or stomped draw too."""
        graph = getattr(self.map, "graph", None)
        if not graph:
            self.write_local("[mapdebug] pane holds NO graph - it is "
                             "drawing the compass fallback, not the map "
                             "(viking biome / chaossea / no room yet).",
                             "#cc9933")
            return
        from .widgets import MapPane
        solid = dashed = nothing = 0
        misses = []
        for (x, y), info in sorted(graph.items()):
            links = info.get("links") or {}
            stubs = [s.lower() for s in (info.get("stubs") or ())]
            for d in info.get("exits") or ():
                off = MapPane.DIRS.get(d.lower())
                if not off:
                    continue            # u/d and named exits: never drawn
                nb = graph.get((x + off[0], y + off[1]))
                if nb is not None and links.get(d) == nb["rid"]:
                    solid += 1
                elif d.lower() in stubs and nb is None:
                    dashed += 1
                else:
                    nothing += 1
                    if nb is not None and len(misses) < 8:
                        misses.append(
                            f"    ({x},{y}) {info['rid']} '{d}' -> "
                            f"links={links.get(d)!r} but the room drawn "
                            f"there is {nb['rid']!r}")
        self.write_local(
            f"[mapdebug] {len(graph)} cells: {solid} solid, {dashed} "
            f"dashed, {nothing} drawn as nothing.", "#cc99ee")
        has_links = sum(1 for i in graph.values() if i.get("links"))
        has_stubs = sum(1 for i in graph.values() if i.get("stubs"))
        self.write_local(f"  cells carrying links: {has_links}/{len(graph)}"
                         f"   stubs: {has_stubs}/{len(graph)}")
        if not has_links:
            self.write_local("  NO cell carries a links dict - whichever "
                             "code built this payload omits it, so a solid "
                             "connector can never be drawn.", "#cc6666")
        for m in misses:
            self.write_local(m, "#cc9933")

    # ---- Mapfind / Mapgo (tin backend manual re-location) -----------------
    MAPFIND_LIMIT = 25

    def _downloads_dir(self):
        """The user's real Downloads folder (it can be moved), else ~/Downloads."""
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion"
                                r"\Explorer\User Shell Folders") as k:
                v, _ = winreg.QueryValueEx(
                    k, "{374DE290-123F-4565-9164-39C4925E467B}")
            p = os.path.expandvars(v)
            if os.path.isdir(p):
                return p
        except (ImportError, OSError):
            pass
        return os.path.expanduser("~/Downloads")

    def _mapsync_retire(self, files):
        """A merged (or nothing-new) phone file becomes *.merged.json."""
        for p in files:
            try:
                os.replace(p, p[:-len(".json")] + ".merged.json")
            except OSError as e:
                self.write_local(f"[mapsync] couldn't rename "
                                 f"{os.path.basename(p)}: {e}", "#cc9933")

    def cmd_mapsync(self, arg):
        """`Mapsync` - merge what the phone charted (its `Mapsync` file,
        brought over via Drive into Downloads) into the 3s map, after a
        review window: changes grouped by area, ticked or not. Nothing is
        written without Approve; unticked changes are remembered as denied
        and never proposed again (`Mapsync denied` lists them, `Mapsync
        undeny` forgets them). `Mapsync <path>` reads one file instead."""
        if self.mud != "3s" or self.map_backend != "sqlite" or not self.mapdb:
            self.write_local("[mapsync] 3s with the sqlite map only.",
                             "#cc9933")
            return
        a = arg.strip()
        dpath = os.path.join(os.path.dirname(self.mapdb.path),
                             "mapsync-denied.json")
        if a.lower() == "denied":
            keys = sorted(mapsync.load_denied(dpath), key=repr)
            for k in keys:
                self.write_local(f"  {' '.join(str(x) for x in k)}", "#aaaaaa")
            self.write_local(f"[mapsync] {len(keys)} denied. "
                             "`Mapsync undeny` forgets them.", "#cc9933")
            return
        if a.lower() == "undeny":
            n = len(mapsync.load_denied(dpath))
            mapsync.save_denied(dpath, set())
            self.write_local(f"[mapsync] forgot {n} denied changes.",
                             "#66cc66")
            return
        folder = self._downloads_dir()
        files = [a] if a else mapsync.find_files(folder)
        if not files:
            self.write_local(f"[mapsync] no katmud-map-3s-*.json in {folder}",
                             "#cc9933")
            return
        docs, good = [], []
        for p in files:
            try:
                docs.append(mapsync.load(p))
                good.append(p)
            except ValueError as e:
                self.write_local(f"[mapsync] {os.path.basename(p)}: {e} - "
                                 "left in place.", "#cc6666")
        if not docs:
            return
        denied = mapsync.load_denied(dpath)
        changes = mapsync.propose(self.mapdb.conn, docs, denied)
        if not changes:
            self._mapsync_retire(good)
            self.write_local("[mapsync] nothing new.", "#66cc66")
            return

        def done(ok, no):
            try:
                n = mapsync.apply(self.mapdb.conn, ok)
            except Exception as e:                   # noqa: BLE001
                self.write_local(f"[mapsync] failed, nothing written: {e}",
                                 "#cc6666")
                return
            mapsync.save_denied(dpath, denied | {c.key for c in no})
            self._mapsync_retire(good)
            self.write_local(
                f"[mapsync] added {n['rooms']} rooms, {n['exits']} exits, "
                f"filled {n['stubs']} stubs, {n['conflicts']} conflicts "
                f"resolved; {len(no)} denied.", "#66cc66")
            self.sql_set_status()

        mapsyncwin.open_review(self.root, changes, done, font=self.small_font)
        self.write_local(f"[mapsync] {len(changes)} changes from {len(good)} "
                         "file(s) - review window open.", "#66cc66")

    def cmd_mapfind(self, arg):
        """`Mapfind <text>` - find rooms by name or area.

        3k has no vnum on the wire, so the Locator identifies a room by
        name + exit list. When that loses track there was no way back
        short of walking until it re-fixed. This is the manual recovery:
        glance, search the name, and tell the candidates apart by their
        exits - 3k names rooms very repetitively (every room on a level
        of Kikipopo's Section Z is "Section 42"), so the exit list is the
        whole point, not a nicety. Then `Mapgo <id>` pins it.

        Bare `Mapfind` does the glance itself - see _mapfind_scan_line."""
        text = arg.strip().lower()
        if not self.tmap:
            self.write_local("[mapfind] no map loaded.", "#cc6666")
            return
        if not text:
            if self.map_backend == "sqlite":
                self.write_local("Usage: Mapfind <part of a room name or "
                                 "area>", "#cc9933")
                return
            self._mapfind_due = time.time()
            self.send_line("glance")
            return
        hits = []
        for rid, room in self.tmap.rooms.items():
            name, exits, _v = mapdata.split_name(room.name or "")
            if text in name.lower() or text in (room.area or "").lower():
                hits.append((rid, name, room.area or "?", exits))
        if not hits:
            self.write_local(f"[mapfind] no rooms match {arg.strip()!r}.",
                             "#cc9933")
            return
        self._mapfind_list(hits, f"{len(hits)} room(s) match "
                                 f"{arg.strip()!r}:")

    def _mapfind_list(self, hits, header):
        hits.sort()
        self.write_local(f"[mapfind] {header}", "#cc99ee")
        for rid, name, area, exits in hits[:self.MAPFIND_LIMIT]:
            self.write_local(f"  {rid:<7} {area:<24} {name}")
            self.write_local(f"          exits: "
                             f"{', '.join(exits) if exits else '(none)'}")
        if len(hits) > self.MAPFIND_LIMIT:
            self.write_local(f"  ... {len(hits) - self.MAPFIND_LIMIT} more; "
                             "narrow the search.", "#cc9933")
        self.write_local("  'Mapgo <id>' to tell the map you're in one.",
                         "#8899bb")

    def _mapfind_scan_line(self, clean):
        """The room title answering a bare `Mapfind`'s glance.

        A 3k glance sends a lone MIP DDD (exits only, no BAD) and prints
        the title as text, e.g. logs/din-20260909.log:

            There is no reason to 'pwho' here.
            >
            MIP DDD w~se
            A Courtyard (w,se)

        so the title line is the only place the name exists. Pinned only
        on a single exact name+exits match; ties and exit mismatches are
        listed for Mapgo instead (see
        TinMap.candidates for why an exit mismatch is a different room)."""
        due = getattr(self, "_mapfind_due", None)
        if due is None:
            return
        if time.time() - due > 5.0:
            self._mapfind_due = None
            self.write_local("[mapfind] no room title came back from the "
                             "glance.", "#cc9933")
            return
        name, exits, _v = mapdata.split_name(clean.lstrip("> "))
        if not exits or not self.tmap or not self.locator:
            return
        self._mapfind_due = None
        title = f"{name} ({','.join(exits)})"
        matches = self.tmap.candidates(name, exits)
        if len(matches) == 1:
            rid = matches[0]
            self.locator.force(rid)
            # Same reason as _sz_try_restore: a stale _last_move would be
            # followed from the new room on the next packet.
            self._last_move = None
            self._tin_moves_pending = 0
            self.write_local(f"[mapfind] now at room {rid}: {name} "
                             f"({self.tmap.rooms[rid].area or '?'})",
                             "#66cc66")
            self.render_tin_map(rid)
            self.update_info()
            return
        if matches:
            hits = matches
            header = f"{len(matches)} rooms match {title} exactly:"
        else:
            hits = self.tmap.by_name.get(name.lower(), [])
            if not hits:
                self.write_local(f"[mapfind] {title} is not on the map.",
                                 "#cc9933")
                return
            header = (f"nothing matches {title} exactly; same name, "
                      "different exits:")
        rows = []
        for rid in hits:
            room = self.tmap.rooms[rid]
            rname, rexits, _v = mapdata.split_name(room.name or "")
            rows.append((rid, rname, room.area or "?", rexits))
        self._mapfind_list(rows, header)

    def cmd_mapgo(self, arg):
        """`Mapgo <id>` - pin the locator to a room found with Mapfind.

        Manual override, so it does NOT verify you're really there - if
        you pin the wrong one of several lookalikes, everything
        downstream believes it."""
        text = arg.strip()
        if not text.isdigit():
            self.write_local("Usage: Mapgo <room id>   (find one with "
                             "Mapfind)", "#cc9933")
            return
        if not self.tmap or not self.locator:
            self.write_local("[mapgo] no map loaded.", "#cc6666")
            return
        rid = int(text)
        room = self.tmap.rooms.get(rid)
        if room is None:
            self.write_local(f"[mapgo] no room {rid} on the map.", "#cc6666")
            return
        self.locator.force(rid)
        name, _exits, _v = mapdata.split_name(room.name or "")
        self.write_local(f"[mapgo] now at room {rid}: {name} "
                         f"({room.area or '?'})", "#66cc66")
        self.update_info()

    def _routine_scope(self):
        """Where Corpse/Combat save. The `role` layer (this character +
        guild + mud) unless the character has no guild, in which case
        there is no role layer and the character file is as specific as
        it gets."""
        return ("role" if "role" in self.cascade.active_scopes()
                else "character")

    # How long in_combat may stand with no hpbar (or blow) before the fight
    # is assumed over. Rule: no hpbar for 3 rounds, of
    # 2s each. 3s (one round) dropped live fights whenever a round ran late.
    COMBAT_STALE_S = 6

    # How long after a kill a damage line naming that same mob is read as
    # the tail of the killing round rather than a new fight.
    POSTMORTEM_S = 5

    def _is_post_mortem(self, target):
        """Is this damage line landing on the mob we just killed?

        A kill's last swings arrive AFTER the kill text - observed
        2026-09-20, eight bot commands and an hpbar block later:

            Din dealt the killing blow to Giant Recruit.
            You hit Giant Recruit 4 times for 5055 damage.

        That second line used to re-arm in_combat past the kill text, the
        only thing that clears it - a phantom fight that cost a whole
        second fight-resolution and a redundant 40s post-kill hold.

        Matched BY NAME, not by a blanket timer, so killing the recruit
        cannot silence damage against the guard beside it. The kill text
        and the damage line share a name form ("Giant Recruit") while
        Room.Death uses the long one ("A giant elite recruit in
        training"), so Room.Death CANNOT substitute here.

        Time-bound, never count-bound: one round can land several trailing
        lines. The window also stops a respawn of the same name minutes
        later being swallowed.

        FRAGILITY: this hangs off the kill-text pattern. Gag it or let the
        mud reword it and suppression silently stops, and the 40s hold
        comes back. Every caller is inside `if not self._fff_combat`, so
        this is 3s-only by construction - 3k still runs FFF, which ends
        fights properly on its own.
        """
        name = getattr(self, "_last_kill_name", "")
        if not name or not target:
            return False
        if str(target).strip().lower() != name:
            return False
        secs = self.setting("postmortem_s", self.POSTMORTEM_S)
        return time.time() - getattr(self, "_last_kill_at", 0.0) <= secs

    def _combat_stale_check(self):
        """Release a stuck in_combat flag. Called once a second from tick().

        FFF's K field used to be "the sole authority for ending a fight"
        (client.py:9461). MIP is gone on 3s, so in_combat is now set by the
        damage-line branch and cleared ONLY by a kill-text match - and a
        fight that ends any other way (fled, outrun, wandered off, killed by
        someone else) leaves it True forever. Run/Bot/Hunt all gate on it:
        _run_tick latches _run_killing and then reschedules every 1.0s with
        NO output, which is the silent hang reported 2026-09-20.

        Gated on `not _fff_combat` - the same gate the damage-line branch
        uses - so 3k, which still runs MIP, keeps FFF as its authority and
        no timeout can override it. (GAME FACT, user 2026-09-20: 3k has no
        GMCP at all; only 3s switched.)

        A damage line is the heartbeat rather than Char.Combat's empty
        snapshot, because Char.Combat only reports what is attacking YOU -
        a passive mob you are killing may never appear in it, so its end
        marker could fire while that fight is still going. Whiffing a whole
        round sends no damage line either, which is why this is a timeout
        and not a single missed round.

        It ANNOUNCES. A bot that walks off a fight with no explanation is
        what made this take a session to find.
        """
        if not self.in_combat or self._fff_combat:
            return
        secs = self.setting("combat_stale_s", self.COMBAT_STALE_S)
        # getattr: #hotswap does not re-run __init__, so a session started
        # before this existed has no timestamp - and a stale flag with no
        # damage ever recorded is exactly the case to release.
        if time.time() - getattr(self, "_last_damage_t", 0.0) <= secs:
            return
        self.in_combat = False
        # Zero the round count too. Without a death there is no kill text,
        # so nothing else clears it and it survives into the next fight -
        # which ALSO defeats the psummon _ticks reset, since that reads a
        # DROP in self.rounds as its new-fight signal
        # (katmud_scripts._fight_stopped). _stash_rounds, not `= 0`: the
        # recent-kills pane reads _rounds_at_end.
        self._stash_rounds()
        self.write_local(
            f"[combat] no blow landed for {int(secs)}s - fight assumed "
            "over (#cstats to check, combat_stale_s to tune).", "#888899")
        # Battle: the enemy broke and ran, so there is no kill text - run
        # the Corpse routine anyway (bladesinger revalrie tops you up fast)
        if self._bot_on and self._bot_battle:
            self._fire_corpse()

    # ---- Combat (baseline per-fight routine) ------------------------------
    def _combat_enemy_live(self):
        """Is there actually a currently-tracked target? Guards against a
        stale in_combat flag (e.g. from a mob run past mid-sprint) firing
        Combat's routine in an empty room."""
        return bool((self.vitals.get("enemy") or "").strip())

    def _combat_mid_sprint(self):
        """True while a manual speedwalk still has rooms left to confirm -
        Combat is suppressed then, so a mob you're running PAST during a
        sprint doesn't get the routine meant for the mob you're running TO.
        Never true while a bot/walker drives - none of them sprint past
        mobs, they engage what's in front of them."""
        if (self._bot_on or self._run_on or self._explore_on
                or self._agent_on or self._chaossea_on):
            return False
        return self._speedwalk_remaining > 0

    def _combat_ok_to_fire(self):
        if not (self.combat_cfg or {}).get("on", True):
            return False
        return self._combat_enemy_live() and not self._combat_mid_sprint()

    def _try_combat_start(self):
        """Fire every command on the `start` list once, right as a fight
        begins - joined into one line, same as Corpse's routine."""
        cmds = (self.combat_cfg or {}).get("start") or []
        if not cmds or self._combat_start_fired or not self._combat_ok_to_fire():
            return
        self._combat_start_fired = True
        sep = self.setting("command_separator", ";")
        line = sep.join(cmds)
        self.write_local(f"[combat: start] {line}", "#aa88cc")
        self.process_input(line, gated=False)

    def _try_combat_if(self):
        """Fire each `if` entry once, the first round the fight has gone
        at least its `round` with the enemy still at/above its `hp`%."""
        entries = (self.combat_cfg or {}).get("if") or []
        if not entries or not self._combat_ok_to_fire():
            return
        hp = self.vitals.get("enemycond")
        for cond in entries:
            key = (cond.get("round", 0), cond.get("hp", 0))
            if key in self._combat_if_fired:
                continue
            if self.rounds < cond.get("round", 0):
                continue
            if hp is None or hp < cond.get("hp", 0):
                continue
            self._combat_if_fired.add(key)
            cmd = cond.get("cmd", "")
            self.write_local(f"[combat: if {key[0]}/{key[1]}%] {cmd}",
                             "#aa88cc")
            self.process_input(cmd, gated=False)

    def cmd_combat(self, arg):
        """`Combat` / `#combat` - view or edit the baseline per-fight
        routine: things you always want to do every time you fight.
          Combat                        show the start list, if list, on/off
          Combat <cmd>                  add <cmd> to the start-of-fight list
          Combat if <round> <hp%> <cmd> add a conditional: fires once the
                                        fight has gone <round> rounds with
                                        the enemy still at/above <hp%>
          Combat rem <cmd>              remove <cmd> from the start list
          Combat rem if <round> <hp%>   remove that conditional
          Combat off | Combat on        disable/re-enable firing (keeps the
                                        lists - 'on' brings back what was set)
          Combat clear                  wipe both lists
        Multiple commands within one entry are separated by '/' (NOT ';',
        which would split the line before this command sees it) - same
        convention as Corpse. Saved to the character layer.

        Requires a live tracked enemy (a stale in_combat flag won't fire it
        in an empty room) and is suppressed while a manual multi-room
        speedwalk hasn't finished yet - unless a bot/walker is driving,
        since none of those sprint past mobs.

        Saved at the same scope as Corpse: this character, this guild,
        this mud."""
        arg = arg.strip()
        scope = self._routine_scope()
        sep = self.setting("command_separator", ";")
        cfg = self.combat_cfg or {}
        if not arg:
            starts = cfg.get("start") or []
            ifs = cfg.get("if") or []
            if not starts and not ifs:
                self.write_local(
                    "No Combat routine set. 'Combat <cmd>' adds something to "
                    "always do at the start of a fight; 'Combat if <round> "
                    "<hp%> <cmd>' adds a conditional. '/' inside one entry "
                    "for multiple commands.", "#cc9933")
                return
            self.write_local(
                f"Combat routine (per fight, {'ON' if cfg.get('on', True) else 'OFF'}):",
                "#cc99ee")
            if starts:
                for c in starts:
                    self.write_local(f"  start: {c!r}")
            else:
                self.write_local("  start:  (none)")
            if ifs:
                for cond in ifs:
                    self.write_local(
                        f"  if round>={cond.get('round', 0)} "
                        f"hp>={cond.get('hp', 0)}%: {cond.get('cmd', '')!r}")
            else:
                self.write_local("  if:     (none)")
            return
        low = arg.lower()
        if low == "off":
            err = self.cascade.save_entry(scope, "combat", "on", False)
        elif low == "on":
            err = self.cascade.save_entry(scope, "combat", "on", True)
        elif low == "clear":
            err = (self.cascade.save_entry(scope, "combat", "start", [])
                   or self.cascade.save_entry(scope, "combat", "if", []))
        elif low.startswith("rem "):
            rest = arg[4:].strip()
            m = re.match(r"if\s+(\d+)\s+(\d+(?:\.\d+)?)\s*$", rest, re.I)
            if m:
                key = (int(m.group(1)), float(m.group(2)))
                new_ifs = [c for c in (cfg.get("if") or [])
                           if (c.get("round", 0), c.get("hp", 0)) != key]
                err = self.cascade.save_entry(scope, "combat", "if", new_ifs)
            else:
                new_starts = [c for c in (cfg.get("start") or []) if c != rest]
                err = self.cascade.save_entry(scope, "combat", "start",
                                              new_starts)
        elif low.startswith("if "):
            rest = arg[3:].strip()
            m = re.match(r"(\d+)\s+(\d+(?:\.\d+)?)\s+(.*)$", rest)
            if not m:
                self.write_local(
                    "Usage: Combat if <round> <hp%> <cmd> - e.g. "
                    "Combat if 5 90 evoke age", "#cc9933")
                return
            entry = {"round": int(m.group(1)), "hp": float(m.group(2)),
                     "cmd": m.group(3).strip().replace("/", sep)}
            new_ifs = list(cfg.get("if") or [])
            new_ifs.append(entry)
            err = self.cascade.save_entry(scope, "combat", "if", new_ifs)
        else:
            cmd = arg.replace("/", sep)
            starts = list(cfg.get("start") or [])
            if cmd in starts:
                self.write_local(f"[combat] {cmd!r} is already in the "
                                 "start list.", "#cc9933")
                return
            starts.append(cmd)
            err = self.cascade.save_entry(scope, "combat", "start", starts)
        if err:
            self.write_local(f"[combat] {err}", "#cc6666")
            return
        self.load_layers()
        self.write_local(f"[combat] updated ({self.cascade.label_for(scope)}). "
                         "Combat to review.", "#cc99ee")

    def persist_seen_max(self):
        vm = dict(self.vitals_max)

        def mutate(data):
            data.setdefault("seen_max", {}).update(vm)
        paths.update_json(paths.character_file(self.character), mutate,
                          default=config.CHARACTER_TEMPLATE)
        self._maxes_dirty = False

    DELTA_RE = re.compile(
        r"\[\s*(-?\d+)\s*/\s*(-?\d+)\s*/\s*(-?\d+)\s*/?\s*(-?\d+)\s*\]")

    def parse_deltas(self, stripped):
        m = self.DELTA_RE.search(stripped)
        if not m:
            return stripped
        hp, sp, g1, g2 = (int(x) for x in m.groups())
        return f"\u0394 hp {hp:+d}  sp {sp:+d}  gp {g1:+d}/{g2:+d}"

    def update_info(self):
        lines = []
        if self.room_vnum is not None:
            lines.append(f"vnum: {self.room_vnum}")
        if self.show_mapdetail:
            lines.extend(self._mapdetail_lines())
        else:
            # the room's live exits; mapdetail's block has them with
            # destinations. Empty = not known (stale exits get cleared).
            lines.append("exits: " + (", ".join(self.exits) or "?"))
        pwr_at, pwr = len(lines), self._powers_lines()
        lines.extend(pwr)
        if self.guild.lower() == "changelings":
            lines.append(f"bioplasts: {self.changeling.get('bioplasts', '?')}")
        if self.last_deltas:
            lines.append(self.last_deltas)
        if self.blur_portal:
            lines.append(self.blur_portal)
        if self.guild.lower() == "elementals":
            lines.extend(elemental.extra_lines(self.elem_extra))
            lines.extend(elemental.defs_lines(self.elem_defs))
            lines.extend(elemental.info_lines(self.elem_info))
        if self.guild.lower() == "vikings":
            # Below the hp/delta line, above recent kills.
            lines.append(self._voyage_text(time.time()))
            settler = viking.settler_line(self.viking_state)
            if settler:
                lines.append(settler)
            raid = self._raid_text(time.time())
            if raid:
                lines.append(raid)
            due = getattr(self, "_campaign_due", None)
            camp = viking.campaign_line(
                getattr(self, "_viking_campaign", {}),
                max(0, int(due - time.time())) if due else None)
            if camp:
                lines.append(camp)
        if self.guild.lower() == "gentech" and self._gentech_line:
            lines.append(self._gentech_line)
        if self.guild.lower() == "monks" and self.monk.get("peace_level"):
            lines.append(self.monk["peace_level"])
        lines.extend(self._merc_lines())
        if self.kills:
            lines.append("recent kills (rounds):")
            for mob, rnds in reversed(self.kills):
                lines.append(f"  {mob} ({rnds})")
        if self.last_unknown_mip:
            lines.append(f"mip? {self.last_unknown_mip}")
        for note in self.status_notes:
            lines.append(f"! {note}")
        self.info.configure(state="normal")
        self.info.delete("1.0", "end")
        self.info.insert("end", "\n".join(lines))
        self._tag_powers(pwr_at, pwr)
        self._render_blade_bars()
        self._render_necro_status()
        self._render_bard_status()
        self._render_angel_status()
        self._render_tracked()
        if self.guild.lower() == "vikings":
            if self.info.index("end-1c") != "1.0":
                self.info.insert("end", "\n")
            self.info.insert("end", "Carts: ", "track_hdr")
            self.info.insert("end", self._cart_status_text(time.time()) + "\n")
        self._render_reminders()
        self._render_missions()
        self._render_newbie_missions()
        self.info.configure(state="disabled")

    def _bard_maintain(self):
        """Top up any bard buff that has fallen below threshold or lapsed
        entirely. All eight must stay up at all times, so this
        fires unattended off each I packet.

        Deadman is respected for free: these go out via send_line WITHOUT
        manual=True, and send_line drops every non-manual send while
        deadman_tripped (a keypress releases it, as everywhere else). That
        is the whole "don't act unattended" contract - no separate gate.

        The per-action cooldown exists because the counter does not move
        until the MUD answers: without it, every I packet in the second or
        two after `cast refresh` would still read low and re-send.
        """
        if self.deadman_tripped:
            # send_line would drop these anyway (non-manual), but returning
            # here keeps us from echoing "[bard] cast x" for a command that
            # never left, and from burning the cooldown while unattended.
            return
        cfg = self.setting("bard_maintain", None)
        actions = bard.due(self.bard_effects, cfg)
        if not actions:
            return
        now = time.time()
        cooldown = (cfg or {}).get("cooldown", 15)
        for key, cmd in actions:
            if now - self._bard_last_cast.get(key, 0) < cooldown:
                continue
            self._bard_last_cast[key] = now
            self.write_local(f"[bard] {cmd}", "#9955cc")
            self.send_line(cmd)
            # ONE cast per I packet (= one per round). At login nothing is up
            # and all six actions come back due at once; firing them together
            # would burst six commands into a single round, which the MUD
            # can't honour anyway (a cast interrupts a cast) and which the
            # trigger flood breaker would NOT catch - it only counts trigger
            # fires. Buffing up from nothing paces itself over six rounds.
            return

    def _render_bard_status(self):
        """Bard block in the info pane: the song being performed, then every
        active buff with its rounds remaining - songs as a fraction of the
        ceiling `cast refresh` restores them to, spells as a bare count.
        Anything under threshold is flagged red, which is also the trigger
        _bard_maintain acts on, so the display explains what it just did."""
        if self.guild.lower() != "bards":
            return
        if not self.bard_effects and not self.bard_status:
            return
        cfg = self.setting("bard_maintain", None) or {}
        limit = cfg.get("threshold", 30)
        if self.info.index("end-1c") != "1.0":
            self.info.insert("end", "\n")
        self.info.insert("end", "Bard\n", "track_hdr")
        st = self.bard_status
        if st.get("song"):
            self.info.insert("end", f"  Song: {st['song']} "
                                    f"({st.get('song_left', '?')}r)\n")
        if "smiles" in st:
            # Smile: banked sp reserves that auto-top-up sp until spent,
            # plus % toward the next one.
            self.info.insert("end", f"  Smiles: {st['smiles']} "
                                    f"({st['reset_pct']}%)\n")
        for token, rounds in self.bard_effects.items():
            name = bard.label(token)
            if rounds is None:                  # toggle, no counter (ab, RF)
                self.info.insert("end", f"  {name}\n")
                continue
            cap = bard.SONG_CAPS.get(token)
            shown = f"{rounds}/{cap}r" if cap else f"{rounds}r"
            self.info.insert("end", f"  {name}: {shown}\n",
                             "track_low" if rounds < limit else ())
        missing = [t for t in bard.SONGS + tuple(cfg.get("spells") or ())
                   if t not in self.bard_effects]
        for token in missing:
            self.info.insert("end", f"  {bard.label(token)}: DOWN\n",
                             "track_low")

    def _render_angel_status(self):
        """Angel block in the info pane: GXP to the next station, then one
        line per transfiguration the angel's side has at its glvl - shown in
        green, hidden in grey. Nothing until the side is known (it comes
        from the first one-side-only name GMCP reports shown)."""
        if self.guild.lower() != "angels":
            return
        if self.angel_gxp is None and not self.angel_side:
            return
        if self.info.index("end-1c") != "1.0":
            self.info.insert("end", "\n")
        self.info.insert("end", "Angel\n", "track_hdr")
        if self.angel_gxp is not None:
            nxt = (f" to station {self.angel_glvl + 1}"
                   if self.angel_glvl else "")
            self.info.insert("end", f"  GXP: {self.angel_gxp:.2f}%{nxt}\n")
        if not self.angel_side:
            return
        shown = self.angel_transfigs or set()
        for name in angel.available(self.angel_side, self.angel_glvl):
            self.info.insert("end", f"  {name}\n",
                             "angel_on" if name in shown else "angel_off")

    def _necro_corpse_line(self):
        """Corpses on you and on your raised follower (Guild.Undead), shown
        at all times - '?' until the first count arrives."""
        v = self.vars
        mine = v.get("corpses", "?")
        if v.get("follower"):
            theirs = (f"{v.get('follower_corpses', '?')} on "
                      f"{v['follower']}")
        else:
            theirs = "no follower"
        return f"  Corpses: {mine} carried, {theirs}"

    def _render_necro_status(self):
        """Necro Status block in the info pane: worth / protection / veil /
        reset / circle, with worth<125 and protection/veil OFF flagged red
        (the conditions the necroguard auto-commands act on)."""
        if self.guild.lower() != "necromancers":
            return
        v = self.vars
        if self.info.index("end-1c") != "1.0":
            self.info.insert("end", "\n")
        self.info.insert("end", "Necro\n", "track_hdr")
        self.info.insert("end", self._necro_corpse_line() + "\n")
        if "worth" in v:
            self.info.insert("end", "  Worth: ")
            self.info.insert("end", f"{v['worth']}%\n",
                             "necro_bad" if v["worth"] < 125 else "necro_ok")
        if "protection" in v or "veil" in v:
            self.info.insert("end", "  ")
            for key, label in (("protection", "Prot"), ("veil", "Veil")):
                if key in v:
                    self.info.insert("end", f"{label} ")
                    self.info.insert("end", "ON  " if v[key] else "OFF  ",
                                     "necro_ok" if v[key] else "necro_bad")
            self.info.insert("end", "\n")
        if "reset" in v:
            self.info.insert("end", f"  Reset: {v['reset']}%\n")
        if "circle" in v:
            self.info.insert("end", f"  Circle: {v['circle']}\n")
            tp = v.get("tier")
            if tp:
                # Position only - the phrase is on the Circle line above,
                # and the steps are not evenly spaced (see necro.py).
                self.info.insert(
                    "end", f"  Tier: {tp['idx'] + 1}/{tp['total']}\n",
                    "necro_ok")

    def _render_tracked(self):
        """Append the Track section to the info pane: one line per tracked
        name (`name: value`), highlighted dim-red when value < its low
        threshold so a depleting power/reagent stands out. Called inside
        update_info's normal/disabled window."""
        if not self.tracked:
            return
        if self.info.index("end-1c") != "1.0":
            self.info.insert("end", "\n")
        self.info.insert("end", "Tracking\n", "track_hdr")
        if self.guild.lower() == "bladesingers":
            self._render_blade_tracked()
            return
        if self.guild.lower() in ("vikings", "shamans"):
            for name in sorted(self.tracked):
                if self.guild.lower() == "shamans":
                    text, ok = shaman.track_line(self.shaman_skills,
                                                 self.shaman_cats, name)
                else:
                    text, ok = viking.track_line(self.viking_skills,
                                                 self.viking_state, name)
                self.info.insert("end", f"  {text}\n",
                                 () if ok is None
                                 else "necro_ok" if ok else "necro_bad")
            return
        for name in sorted(self.tracked):
            low = self.tracked[name]
            val = self.necro_counts.get(name)
            shown = "?" if val is None else str(val)
            suffix = f"  (<{low})" if low is not None else ""
            line = f"  {name}: {shown}{suffix}\n"
            low_hit = (low is not None and val is not None and val < low)
            self.info.insert("end", line, "track_low" if low_hit else ())

    # Bar colours. Green/red are the info pane's existing necro_ok /
    # necro_bad, so the two guilds' "good" and "bad" read the same.
    _BAR_UP, _BAR_DOWN, _BAR_IDLE = "#46c246", "#c0392b", "#555555"

    def _render_blade_bars(self):
        """Two graphic bars for the always-on effects, drawn as a Canvas
        embedded in the info pane.

        A Canvas rather than coloured text because the height has to be one
        CAP HEIGHT, not one text line - taken from the font's ascent so it
        tracks whatever family/size is configured.

        Row 1 is Co/Cs/Ms in thirds, RED when down: a code missing from the
        prompt's [CoCsBlMsRvFl] token is exactly what the player needs to
        see. Row 2 is blur alone, green when up and GREY when not - blur is
        a cooldown you spend, not a defence you should always be holding,
        so its "off" is neutral rather than an alarm.
        """
        if self.guild.lower() != "bladesingers" or not self.blade_flags:
            return
        # Tk does NOT destroy a widget passed to window_create when the
        # text is cleared, so the old canvas has to go explicitly or
        # update_info would orphan one on every call.
        old = getattr(self, "_blade_bar_canvas", None)
        if old is not None:
            try:
                old.destroy()
            except tk.TclError:
                pass
        h = self.small_font.metrics("ascent")
        width = max(120, self.info.winfo_width() - 24)
        # Row 3, 3s only (psummon is a 3s mechanic): the shadow portal.
        portal = str(getattr(self, "mud", "")).lower() == "3s"
        rows = 3 if portal else 2
        cv = tk.Canvas(self.info, height=h * rows + 3 * (rows - 1),
                       width=width,
                       bg="#10141a", highlightthickness=0, borderwidth=0)
        self._blade_bar_canvas = cv
        seg = width / len(blade.FLAG_BAR)
        for i, code in enumerate(blade.FLAG_BAR):
            up = self.blade_flags.get(blade.FLAG_NAMES[code], False)
            x0, x1 = i * seg, (i + 1) * seg
            cv.create_rectangle(x0, 0, x1, h, width=0,
                                fill=self._BAR_UP if up else self._BAR_DOWN)
            cv.create_text((x0 + x1) / 2, h / 2, text=code,
                           font=self.small_font, fill="#0c0c12")
        up = self.blade_flags.get("blur", False)
        cv.create_rectangle(0, h + 3, width, h * 2 + 3, width=0,
                            fill=self._BAR_UP if up else self._BAR_IDLE)
        cv.create_text(width / 2, h + 3 + h / 2, text="Blur",
                       font=self.small_font, fill="#0c0c12")
        if portal:
            # katmud_scripts tracks the portal off its own text lines. Same
            # 120s give-up as its PORTAL_LIFETIME, so a portal walked away
            # from (the copies never seen leaving) does not stay green.
            v = getattr(self, "vars", {})
            # ...and it is destroyed on leaving its room (GAME FACT, user).
            up = (bool(v.get("portals_active"))
                  and time.time() - v.get("_portals_t", 0) <= 120
                  and v.get("_portal_room") == getattr(self, "room_vnum",
                                                       None))
            y = (h + 3) * 2
            cv.create_rectangle(0, y, width, y + h, width=0,
                                fill=self._BAR_UP if up else self._BAR_IDLE)
            cv.create_text(width / 2, y + h / 2, text="Portal",
                           font=self.small_font, fill="#0c0c12")
        self.info.insert("end", "\n")
        self.info.window_create("end", window=cv)
        self.info.insert("end", "\n")

    def _render_blade_tracked(self):
        """Tracked Bladesinger skills: GXP still needed to raise each one
        (skill_cost - live spendable GXP). READY (green) once affordable;
        maxed skills (N/A cost) and unknown costs are noted plainly."""
        avail = self.blade_available
        if avail is not None:
            tag = " " * 2
            self.info.insert("end", f"{tag}(have {blade.fmt_gxp(avail)}"
                             + (f", glvl {self.blade_glvl}"
                                if self.blade_glvl else "") + ")\n")
        for name in sorted(self.tracked):
            if name not in self.blade_skill_costs:
                self.info.insert("end", f"  {name}: ? (read `skills`)\n")
                continue
            cost = self.blade_skill_costs[name]
            if cost is None:
                self.info.insert("end", f"  {name}: maxed\n", "necro_ok")
                continue
            if avail is None:
                self.info.insert("end",
                                 f"  {name}: cost {blade.fmt_gxp(cost)}\n")
                continue
            need = cost - avail
            if need <= 0:
                self.info.insert("end", f"  {name}: READY "
                                 f"({blade.fmt_gxp(cost)})\n", "necro_ok")
            else:
                self.info.insert("end", f"  {name}: need "
                                 f"{blade.fmt_gxp(need)} "
                                 f"({blade.fmt_gxp(cost)})\n", "necro_bad")

    def _render_reminders(self):
        """Append a Reminders section to the info pane - the shared reminders
        (all characters), counting down. Shown on EVERY character by default,
        guild-independent, so a pending Reminder is always in view. The tick
        re-renders while any reminder is pending so the ETA stays live."""
        rems = sorted(self._reminders_cache,
                      key=lambda r: (1 if r.get("expired_at") else 0,
                                     r.get("due", 0)))
        if not rems:
            return
        if self.info.index("end-1c") != "1.0":
            self.info.insert("end", "\n")
        self.info.insert("end", "Reminders\n", "track_hdr")
        now = time.time()
        for r in rems:
            left = r.get("due", 0) - now
            rpt = " (rpt)" if r.get("repeat") else ""
            by = r.get("set_by", "")
            tag = f" [{by}]" if by and by != self.character else ""
            text = r.get("text", "")
            if len(text) > 22:
                text = text[:21] + "…"
            # A fired reminder stays here for _EXPIRED_KEEP, showing how
            # long ago it went: the banner scrolls out of a combat window in
            # seconds, so this is the only place it survives.
            if r.get("expired_at"):
                head = f"expired {self._fmt_dur(now - r['expired_at'])} ago"
            else:
                head = f"{self._fmt_dur(left)}{rpt}"
            line = f"  {head}{tag}: {text}\n"
            self.info.insert(
                "end", line,
                "track_low" if (left <= 0 or r.get("expired_at")) else ())

    def _render_missions(self):
        """Append a Missions section to the info pane: the Missionlist
        recommendation, one line per mission still to run. A pick clears
        itself when fulfilled - see MISSION_FULFILL_RE in _raw_send."""
        if not self._mission_picks:
            return
        if self.info.index("end-1c") != "1.0":
            self.info.insert("end", "\n")
        self.info.insert("end", "Missions\n", "track_hdr")
        for m in self._mission_picks:
            need = ", ".join(f"{q} {g}" for q, g in m["requirements"])
            net = m.get("net", m["daler"])
            self.info.insert(
                "end",
                f"  [{m['id']}] {m['town']}: {need} -> {m['daler']}d "
                f"({net:+d} net)\n")

    def _render_newbie_missions(self):
        """Append a Newbie Errands section to the info pane: the VNlist
        recommendation, one line per errand still to run (fetch_town ->
        town matches VN's <start> <destination> order). A pick clears
        itself when accepted - see NEWBIE_ACCEPT_RE in _raw_send."""
        if not self._newbie_picks:
            return
        if self.info.index("end-1c") != "1.0":
            self.info.insert("end", "\n")
        self.info.insert("end", "Newbie Errands\n", "track_hdr")
        for m in self._newbie_picks:
            extra = ", ".join(f"{q} {g}" for q, g in m["goods"])
            if extra:
                extra = ", " + extra
            net = m.get("net", m["daler"])
            self.info.insert(
                "end",
                f"  [{m['id']}] {m['fetch_town']} -> {m['town']}: "
                f"{m['daler']}d{extra} ({net}d net), "
                f"{m['rep_min']}-{m['rep_max']}rep\n")

    def _merc_lines(self):
        """Mercenary status block for the info pane (see mip_mercenary)."""
        m = self.merc_state
        if not m or not m.get("name"):
            return []
        lines = [f"Mercenary: {m['name']}"]
        if "hp" in m and "hpmax" in m:
            lines.append(
                f"  HP {m['hp']}/{m['hpmax']}  "
                f"Stam {m.get('stamina', '?')}/{m.get('staminamax', '?')}  "
                f"AP {m.get('ap', '?')}/{m.get('apmax', '?')}")
        if "perm_level" in m:
            lines.append(
                f"  Lvl {m['perm_level']} "
                f"({m.get('perm_xp', 0)}/{m.get('perm_xp_next', '?')} xp)  "
                f"Inst {m.get('inst_level', '?')} "
                f"({m.get('inst_xp', 0)}/{m.get('inst_xp_next', '?')})")
        if m.get("target_name"):
            lines.append(
                f"  Target: {m['target_name']} "
                f"({m.get('target_hp_pct', '?')}%)")
        extra = []
        if m.get("damage_type"):
            extra.append(m["damage_type"])
        if "following" in m:
            extra.append("following" if m["following"] else
                         "not following")
        if "cost_per_round" in m:
            extra.append(f"{m['cost_per_round']}/rd")
        if extra:
            lines.append("  " + ", ".join(extra))
        if "funds" in m:
            lines.append(
                f"  Funds: {m['funds']}  Spent: {m.get('spent', 0)}")
        if m.get("abilities"):
            lines.append(f"  {m['abilities']}")
        return lines

    def _tin_detail_lines(self):
        """The current room for the info pane on the tin backend (3k).

        Name and exits come off the WIRE (the BAD room packet and the DDD
        exit packet), not off the map: 3k sends no vnum, its room names
        repeat heavily, and `auto_mapping` is off precisely because the
        locator can't be trusted to say which room this is. The wire is
        always right about the room you are standing in.

        Landmarks and the map's note are keyed by room id, so they can only
        be shown once the locator has actually placed us - and they are
        marked as the map's guess, not fact.
        """
        name, exits, _v = mapdata.split_name(self.room or "")
        if not name and not exits:
            return []
        out = [f"room: {name}" if name else "room: ?"]
        # The DDD packet is the better exit list (BAD's parenthetical can
        # lag a beat behind it), so prefer it and fall back to the name.
        ex = self.exits or exits
        out.append("exits: " + (", ".join(ex) if ex else "(none)"))
        loc = self.locator
        if not (loc and loc.located):
            return out
        rid = loc.room_id
        # Room number after the name, e.g. "room: Section 47 [12345]".
        # It is the LOCATOR's id, not the wire's - 3k sends no vnum - so
        # it is the map's claim about where you are, and showing it is
        # what makes a drifting locator visible instead of silent. No
        # bracket at all means the locator has not placed us.
        out[0] += f" [{rid}]"
        tags = sorted(nm for nm, d in self.landmarks.items()
                      if d.get("rid") == rid)
        if tags:
            out.append("landmark: " + ", ".join(tags))
        room = self.tmap.rooms.get(rid) if self.tmap else None
        note = (getattr(room, "note", "") or "").strip() if room else ""
        if note:
            out.append("notes:")
            for ln in note.splitlines():
                out.append(f"  {ln}")
        return out

    def _mapdetail_lines(self):
        """The current room's exits + notes for the info pane (sqlite
        backend, `Toggle mapdetail` on). Cheap reads off the open db."""
        if self.map_backend != "sqlite":
            return self._tin_detail_lines()
        if self.mapdb is None:
            return []
        v = self._sql_cur_vnum
        if v is None:
            return []
        row = self.mapdb.get_room(v)
        if row is None:
            return ["(uncharted room)"]
        out = []
        lms = sorted({r["tag"] for r in self.mapdb.landmarks_for()
                      if r["vnum"] == v})
        if lms:
            out.append("landmark: " + ", ".join(lms))
        out.append("exits:")
        ex = sorted(self.mapdb.iter_exits(v), key=lambda r: r["direction"])
        if not ex:
            out.append("  (none)")
        for e in ex:
            dest = e["to_vnum"]
            cmd = f" ({e['command']})" if e["command"] else ""
            out.append(
                f"  {e['direction']:<6}"
                f"{('-> ' + str(dest)) if dest is not None else '-> ?'}"
                f"{cmd}")
            pre = []
            if e["setup_command"]:           # prerequisite (unlock/passcode)
                pre.append(f"setup: {e['setup_command']}")
            if e["wait_seconds"]:
                pre.append(f"wait {e['wait_seconds']}s")
            if pre:
                out.append("        " + "; ".join(pre))
        if row["notes"]:
            out.append("notes:")
            for ln in row["notes"].splitlines():
                out.append(f"  {ln}")
        return out

    # ------------------------------------------------ triggers
    def party_on(self):
        return str(self.vars.get("party", "off")).lower() in (
            "on", "1", "true", "yes")

    def trigger_enabled(self, pattern):
        """A trigger tagged with `toggle` fires only while that switch is on
        (default on); untagged triggers always fire."""
        name = self.trigger_toggle_of.get(pattern)
        return name is None or self.trigger_toggles.get(name, True)

    def check_triggers(self, clean):
        if self._trig_tripped:           # flood breaker latched - all off
            return
        party = self.party_on()
        now = time.time()
        for pattern, compiled, command, sound, cooldown in self.triggers:
            mode = self.trigger_modes.get(pattern)
            if (mode == "party" and not party) or \
               (mode == "noparty" and party):
                continue
            if not self.trigger_enabled(pattern):
                continue
            m = compiled.search(clean)
            if not m:
                continue
            play_sound(sound)
            if not command:
                continue
            # Per-trigger cooldown (opt-in): this trigger can't refire within
            # `cooldown` secs - stops a trigger looping on its own echo.
            if cooldown and now - self._trig_cooldowns.get(pattern, 0) \
                    < cooldown:
                continue
            # A trigger may opt out of the guards via "recursion_limit" (for a
            # MUD-forced loop that must fire many times). rlim None = use the
            # global cap + count toward the flood breaker; rlim set = per-trigger
            # cap (0 = unlimited) AND exempt from the flood breaker.
            rlim = self.trigger_limits.get(pattern)
            exempt = rlim is not None
            # Runaway guard: count consecutive fires of this same pattern. A
            # different pattern (below) or a manual command (process_input)
            # resets the run. Past the limit we keep matching but stop running
            # the command, so a feedback loop can't flood the MUD.
            cap = rlim if exempt else TRIGGER_RECURSION_LIMIT
            if pattern == self._trig_run_pattern:
                self._trig_run_count += 1
            else:
                self._trig_run_pattern = pattern
                self._trig_run_count = 1
                self._trig_run_warned = False
            if cap and self._trig_run_count > cap:
                if not self._trig_run_warned:
                    self._trig_run_warned = True
                    self.write_local(
                        f"!! Trigger /{pattern}/ fired {cap} times in a row - "
                        "suppressing (runaway loop?). A manual command or a "
                        "different trigger resets it.", "#cc6666")
                continue
            # Global flood breaker: count ALL fires in a sliding window
            # (pattern-agnostic), so an ALTERNATING loop the consecutive guard
            # misses still trips. Past the limit, latch OFF until reload.
            # recursion_limit triggers are exempt (they don't count or trip).
            if not exempt:
                window = max(0.5,
                             float(self.setting("trigger_flood_window_s", 3.0)))
                limit = max(1, int(self.setting("trigger_flood_limit", 25)))
                self._trig_fires.append(now)
                while self._trig_fires and now - self._trig_fires[0] > window:
                    self._trig_fires.popleft()
                if len(self._trig_fires) > limit:
                    self._trig_tripped = True
                    self.write_local(
                        f"!! Trigger FLOOD: {len(self._trig_fires)} fires in "
                        f"{window:g}s (last /{pattern}/) - ALL trigger firing "
                        "PAUSED to stop MUD spam. Fix the trigger(s), then "
                        "#reload (or relaunch).", "#cc6666")
                    return
            self._trig_cooldowns[pattern] = now
            out = command
            for n in range(min(9, compiled.groups), 0, -1):
                out = out.replace(f"\\{n}", m.group(n) or "")
            self.write_local(f"[trigger {pattern}]", "#aa88cc")
            # gated=False: a trigger is a reaction (mob died/attacked) and
            # must fire NOW, not wait behind queued charting moves (and the
            # gate holds during combat - a gated reaction could stall till
            # the fight ends). not manual: deadman still applies.
            self.process_input(out, gated=False)

    # ------------------------------------------------ quick edits
    # #alias / #trigger / #gag write to the CHARACTER scope - the
    # narrowest default (spec 4). The builder dialog offers all scopes.
    def quick_save_alias(self, name, body):
        err = self.cascade.save_entry("character", "aliases", name,
                                      body)
        if err:
            self.write_local(f"save failed: {err}", "#cc6666")
        self.load_layers()

    def quick_delete_alias(self, name):
        scope = self.cascade.source_of("aliases", name)
        if scope is None:
            return False
        err = self.cascade.delete_entry(scope, "aliases", name)
        if err:
            self.write_local(f"delete failed: {err}", "#cc6666")
        self.load_layers()
        return True

    def quick_save_trigger(self, item):
        err = self.cascade.save_entry("character", "triggers", None,
                                      item)
        if err:
            self.write_local(f"save failed: {err}", "#cc6666")
        self.load_layers()

    def quick_delete_trigger(self, pattern):
        scope = self.cascade.source_of("triggers", pattern)
        if scope is None:
            return False
        err = self.cascade.delete_entry(scope, "triggers", pattern)
        if err:
            self.write_local(f"delete failed: {err}", "#cc6666")
        self.load_layers()
        return True

    def trigger_item(self, pattern):
        for t in self.cascade.get("triggers", []) or []:
            if t.get("pattern") == pattern:
                return dict(t)
        return None

    # ------------------------------------------------ client commands
    def client_command(self, cmd):
        parts = cmd.split(None, 1)
        name = parts[0][1:].lower()
        arg = parts[1] if len(parts) > 1 else ""

        if name == "connect":
            if arg:
                bits = arg.split()
                self.host = bits[0]
                if len(bits) > 1:
                    self.port = int(bits[1])
            self.connect()
        elif name == "disconnect":
            self.disconnect()
        elif name == "mapdebug":
            self._map_debug = not getattr(self, "_map_debug", False)
            self.write_local(
                "[map] debug " + ("ON - narrating every send and room "
                                  "packet." if self._map_debug else "off."),
                "#66cc66" if self._map_debug else "#8899aa")
        elif name == "reload":
            self.reload_cascade()
            self.load_scripts(announce=True)
        elif name == "hotswap":
            self.cmd_hotswap(arg)
        elif name in ("reminder", "reminders"):
            self._reminder_cmd(arg, list_only=(name == "reminders"))
        elif name == "vskills":
            self.cmd_vskills(arg)
        elif name == "missionlist":
            self.cmd_missionlist(arg)
        elif name == "vnlist":
            self.cmd_vnlist(arg)
        elif name == "corpse":
            self.cmd_corpse(arg)
        elif name == "combat":
            self.cmd_combat(arg)
        elif name == "mapdebug":
            self.cmd_mapdebug(arg)
        elif name == "mapsync":
            self.cmd_mapsync(arg)
        elif name == "mapfind":
            self.cmd_mapfind(arg)
        elif name == "mapgo":
            self.cmd_mapgo(arg)
        elif name == "vperf":
            self.vperf = not self.vperf
            self.vperf_stats = {}
            self.write_local(
                "Viking BBE perf trace %s%s" % (
                    "ON - reports every 5s" if self.vperf else "OFF",
                    " (close the Viking window to compare renders vs "
                    "merge cost)" if self.vperf else ""),
                "#cc8855")
        elif name == "mipraw":
            self.mipraw = not self.mipraw
            if self.mipraw:
                self.mipraw_buf = []
                self.write_local("MIP raw display ON (toggle off with "
                                 "#mipraw to save to log).", "#55aacc")
            else:
                fname = os.path.join(
                    paths.LOGS_DIR,
                    time.strftime("mip_%Y%m%d_%H%M%S.log"))
                try:
                    with open(fname, "w", encoding="utf-8") as f:
                        f.write("\n".join(self.mipraw_buf))
                    self.write_local(
                        f"MIP raw OFF - {len(self.mipraw_buf)} packets"
                        f" saved to {fname}", "#55aacc")
                except OSError as e:
                    self.write_local(f"MIP log save failed: {e}",
                                     "#cc6666")
        elif name == "raw":
            # The mirror of #mipraw. With both transports running, having
            # the two raw streams side by side is how a ported feed gets
            # verified against the MIP one it replaces.
            if arg.strip().lower() == "login":
                buf = self._gmcp_login_buf or []
                fname = os.path.join(
                    paths.LOGS_DIR,
                    time.strftime("gmcp_login_%Y%m%d_%H%M%S.log"))
                try:
                    with open(fname, "w", encoding="utf-8") as f:
                        f.write("\n".join(buf))
                    self.write_local(
                        f"GMCP login capture - first {len(buf)} packets"
                        f" since connect saved to {fname}", "#55aacc")
                except OSError as e:
                    self.write_local(f"GMCP log save failed: {e}",
                                     "#cc6666")
                return
            self.gmcpraw = not self.gmcpraw
            if self.gmcpraw:
                self.gmcpraw_buf = []
                self.write_local("GMCP raw display ON (toggle off with "
                                 "#raw to save to log).", "#55aacc")
            else:
                fname = os.path.join(
                    paths.LOGS_DIR,
                    time.strftime("gmcp_%Y%m%d_%H%M%S.log"))
                try:
                    with open(fname, "w", encoding="utf-8") as f:
                        f.write("\n".join(self.gmcpraw_buf))
                    self.write_local(
                        f"GMCP raw OFF - {len(self.gmcpraw_buf)} packets"
                        f" saved to {fname}", "#55aacc")
                except OSError as e:
                    self.write_local(f"GMCP log save failed: {e}",
                                     "#cc6666")
        elif name == "roomrefresh":
            self.cmd_roomrefresh(arg)
        elif name == "gmcpsend":
            # Raw passthrough. Room.Refresh went unanswered on 2026-09-03 and
            # the payload format is one of the suspects, so variants need to
            # be tried without an edit per attempt.
            payload = arg.strip()
            if not payload:
                self.write_local("#gmcpsend <payload>   e.g. "
                                 "#gmcpsend Room.Refresh {}", "#55aacc")
            elif not (self.conn and self.conn.alive and self.gmcp_on):
                self.write_local("#gmcpsend: no GMCP connection.", "#cc6666")
            elif self.conn.send_gmcp(payload):
                self.write_local("[gmcp sent: " + payload + "]", "#55aacc")
            else:
                self.write_local("#gmcpsend: send failed.", "#cc6666")
        elif name == "gmcpsub":
            # Core.Supported arrives once, at connect, and scrolls away.
            if not self._gmcp_supported:
                self.write_local("No Core.Supported seen this connection.",
                                 "#cc9933")
            else:
                for pkg in sorted(self._gmcp_supported):
                    self.write_local(
                        "  %-24s %s" % (pkg, "subscribed"
                                        if self._gmcp_supported[pkg]
                                        else "-"), "#55aacc")
        elif name == "cstats":
            a = arg.strip().lower()
            if a in ("clear", "reset", "off"):
                was = self.in_combat
                self.in_combat = False
                self.write_local(
                    f"[cstats] in_combat forced False (was {was}).",
                    "#cc66cc")
            else:
                self.write_local(
                    f"[cstats] in_combat={self.in_combat} "
                    f"fff_combat={self._fff_combat} "
                    f"enemy={self.vitals.get('enemy', '')!r} "
                    f"run_on={self._run_on} "
                    f"run_killing={getattr(self, '_run_killing', None)} "
                    f"run_engaged={getattr(self, '_run_engaged', None)} "
                    "(#cstats clear to force it off)", "#cc66cc")
        elif name == "hpbar":
            i_raw = self.vitals.get("hpbar1", "")
            j_raw = self.vitals.get("hpbar2", "")
            self.write_local(
                f"[hpbar] I raw={i_raw!r}\n"
                f"        I stripped={strip_mip_colors(i_raw).strip()!r}\n"
                f"        J raw={j_raw!r}\n"
                f"        J stripped={strip_mip_colors(j_raw).strip()!r}\n"
                f"        stat1={self.stat1!r} stat2={self.stat2!r} "
                f"blur_portal={self.blur_portal!r} "
                f"last_deltas={self.last_deltas!r}", "#cc66cc")
        elif name == "markers":
            self.markers_debug = not self.markers_debug
            if self.markers_debug:
                self.write_local(
                    "Marker debug ON - reporting italic (mob) / underline "
                    "(player) room lines. Needs 'aset look_monster italics' "
                    "and 'aset look_player underline' set on the MUD. "
                    "#markers to stop.", "#cc66cc")
            else:
                self.write_local("Marker debug OFF.", "#cc66cc")
        elif name == "chartdebug":
            self._sql_chart_debug = not self._sql_chart_debug
            self.write_local(
                "Chart gate trace " + ("ON - shows each pump/arrival/edge "
                "so wrong-room edges and stalls are visible. #chartdebug "
                "to stop." if self._sql_chart_debug else "OFF."), "#8899bb")
        elif name == "viking":
            self.open_viking_status()
        elif name == "gag":
            m = re.match(r"\s*/(.+)/\s*$", arg)
            if not m:
                self.write_local("Usage: #gag /pattern/   (toggles; "
                                 "matching lines are hidden)")
                return
            pattern = m.group(1)
            if any(g[0] == pattern for g in self.gags):
                scope = self.cascade.source_of("gags", pattern) \
                    or "character"
                self.cascade.delete_entry(scope, "gags", pattern)
                self.write_local(f"Gag /{pattern}/ removed.")
            else:
                try:
                    re.compile(pattern)
                except re.error as e:
                    self.write_local(f"Bad regex: {e}", "#cc6666")
                    return
                self.cascade.save_entry("character", "gags", pattern,
                                        pattern)
                self.write_local(f"Gag /{pattern}/ added.")
            self.load_layers()
        elif name == "gags":
            if not self.gags:
                self.write_local("No gags defined.")
            for p, _x in self.gags:
                scope = self.cascade.source_of("gags", p) or "?"
                self.write_local(f"  ({scope}) /{p}/")
        elif name == "chatgag":
            m = re.match(r"\s*/(.+)/\s*$", arg)
            if not m:
                self.write_local(
                    "Usage: #chatgag /pattern/   (toggles; matching "
                    "chat/tell lines are hidden from the chat pane)")
                return
            pattern = m.group(1)
            if any(g[0] == pattern for g in self.chat_gags):
                scope = self.cascade.source_of("chat_gags", pattern) \
                    or "character"
                self.cascade.delete_entry(scope, "chat_gags", pattern)
                self.write_local(f"Chat gag /{pattern}/ removed.")
            else:
                try:
                    re.compile(pattern)
                except re.error as e:
                    self.write_local(f"Bad regex: {e}", "#cc6666")
                    return
                self.cascade.save_entry("character", "chat_gags",
                                        pattern, pattern)
                self.write_local(f"Chat gag /{pattern}/ added.")
            self.load_layers()
        elif name == "ignore":
            # Global scope: a player's name is the same whichever character
            # or mud you are on.
            who = arg.strip().lower()
            if not who:
                if not self.ignores:
                    self.write_local("Nobody is ignored. #ignore <name> "
                                     "to add (toggles).")
                for n in sorted(self.ignores):
                    self.write_local(f"  {n}")
                return
            if who in self.ignores:
                self.cascade.delete_entry("global", "ignores", who)
                self.write_local(f"No longer ignoring {who}.")
            else:
                self.cascade.save_entry("global", "ignores", who, who)
                self.write_local(f"Ignoring {who}: all their chat and tells "
                                 "are hidden, here and in the chat pane.")
            self.load_layers()
        elif name == "chatgags":
            if not self.chat_gags:
                self.write_local("No chat gags defined.")
            for p, _x in self.chat_gags:
                scope = self.cascade.source_of("chat_gags", p) or "?"
                self.write_local(f"  ({scope}) /{p}/")
        elif name == "dmg":
            if arg.strip() == "reset":
                for d in self.dmg.values():
                    d.update(rounds=0, hits=0, damage=0)
                self.write_local("Damage tracker reset.")
                return
            self._dmg_report()
        elif name == "party":
            a = arg.strip().lower()
            if a in ("on", "off"):
                self.vars["party"] = a
            elif a:
                self.write_local(
                    "Usage: #party [on|off]  (no arg toggles)")
                return
            else:
                self.vars["party"] = "off" if self.party_on() else "on"
            self.write_local(
                f"Party mode {self.vars['party'].upper()}.", "#aa88cc")
        elif name == "trigmode":
            m = re.match(r"\s*/(.+?)/\s*(?:=\s*(\w+))?$", arg)
            if not m:
                self.write_local(
                    "Usage: #trigmode /regex/ = party|noparty|always")
                return
            pattern, mode = m.group(1), (m.group(2) or "").lower()
            item = self.trigger_item(pattern)
            if item is None:
                self.write_local(f"No trigger /{pattern}/.", "#cc6666")
                return
            if mode in ("party", "noparty"):
                item["mode"] = mode
            elif mode in ("always", ""):
                item.pop("mode", None)
                mode = "always"
            else:
                self.write_local(
                    "Mode must be party, noparty, or always.")
                return
            scope = self.cascade.source_of("triggers", pattern) \
                or "character"
            self.cascade.save_entry(scope, "triggers", None, item)
            self.load_layers()
            self.write_local(f"Trigger /{pattern}/ mode: {mode}")
        elif name == "var":
            if "=" in arg:
                k, v = (s.strip() for s in arg.split("=", 1))
                try:
                    v = int(v)
                except ValueError:
                    pass
                self.vars[k] = v
                self.write_local(f"var {k} = {v}")
            elif arg.strip():
                self.write_local(
                    f"var {arg.strip()} = "
                    f"{self.vars.get(arg.strip(), '(unset)')}")
            else:
                if not self.vars:
                    self.write_local("No vars set.")
                for k, v in sorted(self.vars.items()):
                    self.write_local(f"  {k} = {v}")
        elif name == "tellsound":
            a = arg.strip()
            if a:
                self.set_setting("tell_sound", a)
                self.load_layers()
                self.write_local(f"Tell sound: {a}")
                play_sound(a)
            else:
                self.write_local(
                    f"Tell sound: {self.setting('tell_sound', 'beep')}"
                    "   Set: #tellsound <path.wav|beep|off>")
        elif name == "trigsound":
            m = re.match(r"\s*/(.+?)/\s*(?:=\s*(.*))?$", arg)
            if not m:
                self.write_local(
                    "Usage: #trigsound /pattern/ = <path.wav|beep|off>")
                return
            pattern, snd = m.group(1), (m.group(2) or "").strip()
            item = self.trigger_item(pattern)
            if item is None:
                try:
                    re.compile(pattern)
                except re.error as e:
                    self.write_local(f"Bad regex: {e}", "#cc6666")
                    return
                item = {"pattern": pattern, "command": ""}
            item["sound"] = snd
            scope = self.cascade.source_of("triggers", pattern) \
                or "character"
            self.cascade.save_entry(scope, "triggers", None, item)
            self.load_layers()
            self.write_local(f"Trigger /{pattern}/ sound: "
                             f"{snd or '(none)'}")
            play_sound(snd)
        elif name == "histmin":
            a = arg.strip()
            if a.isdigit():
                self.set_setting("history_min_chars", int(a))
                self.load_layers()
                self.write_local(f"History keeps commands longer than "
                                 f"{a} chars.")
            else:
                self.write_local(
                    f"History min length: "
                    f"{self.setting('history_min_chars', 0)}   "
                    "Set: #histmin 3")
        elif name == "separator":
            a = arg.strip()
            if len(a) == 1 and not a.isalnum() and a != "#":
                self.set_setting("command_separator", a)
                self.load_layers()
                self.write_local(
                    f"Command separator is now '{a}' "
                    f"(doubled '{a}{a}' = literal).")
            elif a:
                self.write_local("Separator must be a single "
                                 "non-alphanumeric character (not #).")
            else:
                self.write_local(
                    f"Current separator: "
                    f"'{self.setting('command_separator', ';')}'  "
                    "Change: #separator /")
        elif name == "keys":
            order = sorted(self.keys)
            if not order:
                self.write_local("No keybindings.")
            for k in order:
                scope = self.cascade.source_of("keys", k) or "?"
                self.write_local(f"  {k:>12} -> {self.keys[k]}  "
                                 f"({scope})")
            self.write_local("Edit via Tools > Keybindings... or the "
                             "layer json files.")
        elif name == "guild":
            self.write_local(
                f"Guild: {self.guild}  file: "
                f"{paths.guild_file(self.mud, self.guild)}")
            self.write_local(
                "The profile's default guild is set in the picker (Edit "
                "profile). Swap live this session with Gswap <guild>.")
        elif name == "gswap":
            self.cmd_gswap(arg)
        elif name == "mip":
            self.mip_sent = False
            self.maybe_handshake("welcome")
        elif name == "deadman":
            a = arg.strip().lower()
            if a == "off" or a == "0":
                self.deadman_minutes = 0
                self.deadman_tripped = False
                self.write_local("Deadman disabled.")
            elif a.isdigit():
                self.deadman_minutes = int(a)
                self.write_local(f"Deadman set to {a} minutes.")
            else:
                self.write_local(
                    f"Deadman: {self.deadman_minutes}m. "
                    "#deadman <minutes|off>")
                return
            self.set_setting("deadman_minutes", self.deadman_minutes)
        elif name == "alias":
            if "=" in arg:
                aname, body = (s.strip() for s in arg.split("=", 1))
                if not aname:
                    self.write_local("Usage: #alias name = commands")
                    return
                self.quick_save_alias(aname, body)
                self.write_local(f"Alias '{aname}' = {body} "
                                 "(character scope)")
            elif arg.strip():
                if self.quick_delete_alias(arg.strip()):
                    self.write_local(f"Alias '{arg.strip()}' removed.")
                else:
                    self.write_local(f"No alias '{arg.strip()}'.")
            else:
                self.write_local("Usage: #alias name = commands")
        elif name == "aliases":
            if not self.aliases:
                self.write_local("No aliases defined.")
            for k, v in sorted(self.aliases.items()):
                scope = self.cascade.source_of("aliases", k) or "?"
                self.write_local(f"  ({scope}) {k} = {v}")
        elif name == "trigger":
            m = re.match(r"\s*/(.+?)/\s*(?:=\s*(.*))?$", arg)
            if not m:
                self.write_local("Usage: #trigger /regex/ = commands")
                return
            pattern, body = m.group(1), m.group(2)
            if body is None:
                if self.quick_delete_trigger(pattern):
                    self.write_local("Trigger removed.")
                else:
                    self.write_local("No such trigger.")
                return
            try:
                re.compile(pattern)
            except re.error as e:
                self.write_local(f"Bad regex: {e}", "#cc6666")
                return
            item = self.trigger_item(pattern) or {"pattern": pattern}
            item["command"] = body
            self.quick_save_trigger(item)
            self.write_local(f"Trigger /{pattern}/ = {body} "
                             "(character scope)")
        elif name == "triggers":
            if not self.triggers:
                self.write_local("No triggers defined.")
            for pattern, _c, body, snd, _cd in self.triggers:
                scope = self.cascade.source_of("triggers", pattern) \
                    or "?"
                extra = f"  [{snd}]" if snd else ""
                if self.trigger_modes.get(pattern):
                    extra += f"  [{self.trigger_modes[pattern]}]"
                self.write_local(
                    f"  ({scope}) /{pattern}/ = {body}{extra}")
        elif name == "log":
            if self.log_file:
                # Name it on the way out: the path is printed when
                # logging STARTS, which by the time you stop is buried
                # under a session of raw MIP/GMCP spam.
                fname = getattr(self.log_file, "name", "")
                self.log_file.close(); self.log_file = None
                self.write_local("Logging stopped"
                                 + (f": {fname}" if fname else "."))
            else:
                fname = arg.strip() or \
                    paths.session_log_file(self.character)
                self.log_file = open(fname, "a", encoding="utf-8")
                self.write_local(
                    "Logging EVERYTHING (text + MIP + LOCAL client lines + RATE "
                    f"replies) to {fname}")
        elif name == "go":
            if not arg.strip():
                self.write_local("Usage: #go <landmark>", "#cc6666")
            elif self.wilds_go(arg.strip()):
                pass            # handled by Shaman Wilds coordinate nav
            elif self.viking_go(arg.strip()):
                pass            # handled by guild-map coordinate nav
            elif self.guild.lower() == "vikings" and                     not viking.map_landmarks(self.viking_state):
                # Otherwise the room-map walker answers "No landmark or
                # speedrun '<name>'", which reads as a typo. It is not one:
                # the POI names come from MIP's VMAPL, and since MIP went
                # away (2026-09-15) no GMCP package carries them - so this
                # is permanent, not a push cycle that has not finished.
                # The grid and the live position both arrive, so point the
                # player at the form that still works.
                self.write_local(
                    "[viking nav] no POI names - the mud sends no VMAPL "
                    "over GMCP, so landmarks cannot be looked up by name. "
                    "Walk to a cell instead: Go <x>,<y>  (#vmarks "
                    "lists what is on the map).", "#cc9933")
            else:
                self.start_go(arg.strip())
        elif name == "toguild":
            # guild_halls lives only in 3s's mud.json (3k has no vnums).
            hall = (self.cascade.get("guild_halls", {}) or {}).get(
                self.guild.lower())
            if hall is None:
                self.write_local(f"No guild hall known for '{self.guild}' "
                                 f"on {self.mud}.", "#cc6666")
            else:
                self.sql_go(str(hall))
        elif name == "vmarks":
            marks = viking.map_landmarks(self.viking_state)
            for nm, (x, y, label) in sorted(marks.items()):
                self.write_local(f"  ({label}) {nm} @ {x},{y}")
            # Anything the grid shows as a POI that no name covers. With
            # VMAPL gone the names come from WORLD_POIS, which cannot know
            # about a settlement founded since the last capture - so list
            # the leftovers rather than let them be invisible. Go takes a
            # cell, so they are still reachable.
            pois = viking.map_glyph_pois(self.viking_state)
            if not pois and not marks:
                self.write_local("No guild map loaded yet.", "#cc9933")
                return
            placed = {(x, y) for x, y, _lab in marks.values()}
            spare = [(x, y, ch) for x, y, ch in pois if (x, y) not in placed]
            if spare:
                self.write_local(
                    f"  {len(spare)} map feature(s) with no known name "
                    f"(founded since the last VMAPL capture?) - "
                    f"reach one with Go <x>,<y>:", "#cc9933")
                for x, y, ch in spare:
                    label = viking.POI_LABEL.get(
                        viking.GLYPH_POI.get(ch, ""), ch)
                    self.write_local(f"  ({label}) ? @ {x},{y}")
        elif name == "vsettlements":
            self.cmd_vsettlements(arg)
        elif name == "pouchtrim":
            self.cmd_pouchtrim(arg)
        elif name == "satchel":
            self.cmd_satchel(arg)
        elif name == "consecrate":
            self.cmd_consecrate(arg)
        elif name == "panic":
            self.cmd_panic(arg)
        elif name == "upkeep":
            self.cmd_upkeep(arg)
        elif name == "herds":
            self.cmd_herds(arg)
        elif name == "craft":
            self.open_craft_status()
        elif name == "vn":
            self.cmd_vn(arg)
        elif name == "wilds":
            self.cmd_wilds(arg)
        elif name == "find":
            self.cmd_find(arg)
        elif name == "battle":
            self.cmd_battle(arg)
        elif name == "highlight":
            self.cmd_highlight(arg)
        elif name == "track":
            self.cmd_track(arg)
        elif name == "untrack":
            self.cmd_untrack(arg)
        elif name == "bot":
            self.cmd_bot(arg)
        elif name == "hunt":
            self.cmd_hunt(arg)
        elif name == "fence":
            self.cmd_fence(arg)
        elif name == "chaossea":
            self.cmd_chaossea(arg)
        elif name == "cube":
            self.cmd_cube(arg)
        elif name == "run":
            self.cmd_run(arg)
        elif name == "explore":
            self.cmd_explore(arg)
        elif name == "mapcheck":
            self.cmd_mapcheck(arg)
        elif name == "mapwipe":
            self.cmd_mapwipe(arg)
        elif name == "agent":
            self.cmd_agent(arg)
        elif name in self._macro_defs():
            self.cmd_macro(name, arg)
        elif name == "reagents":
            self.cmd_reagents(arg)
        elif name in ("mob", "mobs", "scan"):
            self.cmd_mob(arg)
        elif name == "kills":
            self.cmd_kills(arg)
        elif name == "stop":
            self._stop_all_automation("stopped")
        elif name == "speedruns":
            filt = arg.strip().lower()
            shown = 0
            for nm, entries in sorted(self.speedruns.items()):
                for rid, typ, desc in entries:
                    if filt and filt != typ.lower():
                        continue
                    tag = (f"{nm} x{len(entries)}"
                           if len(entries) > 1 else nm)
                    self.write_local(f"  {tag:<16} {typ:<9} {desc}")
                    shown += 1
            for nm, d in sorted(self.landmarks.items()):
                if filt and filt != "landmark":
                    continue
                self.write_local(f"  {nm:<16} {'landmark':<9} "
                                 f"{d.get('desc','')}")
                shown += 1
            self.write_local(f"{shown} entries. 'Go <name>' to "
                             "travel; filters: shop mob area eq misc "
                             "clan crafting landmark")
        elif name == "landmark" and self.map_backend == "sqlite":
            self.sql_landmark(arg)
        elif name == "landmark":
            bits = arg.split(None, 2)
            if not bits or bits[0] == "list":
                self._tin_landmark_list()
            elif bits[0] == "add" and len(bits) > 1:
                if not (self.locator and self.locator.located):
                    self.write_local("Not located on the map - can't "
                                     "save this room.", "#cc6666")
                else:
                    nm = bits[1].lower()
                    desc = bits[2] if len(bits) > 2 else self.room
                    self.landmarks[nm] = {"rid": self.locator.room_id,
                                          "desc": desc}
                    self.save_landmarks()
                    self.write_local(
                        f"Landmark '{nm}' saved (tt room "
                        f"{self.locator.room_id}). 'go {nm}' to "
                        "return.", "#66cc66")
            elif bits[0] == "del" and len(bits) > 1:
                if self.landmarks.pop(bits[1].lower(), None):
                    self.save_landmarks()
                    self.write_local(f"Landmark '{bits[1]}' deleted.")
                else:
                    self.write_local(f"No landmark '{bits[1]}'.",
                                     "#cc6666")
            else:
                self.write_local("Usage: #landmark add <name> [desc] "
                                 "| #landmark del <name>", "#cc6666")
        elif name in ("clearchat", "chatclear"):
            self.chat.configure(state="normal")
            self.chat.delete("1.0", "end")
            self.chat.configure(state="disabled")
            self.write_local("[chat/tell pane cleared]")
        elif name == "map" and self.map_backend == "sqlite":
            self.sql_map_command(arg.strip().lower())
        elif name == "map":
            a = arg.strip().lower()
            if a == "here":
                if self.locator and self.locator.located:
                    r = self.tmap.rooms[self.locator.room_id]
                    self.write_local(
                        f"Room {self.locator.room_id}: {r.name}  "
                        f"area: {r.area or '?'}"
                        + (f" [{r.coder}]" if r.coder else "")
                        + ("  (house)" if r.house else ""))
                    self.write_local(
                        "  patch syntax: {\"op\": \"redirect\", "
                        f"\"room\": {self.locator.room_id}, "
                        "\"exit\": \"<cmd>\", \"to\": <rid>}")
                else:
                    self.write_local("Not located.", "#cc6666")
            elif a in ("on", "start"):
                self.enter_mapping(auto=False)
            elif a == "new":
                mpath = paths.map_file(self.mud)
                if os.path.exists(mpath):
                    self.write_local(
                        f"[map] {os.path.basename(mpath)} already "
                        "exists - rename or delete it (and "
                        "landmarks.json / map-extra.json, whose room "
                        "ids belong to the old map) first.",
                        "#cc6666")
                elif not self.room:
                    self.write_local(
                        "[map] no current room data yet - walk into "
                        "a room so MIP reports it, then #map new.",
                        "#cc6666")
                else:
                    nm, exits, _v = mapdata.split_name(self.room)
                    use_exits = self.exits or exits
                    full = (f"{nm} ({','.join(use_exits)})"
                            if use_exits else nm)
                    with open(mpath, "w", encoding="utf-8") as f:
                        f.write("C 1000\n\n")
                        f.write("R {1} {0} {} {%s} {} {} {} {} {} {} "
                                "{1}\n" % full)
                    self.write_local(
                        f"[map] created {os.path.basename(mpath)} "
                        f"with seed room 1: {full}. Now '#map on' "
                        "and walk - new rooms persist as patches in "
                        "map-extra.json.", "#66cc66")
                    self.start_map_loader()
            elif a in ("off", "stop"):
                self.exit_mapping("manual")
            elif a == "rate":
                if self.locator and self.locator.located:
                    self.send_rating(self.locator.room_id)
                    self._pending_persist = None  # refresh only
                    self.write_local("[re-rating current room]",
                                     "#ffaa44")
                else:
                    self.write_local("Not located.", "#cc6666")
            else:
                self.write_local("Usage: #map here | on | off | rate")
        elif name == "record":
            self.arm_record(arg.strip().lower() or "character")
        elif name == "mapfix":
            if self.map_backend == "sqlite":
                self.sql_mapfix(arg)
            else:
                self.write_local("#mapfix is for the sqlite map backend "
                                 "only.", "#cc9933")
        elif name == "chart":
            if arg.strip():
                self.cmd_chartwalk(arg)      # Chart <entry> ... = auto-charter
            else:
                self.sql_chart_toggle()      # bare Chart = manual toggle
        elif name == "maproom":
            self.sql_maproom()
        elif name == "areadetail":
            self.sql_areadetail()
        elif name == "maprerate":
            self.sql_maprerate()
        elif name == "mapnote":
            self.sql_mapnote(arg)
        elif name == "mapoverland":
            self.sql_mapoverland(arg)
        elif name == "maplink":
            self.sql_maplink(arg)
        elif name == "mapunlink":
            self.sql_mapunlink(arg)
        elif name in ("toggle", "toggles"):
            self.cmd_toggle("" if name == "toggles" else arg)
        elif name == "maploc" and self.map_backend == "sqlite":
            v = self._sql_cur_vnum
            self.write_local(
                f"Current room: {v if v is not None else 'unknown'}"
                + (" (uncharted)" if v is not None and self.mapdb
                   and not self.mapdb.has_room(v) else ""))
        elif name == "maploc":
            if not self.tmap:
                self.write_local("Map not loaded.")
            elif self.locator.located:
                r = self.tmap.rooms[self.locator.room_id]
                self.write_local(f"Located: tt room "
                                 f"{self.locator.room_id} - {r.name} "
                                 f"[{r.area}]")
            else:
                self.write_local(f"Not located. Candidates: "
                                 f"{self.locator.cands[:10]}")
        elif name == "help":
            self.show_help()
        else:
            self.write_local(f"Unknown client command #{name}. "
                             "Try #help.")

    def show_help(self):
        for line in HELP_TEXT.splitlines():
            self.write_local(line)

    # ------------------------------------------------ live code reload
    def cmd_hotswap(self, _arg=""):
        """Reload katmud_lib into THIS running client (see HOTSWAP_SKIP
        above for why it works). Everything on `self` survives - a bot's
        route, Chaossea's visited rooms, Explore's BFS state - because
        only the class behind the instance is replaced.

        Also does what #reload does (cascade + katmud_scripts.py), so one
        command picks up an edit anywhere."""
        import importlib
        mods = hotswap_targets()
        bad = hotswap_syntax_errors(mods)
        if bad:
            for b in bad:
                self.write_local(f"[hotswap] {b}", "#cc6666")
            self.write_local("[hotswap] nothing reloaded.", "#cc6666")
            return
        try:
            for m in mods:
                importlib.reload(m)
        except Exception as e:
            # Half-reloaded and unrollable - say so plainly rather than
            # let the session limp on in a mixed state.
            self.write_local(f"[hotswap] FAILED mid-reload ({e}). The "
                             "session is now in a mixed state - relaunch.",
                             "#cc6666")
            return
        # The reload re-executed this module into its own dict, so these
        # globals are already the new classes.
        self.__class__ = MudClient
        for attr, cls in (("map", MapPane), ("conn", MudConnection),
                          ("mapdb", mapsql.MapDB),
                          ("cascade", config.Cascade),
                          ("viking_win", viking.VikingStatus)):
            obj = getattr(self, attr, None)
            if obj is not None:
                obj.__class__ = cls
        self.reload_cascade()
        self.load_scripts(announce=False)
        self.write_local(f"[hotswap] {len(mods)} modules reloaded, "
                         "cascade + scripts too.", "#66cc66")
        missing = sorted(hotswap_init_attrs(__file__) - set(vars(self)))
        if missing:
            self.write_local("[hotswap] new __init__ attributes this "
                             "instance never got: " + ", ".join(missing)
                             + " - relaunch if the new code reads them.",
                             "#cc9933")
        self.write_local("[hotswap] not covered: the connection reader "
                         "loop (already running old code), an open guild "
                         "or dialog window, and one stale tick from any "
                         "timer already pending.", "#557755")

    # ------------------------------------------------ scripts
    def load_scripts(self, announce=True):
        self.hooks = None
        if not os.path.exists(paths.SCRIPTS_FILE):
            if announce:
                self.write_local("No katmud_scripts.py found.")
            return
        import importlib.util
        try:
            spec = importlib.util.spec_from_file_location(
                "katmud_scripts", paths.SCRIPTS_FILE)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.hooks = mod
            if announce:
                self.write_local("katmud_scripts.py loaded.",
                                 "#66cc66")
        except Exception as e:
            # ALWAYS show errors - a silently dead script file cost a
            # morning of debugging once (2026-06-10)
            self.write_local(f"Script error: {e}", "#cc6666")

    def call_hook(self, name, *args):
        if self.hooks and hasattr(self.hooks, name):
            try:
                return getattr(self.hooks, name)(self, *args)
            except Exception as e:
                self.write_local(f"Hook {name} error: {e}", "#cc6666")
        return None

    # Guild-scoped Agent hooks (agent_spec.md): agent_<name> on the active
    # guild's module overrides the engine default. Unlike call_hook (the user's
    # personal katmud_scripts surface) this is shipped guild code that travels
    # with the guild; it returns `default` on a missing/erroring hook so each
    # call site can name its fallback inline.
    GUILD_AGENT_MODULES = {"changelings": changeling}

    def agent_hook(self, name, *args, default=None):
        mod = self.GUILD_AGENT_MODULES.get(self.guild.lower())
        fn = getattr(mod, f"agent_{name}", None) if mod else None
        if fn is None:
            return default
        try:
            return fn(self, *args)
        except Exception as e:
            self.write_local(f"agent_{name} error: {e}", "#cc6666")
            return default

    # ------------------------------------------------ context menu
    def output_context_menu(self, event):
        idx = self.text.index(f"@{event.x},{event.y}")
        line = self.text.get(f"{idx} linestart", f"{idx} lineend")
        menu = tk.Menu(self.root, tearoff=0)
        if line.strip():
            menu.add_command(
                label="Trigger from this line...",
                command=lambda: dialogs.BuilderDialog(
                    self, prefill_pattern=re.escape(line.strip()),
                    sample_line=line.strip()))
            menu.add_command(
                label="Copy line",
                command=lambda: (self.root.clipboard_clear(),
                                 self.root.clipboard_append(line)))
        menu.add_command(label="Aliases && Triggers...",
                         command=lambda: dialogs.BuilderDialog(self))
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def restore_pane_sashes(self):
        """Put the right-column split (text|panes divider) and the chat/map/info
        splits back where they were left. Runs once the panes have a real size -
        sash_place is a no-op on a zero-size pane, so retry until laid out."""
        sx = self._win_state("main_sash_x")
        rys = self._win_state("right_sash_y")
        if sx is None and not rys:
            return
        if self.paned.winfo_width() <= 1 or self.right_pane.winfo_height() <= 1:
            self.root.after(100, self.restore_pane_sashes)
            return
        try:
            if sx is not None:
                self.paned.sash_place(0, int(sx), 1)
            for i, y in enumerate(rys or []):
                self.right_pane.sash_place(i, 1, int(y))
        except (tk.TclError, ValueError, IndexError):
            pass

    def save_window_geometry(self):
        """Remember the main window's size/position/monitor (and maximized
        state) for next launch. When zoomed we keep the last NORMAL geometry
        so un-maximizing restores a sane size. Viking window saved too if
        open. Stored per CHARACTER, so a 3s and a 3k client running side by
        side each keep their own spot."""
        vals = {}
        try:
            zoomed = self.root.state() == "zoomed"
            vals["main_zoomed"] = zoomed
            if not zoomed:
                vals["main_geometry"] = self.root.geometry()
            if self.viking_win is not None and \
                    self.viking_win.winfo_exists():
                vals["viking_geometry"] = self.viking_win.geometry()
            if self.craft_win is not None and self.craft_win.winfo_exists():
                vals["craft_geometry"] = self.craft_win.geometry()
                vals["craft_topmost"] = bool(
                    self.craft_win.topmost_var.get())
                vals["craft_all_realms"] = bool(
                    self.craft_win.all_realms_var.get())
            # right-column sash positions: text|panes divider x, then the
            # chat/map/info divider ys (2 sashes for the 3 stacked panes).
            # Nested so a sash hiccup never blocks the geometry save.
            try:
                vals["main_sash_x"] = self.paned.sash_coord(0)[0]
                vals["right_sash_y"] = [self.right_pane.sash_coord(i)[1]
                                        for i in range(2)]
            except tk.TclError:
                pass
            self._save_win_state(**vals)
        except tk.TclError:
            pass

    def _take_focus(self):
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self.entry.focus_set()
        except tk.TclError:
            pass

    def _switch_character(self):
        picker.spawn_picker()
        self.on_close()

    def on_close(self):
        self.save_window_geometry()
        self._vocab_save()
        if self._maxes_dirty:
            self.persist_seen_max()
        if self.log_file:
            self.log_file.close()
        self.disconnect()
        self.root.destroy()


HELP_TEXT = """\
CLIENT COMMANDS - one per line. Full details: docs/COMMANDS.md
Capitalised words (Bot, Go, Map*...) work without '#'; lowercase goes to the MUD.

== CONNECTION & CONFIG ==
  #connect [host port]                connect; host/port override the profile
  #disconnect                         drop the connection
  #reload                             reload the config cascade + katmud_scripts.py
  #hotswap                            #reload plus the Python code, keeping the live session and bots
  #guild                              active guild and its layer file path
  Gswap <guild>                       switch the active guild live, no relaunch
  Gswap                               list guild layers for this mud
  Toggle <name>                       flip a side-pane switch (charting, mapdetail, flat, necroguard, blur...)
  Toggle                              list every switch and its state (also: Toggles)
  #separator <char>                   change the command separator (default ;)
  #histmin <n>                        only keep commands longer than n chars in history
  #tellsound <path.wav|beep|off>      sound on an incoming tell
  #log [file]                         toggle capturing EVERYTHING (text + protocol) to a log
  #help                               this list

== INPUT ==
  ;15el8esr(open gate)q               speedwalk: line starts with the separator; letters from 'speedwalk'
  ;;                                  a doubled separator is a literal character

== ALIASES, TRIGGERS, GAGS, CHAT ==
  #alias <name> = <cmds>              add/replace an alias (character layer; %1-%9, %*)
  #alias <name>                       delete that alias
  #aliases                            list aliases with their source layer
  #trigger /<regex>/ = <cmds>         add/replace a trigger (character layer)
  #trigger /<regex>/                  delete that trigger
  #triggers                           list triggers with layer, sound and party mode
  #trigmode /<regex>/ = <mode>        party | noparty | always
  #trigsound /<regex>/ = <snd>        attach a sound (path.wav | beep | off) to a trigger
  #party [on|off]                     set/toggle party mode (decides which trigmode triggers fire)
  #gag /<pattern>/                    toggle a gag: matching lines are hidden
  #gags                               list gags
  #chatgag /<pattern>/                toggle a gag on the chat/tell pane only
  #chatgags                           list chat gags
  #ignore <name>                      toggle hiding a player's chat + tells everywhere
  #ignore                             list ignored players
  #clearchat                          clear the chat/tell pane (also: #chatclear)
  #keys                               list keybindings and their source layer
  #var <name> = <value>               set a script variable
  #var [name]                         show one variable, or list all
  loop guards: a runaway trigger is auto-suppressed; >25 fires in 3s pauses all
  triggers until #reload. JSON keys: "cooldown": <secs>, "recursion_limit": <n>.

== FIGHT ROUTINES, LOOT, TRACKING ==
  Corpse                              show the on-kill loot routine (solo/party, layer, which is active)
  Corpse [solo] <cmds>                set the solo routine; separate commands with '/', not ';'
  Corpse party <cmds>                 set the party routine (falls back to solo if unset)
  Corpse off                          switch it off, keeping the commands
  Corpse on                           re-arm it
  Corpse [solo|party] clear           wipe the routine
  Corpse presets                      list saved routines
  Corpse preset <name>                switch to a saved routine
  Corpse preset save <name>           save the current routine under a name
  Corpse preset delete <name>         delete a saved routine
  Combat                              show the per-fight routine
  Combat <cmd>                        add a command run at the start of every fight
  Combat if <round> <hp%> <cmd>       add one that fires after <round> rounds with enemy >= <hp%>
  Combat rem <cmd>                    remove an always-run command
  Combat rem if <round> <hp%>         remove a conditional
  Combat off                          disable without losing the lists (Combat on re-enables)
  Combat clear                        wipe the lists
  Track <name> [low]                  watch a skill/power/reagent in the info pane (see guild sections)
  Untrack <name>                      stop tracking it
  Track                               list what is tracked
  Reminder <time> <text>              one-shot reminder, e.g. 'Reminder 1h30m reboot soon'
  Reminder every <time> <text>        repeating reminder
  Reminder                            list pending reminders (also: Reminders)
  Reminder clear [id|all|expired]     cancel one, all, or drop the already-fired ones

== BOTS & AUTOMATION ==
  #stop                               kill switch for Bot/Hunt/Fence/Run/Explore/Chart/Agent/macros (not Chaossea)
  Esc                                 panic key: unfreeze output, else stop automation, else clear input
  #deadman <minutes|off>              idle cutoff: stop automation after N minutes without input
  Upkeep hp 99% rejuvenate            send a command on each new hp reading under 99% (sp 300 = flat number)
  Upkeep gp1 >80% meditate            ... or while a vital is OVER a threshold
  Upkeep gp2 <1000 a/(b c)/d combat   several commands split by /; anytime (not in a death room) unless 'combat'
  Upkeep | Upkeep remove hp [99%]     list rules / remove hp's rule (threshold picks one of several)
  Upkeep off | Upkeep hp off          clear all / clear one vital
  Panic sp 300 | Panic rad >90%       panic trigger: below (or > above) a number or %, combat only
  Panic out                           the ONE escape every trigger sends; stops bots, red line + chime
  Panic reverse [off]                 each fight's escape = the way back to the room you came from (Panic <cmd> = fallback)
  Panic | Panic remove sp | off       list / remove a trigger / clear all (lowercase panic goes to the mud)
                                      vitals: hp/sp/gp1/gp2 or the guild's bar names (seid, vig, will...)
  Bot                                 roam this area, fighting aggro mobs as they engage
  Bot mapless                         same, by direction only (zones that can't be charted)
  Hunt                                roam this area and actively attack every mob
  Hunt mapless                        same, by direction only
  Hunt <target>                       roam, killing only <target>
  Hunt <target> <watch>               farm <target>; stop and alert when <watch> shows up
  Hunt mapless <target> [watch]       mapless targeted hunt
  Fence <dir> [target] [watch]        hunt every way from here EXCEPT <dir>; one level only
  Hunt off                            stop Hunt/Fence (Bot off stops Bot)
  Hunt debug                          toggle per-room reporting (also: Bot debug, Fence debug)
  Run <bot> [loop] [step]             run a fixed-route bot from muds/<mud>/bots/*.json
  Run <bot> here                      start at the step for the room you are in
  Run resume                          restart the last bot from where it stopped
  Run                                 list bots, or show progress
  Run off                             stop
  Agent [on|full]                     chart the whole area, then hunt it, healing/fleeing per guild
  Agent hunt                          hunt phase only (Agent explore: explore phase only)
  Agent status                        mode, phase, goal, hp and pools (bare Agent too)
  Agent debug                         toggle per-tick goal reporting
  Agent off                           stop
  Chaossea                            Sea of Chaos: find charm + cube, then retreat
  Chaossea fight                      kill every mutant, ignore drops
  Chaossea resume                     resume the previous run
  Chaossea clear                      wipe the temp map without restarting
  Chaossea off                        stop (#stop does NOT stop Chaossea)
  pause game / unpause game           3k Section Z: sent to the MUD; also remembers/restores the room

== MAPPING & TRAVEL ==
  Go <name>                           walk to a landmark (also: #go)
  Landmark                            list landmarks with room numbers (also: #landmark list)
  #landmark add <name> [desc]         save the current room as a landmark
  #landmark del <name>                delete a landmark
  #speedruns [filter]                 list speedrun destinations (tin map)
  Chart                               toggle map-building mode (input gated one move at a time)
  Chart <entry> [return] [simple]     auto-chart a whole area through <entry>, then come back
  Chart off                           stop the auto-charter
  Explore                             auto-chart this area's open stubs (while running: stubs left)
  Explore fence <dir> [<dir>...]      Explore, but never take those exits from this room
  Explore off                         stop
  Mapcheck                            read-only audit of this area's mischarts and unrated rooms
  Mapwipe                             preview wiping this area's rooms and exits
  Mapwipe confirm                     DELETE this area's rooms and exits for a re-chart
  Areadetail                          this area: coder, rooms, mobs seen, untested exits
  Maproom                             full details for the current room
  Maprerate                           re-send the rating request for this room
  Mapnote <text>                      attach a note to this room
  Mapnote clear                       clear the room note
  Mapoverland <name>                  name the area-less overland you stand on as an area
  Mapoverland                         re-flood a named overland to pick up new rooms
  Maplink <dir> [cmd] <destvnum>      manually chart an exit
  Mapunlink <dir|cmd>                 remove a charted exit
  Mapfix <dir>                        show a special exit's record
  Mapfix <dir> <field> <value>        set cmd | setup | return | wait on a special exit
  Mapfix <dir> relink <vnum|clear>    repoint an exit's destination
  Mapfix <dir> clear                  clear the special-exit record
  Mapfind <text>                      tin map: list rooms matching a name/area, with ids and exits
  Mapfind                             glance and pin the map if exactly one room matches
  Mapgo <id>                          tin map: pin the map to that room
  #map here                           current room: vnum, area, charted exits (bare #map too)
  #map on                             resume charting/mapping (#map off pauses)
  #map rate                           re-rate the current room
  #map new                            tin map: bootstrap a blank map from this room
  #maploc                             current vnum / located room, or candidates
  #record [scope]                     tin map: record the next observed edge

== KILLS, MOBS, STATS ==
  #kills                              this character's kill totals, top 3 and last 10
  #kills all                          the same across every character
  #kills mobs [name]                  kills grouped by mob
  #kills best [all]                   kill tracker window: best XP and XP/min by area
  Scan <name>                         search the mob database (also: #mob <name>)
  Scan                                mob count (also: #mobs)
  #dmg                                damage table: rounds, hits, damage per round/hit
  #dmg reset                          zero the damage tracker

== DEBUG & PROTOCOL ==
  #cstats                             combat state flags (in_combat, enemy, Run)
  #cstats clear                       force in_combat off when stuck
  #hpbar                              dump the raw + stripped hpbar fields
  #chartdebug                         toggle the chart-gate trace
  #mapdebug                           tin map: narrate every command and room packet
  #markers                            report mob/player marker lines (needs the italics/underline asets)
  #raw                                toggle raw output display
  #mip                                re-send the MIP handshake
  #mipraw                             toggle raw MIP display; off writes logs/mip_<time>.log
  #gmcpsub                            reprint the last Core.Supported (packages + subscriptions)
  #gmcpsend <payload>                 send a raw GMCP message
  #roomrefresh [info|contents|map]    re-ask GMCP for this room's packages and time the reply

== 3S CRAFTING & STORAGE ==
  Craft                               open the Crafting panel (build timers, tokens, souls, skills)
  Toggle cbuilt                       alert when a build finishes (also: cready, cwell, crank, csound)
  Satchel                             read stashlist, combine fragments/essences up, stash the results
  Consecrate [<pct>|off]              angels: show/set the Essence % that auto-fires consecrate

== BLADESINGERS ==
  Track <skill>                       GXP still needed to raise it; costs refresh from 'skills'
  Toggle blur                         auto-fire the kickoff blur before a reset wastes charges
  Autoregen <item>                    3k guild macro: prepare, then inscribe the runes (Autoregen off stops)

== NECROMANCERS ==
  Track <name> [low]                  watch a power/reagent count; dim-red below <low>
  Reagents [n]                        'gs' then buy each reagent up to n (default 999)
  Toggle necroguard                   auto con/protection/veil

== SHAMANS (3s) ==
  Wilds                               where you are in the wilds (type shmap if unknown)
  Wilds gather [terrain]              walk to the nearest cell not gathered in 3h, gather, repeat
  Wilds stop                          stop gathering
  Wilds reset                         forget gather cooldowns so the next sweep covers every cell
  Find <text>                         walk every room of this area (or the wilds) until a mob/item name contains <text> (Toggle flat: no up/down)
  Find resume                         keep searching for the same text, skipping searched cells
  Find off                            stop (pauses in fights unless Toggle ignorecombat)
  Battle <target>                     Warfields: hunt the field, attacking only mobs named <target> (e.g. confederate)
  Battle off                          stop (also stops itself when the battle is over)
  Highlight <text> <color>            color <text> wherever it shows (last word = color, e.g. Highlight Up for bids hiblue)
  Highlight <text> off                remove it;  Highlight  lists them
  Track <skill>                       category GXP still needed; costs refresh from shskills

== VIKINGS (3s) ==
  #viking                             open the Viking status window
  #vmarks                             list guild-map coordinate landmarks (Go <name> walks there)
  Vskills                             read vskills to refresh the Skills tab's pools and costs
  Track <skill>                       pool GXP and daler still needed; costs refresh from Vskills
  Pouchtrim                           discard all but one of every T1/T2 mushroom in vpouch
  Missionlist                         recommend missions for the most net daler within stock + quota
  Missionlist top5                    best five, ignoring the quota
  VNlist [metric]                     recommend newbie errands by daler (default) or a good
  VNlist top5                         best five, ignoring the quota
  VNlist clear                        wipe the Newbie Errands section from the info pane
  VN <id> <start> <dest>              run a newbie fetch errand end to end
  Herds                               buy every tagged livestock row across all 13 lineages
  #vperf                              toggle the Viking feed perf trace

== SCRIPT HOOKS (katmud_scripts.py, #reload to refresh) ==
  on_connect(client)                  after connecting
  on_line(client, clean)              every output line
  on_command(client, cmd)             every command you send
  on_mip(client, tag, data)           every MIP packet
  on_vitals(client, v)                every vitals update
  on_tick(client)                     every timer tick
"""


def run(profile_id):
    paths.ensure_dirs()
    data, err = profiles.load()
    entry = profiles.get(data, profile_id)
    if entry is None:
        import tkinter.messagebox as mb
        root = tk.Tk()
        root.withdraw()
        mb.showerror("KatMUD",
                     f"No profile '{profile_id}' in profiles.json."
                     + (f"\n(profiles.json error: {err})" if err
                        else ""))
        root.destroy()
        return
    root = tk.Tk()
    app = MudClient(root, entry, data)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()
