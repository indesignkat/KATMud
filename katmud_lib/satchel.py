"""Combine crafting materials in the crafting satchel (`Satchel`).

`stashlist` prints one row per component with a count per quality:
    Fragment Of Water         | 109 |  6 | 12 | 11 | 58 | 22 |
columns T(otal), L(egendary), S(uperior), G(ood), A(verage), P(oor).
`assemble <id>` turns 5 fragments into an essence or 5 essences into a
heart, one per command, no count. It would mix qualities if you held more
than one, so each quality gets its own pass and is stashed (`sta`) before
the next; the output keeps the input's quality. `unstash2 <n> <quality>
<id>` pulls at most 50 at a time.
"""
import re

QUALITIES = ("legendary", "superior", "good", "average", "poor")
UNSTASH_MAX = 50

ROW_RE = re.compile(r"^\s*(Fragment|Essence|Heart) Of (.+?)\s*\|\s*\d+\s*"
                    r"\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*"
                    r"\|\s*(\d+)\s*\|")


def parse_stashlist(lines):
    """{(tier, material): {quality: count}}, lowercase."""
    out = {}
    for line in lines:
        m = ROW_RE.match(line)
        if m:
            key = (m.group(1).lower(), m.group(2).lower())
            out[key] = dict(zip(QUALITIES, map(int, m.group(3, 4, 5, 6, 7))))
    return out


def _unstash(n, quality, item):
    cmds = []
    while n > 0:
        k = min(n, UNSTASH_MAX)
        cmds.append(f"unstash2 {k} {quality} {item}")
        n -= k
    return cmds


def plan(counts):
    """(commands, essences made, hearts made). Pulls only what combines:
    fragments in fives, then just enough stored essences to round the new
    ones up to whole hearts."""
    cmds, essences, hearts = [], 0, 0
    materials = sorted({mat for _, mat in counts})
    for q in QUALITIES:
        step = []
        for mat in materials:
            frags = counts.get(("fragment", mat), {}).get(q, 0)
            stored = counts.get(("essence", mat), {}).get(q, 0)
            made = frags // 5
            h = (stored + made) // 5
            step += _unstash(5 * made, q, f"fragment of {mat}")
            step += [f"assemble fragment of {mat}"] * made
            step += _unstash(max(0, 5 * h - made), q, f"essence of {mat}")
            step += [f"assemble essence of {mat}"] * h
            essences += made
            hearts += h
        if step:
            cmds += step + ["sta"]
    return cmds, essences, hearts
