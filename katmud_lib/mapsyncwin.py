"""Mapsync review window: phone map changes grouped by area, collapsed,
each ticked or not. Approve writes the ticked ones and remembers the rest
as denied; Cancel (or closing the window) writes nothing."""
import tkinter as tk
from tkinter import ttk

from .mapsync import NO_AREA

ON, OFF, SOME = "☑", "☐", "▣"


class ReviewModel:
    """The ticks, without Tk."""

    def __init__(self, changes):
        self.changes = list(changes)
        self.ticks = [c.on for c in self.changes]

    def _names(self):
        names = {c.area for c in self.changes}
        return sorted(names - {NO_AREA}) + ([NO_AREA] if NO_AREA in names else [])

    def indexes(self, area):
        return [i for i, c in enumerate(self.changes) if c.area == area]

    def areas(self):
        """(name, ticked, total) per area."""
        out = []
        for a in self._names():
            idx = self.indexes(a)
            out.append((a, sum(self.ticks[i] for i in idx), len(idx)))
        return out

    def toggle(self, i):
        self.ticks[i] = not self.ticks[i]

    def toggle_area(self, area):
        idx = self.indexes(area)
        v = not all(self.ticks[i] for i in idx)
        for i in idx:
            self.ticks[i] = v

    def split(self):
        ok = [c for c, t in zip(self.changes, self.ticks) if t]
        no = [c for c, t in zip(self.changes, self.ticks) if not t]
        return ok, no

    def summary(self, area):
        n = {"room": 0, "exit": 0, "stub": 0, "conflict": 0}
        for i in self.indexes(area):
            n[self.changes[i].kind] = n.get(self.changes[i].kind, 0) + 1
        parts = [f"{n['room']} new rooms", f"{n['exit']} new exits"]
        if n["stub"]:
            parts.append(f"{n['stub']} exits filled in")
        if n["conflict"]:
            parts.append(f"{n['conflict']} conflicts")
        return f"{area} - " + ", ".join(parts)


def open_review(root, changes, on_done, font=None):
    """on_done(approved, denied) runs only on Approve."""
    model = ReviewModel(changes)
    win = tk.Toplevel(root)
    win.title("Mapsync - review phone map changes")
    win.configure(bg="#0c0c12")
    win.geometry("820x640")
    style = ttk.Style(win)
    style.configure("Mapsync.Treeview", background="#101014", fieldbackground="#101014",
                    foreground="#cccccc", font=font, rowheight=22)
    tk.Label(win, text="Click a line to tick or untick it; click an area to tick or untick all of it. "
                       "Conflicts start unticked. Unticked changes are remembered as denied.",
             bg="#0c0c12", fg="#999999", anchor="w", justify="left", wraplength=780
             ).pack(side="top", fill="x", padx=8, pady=(8, 4))
    frame = tk.Frame(win, bg="#0c0c12")
    frame.pack(side="top", fill="both", expand=True, padx=8)
    tree = ttk.Treeview(frame, show="tree", style="Mapsync.Treeview", selectmode="none")
    ysb = tk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=ysb.set)
    ysb.pack(side="right", fill="y")
    tree.pack(side="left", fill="both", expand=True)

    area_iid = {}
    for a, _, _ in model.areas():
        area_iid[a] = tree.insert("", "end", open=False, text="")
        for i in model.indexes(a):
            tree.insert(area_iid[a], "end", iid=f"c{i}", text="")

    def redraw():
        for a, on, total in model.areas():
            mark = ON if on == total else OFF if on == 0 else SOME
            tree.item(area_iid[a], text=f"{mark} {model.summary(a)}  ({on} of {total} ticked)")
            for i in model.indexes(a):
                tree.item(f"c{i}", text=f"{ON if model.ticks[i] else OFF} {model.changes[i].text}")

    def click(ev):
        iid = tree.identify_row(ev.y)
        if not iid or "indicator" in tree.identify_element(ev.x, ev.y):
            return None                     # let the expand arrow work
        if iid.startswith("c"):
            model.toggle(int(iid[1:]))
        else:
            model.toggle_area(next(a for a, v in area_iid.items() if v == iid))
        redraw()
        return "break"

    tree.bind("<Button-1>", click)
    redraw()

    def approve():
        ok, no = model.split()
        win.destroy()
        on_done(ok, no)

    bar = tk.Frame(win, bg="#0c0c12")
    bar.pack(side="bottom", fill="x", padx=8, pady=8)
    tk.Button(bar, text="Cancel", command=win.destroy).pack(side="right")
    tk.Button(bar, text="Approve ticked", command=approve).pack(side="right", padx=(0, 8))
    win.protocol("WM_DELETE_WINDOW", win.destroy)
    return win
