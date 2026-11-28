"""Kill tracker window: best XP a kill, grouped by area (data: killlog.py).

    + Muspelheim  4 monsters, best 113.6M xp
    - Angarboda  10 monsters, best 52.9M xp
      Monster                        XP  XP/min
      Ancient draugr of immense size 52.9M  28.3M
          room 51357  3 kills          <- a mob's kill rooms, once clicked

Click an area or a monster to open it, double-click a room to walk there.
"""
import tkinter as tk

from . import killlog, widgets

BG = "#000000"


def tracker_lines(areas, open_areas, open_mobs):
    """[(segments, item)] for the window: segments is [(text, tag)], item is
    None or ("area", name) / ("mob", (area, mob)) / ("room", vnum) - what a
    click on that line acts on."""
    out = []
    for a in areas:
        name = a["area"]
        is_open = name in open_areas
        out.append(([("- " if is_open else "+ ", "dim"), (name, "area"),
                     ("  %d monster%s, best %s xp" % (
                         len(a["mobs"]), "" if len(a["mobs"]) == 1 else "s",
                         killlog.fmt_xp(a["best"])), "dim")],
                    ("area", name)))
        if not is_open:
            continue
        w = max(len("Monster"), *(len(m["mob"]) for m in a["mobs"]))
        out.append(([("  %-*s  %6s  %6s" % (w, "Monster", "XP", "XP/min"),
                      "dim")], None))
        for m in a["mobs"]:
            key = (name, m["mob"])
            rate = "-" if m["rate"] is None else killlog.fmt_xp(int(m["rate"]))
            best = killlog.fmt_xp(m["best"]) if m["best"] else "-"
            out.append(([("  ", "dim"), ("%-*s" % (w, m["mob"]), "mob"),
                         ("  %6s  %6s" % (best, rate), "val")],
                        ("mob", key)))
            if key in open_mobs:
                for vnum, n in m["rooms"]:
                    out.append(([("      room %s" % vnum, "room"),
                                 ("  %d kill%s" % (n, "" if n == 1 else "s"),
                                  "dim")], ("room", vnum)))
    return out


class KillTracker(tk.Toplevel):
    """`load()` returns the records to show; `on_go(vnum)` walks there."""

    def __init__(self, master, load, on_go, fonts=None, on_close=None,
                 geometry=None, topmost=False):
        super().__init__(master)
        self.title("Area =[ Best ]")
        self.configure(bg=BG)
        self.geometry(geometry or "640x700")
        self.load, self.on_go, self.on_close = load, on_go, on_close
        self.protocol("WM_DELETE_WINDOW", self._closed)
        widgets.add_window_menu(self, topmost)
        f = fonts or {}
        self.mono = f.get("mono", (widgets.MONO, 11))
        self.open_areas, self.open_mobs = set(), set()
        self.items = []
        self.sub = tk.Label(self, bg=BG, fg="#aaaaaa", font=self.mono,
                            anchor="w", padx=10)
        self.sub.pack(side="top", fill="x")
        foot = tk.Frame(self, bg=BG)
        foot.pack(side="bottom", fill="x")
        tk.Label(foot, text="click a name to open it, a room twice to walk "
                 "there - wheel or arrows scroll - Esc closes", bg=BG,
                 fg="#aaaaaa", font=self.mono, anchor="w",
                 padx=10).pack(side="left")
        self.count = tk.Label(foot, bg=BG, fg="#aaaaaa", font=self.mono,
                              padx=10)
        self.count.pack(side="right")
        sb = tk.Scrollbar(self)
        sb.pack(side="right", fill="y")
        self.txt = tk.Text(self, bg=BG, fg="#cccccc", font=self.mono,
                           wrap="none", state="disabled", padx=10, pady=4,
                           highlightthickness=0, borderwidth=0,
                           cursor="arrow",
                           yscrollcommand=lambda a, b: (sb.set(a, b),
                                                        self._count()))
        self.txt.pack(side="left", fill="both", expand=True)
        sb.configure(command=self.txt.yview)
        for tag, colour in (("dim", "#aaaaaa"), ("val", "#ffffff"),
                            ("area", "#ffff55"), ("mob", "#55ffff"),
                            ("room", "#55ff55")):
            self.txt.tag_configure(tag, foreground=colour)
        self.txt.bind("<Button-1>", self._click)
        self.txt.bind("<Double-Button-1>", self._double)
        for key, units in (("<Up>", -1), ("<Down>", 1),
                           ("<Prior>", -20), ("<Next>", 20)):
            self.txt.bind(key, lambda e, u=units: (
                self.txt.yview_scroll(u, "units"), "break")[1])
        self.bind("<Escape>", lambda e: self._closed())
        self.txt.focus_set()
        self.refresh()

    def _closed(self):
        if self.on_close:
            self.on_close()
        self.destroy()

    def refresh(self):
        """Re-read the records and redraw, keeping what is open and where
        the view is scrolled."""
        if not self.winfo_exists():
            return
        recs = self.load()
        areas = killlog.best_by_area(recs)
        self.sub.configure(
            text="XP a kill, by area - click an area to open it"
            if areas else "No kills recorded for this character yet.")
        lines = tracker_lines(areas, self.open_areas, self.open_mobs)
        self.items = [item for _, item in lines]
        pos = self.txt.yview()[0]
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        for segs, _ in lines:
            for text, tag in segs:
                self.txt.insert("end", text, tag)
            self.txt.insert("end", "\n")
        self.txt.configure(state="disabled")
        self.txt.yview_moveto(pos)
        self._count()

    def _item_at(self, event):
        line = int(self.txt.index("@%d,%d" % (event.x, event.y))
                   .split(".")[0]) - 1
        return self.items[line] if 0 <= line < len(self.items) else None

    def _click(self, event):
        item = self._item_at(event)
        if item and item[0] in ("area", "mob"):
            opened = self.open_areas if item[0] == "area" else self.open_mobs
            opened.symmetric_difference_update({item[1]})
            self.refresh()
        return "break"

    def _double(self, event):
        item = self._item_at(event)
        if item and item[0] == "room":
            self.on_go(item[1])
        return "break"

    def _count(self):
        total = len(self.items)
        if not total:
            self.count.configure(text="")
            return
        first = int(self.txt.index("@0,0").split(".")[0])
        last = int(self.txt.index(
            "@0,%d" % self.txt.winfo_height()).split(".")[0])
        self.count.configure(text="%d-%d/%d" % (first, min(last, total),
                                                total))
