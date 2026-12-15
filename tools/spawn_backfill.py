"""spawn_backfill.py - one-time load of spawn memory from old logs.

Replays every Room.Info / Room.Contents / Room.Death packet in logs/ through
the same rules the live client uses (mapsql.spawn_observe / spawn_gone), then
merges the result UNDER what the live client has already recorded:

  * gmcp_*.log has the raw packets; the text logs have them as "GMCP ..."
    lines (the "LOCAL GMCP>" display copies are ignored).
  * A session logged by both kinds is replayed ONCE. Replaying a session
    twice would fake a respawn (end "gone", start again "present").
  * A Room.Contents with no Room.Info before it (look/refresh) is not a
    visit; a truncated/paged list is skipped (its absences lie).
  * Our own mercs (every Merc.Info name in the logs) and "A warband in
    service to ..." are left out, as live.
  * Merge: a live row's first observation is always "present", so history
    ending "gone" + a live row = one more respawn at the seam.

Run it with the client CLOSED, from the katmud folder:
    python tools/spawn_backfill.py           (report only)
    python tools/spawn_backfill.py --write   (backs up the db, then merges)
"""

import glob
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from katmud_lib.mapsql import MapDB  # noqa: E402

PKGS = ("Room.Info", "Room.Contents", "Room.Death", "Merc.Info")
RAW_RE = re.compile(r"^(Room\.Info|Room\.Contents|Room\.Death|Merc\.Info) (.*)$")
TEXT_RE = re.compile(
    r"^GMCP (Room\.Info|Room\.Contents|Room\.Death|Merc\.Info) (.*)$")
STAMP_RE = re.compile(r"(\d{8})(?:[-_](\d{6}))?\.log$")


def read_source(path):
    """[(pkg, data)] of one log, in order."""
    pat = RAW_RE if os.path.basename(path).startswith("gmcp_") else TEXT_RE
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = pat.match(line.rstrip("\r\n"))
            if not m:
                continue
            try:
                data = json.loads(m.group(2))
            except ValueError:
                continue
            if isinstance(data, dict):
                out.append((m.group(1), data))
    return out


def start_time(path):
    m = STAMP_RE.search(os.path.basename(path))
    if not m:
        return 0.0
    return datetime.strptime(m.group(1) + (m.group(2) or "000000"),
                             "%Y%m%d%H%M%S").timestamp()


def nums(events):
    return [str(d.get("num")) for p, d in events if p == "Room.Info"]


def pick_sources(paths):
    """Drop any log whose whole room sequence is inside a longer one."""
    srcs = []
    for p in paths:
        if os.path.basename(p).startswith("mip_"):
            continue
        ev = read_source(p)
        if ev:
            srcs.append((p, ev))
    srcs.sort(key=lambda s: -len(s[1]))
    kept, dropped, seqs = [], [], []
    for p, ev in srcs:
        seq = " " + " ".join(nums(ev)) + " "
        if seq.strip() and any(seq in s for s in seqs):
            dropped.append(p)
            continue
        kept.append((p, ev))
        seqs.append(seq)
    kept.sort(key=lambda s: (start_time(s[0]), s[0]))
    return kept, dropped


def own_filter(sources):
    mercs = {str(d["merc"]).lower() for _p, ev in sources
             for pkg, d in ev if pkg == "Merc.Info" and d.get("merc")}

    def ours(name):
        low = name.lower()
        words = {re.sub(r"[^a-z0-9']", "", t) for t in low.split()}
        return bool(mercs & words) or "warband in service to" in low
    return ours, mercs


def replay(db, sources, ours):
    stats = {"visits": 0, "kills": 0}
    for path, events in sources:
        t0 = start_time(path) or 0.0
        pending = here = None
        counts = {}
        for i, (pkg, d) in enumerate(events):
            when = t0 + i * 0.01
            if pkg == "Room.Info":
                n = d.get("num")
                pending = n if isinstance(n, int) and n > 0 else None
                here = pending
            elif pkg == "Room.Contents":
                v, pending = pending, None
                counts = {}
                items = d.get("items")
                trunc, pages = d.get("truncated"), d.get("pages")
                partial = (isinstance(trunc, int) and trunc != 0) or \
                    (isinstance(pages, int) and pages > 1)
                if not isinstance(items, list):
                    continue
                mobs = {}
                for it in items:
                    if not isinstance(it, dict) or it.get("type") != "monster":
                        continue
                    disp = str(it.get("name") or "").strip()
                    if not disp:
                        continue
                    c = it.get("count")
                    c = c if isinstance(c, int) else 1
                    counts[disp.lower()] = c
                    if not ours(disp):
                        mobs[disp.lower()] = (disp, c)
                if v is not None and not partial:
                    db.spawn_observe(v, mobs, when)
                    stats["visits"] += 1
            elif pkg == "Room.Death":
                name = str(d.get("name") or "").strip().lower()
                n = counts.get(name)
                if n is None:
                    continue
                if n > 1:
                    counts[name] = n - 1
                else:
                    counts.pop(name)
                    if here is not None:
                        db.spawn_gone(here, name, when)
                        stats["kills"] += 1
    return stats


def merge(hist, live):
    """Fold the replayed history under the live rows, one transaction."""
    cur = {(r["vnum"], r["name"]): r for r in
           live.conn.execute("SELECT * FROM spawn_obs")}
    added = joined = 0
    with live.conn:
        for h in hist.conn.execute("SELECT * FROM spawn_obs"):
            k = (h["vnum"], h["name"])
            r = cur.get(k)
            if r is None:
                live.conn.execute(
                    "INSERT INTO spawn_obs (vnum, name, display, state, "
                    "respawns, max_count, first_seen, last_seen, last_gone) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (h["vnum"], h["name"], h["display"], h["state"],
                     h["respawns"], h["max_count"], h["first_seen"],
                     h["last_seen"], h["last_gone"]))
                added += 1
                continue
            seam = 1 if h["state"] == "gone" else 0
            live.conn.execute(
                "UPDATE spawn_obs SET respawns=respawns+?, "
                "max_count=MAX(max_count,?), first_seen=?, "
                "last_gone=COALESCE(last_gone,?) WHERE vnum=? AND name=?",
                (h["respawns"] + seam, h["max_count"], h["first_seen"],
                 h["last_gone"], h["vnum"], h["name"]))
            joined += 1
    return added, joined


def main():
    write = "--write" in sys.argv
    db_path = os.path.join(ROOT, "muds", "3s", "3s.db")
    paths = sorted(glob.glob(os.path.join(ROOT, "logs", "*.log")))
    sources, dropped = pick_sources(paths)
    ours, mercs = own_filter(sources)
    print(f"{len(sources)} logs replayed, {len(dropped)} skipped as "
          f"duplicates of a longer log; mercs left out: "
          f"{', '.join(sorted(mercs)) or 'none'}")

    tmp = tempfile.mkdtemp()
    hist = MapDB(os.path.join(tmp, "hist.db"))
    stats = replay(hist, sources, ours)
    rows, proven = hist.conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(respawns >= 1), 0) "
        "FROM spawn_obs").fetchone()
    print(f"{stats['visits']} room visits, {stats['kills']} last-of-name "
          f"kills -> {rows} room/mob pairs, {proven} proven spawns")

    live = MapDB(db_path)
    hist.conn.execute("ATTACH DATABASE ? AS live", (db_path,))
    by_area = hist.conn.execute(
        "SELECT COALESCE(a.name, '(uncharted)') AS area, COUNT(*) AS n "
        "FROM spawn_obs s LEFT JOIN live.rooms r ON r.vnum = s.vnum "
        "LEFT JOIN live.areas a ON a.area_id = r.area_id "
        "WHERE s.respawns >= 1 GROUP BY area ORDER BY n DESC").fetchall()
    hist.conn.execute("DETACH DATABASE live")
    for r in by_area[:15]:
        print(f"  {r['n']:4}  {r['area']}")
    if len(by_area) > 15:
        print(f"  ... and {len(by_area) - 15} more areas")

    if not write:
        print("Report only. Close the client, then run again with --write.")
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(os.path.dirname(db_path),
                          f"3s-backup-{stamp}-pre-spawn-backfill.db")
    with sqlite3.connect(backup) as dst:
        live.conn.backup(dst)
    added, joined = merge(hist, live)
    print(f"Backup: {backup}")
    print(f"Merged: {added} new pairs, {joined} joined onto live rows.")


if __name__ == "__main__":
    main()
