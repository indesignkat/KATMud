"""3s crafting (rebuilt 2026-11): GMCP state, `cscore`/`cenchant` text
scrape, alerts and the detached Crafting panel (`Craft`).

Wire facts, from logs/gmcp_login_20261116_201338.log (docs/gmcp/craft.md):
  * Core.Supported advertises Craft.State/Info/Extra; what actually arrives
    is Craft.Statedata / Infodata / Skills / Jobs / Structures (handled
    here) plus Recipes and Market (not shown, so not handled).
  * Big values are split across packets with the chunk number IN THE KEY:
    `skills`, `skills_1`, ... Every skill is re-sent on any change.
  * Craft.Jobs `builds[].due` is a unix epoch.

GMCP does not carry the next production tick, universal tokens, legacy XP,
essence or locked-skill prerequisites. Those are read off `cscore` and
`cenchant` when the player types them - never auto-sent - and shown as of
that read. Token stash limits are in neither, so nothing warns on them.
"""
import os
import re
import time
import tkinter as tk

from . import widgets

REALMS = ("Chaos", "Fantasy", "Science")
CRAFT_BG = "#14161a"

_CHUNK_RE = re.compile(r"_\d+$")
_STATE_KEYS = ("souls", "soul_cap", "soul_tiers", "stock_used", "stock_cap")
_INFO_KEYS = ("realms", "bonuses", "soul", "storage", "standing")
_JOB_KEYS = ("builds", "ready", "queues", "pending_builds", "masterwork",
             "queue_total", "queue_cap")


def new_state():
    return {"skills": {}, "tokens": {}, "bldgs": [], "text": {}}


def merge(state, pkg, data):
    """Fold one Craft.* packet into state. True if anything changed.
    Unknown packages and keys are ignored."""
    if not isinstance(data, dict):
        return False
    before = repr(state)
    sub = pkg.partition(".")[2].lower()
    for key, val in data.items():
        base = _CHUNK_RE.sub("", key)
        if sub == "skills" and base == "skills" and isinstance(val, dict):
            state["skills"].update(val)
        elif sub == "statedata":
            if base.startswith("tokens_") and isinstance(val, list):
                state["tokens"][base[7:].capitalize()] = val
            elif key in _STATE_KEYS:
                state[key] = val
        elif sub == "infodata" and key in _INFO_KEYS:
            state[key] = val
        elif sub == "jobs" and key in _JOB_KEYS:
            state[key] = val
        elif sub == "structures" and base == "bldgs" and \
                isinstance(val, list):
            # Sent in chunks of 12: `bldgs`, then `bldgs_1`, ... The
            # unsuffixed one comes first and starts a fresh list, so a
            # list that shrinks cannot keep a stale later chunk.
            n = int(key[len(base) + 1:]) if key != base else 0
            if n == 0:
                state["_bldg_chunks"] = {}
            chunks = state.setdefault("_bldg_chunks", {})
            chunks[n] = [b.split("|") for b in val if isinstance(b, str)]
            state["bldgs"] = [b for i in sorted(chunks) for b in chunks[i]]
    return repr(state) != before


# ---- typed-readout scrape -------------------------------------------------

_FRAME_RE = re.compile(r"^-~\[(.*)\]~-\s*$")
# "Next production tick" until 2026-11-19, "Next material batch" since
_TICK_RE = re.compile(r"Next (?:production tick|material batch):\s*(.+)")
_DUR_RE = re.compile(r"(\d+)\s*([dhms])")
_UNIT = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_NUM_RES = (("universal", re.compile(r"Universal tokens:\s*(\d+)")),
            ("legacy_xp", re.compile(r"Unspent legacy XP:\s*(\d+)")),
            ("prime", re.compile(r"Prime Essence \(all realms\):\s*(\d+)")))
_ESS_RE = re.compile(r"Essence:\s*(\d+)\s+Greater:\s*(\d+)\s+"
                     r"Sanctum:\s*(\S+)")
_LOCK_RE = re.compile(r"^(\S.*?)\s{2,}(\S.*)$")
_REQ_RE = re.compile(r"^(.+?) (\d+) \((\d+)\)$")
_LOCK_END = ("Drop Skills", "General Skills", "Tokens")


def skill_key(name):
    return name.strip().lower().replace(" ", "-")


def scan_line(text, clean, now=None):
    """Feed one line of mud text. `text` is state["text"]. True if a value
    the panel shows changed."""
    m = _FRAME_RE.match(clean)
    if not m:
        return False
    body = m.group(1).strip()
    if not body:
        return False
    before = repr(text)
    if body == "Crafting Score":
        # cscore leaves the universal line out once none are left, so a
        # count from an earlier cscore must not outlive this one.
        text.pop("universal", None)
    if body in REALMS:
        text["_realm"] = body
    elif body == "Locked Skills":
        text["_locked"] = True
        text["prereqs"] = {}
    elif body in _LOCK_END:
        text["_locked"] = False
    m = _TICK_RE.search(body)
    if m:
        secs = sum(int(n) * _UNIT[u] for n, u in _DUR_RE.findall(m.group(1)))
        text["tick_due"] = (time.time() if now is None else now) + secs
    for key, rx in _NUM_RES:
        m = rx.search(body)
        if m:
            text[key] = int(m.group(1))
    m = _ESS_RE.search(body)
    if m and text.get("_realm"):
        text.setdefault("essence", {})[text["_realm"]] = (
            int(m.group(1)), int(m.group(2)), m.group(3))
    if text.get("_locked"):
        m = _LOCK_RE.match(body)
        if m:
            reqs = [_REQ_RE.match(r.strip()) for r in m.group(2).split(" + ")]
            if all(reqs):
                text["prereqs"][skill_key(m.group(1))] = [
                    (r.group(1), int(r.group(2))) for r in reqs]
    return repr(text) != before


def ranks_short(state, skill):
    """How many prerequisite ranks a locked skill is short, off the live
    GMCP ranks. None when its prerequisites have not been read."""
    reqs = state["text"].get("prereqs", {}).get(skill)
    if not reqs:
        return None
    short = 0
    for name, need in reqs:
        have = (state["skills"].get(skill_key(name)) or {}).get("rank", 0)
        short += max(0, need - have)
    return short


# ---- snapshot file (for a spreadsheet) --------------------------------------

def snapshot_rows(state, now, character=""):
    """The whole crafting state as (key, value) rows, e.g.
    ("skill|jewelcraft|rank", 20). One flat table is the easiest thing for a
    spreadsheet to load and look values up in."""
    text = state["text"]
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    rows = [("meta|updated", stamp(now)), ("meta|character", character)]
    for key in ("universal", "legacy_xp", "prime"):
        if key in text:
            rows.append(("acct|" + key, text[key]))
    if "tick_due" in text:
        rows.append(("acct|tick_due", stamp(text["tick_due"])))
    for key in _STATE_KEYS:
        if key != "soul_tiers" and key in state:
            rows.append(("acct|" + key, state[key]))
    for key in ("queue_total", "queue_cap"):
        if key in state:
            rows.append(("jobs|" + key, state[key]))
    if "ready" in state:
        rows.append(("jobs|ready", len(state["ready"] or ())))
    for realm, r in sorted((state.get("realms") or {}).items()):
        if isinstance(r, dict):
            rows += [("realm|%s|%s" % (realm, k), r[k])
                     for k in ("level", "xp") if k in r]
    for realm, e in sorted((text.get("essence") or {}).items()):
        rows += [("essence|%s|%s" % (realm, k), v)
                 for k, v in zip(("essence", "greater", "sanctum"), e)]
    for t in state.get("soul_tiers") or ():
        if isinstance(t, dict):
            rows += [("soul|%s|%s" % (t.get("tier"), k), t.get(k))
                     for k in ("name", "count", "cap")]
    for realm, toks in sorted(state["tokens"].items()):
        rows += [("token|%s|%s" % (realm, t.get("level")), t.get("qty"))
                 for t in toks if isinstance(t, dict)]
    for name in sorted(state["skills"]):
        s = state["skills"][name]
        if isinstance(s, dict):
            rows += [("skill|%s|%s" % (name, k), s[k])
                     for k in ("rank", "into", "to_next", "unlocked",
                               "can_train", "train_cost", "train_tier",
                               "train_realm") if k in s]
    for b in state["bldgs"]:
        rows.append(("bldg|%s|tier" % b[0], b[1] if len(b) > 1 else ""))
    for b in state.get("builds") or ():
        if isinstance(b, dict):
            rows.append(("build|%s|tier" % b.get("building"), b.get("tier")))
            if isinstance(b.get("due"), (int, float)):
                rows.append(("build|%s|due" % b.get("building"),
                             stamp(b["due"])))
    return rows


def write_snapshot(path, rows):
    """Written to a temp file and swapped in, so a spreadsheet refreshing
    at the same moment never reads half a file."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("Key\tValue\n")
        for key, val in rows:
            f.write("%s\t%s\n" % (key, str(val).replace("\t", " ")))
    os.replace(tmp, path)


# ---- alerts ---------------------------------------------------------------

ALERTS = (("cbuilt", "crafting: building finished"),
          ("cready", "crafting: items ready to collect"),
          ("cwell", "crafting: Soul Well full"),
          ("crank", "crafting: skill ranked up"))


def snapshot(state):
    """The values alerts compare across a packet."""
    return {"ready": len(state.get("ready") or ()),
            "well_full": bool(state.get("soul_cap")) and
            state.get("souls", 0) >= state["soul_cap"],
            "ranks": {k: v.get("rank") for k, v in state["skills"].items()
                      if isinstance(v, dict)}}


def packet_alerts(prev, cur):
    """[(alert key, message)] for the change from snapshot prev to cur."""
    out = []
    if cur["ready"] > prev["ready"]:
        out.append(("cready", "%d item%s ready to collect (ccollect)"
                    % (cur["ready"], "" if cur["ready"] == 1 else "s")))
    if cur["well_full"] and not prev["well_full"]:
        out.append(("cwell", "Soul Well is full"))
    for name, rank in sorted(cur["ranks"].items()):
        old = prev["ranks"].get(name)
        if old is not None and rank is not None and rank > old:
            out.append(("crank", "%s reached rank %d"
                        % (name.replace("-", " ").title(), rank)))
    return out


def due_alerts(state, announced, now):
    """Builds whose `due` has passed and were not announced yet."""
    out = []
    for b in state.get("builds") or ():
        if not isinstance(b, dict):
            continue
        # not keyed on `due`: the mud re-sends it a few seconds later
        key, due = (b.get("building"), b.get("tier")), b.get("due")
        if isinstance(due, (int, float)) and due <= now and \
                key not in announced:
            announced.add(key)
            out.append(("cbuilt", "%s T%s finished building"
                        % (key[0], key[1])))
    return out


# ---- panel ----------------------------------------------------------------

def fmt_left(secs):
    secs = int(secs)
    if secs <= 0:
        return "done"
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return "%dd %dh" % (d, h)
    if h:
        return "%dh %02dm" % (h, m)
    return "%dm %02ds" % (m, s)


def _bar(into, total, width=10):
    # banked XP can exceed the rank's bar (legacy XP assigned ahead of ctrain)
    fill = min(width, int(width * into / total)) if total > 0 else 0
    return "[" + "|" * fill + "-" * (width - fill) + "]"


def active_realms(state):
    """Realms the account has touched: tokens held, or a skill past its
    starting rank. All three when none stands out."""
    hit = set()
    for realm, toks in state["tokens"].items():
        if any(isinstance(t, dict) and t.get("qty") for t in toks):
            hit.add(realm)
    for s in state["skills"].values():
        if isinstance(s, dict) and s.get("train_realm") in REALMS and \
                (s.get("rank", 1) > 1 or s.get("into")):
            hit.add(s["train_realm"])
    return [r for r in REALMS if r in hit] or list(REALMS)


def _skill_rows(state, names):
    out = []
    for name in names:
        s = state["skills"][name]
        label = name.replace("-", " ").title()
        if not s.get("unlocked"):
            short = ranks_short(state, name)
            reqs = state["text"].get("prereqs", {}).get(name)
            need = " + ".join("%s %d" % r for r in reqs) if reqs else "locked"
            # "away" only when the prerequisite itself can be trained now
            away = short == 1 and all(
                (state["skills"].get(skill_key(n)) or {}).get("unlocked")
                for n, _ in reqs)
            word = "1 rank away:" if away else "needs"
            row = "  %-16s %s %s" % (label, word, need)
            if len(row) > 44:
                row = "  %s\n      %s %s" % (label, word, need)
            out.append((row, "ok" if away else "dim"))
            continue
        into, left = s.get("into", 0), s.get("to_next", 0)
        out.append(("  %-16s R%-3s %s %d/%d"
                    % (label, s.get("rank", "?"), _bar(into, into + left),
                       into, into + left),
                    "ok" if s.get("can_train", 0) > 0 else "val"))
    return out


# What one token of each tier is worth in tier-1 tokens when it pays a
# lower-tier cost (the game's "Qty (with higher)" column, 2026-11-18:
# 53 legendary showed as 1456 worn / 697 weathered / 318 rune / 159 radiant).
TOKEN_VALUE = (1, 2, 4, 8, 27)


def effective_tokens(toks):
    """Per tier, what that realm's tokens can pay at that tier: its own
    count plus every higher token broken down, rounded down per token as
    the game does (one legendary pays 13 weathered, not 13.5)."""
    qty = [(t.get("qty") or 0) if isinstance(t, dict) else 0 for t in toks]
    out = []
    for i in range(len(qty)):
        out.append(qty[i] + sum(
            qty[j] * (TOKEN_VALUE[j] // TOKEN_VALUE[i])
            for j in range(i + 1, min(len(qty), len(TOKEN_VALUE)))))
    return out


def panel_lines(state, now, all_realms=False):
    """[(text, tag)] for the whole panel; kept under ~44 columns."""
    text = state["text"]
    realms = list(REALMS) if all_realms else active_realms(state)
    out = [("Crafting", "sec")]
    due = text.get("tick_due")
    if due is None:
        out.append(("  next tick   ? (type cscore)", "dim"))
    elif due > now:
        out.append(("  next tick   %s" % fmt_left(due - now), "val"))
    else:
        out.append(("  next tick   passed (type cscore)", "dim"))
    if text.get("universal"):           # left out when there are none
        out.append(("  universal   {:,}".format(text["universal"]), "val"))
    if "legacy_xp" in text:
        out.append(("  legacy XP   {:,}".format(text["legacy_xp"]), "val"))
    else:
        out.append(("  legacy XP   ? (type cscore)", "dim"))

    ready = state.get("ready")
    if ready is None:
        out.append(("\nReady to collect   ?", "sec"))
    elif ready:
        out.append(("\nReady to collect   %d  - ccollect" % len(ready),
                    "alert"))
    else:
        out.append(("\nReady to collect   0", "sec"))

    out.append(("\nBuildings", "sec"))
    builds = [b for b in state.get("builds") or () if isinstance(b, dict)]
    for b in sorted(builds, key=lambda b: b.get("due") or 0):
        left = (b.get("due") or 0) - now
        out.append(("  %-20s T%s  %s" % (b.get("building"), b.get("tier"),
                                         fmt_left(left)),
                    "ok" if left <= 0 else "cyan"))
    for b in state["bldgs"]:
        out.append(("  %-20s T%s  built"
                    % (b[0], b[1] if len(b) > 1 else "?"), "val"))
    if not builds and not state["bldgs"]:
        out.append(("  none", "dim"))

    out.append(("\nTokens", "sec"))
    for realm in realms:
        toks = state["tokens"].get(realm)
        if not toks:
            continue
        out.append(("  " + realm, "cyan"))
        eff = effective_tokens(toks)
        for t, total in zip(toks, eff):
            if isinstance(t, dict):
                qty = t.get("qty") or 0
                more = " ({:,})".format(total) if total != qty else ""
                out.append(("    %-14s %s%s" % (t.get("name"), qty, more),
                            "val" if total else "dim"))
    if not state["tokens"]:
        out.append(("  no data yet", "dim"))

    out.append(("\nSouls", "sec"))
    if "souls" not in state:
        out.append(("  no data yet", "dim"))
    elif not state.get("soul_cap"):
        out.append(("  no Soul Well built", "dim"))
    else:
        full = state["souls"] >= state["soul_cap"]
        out.append(("  well  %s / %s%s" % (state["souls"], state["soul_cap"],
                                           "  FULL" if full else ""),
                    "alert" if full else "val"))
        for t in state.get("soul_tiers") or ():
            if isinstance(t, dict):
                out.append(("    %-10s %s / %s" % (t.get("name"),
                                                   t.get("count"),
                                                   t.get("cap")),
                            "val" if t.get("count") else "dim"))
    if "stock_cap" in state:
        out.append(("  storage  %s / %s" % (state.get("stock_used", 0),
                                            state["stock_cap"]), "val"))

    out.append(("\nSkills", "sec"))
    by_realm = {}
    for name in sorted(state["skills"]):
        s = state["skills"][name]
        if isinstance(s, dict):
            by_realm.setdefault(s.get("train_realm"), []).append(name)
    for realm in realms:
        if realm in by_realm:
            lvl = ((state.get("realms") or {}).get(realm) or {}).get("level")
            out.append(("  %s%s" % (realm, "  (realm R%s)" % lvl
                                    if lvl is not None else ""), "cyan"))
            out.extend(_skill_rows(state, by_realm[realm]))
    other = [n for r, names in by_realm.items() if r not in REALMS
             for n in names]
    if other:
        out.append(("  Drop & General", "cyan"))
        out.extend(_skill_rows(state, sorted(other)))
    hidden = [r for r in REALMS if r not in realms and r in by_realm]
    if hidden:
        out.append(("  hidden: %s" % ", ".join(hidden), "dim"))
    if not state["skills"]:
        out.append(("  no data yet", "dim"))

    out.append(("\nEssence", "sec"))
    ess = text.get("essence")
    if not ess:
        out.append(("  ? (type cenchant)", "dim"))
    else:
        for realm in realms:
            if realm in ess:
                e, g, sanctum = ess[realm]
                out.append(("  %-8s %d  greater %d  sanctum %s"
                            % (realm, e, g, sanctum), "val"))
        if "prime" in text:
            out.append(("  prime    %d" % text["prime"], "val"))
    return out


class CraftStatus(tk.Toplevel):
    """Detached Crafting panel. One Text pane, like BladeStatus; redraws
    only when the rendered lines differ, so the client may call
    update_state() as often as it likes."""

    def __init__(self, master, fonts=None, on_close=None, geometry=None,
                 topmost=False, all_realms=False):
        super().__init__(master)
        self.title("Crafting")
        self.configure(bg=CRAFT_BG)
        self.geometry(geometry or "380x640")
        self.on_close = on_close
        self.protocol("WM_DELETE_WINDOW", self._closed)
        widgets.add_window_menu(self, topmost)
        f = fonts or {}
        self.mono = f.get("mono", (widgets.MONO, 11))
        self._state = None
        self._drawn = None
        self.all_realms_var = tk.BooleanVar(value=bool(all_realms))
        tk.Checkbutton(self, text="All realms", variable=self.all_realms_var,
                       command=self._redraw, bg=CRAFT_BG, fg="#aaaaaa",
                       selectcolor=CRAFT_BG, activebackground=CRAFT_BG,
                       activeforeground="#cccccc", font=self.mono,
                       anchor="w").pack(side="top", fill="x")
        sb = tk.Scrollbar(self)
        sb.pack(side="right", fill="y")
        self.txt = tk.Text(self, bg=CRAFT_BG, fg="#cccccc", font=self.mono,
                           wrap="none", state="disabled", padx=10, pady=8,
                           highlightthickness=0, borderwidth=0,
                           yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.configure(command=self.txt.yview)
        for tag, colour in (("val", "#cccccc"), ("dim", "#777777"),
                            ("cyan", "#6fb6d6"), ("ok", "#46c246"),
                            ("alert", "#ffcc44")):
            self.txt.tag_configure(tag, foreground=colour)
        self.txt.tag_configure("sec", foreground="#d79030",
                               font=f.get("mono_bold",
                                          (widgets.MONO, 11, "bold")))

    def _closed(self):
        if self.on_close:
            self.on_close()
        self.destroy()

    def _redraw(self):
        if self._state is not None:
            self.update_state(self._state)

    def update_state(self, state):
        if not self.winfo_exists():
            return
        self._state = state
        lines = panel_lines(state, time.time(), self.all_realms_var.get())
        if lines == self._drawn:
            return
        self._drawn = lines
        pos = self.txt.yview()[0]
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        for text, tag in lines:
            self.txt.insert("end", text + "\n", tag)
        self.txt.configure(state="disabled")
        self.txt.yview_moveto(pos)
