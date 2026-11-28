"""Scrollback helpers for the main output Text: the live strip and find.

LiveStrip: while the output is scrolled back, a few lines at the bottom keep
showing the newest text. It is a Tk *peer* of the output widget - the same
content and tags (colours) with a view of its own - so nothing is copied.

Finder: case-insensitive plain-text search of the output, highlighting every
hit and stepping through them newest-first.
"""
import tkinter as tk


class _PeerText(tk.Text):
    """A Text that shares `source`'s content (Tk `peer create`)."""

    def __init__(self, master, source, **kw):
        tk.BaseWidget._setup(self, master, {})
        self.widgetName = "text"
        self.tk.call(source._w, "peer", "create", self._w, *self._options(kw))


class LiveStrip:
    """`lines` lines of the newest output under a scrolled-back `text`.
    0 lines = off. Installs itself as text's yscrollcommand, so a caller
    with its own scroll handler must chain through `on_scroll`."""

    def __init__(self, frame, text, lines=8, **kw):
        self.text = text
        self.lines = lines
        self.shown = False
        opts = dict(state="disabled", wrap=text.cget("wrap"),
                    font=text.cget("font"), bg=text.cget("bg"),
                    fg=text.cget("fg"), padx=text.cget("padx"), pady=2,
                    height=max(1, lines), cursor="arrow")
        opts.update(kw)
        self.sep = tk.Frame(frame, height=2, bg="#334466")
        self.widget = _PeerText(frame, text, **opts)
        text.configure(yscrollcommand=self.on_scroll)

    def set_lines(self, lines):
        self.lines = lines
        if lines > 0:
            self.widget.configure(height=lines)
        if lines <= 0 and self.shown:
            self._hide()

    def on_scroll(self, first, last):
        back = float(last) < 0.999
        if back and not self.shown and self.lines > 0:
            self.widget.pack(side="bottom", fill="x", before=self.text)
            self.sep.pack(side="bottom", fill="x", before=self.text)
            self.shown = True
            self.follow()
        elif not back and self.shown:
            self._hide()

    def _hide(self):
        self.widget.pack_forget()
        self.sep.pack_forget()
        self.shown = False

    def follow(self):
        """Call after every append: keeps the strip on the newest line."""
        if self.shown:
            # Every line ends in "\n", so the content ends in an empty line
            # that Tk will not scroll past - it would take the strip's
            # bottom row. A peer's -endline stops its view just before it
            # (line numbers shift as the top is trimmed, so set it each
            # time). A partial last line (a prompt) is shown as is.
            t, w = self.text, self.widget
            last = int(t.index("end-1c").split(".")[0])
            empty = t.compare(f"{last}.0", "==", "end-1c")
            w.configure(endline=last if empty and last > 1 else "")
            w.yview_moveto(1.0)


class Finder:
    """Search `text`; step() moves through the hits, newest-first."""

    def __init__(self, text):
        self.text = text
        self.pattern = ""
        self.pos = None
        text.tag_configure("find_hit", background="#4a4420")
        text.tag_configure("find_cur", background="#aa8822",
                           foreground="#000000")

    def search(self, pattern):
        """Highlight every hit of `pattern`; returns how many."""
        self.clear()
        self.pattern = pattern
        if not pattern:
            return 0
        t, n, idx = self.text, 0, "1.0"
        count = tk.IntVar(t)
        while True:
            idx = t.search(pattern, idx, stopindex="end", nocase=True,
                           count=count)
            if not idx:
                break
            end = f"{idx}+{count.get()}c"
            t.tag_add("find_hit", idx, end)
            n += 1
            idx = end
        t.tag_raise("find_hit")
        t.tag_raise("find_cur")
        return n

    def step(self, older=True):
        """The next hit older (up) or newer (down) than the current one,
        wrapping round; None when there are none. Scrolls it into view."""
        if not self.pattern:
            return None
        t = self.text
        count = tk.IntVar(t)
        if older:
            start = self.pos or "end"
            pos = t.search(self.pattern, start, stopindex="1.0",
                           backwards=True, nocase=True, count=count) \
                or t.search(self.pattern, "end", stopindex="1.0",
                            backwards=True, nocase=True, count=count)
        else:
            start = f"{self.pos}+1c" if self.pos else "1.0"
            pos = t.search(self.pattern, start, stopindex="end",
                           nocase=True, count=count) \
                or t.search(self.pattern, "1.0", stopindex="end",
                            nocase=True, count=count)
        if not pos:
            return None
        self.pos = pos
        t.tag_remove("find_cur", "1.0", "end")
        t.tag_add("find_cur", pos, f"{pos}+{count.get()}c")
        t.see(pos)
        return pos

    def clear(self):
        self.text.tag_remove("find_hit", "1.0", "end")
        self.text.tag_remove("find_cur", "1.0", "end")
        self.pos = None
