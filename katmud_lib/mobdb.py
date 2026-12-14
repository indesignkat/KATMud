"""katmud_lib.mobdb - parse a `vscan1` report into a mob record.

vscan1 (a VAF power; Din bought it on 3s) prints a boxed report per mob:

    [[                                                             ]]
    [[              <Mob name>                                     ]]
    [[   Race: <race>                                              ]]
    [[   Class: <n>                                                ]]
    [[   Offensive                                                 ]]
    [[   Edged:           [n]         Blunt:           [n]         ]]
    ... offensive resists ...
    [[   Attack pattern: <n>                                       ]]
    [[   Penetration: <n>%                                         ]]
    [[   This enemy does NOT have custom attacks.                  ]]
    [[   Specials                                                  ]]
    [[   Chance:  <n>%                                             ]]   (may be absent)
    [[   Damage types: <types>                                     ]]
    [[   WC:           <n>                                         ]]
    [[   Defensive                                                 ]]
    [[   Edged:           [n]         Blunt:           [n]         ]]
    ... defensive resists ...
    [[   Lives: <n>/<n>                                            ]]
    [[   Dodge / Defense / Regeneration ...                        ]]
    [[   Miscellaneous                                             ]]
    [[   Hunts / Aggressive / Switches / Moves / Peaceable: Yes/No ]]

The Edged:/Blunt:/... resist rows appear under BOTH "Offensive" and
"Defensive", so parsing tracks the current section to route them. Area +
coder come from the map (the room's rating), NOT from this box - the parser
returns only the per-mob fields. Returns None for a box that isn't a mob
(e.g. a help `[[ ... ]]` box), so the caller can ignore it.
"""

import re

_BOX_RE = re.compile(r"^\s*\[\[(.*)\]\]\s*$")
_SECTIONS = {"Offensive": "off", "Defensive": "def",
             "Specials": "spec", "Miscellaneous": "misc"}
# damage-type label -> column suffix (order as displayed)
_DMG = {"edged": "edged", "blunt": "blunt", "fire": "fire", "ice": "ice",
        "acid": "acid", "electric": "electric", "mind": "mind",
        "energy": "energy", "poison": "poison", "radiation": "radiation"}
_RESIST_RE = re.compile(r"([A-Za-z]+):\s*\[(-?\d+)\]")
_BOOL = {"hunts", "aggressive", "switches", "moves", "peaceable"}


def is_box_line(line):
    return bool(_BOX_RE.match(line))


def box_inner(line):
    """Inner text of a `[[ ... ]]` line (stripped), or None."""
    m = _BOX_RE.match(line)
    return m.group(1).strip() if m else None


def _to_int(s):
    try:
        return int(s.replace(",", "").replace("%", "").strip())
    except (ValueError, AttributeError):
        return None


def parse_vscan(lines):
    """Parse one captured box (a list of raw output lines). Returns a dict
    of mob fields (always includes 'name'), or None if the box is not a
    mob report (no Race/Class signature)."""
    inner = [box_inner(ln) for ln in lines if is_box_line(ln)]
    inner = [s for s in inner if s is not None]
    data = {}
    name = None
    section = None
    for line in inner:
        if not line:
            continue
        if line in _SECTIONS:
            section = _SECTIONS[line]
            continue
        if name is None and ":" not in line and "[" not in line \
                and not line.lower().startswith("this enemy"):
            name = line                          # centered title line
            continue
        # resist rows (under Offensive / Defensive) - may carry two pairs
        if "[" in line and section in ("off", "def"):
            for label, val in _RESIST_RE.findall(line):
                suf = _DMG.get(label.lower())
                if suf:
                    data[f"{section}_{suf}"] = _to_int(val)
            continue
        # custom-attack flag (a sentence, no colon)
        low = line.lower()
        if "custom attack" in low:
            data["custom_attacks"] = 0 if "not have" in low or "no custom" \
                in low else 1
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if key == "race":
            data["race"] = val
        elif key == "alignment":
            data["alignment"] = _to_int(val)
        elif key == "class":
            data["class"] = _to_int(val)
        elif key == "attack pattern":
            data["attack_pattern"] = val
        elif key == "penetration":
            data["penetration"] = _to_int(val)
        elif key == "chance":
            data["special_chance"] = _to_int(val)
        elif key == "damage types":
            data["special_damage"] = val
        elif key == "wc":
            data["special_wc"] = val
        elif key == "lives":
            data["lives"] = val
        elif key == "dodge":
            data["dodge"] = _to_int(val)
        elif key == "defense":
            data["defense"] = _to_int(val)
        elif key == "regeneration":
            data["regeneration"] = _to_int(val)
        elif key in _BOOL:
            data[key] = 1 if val.lower().startswith("y") else 0
    if name is None or "race" not in data:
        return None                              # not a mob box
    data["name"] = name
    return data


# vscan1's box cuts a title at ~57 characters (the longest saved is 57), so
# only a name this long can be a cut-down version of the GMCP room name.
_TRUNC_MIN = 50


def name_matches(scanned, room_name):
    """A saved vscan1 name vs a GMCP Room.Contents name: equal ignoring
    case, or a box-truncated long name that starts the room name."""
    a, b = scanned.strip().lower(), room_name.strip().lower()
    return a == b or (len(a) >= _TRUNC_MIN and b.startswith(a))


def room_scans(rows, room_names, word):
    """The saved scans (`rows`) of mobs in the room (`room_names`). GMCP
    never sends a mob's id aliases, so `word` only narrows when it is the
    saved race or a word of the name; otherwise every scanned mob in the
    room is returned (the word was probably an alias we can't see)."""
    in_room = [r for r in rows
               if any(name_matches(r["name"], n) for n in room_names)]
    w = word.strip().lower()
    hits = [r for r in in_room
            if (r["race"] or "").lower() == w
            or w in re.findall(r"[\w'-]+", r["name"].lower())]
    return hits or in_room


def format_scan(r):
    """A saved scan as display lines (None -> '?')."""
    def v(key, suffix=""):
        x = r[key]
        if x is None:
            return "?"
        if isinstance(x, int) and key == "class":
            return f"{x:,}"
        return f"{x}{suffix}"

    def yn(key):
        return "?" if r[key] is None else ("yes" if r[key] else "no")

    dmg = list(_DMG)
    head = "".join(f"{d[:4].title():>6}" for d in dmg)
    off = "".join(f"{v('off_' + d):>6}" for d in dmg)
    dfn = "".join(f"{v('def_' + d):>6}" for d in dmg)
    if r["special_chance"] is None and r["special_damage"] is None:
        spec = "none"
    else:
        spec = (f"{v('special_chance', '%')} {v('special_damage')}"
                f"  WC {v('special_wc')}")
    return [
        f"{r['name']}  @ {r['area_name'] or '?'}",
        f"  Race {v('race')}   Align {v('alignment')}   Class {v('class')}",
        f"          {head}",
        f"  Offense {off}",
        f"  Defense {dfn}",
        f"  Attack pattern {v('attack_pattern')}   Penetration "
        f"{v('penetration', '%')}   Custom attacks {yn('custom_attacks')}",
        f"  Specials {spec}",
        f"  Lives {v('lives')}   Dodge {v('dodge', '%')}   Defense "
        f"{v('defense', '%')}   Regen {v('regeneration')}",
        f"  Hunts {yn('hunts')}  Aggressive {yn('aggressive')}  Switches "
        f"{yn('switches')}  Moves {yn('moves')}  Peaceable {yn('peaceable')}",
        f"  scanned by {r['scanned_by'] or '?'}, last {r['last_seen'] or '?'}",
    ]
