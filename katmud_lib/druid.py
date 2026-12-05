"""katmud_lib.druid - 3s Druid decoders.

Sources (logs/gmcp_20261202_233158.log + the gs readout):

  * GMCP Guild.State    DELTA feed, on change only (logs/gmcp_20261203_001857):
                        will (no max), gtnl, pain (the short level name),
                        casting + cast_left (casting "" / cast_left -1 when
                        done), cadaver (the Cadaverous Rebirth pool).
  * GMCP Guild.Lingers  the WHOLE list of maintained spells every round:
                        {"lingers": [{"name": "skug", "rounds": 157}, ...]}
                        so each packet replaces the last.
  * GMCP Guild.Queue    {"queue_len": 1, "queue": [{"spell": "skug"}]}.

GAME FACT (2026-12-03 capture): Pain only climbs during a long fight even
while HP is refilled, and the Will cost per round climbs with it - about 8
at Unbothered, 136 at Visions, 465 at Consumed. Will, not HP, is the danger.
  * `gs`, fixed layout:
        HP   209  /  209(0    )  SP  150   /   150        Will  13081 / 17587
        Focus   22  /  25        Raud  0   /   3       Essence 4    /   22
        Pain    You're unbothered
        Cast Queue   [0  /  1]:
    the only place Will's max, Focus, Raud, Essence and Pain appear.

The prompt is player-defined (`sethp`), so nothing here reads it.
Will (gp1) at 0 in combat means fainting.
"""
import re

_GS_WILL_RE = re.compile(r"\bWill\s+(\d+)\s*/\s*(\d+)")
_GS_FOCUS_RE = re.compile(r"^\s*Focus\s+(\d+)\s*/\s*(\d+)")
_GS_RAUD_RE = re.compile(r"\bRaud\s+(\d+)\s*/\s*(\d+)")
_GS_ESS_RE = re.compile(r"\bEssence\s+(\d+)\s*/\s*(\d+)")
_GS_PAIN_RE = re.compile(r"^\s*Pain\s{2,}(\S.*?)\s*$")
_GS_QUEUE_RE = re.compile(r"^\s*Cast Queue\s*\[\s*(\d+)\s*/\s*(\d+)\s*\]")

# gs phrase -> short name, from the guild's pain-level help corrected by
# GMCP pain_long (which pairs each phrase with its short name).
_PAIN = {
    "you're unbothered": "Unbothered",
    "you feel touched by the pain": "Touched",
    "you're slightly uncomfortable": "Uncomfortable",
    "you're disturbed by the pain": "Disturbed",
    "lashes of pain course through your body": "Lashes",
    "your body aches from the pain": "Aches",
    "ripples of immense pain courses through you": "Ripples",
    "the pain is pulsating throughout your body": "Pulsating",
    "horrendous visions pass through your mind as you are tormented":
        "Visions",
    "the agony has now consumed the entirety of your being": "Consumed",
    "bliss": "Bliss",
}


def parse_gs(line):
    """One `gs` line -> whatever it carries, or {}."""
    line = line or ""
    out = {}
    m = _GS_WILL_RE.search(line)
    if m and line.lstrip().startswith("HP"):
        out["gp1"], out["gp1max"] = int(m.group(1)), int(m.group(2))
        return out
    m = _GS_FOCUS_RE.search(line)
    if m:
        out["focus"], out["focus_max"] = int(m.group(1)), int(m.group(2))
        for rx, key in ((_GS_RAUD_RE, "raud"), (_GS_ESS_RE, "essence")):
            r = rx.search(line)
            if r:
                out[key], out[key + "_max"] = int(r.group(1)), int(r.group(2))
        return out
    m = _GS_PAIN_RE.match(line)
    if m:
        text = m.group(1).rstrip(".")
        return {"pain": _PAIN.get(text.lower(), text)}
    m = _GS_QUEUE_RE.match(line)
    if m:
        return {"queue": int(m.group(1)), "queue_max": int(m.group(2))}
    return out


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def parse_gmcp(data):
    """Guild.State -> Will (gp1), gtnl, pain, casting, cadaver pool."""
    out = {}
    for src, dst in (("will", "gp1"), ("gtnl", "gtnl"),
                     ("cadaver", "cadaver"), ("cast_left", "cast_left")):
        if _int(data.get(src)):
            out[dst] = data[src]
    if isinstance(data.get("pain"), str) and data["pain"]:
        out["pain"] = data["pain"]
    if isinstance(data.get("casting"), str):
        out["casting"] = data["casting"]
    return out


def parse_queue(data):
    """Guild.Queue -> {queue, queue_spells}, or {}."""
    if not isinstance(data, dict) or not _int(data.get("queue_len")):
        return {}
    spells = [e["spell"] for e in data.get("queue") or []
              if isinstance(e, dict) and isinstance(e.get("spell"), str)]
    return {"queue": data["queue_len"], "queue_spells": spells}


def parse_lingers(data):
    """Guild.Lingers -> [(name, rounds), ...], the complete current list,
    or None when the packet has no list."""
    lst = data.get("lingers") if isinstance(data, dict) else None
    if not isinstance(lst, list):
        return None
    out = []
    for e in lst:
        if isinstance(e, dict) and isinstance(e.get("name"), str):
            r = e.get("rounds")
            out.append((e["name"], r if isinstance(r, int) else None))
    return out


def status_line(st):
    """`Pain Unbothered  ·  Casting skug 5  ·  Focus 22/25  ·  Queue 0/1  ·
    Raud 0/3  ·  Essence 4/22  ·  CR pool 1,735  ·  GTNL 4,187  ·
    skug 157`; anything never received is left out."""
    parts = []
    if st.get("pain"):
        parts.append(f"Pain {st['pain']}")
    if st.get("casting") and st.get("cast_left", 0) >= 0:
        left = f" {st['cast_left']}" if "cast_left" in st else ""
        parts.append(f"Casting {st['casting']}{left}")
    for key, label in (("focus", "Focus"), ("queue", "Queue"),
                       ("raud", "Raud"), ("essence", "Essence")):
        if key in st:
            mx = st.get(key + "_max")
            txt = f"{label} {st[key]}" + (f"/{mx}" if mx is not None else "")
            if key == "queue" and st.get("queue_spells"):
                txt += " " + ", ".join(st["queue_spells"])
            parts.append(txt)
    if "cadaver" in st:
        parts.append(f"CR pool {st['cadaver']:,}")
    if "gtnl" in st:
        parts.append(f"GTNL {st['gtnl']:,}")
    lingers = st.get("lingers")
    if lingers:
        parts.append(", ".join(n if r is None else f"{n} {r}"
                               for n, r in lingers))
    return "  ·  ".join(parts)
