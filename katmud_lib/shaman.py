"""katmud_lib.shaman - 3s Shaman GMCP decoders.

Source: logs/gmcp_20261205_060404.log + a 2026-12-05 session log (glvl 1).

  * GMCP Guild.State   gp1 (= Vis, the working pool), gp1_max, gp2 (= Vis
                       Maior), gp2_max, fervor, claw_depth - a DELTA feed:
                       the first frame after subscribing is `full` with
                       every key (3s admins' Lera plugin), after that a
                       field only arrives when it changes.
  * GMCP Guild.Leyline here_discord (help: $LEY$, discord on the ley line
                       you stand on) and realms[].d ($REALMLEY$, discord
                       across your realm). Every packet carries realms and
                       regions, so it is read as a full snapshot: a packet
                       without here_discord means none here.

The shsethp bar prints after every combat round and also states Vis
Maior and both maxes. parse_bar reads the
default form ('Vis:58/58  Vis-Major:29/29') and the short tokens
('V[699/728] VM[364/364]'); a custom bar using other labels is not read.

Fervor builds while pressing an attack and fades after (help: combat/claws).
claw_depth is never zeroed when a fight ends (its last packet can be 1), so
the chain is shown only while fervor is above zero.
"""
import re


def parse_state(data):
    """Guild.State -> {gp1?, gp1max?, gp2?, gp2max?, fervor?, chain?};
    only what this packet has."""
    out = {}
    for src, dst in (("gp1", "gp1"), ("gp1_max", "gp1max"), ("gp2", "gp2"),
                     ("gp2_max", "gp2max"), ("fervor", "fervor"),
                     ("claw_depth", "chain")):
        v = data.get(src)
        if isinstance(v, int) and not isinstance(v, bool):
            out[dst] = v
    return out


_BAR_VIS = re.compile(r"(?<![A-Za-z])(?:Vis:|V\[)\s*(\d+)/(\d+)")
_BAR_VISM = re.compile(r"(?<![A-Za-z])(?:Vis-Major:|VM\[)\s*(\d+)/(\d+)")


def parse_bar(clean):
    """shsethp bar line -> {gp1, gp1max, gp2, gp2max}, only what it shows.
    Needs the Vis Maior part, so a stray 'V[..]' elsewhere isn't read."""
    m = _BAR_VISM.search(clean)
    if not m:
        return {}
    out = {"gp2": int(m.group(1)), "gp2max": int(m.group(2))}
    v = _BAR_VIS.search(clean)
    if v:
        out.update(gp1=int(v.group(1)), gp1max=int(v.group(2)))
    return out


def parse_leyline(data):
    """Guild.Leyline -> {ley, realm}; None where the packet has none."""
    here = data.get("here_discord")
    realm = None
    realms = data.get("realms")
    if isinstance(realms, list) and realms and isinstance(realms[0], dict):
        d = realms[0].get("d")
        if isinstance(d, int):
            realm = d
    return {"ley": here if isinstance(here, int) else None, "realm": realm}


def _num(n):
    return f"{n / 1000:.1f}k" if n >= 10000 else str(n)


def status_line(st):
    """'Fervor 6  Chain 1    Ley 421  Realm 12.6k'; unseen parts left out."""
    combat = []
    if "fervor" in st:
        combat.append(f"Fervor {st['fervor']}")
        if st["fervor"] > 0 and "chain" in st:
            combat.append(f"Chain {st['chain']}")
    ley = []
    if st.get("ley") is not None:
        ley.append(f"Ley {_num(st['ley'])}")
    if st.get("realm") is not None:
        ley.append(f"Realm {_num(st['realm'])}")
    return "    ".join(p for p in ("  ".join(combat), "  ".join(ley)) if p)


# ---- Track: skill levels + per-category GXP -------------------------------
# `shskills` prints one block per category (docs/shaman help.txt):
#   -~*  Magia Spiritualis  (GXP: 44)                    *~-
#   -~*  Visus Spiritualis                14/100 44/126  *~-
#   -~*    - Scutum Spiritale             0/100 0/12     *~-
#   -~*      - Scientia Ignis             0/100 capped   *~-
# Next = "<category GXP>/<cost>". The cost is read, not computed: Scutum
# Spiritale's first level costs 12, so it is not one formula for all.
# GMCP Guild.Skills carries only the category GXP, by index, in this order
# (skill counts per index match: 9, 26, 18, 6, 11, 9).
CATS = ("De Bello Spirituali", "Comes Spiritualis", "Magia Spiritualis",
        "De Natura", "De Societate", "De Praesidiis")

_CAT_RE = re.compile(r"^-~\*\s+(.+?)\s+\(GXP:\s*([\d,]+)\)")
_SKILL_RE = re.compile(r"^-~\*\s+(?:-\s+)?([A-Z][A-Za-z ]*?[a-z])\s+"
                       r"(\d+)/(\d+)\s+(?:[\d,]+/([\d,]+)|(\w+))")


def parse_skills_line(line):
    """('cat', name, gxp) | ('skill', name, lvl, max, cost-or-None, note)
    | None. note is the word shown instead of a cost ('capped')."""
    m = _CAT_RE.match(line)
    if m and m.group(1) in CATS:
        return ("cat", m.group(1), int(m.group(2).replace(",", "")))
    m = _SKILL_RE.match(line)
    if m:
        cost = m.group(4)
        return ("skill", m.group(1), int(m.group(2)), int(m.group(3)),
                int(cost.replace(",", "")) if cost else None, m.group(5))
    return None


def skills_gmcp(data):
    """Guild.Skills -> {category: {"gxp", "levels"}} for this page's cats.
    levels = the sum of trained levels in the category (wire: De Bello
    levels 9 = Custodio 1 + Ictum Excipere 2 + Ungues 4 + Vitare 2)."""
    out = {}
    for c in data.get("cats") or ():
        if not isinstance(c, dict):
            continue
        i, g, lv = c.get("cat"), c.get("gxp"), c.get("levels")
        if isinstance(i, int) and 0 <= i < len(CATS) and isinstance(g, int):
            out[CATS[i]] = {"gxp": g,
                            "levels": lv if isinstance(lv, int) else None}
    return out


def track_line(skills, cats, name):
    """(text, ok) for one tracked name; ok None = nothing to colour.
    skills = {lower name: {cat, lvl, cost, note}} from shskills; cats =
    live {category: {gxp, levels}} from GMCP (or shskills headers)."""
    s = skills.get(name)
    if s is None:
        return f"{name}: ? (read shskills)", None
    head = f"{name} {s['lvl']}"
    cat = cats.get(s["cat"]) or {}
    lv = cat.get("levels")
    if lv is not None and lv != sum(k["lvl"] for k in skills.values()
                                    if k["cat"] == s["cat"]):
        return f"{head}: ? (trained since - read shskills)", None
    if s["cost"] is None:
        return f"{head}: {s['note'] or 'maxed'}", None
    have = cat.get("gxp")
    if have is None:
        return f"{head}: next {s['cost']}", None
    need = s["cost"] - have
    if need <= 0:
        return f"{head}: READY ({have}/{s['cost']})", True
    return f"{head}: need {need} ({have}/{s['cost']})", False
