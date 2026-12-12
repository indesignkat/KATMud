"""katmud_lib.fremen - 3s Fremen decoders.

Sources (logs/gmcp_20261212_002222.log + docs/guild charting.txt):

  * The prompt, every combat round and on `hp`:
        HP: 948/952 SP: 202/406 W: 949/1079(11) L: 14% P: 2/1% T: emergency G: 5162
    W: water cur/max(cycling), L: limberness % (rises while fighting),
    G: gxp gained last round (on the prompt only - no GMCP field).
  * GMCP Guild.State, a DELTA feed: water, cycling_water, limberness_pct,
    poison_reset_pct. The water MAX is on the prompt only.

GAME FACT: water spent on guild powers cycles back through the stillsuit
over some rounds (losing some on the way, per water discipline) and
becomes usable again. Water is the gp1 bar, cycling water the gp2 bar.
"""
import re

_WATER_RE = re.compile(r"\bW:\s*(\d+)/(\d+)\((\d+)\)")
_LIMBER_RE = re.compile(r"\bL:\s*(\d+)%")
_GXP_RE = re.compile(r"\bG:\s*(-?\d+)")


def parse_prompt(line):
    """The fremen prompt -> {gp1, gp1max, gp2[, limber, gxp_last]}, or None.
    W: is the anchor."""
    line = line or ""
    m = _WATER_RE.search(line)
    if not m:
        return None
    out = {"gp1": int(m.group(1)), "gp1max": int(m.group(2)),
           "gp2": int(m.group(3))}
    lm = _LIMBER_RE.search(line)
    if lm:
        out["limber"] = int(lm.group(1))
    g = _GXP_RE.search(line)
    if g:
        out["gxp_last"] = int(g.group(1))
    return out


def parse_gmcp(data):
    """Guild.State -> the fields it carries."""
    out = {}
    for src, dst in (("water", "gp1"), ("cycling_water", "gp2"),
                     ("limberness_pct", "limber")):
        v = data.get(src)
        if isinstance(v, int) and not isinstance(v, bool):
            out[dst] = v
    return out


def status_line(st):
    """The status-bar line; anything never received is left out."""
    parts = []
    if "limber" in st:
        parts.append(f"Limberness {st['limber']}%")
    if "gxp_last" in st:
        parts.append(f"Last round GXP {st['gxp_last']:,}")
    return "  ".join(parts)
