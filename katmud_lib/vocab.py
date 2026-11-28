"""The smart dictionary: learns the commands you type, completes the word
you are typing (Tab), and finds the closest known command for one the mud
refused. Same rules as the phone's core/Vocab.kt. One per
character+guild+mud, saved to logs/vocab-<char>-<mud>-<guild>.json.
"""
import json
import re

MAX_VERBS = 300
MAX_ARGS = 20
MAX_SHOWN = 5
_WS = re.compile(r"\s+")


def _bump(d, k):
    d[k] = d.pop(k, 0) + 1          # re-inserted: dict order = least recent first


def _ranked(d):
    """Most used first; a tie goes to the most recently used."""
    return [k for k, _n in sorted(reversed(list((d or {}).items())),
                                   key=lambda kv: -kv[1])]


def _distance(a, b):
    """Optimal string alignment: edits, a swap of neighbours counting one."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1,
                          d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] \
                    and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


class Vocab:
    def __init__(self):
        self.verbs = {}
        self.args = {}
        self.dirty = 0

    def learn(self, cmd):
        """One command as sent (already split on the separator)."""
        words = cmd.split()
        if not words or len(words[0]) < 2:   # n/e/s/w live on the numpad
            return
        verb = words[0]
        _bump(self.verbs, verb)
        if len(words) > 1:
            m = self.args.setdefault(verb, {})
            for w in words[1:]:
                if len(w) >= 2:
                    _bump(m, w)
        self.dirty += 1

    def forget(self, verb):
        """The mud refused it: take back one use, so typos never stick."""
        n = self.verbs.get(verb)
        if n is None:
            return
        if n <= 1:
            self.verbs.pop(verb, None)
            self.args.pop(verb, None)
        else:
            self.verbs[verb] = n - 1
        self.dirty += 1

    def complete(self, text, nouns=(), fixed=()):
        """Completions as whole replacement texts, each ending in a space.
        First word: learned commands, then `fixed` (aliases, client words).
        Later words: `nouns` (the room now), then words used after this
        command before."""
        words = text.split()
        new_word = text == "" or text[-1].isspace()
        partial = "" if new_word else words[-1]
        head = text if new_word else text[:len(text) - len(partial)]
        if not text.strip() or (len(words) <= 1 and not new_word):
            pool = _ranked(self.verbs) + [f for f in fixed
                                          if f not in self.verbs]
        else:
            used = _ranked(self.args.get(words[0]))
            pool = list(nouns) + [u for u in used if u not in nouns]
        out, low = [], partial.lower()
        for w in pool:
            lw = w.lower()
            if lw.startswith(low) and lw != low and f"{head}{w} " not in out:
                out.append(f"{head}{w} ")
            if len(out) == MAX_SHOWN:
                break
        return out

    def closest(self, word, fixed=()):
        """The known command nearest to `word` (a typo of it), or None.
        Only commands used twice or more, or `fixed` ones, are trusted."""
        limit = 1 if len(word) <= 4 else 2
        known = [v for v, n in self.verbs.items() if n >= 2] + list(fixed)
        best = None
        for k in known:
            if k.lower() == word.lower():
                continue
            d = _distance(word.lower(), k.lower())
            if d > limit:
                continue
            key = (d, -self.verbs.get(k, 0))
            if best is None or key < best[0]:
                best = (key, k)
        return best[1] if best else None

    def to_json(self):
        top = set(_ranked(self.verbs)[:MAX_VERBS])
        verbs = {k: n for k, n in self.verbs.items() if k in top}
        args = {}
        for v, m in self.args.items():
            if v in top:
                t = set(_ranked(m)[:MAX_ARGS])
                args[v] = {k: n for k, n in m.items() if k in t}
        return {"verbs": verbs, "args": args}

    @classmethod
    def from_json(cls, data):
        v = cls()
        if not isinstance(data, dict):
            return v
        for k, n in (data.get("verbs") or {}).items():
            if isinstance(n, int):
                v.verbs[str(k)] = n
        for k, m in (data.get("args") or {}).items():
            if isinstance(m, dict):
                d = {str(a): n for a, n in m.items() if isinstance(n, int)}
                if d:
                    v.args[str(k)] = d
        return v

    def save(self, path):
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.to_json(), f)
            self.dirty = 0
        except OSError:
            pass

    @classmethod
    def load(cls, path):
        try:
            with open(path, encoding="utf-8") as f:
                return cls.from_json(json.load(f))
        except (OSError, ValueError):
            return cls()
