"""katmud_lib.cyborg - 3s Cyborg decoders.

Sources (logs/gmcp_20261212_001828.log + docs/guild charting.txt):

  * The prompt, every combat round and on `hp`:
        HP: 662[662](0) PWR: 1000[1000](0) HT: [0%] SI: [39.2643%|0]
    PWR cur[max], HT heat %, SI glvl.progress - GAME FACT: 39.2643 means
    glvl 39 and 26.43% of the way to 40 (not 39% of anything). The `|0`
    is not known.
  * GMCP Guild.State, a DELTA feed after its full:1 packet: power,
    power_max, heat_pct (seen as low as -37), si_level, si_pct (2644 =
    26.44%).

Power is the gp1 bar, Heat the gp2 bar (out of 100).
"""
import re

_PROMPT_RE = re.compile(
    r"\bPWR:\s*(-?\d+)\[(\d+)\].*?\bHT:\s*\[(-?\d+)%\]"
    r"(?:.*?\bSI:\s*\[(\d+(?:\.\d+)?)%)?")


def parse_prompt(line):
    """The cyborg prompt -> {gp1, gp1max, gp2[, si_level, si_pct]}, or None."""
    m = _PROMPT_RE.search(line or "")
    if not m:
        return None
    out = {"gp1": int(m.group(1)), "gp1max": int(m.group(2)),
           "gp2": int(m.group(3)), "gp2max": 100}
    if m.group(4):
        si = float(m.group(4))
        out["si_level"] = int(si)
        out["si_pct"] = round((si - int(si)) * 100, 2)
    return out


def parse_gmcp(data):
    """Guild.State -> the fields it carries."""
    out = {}
    for src, dst in (("power", "gp1"), ("power_max", "gp1max"),
                     ("heat_pct", "gp2"), ("si_level", "si_level")):
        v = data.get(src)
        if isinstance(v, int) and not isinstance(v, bool):
            out[dst] = v
    v = data.get("si_pct")
    if isinstance(v, int) and not isinstance(v, bool):
        out["si_pct"] = v / 100
    if "gp2" in out:
        out["gp2max"] = 100
    return out


def status_line(st):
    """The status-bar line; empty until the SI level is known."""
    if "si_level" not in st:
        return ""
    lvl = st["si_level"]
    if "si_pct" not in st:
        return f"SI glvl {lvl}"
    return f"SI glvl {lvl}  {st['si_pct']:.2f}% to {lvl + 1}"
