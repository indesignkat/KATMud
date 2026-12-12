"""Mapsync: rooms the phone charted on 3s, merged into the desktop map only
as the player approves.

The phone's `Mapsync` shares katmud-map-3s-<char>-<stamp>.json (format 1:
areas [[name, coder]], rooms [[vnum, name, area]], exits [[from, dir, to,
"walked"|"listed"]]). propose() turns the files into Changes against the
sqlite map; apply() writes the approved ones in one transaction. Raw SQL on
purpose: mapsql's helpers commit per call, which would break that.
"""
import glob
import json
import os
from dataclasses import dataclass, field

NO_AREA = "(no area)"
_ORDER = {"room": 0, "exit": 1, "stub": 2, "conflict": 3}


@dataclass
class Change:
    kind: str          # room | exit | stub | conflict
    area: str          # the group it shows under
    key: tuple         # identity, also what "deny" remembers
    text: str          # one line for the review window
    on: bool = True    # ticked by default
    data: dict = field(default_factory=dict)


def find_files(folder):
    pats = glob.glob(os.path.join(folder, "katmud-map-3s-*.json"))
    return sorted((p for p in pats if not p.endswith(".merged.json")), key=os.path.basename)


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        raise ValueError(f"not a JSON file ({e})") from None
    if not isinstance(d, dict):
        raise ValueError("not a JSON object")
    if d.get("format") != 1:
        raise ValueError(f"unknown format {d.get('format')!r} (expected 1)")
    if d.get("mud") != "3s":
        raise ValueError(f"for mud {d.get('mud')!r}, not 3s")
    return d


def load_denied(path):
    try:
        with open(path, encoding="utf-8") as f:
            return {tuple(k) for k in json.load(f)}
    except FileNotFoundError:
        return set()


def save_denied(path, keys):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted((list(k) for k in keys), key=repr), f)
    os.replace(tmp, path)


def _merge(docs):
    """Later docs win per key."""
    rooms, exits, coders = {}, {}, {}
    for d in docs:
        for a in d.get("areas") or []:
            if a and a[0]:
                coders[a[0]] = a[1] if len(a) > 1 else None
        for r in d.get("rooms") or []:
            rooms[int(r[0])] = (r[1] or "", r[2] if len(r) > 2 else None)
        for e in d.get("exits") or []:
            exits[(int(e[0]), e[1])] = None if e[2] is None else int(e[2])
    return rooms, exits, coders


def propose(conn, docs, denied):
    rooms, exits, coders = _merge(docs)
    db_rooms = {r[0]: (r[1] or "", r[2]) for r in conn.execute(
        "SELECT r.vnum, r.short_desc, a.name FROM rooms r LEFT JOIN areas a ON a.area_id = r.area_id")}
    db_exits = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT from_vnum, direction, to_vnum FROM exits")}

    def name(v):
        if v is None:
            return "?"
        n = rooms.get(v, db_rooms.get(v, ("?", None)))[0]
        return f"{n} [{v}]"

    def area_of(v):
        a = (rooms.get(v) or (None, None))[1] or (db_rooms.get(v) or (None, None))[1]
        return a or NO_AREA

    # A denied new room isn't coming, so neither are its exits.
    known = {v for v in rooms if ("room", v) not in denied} | set(db_rooms)
    out = []

    def add(kind, area, key, text, on, data):
        if key not in denied:
            out.append(Change(kind, area, key, text, on, data))

    for v, (n, a) in sorted(rooms.items()):
        data = {"vnum": v, "name": n, "area": a, "coder": coders.get(a)}
        if v not in db_rooms:
            add("room", a or NO_AREA, ("room", v), f"room: {n} [{v}]", True, data)
            continue
        dn, da = db_rooms[v]
        if n and n != dn:
            add("conflict", a or da or NO_AREA, ("room-name", v, n),
                f"rename: {dn} [{v}] -> {n}", False, dict(data, what="room-name"))
        if a and a != da:
            add("conflict", a, ("room-area", v, a),
                f"move: {dn} [{v}] from {da or NO_AREA} to {a}", False, dict(data, what="room-area"))

    for (f, d), t in sorted(exits.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if f not in known:
            continue
        data = {"from": f, "dir": d, "to": t}
        text = f"{d}: {name(f)} -> {name(t)}"
        if (f, d) not in db_exits:
            add("exit", area_of(f), ("exit", f, d, t), text, True, data)
            continue
        cur = db_exits[(f, d)]
        if t is None or t == cur or t not in known:
            continue
        if cur is None:
            add("stub", area_of(f), ("stub", f, d, t), text, True, data)
        else:
            add("conflict", area_of(f), ("exit-to", f, d, t),
                f"{text} (map has {name(cur)})", False, dict(data, what="exit-to"))
    return out


def apply(conn, changes):
    counts = {"rooms": 0, "exits": 0, "stubs": 0, "conflicts": 0}
    with conn:
        areas = {}

        def area_id(name, coder):
            if not name:
                return None
            if name not in areas:
                row = conn.execute("SELECT area_id FROM areas WHERE name=?", (name,)).fetchone()
                areas[name] = row[0] if row else conn.execute(
                    "INSERT INTO areas (name, author) VALUES (?, ?)", (name, coder)).lastrowid
            return areas[name]

        def room_exists(v):
            return v is not None and conn.execute(
                "SELECT 1 FROM rooms WHERE vnum=?", (v,)).fetchone() is not None

        for ch in sorted(changes, key=lambda c: _ORDER.get(c.kind, 9)):
            d = ch.data
            if ch.kind == "room":
                cur = conn.execute("INSERT OR IGNORE INTO rooms (vnum, short_desc, area_id) VALUES (?, ?, ?)",
                                   (d["vnum"], d["name"], area_id(d["area"], d.get("coder"))))
                counts["rooms"] += cur.rowcount
            elif ch.kind == "exit":
                if not room_exists(d["from"]):
                    continue
                to = d["to"] if room_exists(d["to"]) else None
                cur = conn.execute("INSERT OR IGNORE INTO exits (from_vnum, direction, to_vnum) VALUES (?, ?, ?)",
                                   (d["from"], d["dir"], to))
                counts["exits"] += cur.rowcount
            elif ch.kind == "stub":
                if room_exists(d["to"]):
                    counts["stubs"] += conn.execute(
                        "UPDATE exits SET to_vnum=? WHERE from_vnum=? AND direction=? AND to_vnum IS NULL",
                        (d["to"], d["from"], d["dir"])).rowcount
            elif ch.kind == "conflict":
                what = d.get("what")
                if what == "room-name":
                    n = conn.execute("UPDATE rooms SET short_desc=? WHERE vnum=?", (d["name"], d["vnum"])).rowcount
                elif what == "room-area":
                    n = conn.execute("UPDATE rooms SET area_id=? WHERE vnum=?",
                                     (area_id(d["area"], d.get("coder")), d["vnum"])).rowcount
                elif what == "exit-to" and room_exists(d["to"]):
                    n = conn.execute("UPDATE exits SET to_vnum=? WHERE from_vnum=? AND direction=?",
                                     (d["to"], d["from"], d["dir"])).rowcount
                else:
                    n = 0
                counts["conflicts"] += n
            else:
                raise ValueError(f"unknown change kind {ch.kind!r}")
    return counts
