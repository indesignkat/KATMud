"""One line per kill: who, what, how long, and what the corpse paid.

Written to logs/kills.tsv (tab-separated, opens in a spreadsheet), shared by
every character so token and soul tiers can be compared across them.

A kill starts at GMCP Room.Death and is held for a few seconds, because the
lines that say what it paid arrive after it:
    You bind 1 Faint soul from the remains.
    You salvage 1 Weathered Fantasy Token from the remains.
Room.Death fires for anything that dies in the room. A death is written
only when its killer is the active character - the name the mud's "X dealt
the killing blow" line gives - or when it paid this character a token or
soul, which is how a companion's kill still counts.
"""
import os
import re
import time

COLUMNS = ("time", "mud", "character", "mob", "killer", "rounds",
           "token_qty", "token_tier", "token_realm", "soul_qty", "soul_tier",
           "class", "area", "vnum", "xp", "secs")
HOLD_S = 5.0

_TOKEN_RE = re.compile(
    r"^You salvage (\d+) (\S+) (\S+) Tokens? from the remains\.")
_SOUL_RE = re.compile(r"^You bind (\d+) (\S+) souls? from the remains\.")


def start(pending, now, mob, killer, rounds, mine=False, **extra):
    """Open a record for a death. `pending` is the caller's list; `mine`
    says the killer is the active character."""
    rec = dict.fromkeys(COLUMNS, "")
    rec.update(extra, mob=mob, killer=killer, rounds=rounds or 0, _t=now,
               _mine=bool(mine))
    pending.append(rec)
    return rec


def scan_line(pending, clean):
    """Attach a payout line to the oldest kill still missing that payout.
    True if the line was one."""
    for rx, keys in ((_TOKEN_RE, ("token_qty", "token_tier", "token_realm")),
                     (_SOUL_RE, ("soul_qty", "soul_tier"))):
        m = rx.match(clean)
        if m:
            for rec in pending:
                if rec[keys[0]] == "":
                    rec.update(zip(keys, m.groups()))
                    break
            return True
    return False


def note_rounds(pending, rounds):
    """The kill text knows the fight's length better than Room.Death, which
    can arrive after the counter was cleared."""
    if pending and rounds and rounds > pending[-1]["rounds"]:
        pending[-1]["rounds"] = rounds


def due(pending, now):
    """Pop and return the records whose hold has expired and that are ours
    (our killing blow, or a payout). Others are dropped."""
    out = []
    while pending and now - pending[0]["_t"] >= HOLD_S:
        rec = pending.pop(0)
        if rec["_mine"] or rec["token_qty"] != "" or rec["soul_qty"] != "":
            out.append(rec)
    return out


def _line(row):
    return "\t".join(str(row.get(c, "")).replace("\t", " ")
                     for c in COLUMNS) + "\n"


def write(path, recs):
    old = read(path)
    try:
        with open(path, encoding="utf-8") as f:
            current = f.readline().rstrip("\n") == "\t".join(COLUMNS)
    except OSError:
        current = False
    # A file from before a column was added is rewritten under the new
    # header, so every row lines up in a spreadsheet.
    with open(path, "a" if current else "w", encoding="utf-8") as f:
        if not current:
            f.write("\t".join(COLUMNS) + "\n")
            f.writelines(_line(r) for r in old)
        for rec in recs:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(rec["_t"]))
            f.write(_line(dict(rec, time=stamp)))


def read(path):
    """Every record in the file as a dict; [] when there is no file."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    if not lines:
        return []
    cols = lines[0].split("\t")
    return [dict(zip(cols, ln.split("\t"))) for ln in lines[1:] if ln]


def summary(recs, needle=""):
    """Lines for `#kills mobs`: one per mob + payout, with kills and mean
    rounds."""
    groups = {}
    for r in recs:
        if needle and needle.lower() not in r.get("mob", "").lower():
            continue
        key = (r.get("mob", ""), r.get("token_tier", ""),
               r.get("soul_tier", ""), r.get("class", ""))
        g = groups.setdefault(key, {"n": 0, "rounds": 0, "who": set()})
        g["n"] += 1
        g["rounds"] += int(r.get("rounds") or 0)
        g["who"].add(r.get("character", ""))
    out = []
    for (mob, tok, soul, cls), g in sorted(groups.items()):
        out.append("%3dx %-34.34s %5.1f rds  token %-11s soul %-9s%s  [%s]"
                   % (g["n"], mob, g["rounds"] / g["n"], tok or "-",
                      soul or "-",
                      "  class {:,}".format(int(cls)) if cls.isdigit() else "",
                      ", ".join(sorted(g["who"]))))
    return out


def _num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _tally(recs, qty, *keys):
    """'3 Legendary Fantasy, 1 Radiant Fantasy' from the payout columns."""
    out = {}
    for r in recs:
        if r.get(qty):
            name = " ".join(r.get(k, "") for k in keys)
            out[name] = out.get(name, 0) + _num(r[qty])
    return ", ".join("%d %s" % (n, name) for name, n in
                     sorted(out.items(), key=lambda kv: -kv[1])) or "none"


def _xp(r):
    return "{:,}".format(_num(r.get("xp"))) if r.get("xp") else "-"


def _kill_line(r, width):
    """`width` is the XP column's width; 0 leaves the column out, so a
    listing with no XP recorded starts at the mob name."""
    paid = ", ".join(p for p in (
        ("%s %s" % (r["token_qty"], r["token_tier"])
         if r.get("token_qty") else ""),
        ("%s %s" % (r["soul_qty"], r["soul_tier"])
         if r.get("soul_qty") else "")) if p) or "no payout"
    lead = "  %*s : " % (width, _xp(r)) if width else "  "
    return lead + "%-40.40s %4s rds  %s" % (
        r.get("mob", "?"), r.get("rounds") or "?", paid)


def report(recs, character=None, last=10):
    """Lines for `#kills`: totals, top 3 and the last few kills. With a
    character, only that character's kills."""
    if character:
        recs = [r for r in recs
                if r.get("character", "").lower() == character.lower()]
    if not recs:
        return []
    rounds = sum(_num(r.get("rounds")) for r in recs)
    with_xp = [r for r in recs if r.get("xp")]
    xp = sum(_num(r["xp"]) for r in with_xp)
    out = ["-" * 27 + "  Kill Statistics  " + "-" * 21,
           "%s, since %s" % (character or "all characters",
                             recs[0].get("time", "?")[:10]),
           "",
           "Total Kills:      {:,}".format(len(recs)),
           "Combat Rounds:    {:,}".format(rounds),
           "Rounds Per Kill:  %.1f" % (rounds / len(recs)),
           ""]
    if with_xp:
        out += ["XP Gained:        {:,}".format(xp),
                "XP Per Kill:      {:,}".format(xp // len(with_xp))
                + ("" if len(with_xp) == len(recs) else
                   "   (%d of %d kills have XP recorded)"
                   % (len(with_xp), len(recs))),
                ""]
    out += ["Tokens:  " + _tally(recs, "token_qty", "token_tier",
                                 "token_realm"),
            "Souls:   " + _tally(recs, "soul_qty", "soul_tier"),
            ""]
    top = sorted(with_xp, key=lambda r: -_num(r["xp"]))[:3]
    shown = recs[-last:]
    width = max((len(_xp(r)) for r in top + shown if r.get("xp")),
                default=0)
    if top:
        out.append("Top 3 kills:")
        out += [_kill_line(r, width) for r in top]
        out.append("")
    out.append("Last %d kills:" % len(shown))
    out += [_kill_line(r, width) for r in shown]
    return out


def fmt_xp(n):
    """52.9M / 113.6M / 9.7K - the tracker window's short XP."""
    for size, unit in ((10 ** 9, "B"), (10 ** 6, "M"), (10 ** 3, "K")):
        if n >= size:
            return "%.1f%s" % (n / size, unit)
    return str(n)


def best_by_area(recs):
    """The kill tracker's data: one entry per area, highest best XP first.
    Each area has its mobs (highest best XP first), and each mob its best
    XP, XP a minute (total XP / total fight minutes over the kills that
    have both, None when none do) and the rooms it died in with a count.
    Mobs group on their raw name, ignoring case."""
    areas = {}
    for r in recs:
        mob = r.get("mob", "")
        if not mob:
            continue
        area = areas.setdefault(r.get("area") or "(no area)", {})
        m = area.setdefault(mob.lower(), {"mob": mob, "best": 0, "xp": 0,
                                          "secs": 0, "rooms": {}})
        m["mob"] = mob                      # latest spelling wins
        xp, secs = _num(r.get("xp")), _num(r.get("secs"))
        m["best"] = max(m["best"], xp)
        if xp and secs > 0:
            m["xp"] += xp
            m["secs"] += secs
        vnum = r.get("vnum", "")
        if vnum:
            m["rooms"][vnum] = m["rooms"].get(vnum, 0) + 1
    out = []
    for name, mobs in areas.items():
        rows = sorted(({"mob": m["mob"], "best": m["best"],
                        "rate": m["xp"] * 60 / m["secs"] if m["secs"]
                        else None,
                        "rooms": sorted(m["rooms"].items(),
                                        key=lambda kv: -kv[1])}
                       for m in mobs.values()),
                      key=lambda m: (-m["best"], m["mob"].lower()))
        out.append({"area": name, "best": rows[0]["best"], "mobs": rows})
    out.sort(key=lambda a: (-a["best"], a["area"].lower()))
    return out
