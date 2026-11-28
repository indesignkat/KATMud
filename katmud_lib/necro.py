"""katmud_lib.necro - 3s Necromancer text decoders + the Track tracker.

GUILD DISCIPLINE (spec 2.4): everything necro-specific lives here and is
wired in only through muds/3s/guilds/necromancers.json (the vitals bar
layout) plus the `guild == "necromancers"` branches in client.py.

Necros have NO guild-specific MIP tag - their live data rides the mud-wide
FFF vitals feed (numeric hp/sp/np + the `I` hpbar text) and, for the things
that matter most, plain TEXT readouts the player types:

  * `powers` - the memorized-powers table; each `name(globes): uses total`
    row gives the REMAINING USES of a power (what the player tracks, so they
    know when to go re-memorize before a power runs dry).
  * `gs` (guild score) - the reagent stock lines (`ginseng:1095  ...`).
  * `inv` - corpse counts (on you / on follower / smuggled) - format TBD.

So these are LINE parsers, not MIP parsers. Power-firing decrements and the
inventory/corpse format await live examples; the parsers here cover the
readouts we have samples for.
"""

import re

# Canonical power names (lowercase, as the memorized table prints them).
# Drives the Track tracker's "is this a power?" test, so a tracked power
# that drops out of a fresh `powers` readout can be zeroed rather than left
# reading its last (stale) value.
NECRO_POWERS = {
    "sense", "create light", "create darkness", "turn undead",
    "funeral pyre", "dispell", "curse", "create dart", "protection",
    "animate dead", "mirror", "daemon graft", "spiritgrasp", "cryptwalk",
    "unholy ground", "revenant", "di/nocturnum", "corpselight", "requiem",
    "corpsecion", "alarm", "fright", "drain", "projection", "clutch",
    "scythe", "dream", "chest", "bloodforge", "soulbind", "deathwatch",
    "shroud", "serenity", "grim harvest",
}

# Reagents, as the gs screen prints them (multi-word names included).
NECRO_REAGENTS = {
    "ginseng", "black pearls", "spider web", "goldenrod", "mandrake",
    "pine needles", "nightshade", "bloodmoss",
}

# One memorized-powers row entry: `name(globes_each): uses globes_total`.
# uses = remaining memorized usages (the tracked number). Names may carry
# spaces ("animate dead") or a slash ("di/nocturnum").
_POWER_RE = re.compile(r"([a-z][a-z/ ]*?)\((\d+)\):\s*(\d+)\s+(\d+)")
# A `name: count` reagent pair off a gs line.
_REAGENT_RE = re.compile(r"([a-z][a-z ]*?):\s*(\d+)")

POWERS_HEADER = "powers memorized this cycle"
POWERS_FOOTER = "For more on any power"


def parse_powers_line(line):
    """Memorized-powers row -> {power: remaining_uses} for the (0, 1 or 2)
    entries on the line. Empty when the line isn't a powers row."""
    out = {}
    for name, _globes, uses, _total in _POWER_RE.findall(line):
        out[name.strip()] = int(uses)
    return out


def parse_reagents_line(line):
    """gs reagent line -> {reagent: count} for the known reagents on it.
    Restricted to NECRO_REAGENTS so unrelated `word: number` text (worth,
    timers, ...) can't masquerade as a reagent."""
    out = {}
    for name, count in _REAGENT_RE.findall(line):
        name = name.strip()
        if name in NECRO_REAGENTS:
            out[name] = int(count)
    return out


def parse_powers_block(text):
    """Whole `powers` readout -> {power: remaining_uses}. Convenience for
    tests / one-shot parsing; the client scans line-by-line live."""
    out = {}
    for line in text.splitlines():
        out.update(parse_powers_line(line))
    return out


# --- hpbar I-field (FFF composite hpbar1 text) ------------------------
# Wire sample (logs/mip_20260614_122626), the MIP feed that's ALWAYS on
# (no need to pipe the text hpbar to the main window):
#   <vC:1>  <gWorth:125%>  Tport:5/5  <gBlaz:9/9>  <gProt:ONX>  Circle:...
# The leading letter of each <...> tag is a COLOR (g=green/y=yellow=warn),
# and strip_mip_colors turns `<gWorth:125%>` into `Worth:125%`, so we parse
# the STRIPPED text. This MIP feed carries worth / protection / glamor /
# tport / circle - but NOT reset%, corpses, or veil (`vC` is a counter, not
# veil). Those three live ONLY in the full text hpbar prompt (parse_prompt).
def parse_hpbar(stripped):
    """Necro FFF hpbar1 text, AFTER strip_mip_colors -> {worth, protection,
    tport, circle} plus EITHER glamor+glamor_pct (one is running) OR
    glamor_left+glamor_max (the per-reset pool), for the fields present."""
    out = {}
    m = re.search(r"Worth:\s*(-?\d+)", stripped)
    if m:
        out["worth"] = int(m.group(1))
    m = re.search(r"Prot:\s*(\w+)", stripped)
    if m:
        out["protection"] = m.group(1).upper().startswith("ON")
    # ONE slot, two states - SETTLED by logs/mip_20260909_183450.log, which
    # captured the changeover mid-fight:
    #   `{furious:78%}` while a glamor RUNS - the active glamor's name and
    #                   the % of its duration left;
    #   `Blaz:8/9`      the moment it expires - the per-reset USAGE POOL.
    # The pool is SHARED across glamors and always labelled `Blaz`: that
    # 8/9 followed a FURY, not a blaze (Dru is a reaper carrying werebeast's
    # fury as the Ordained I second glamor). So `Blaz` is a misnomer for
    # anyone with two glamors - never render it as "blaze".
    # The braced form is matched on STRUCTURE, not on the word, so
    # spark/rage/illume will be captured unseen; `furious` is the only
    # non-blaze name sampled so far.
    m = re.search(r"\{(\w+):\s*(\d+)%\}", stripped)
    if m:
        out["glamor"] = m.group(1)
        out["glamor_pct"] = int(m.group(2))
    else:
        m = re.search(r"Blaz:\s*(\d+)/(\d+)", stripped)
        if m:
            out["glamor_left"] = int(m.group(1))
            out["glamor_max"] = int(m.group(2))
    m = re.search(r"Tport:\s*(\S+)", stripped)
    if m:
        out["tport"] = m.group(1)
    m = re.search(r"Circle:\s*(.+?)\s*$", stripped)
    if m:
        out["circle"] = m.group(1).strip()
    return out


# --- text prompt -------------------------------------------------------
# The in-game prompt prints in the main output (confirmed in play) and is the
# authoritative source for the guild Status fields - it carries everything
# the FFF I-field does PLUS reset% and the corpse count:
#   HP[1114(118)/1114] SP[652(118)/652] NP[3700/3700|0c] E[none]
#   Status[w125%|pOFF|vON|r57%] Cr[You are miles from advancement.]
_PROMPT_HP = re.compile(r"HP\[(\d+)(?:\(\d+\))?/(\d+)\]")
_PROMPT_SP = re.compile(r"SP\[(\d+)(?:\(\d+\))?/(\d+)\]")
_PROMPT_NP = re.compile(r"NP\[(\d+)/(\d+)\|(\d+)c\]")
_PROMPT_E = re.compile(r"E\[([^\]]*)\]")
_PROMPT_STATUS = re.compile(r"Status\[([^\]]*)\]")
_PROMPT_CR = re.compile(r"Cr\[([^\]]*)\]")


def is_prompt(line):
    """A necro status prompt = a Status[...] and Cr[...] on one line."""
    return "Status[" in line and "Cr[" in line


def parse_prompt(line):
    """Necro status prompt -> dict. Numeric vitals (hp/sp/np + max) feed the
    bars (NP especially - FFF rarely sends it); corpses/worth/protection/
    veil/reset/circle are the guild Status fields. Returns {} if not a
    prompt."""
    if not is_prompt(line):
        return {}
    out = {}
    m = _PROMPT_HP.search(line)
    if m:
        out["hp"], out["hpmax"] = int(m.group(1)), int(m.group(2))
    m = _PROMPT_SP.search(line)
    if m:
        out["sp"], out["spmax"] = int(m.group(1)), int(m.group(2))
    m = _PROMPT_NP.search(line)
    if m:
        out["np"], out["npmax"] = int(m.group(1)), int(m.group(2))
        out["corpses"] = int(m.group(3))
    m = _PROMPT_E.search(line)
    if m:
        out["enemy"] = m.group(1).strip()
    m = _PROMPT_STATUS.search(line)
    if m:
        for tok in m.group(1).split("|"):
            tok = tok.strip()
            if not tok:
                continue
            key, val = tok[0], tok[1:]
            if key == "w":
                d = re.search(r"-?\d+", val)
                if d:
                    out["worth"] = int(d.group())
            elif key == "p":
                out["protection"] = val.upper().startswith("ON")
            elif key == "v":
                out["veil"] = val.upper().startswith("ON")
            elif key == "r":
                d = re.search(r"-?\d+", val)
                if d:
                    out["reset"] = int(d.group())
    m = _PROMPT_CR.search(line)
    if m:
        out["circle"] = m.group(1).strip()
    return out


# --- inventory corpse counts ------------------------------------------
# `inv` footer lines, each: `<Section>  [used/max| pct%|  Nc]`. The corpse
# count is the trailing `Nc`. Three carriers (sample 2026-06-15):
#   Encumberance -> on you, Grimare -> in the grimoire, Smuggling -> smuggled.
_INV_SECTIONS = {"Encumberance": "corpses", "Grimare": "grimare",
                 "Smuggling": "smuggled"}
_INV_RE = re.compile(
    r"^(Encumberance|Grimare|Smuggling)\s+\[\s*\d+/\s*\d+\|\s*\d+%\|"
    r"\s*(\d+)c\]")


def parse_inv_line(line):
    """An `inv` footer line -> {tracked_name: corpse_count}, or {}."""
    m = _INV_RE.search(line)
    if not m:
        return {}
    return {_INV_SECTIONS[m.group(1)]: int(m.group(2))}


# 3k: the follower's footer section is named after its KIND, not a fixed
# word (e.g. `Bayen  [ 384/1040|36%|  8c]`).
_INV_3K_RE = re.compile(
    r"^([A-Za-z]+)\s+\[\s*\d+/\s*\d+\|\s*\d+%\|\s*(\d+)c\]")


def parse_inv_footer_3k(line):
    """A 3k `inv` footer line -> (section, corpses), or None."""
    m = _INV_3K_RE.search(line)
    return (m.group(1), int(m.group(2))) if m else None


def hpbar_corpses(stripped):
    """Corpses on you from the 3k FFF hpbar1 `C:N` token (3kdb tintin,
    modules/mip/stats.tin), or None."""
    m = re.search(r"(?<![A-Za-z])C:\s*(\d+)", stripped)
    return int(m.group(1)) if m else None


# --- tier advancement (max-Circle Cr[...] messages) -------------------
# Once a necro hits max Circle, Cr[...] stops being a % and cycles these
# wordy messages toward the next tier. Ordered 0 (just started) -> last
# (ready). tier_progress maps a message to (index, total).
#
# The ORDER is player-reported - necros who have been through the tiers -
# not documented anywhere, and it is the only thing the position rests on.
#
# No percentage is derived from that index, deliberately. The MUD sends a
# phrase and nothing else, so any % would be interpolation over 15 steps
# we know are NOT evenly spaced: the first tier is much longer than the
# rest and they get quicker after it (player-reported, 2026-09-07). The
# old '6/15 -> 36%' also mixed bases - a 1-based position beside a
# 0-based i/(total-1) fraction - which read as a bug on top of being a
# guess. The phrase itself is already shown on the Circle line.
TIER_MESSAGES = [
    "you are miles from advancement",
    "you still have a long road to travel",
    "you have barely begun",
    "hard work pays off, but not yet",
    "you have completed a portion of your advancement",
    "you have more to do, but have done much",
    "you can almost begin to see the end",
    "the road is long, but shorter than behind you",
    "you have begun the end of your work",
    "your goal draws nearer",
    "your goal is in sight",
    "your goal draws ever closer",
    "you can almost feel your ascension in your bones",
    "your ascension is nigh",
    "you are ready to ascend!",
]


def tier_progress(circle_text):
    """Cr[...] wordy message -> {"idx", "total"} or None when the text
    isn't a tier message (e.g. it's still a plain 'NN%')."""
    norm = (circle_text or "").strip().rstrip(".").lower()
    for i, msg in enumerate(TIER_MESSAGES):
        if norm == msg:
            total = len(TIER_MESSAGES)
            return {"idx": i, "total": total}
    return None


# --- status bar (compact Status[...] Cr[...] line) --------------------
# Shown on the connection status bar in place of the (redundant) connection
# text - same slot Changelings/Bladesingers already use. Sourced from
# self.vars, which both parse_prompt and parse_hpbar feed, so it tracks
# live even when only the MIP hpbar (no text prompt) is on screen.
def format_status_bar(v):
    """self.vars-shaped dict -> the compact 'Status[w.%|p..|v..|r.%] Cr[.]'
    bar string. Each Status[] field is included only if present, so the
    bar degrades gracefully before all data has arrived. Cr[] shows the
    tier POSITION once Circle is capped (v["tier"] set by tier_progress)
    instead of the wordy advancement message, which doesn't fit the bar.
    Position, not a percentage: the 15 steps are not evenly spaced, so a
    derived % would be a guess dressed as a measurement (see
    TIER_MESSAGES)."""
    parts = []
    if "worth" in v:
        parts.append(f"w{v['worth']}%")
    if "protection" in v:
        parts.append("pON" if v["protection"] else "pOFF")
    if "veil" in v:
        parts.append("vON" if v["veil"] else "vOFF")
    if "reset" in v:
        parts.append(f"r{v['reset']}%")
    out = f"Status[{'|'.join(parts)}]" if parts else ""
    tier = v.get("tier")
    if tier:
        cr = f"{tier['idx'] + 1}/{tier['total']}"
    else:
        cr = v.get("circle")
    if cr is not None:
        out = f"{out} Cr[{cr}]" if out else f"Cr[{cr}]"
    return out


# --- GMCP (2026-09-03 capture, logs/gmcp_20260903_172942.log) ----------
# Necros have no guild MIP tag - the readouts above are TYPED. GMCP sends
# the same data unprompted, so these decoders retire those round-trips.
#
# Guild.State.reagents keys are singular and underscored, where the `gs`
# screen prints them plural and spaced. Mapped explicitly rather than by a
# transform: `spider_web`->`spider web` needs no plural, `black_pearl`->
# `black pearls` does, and only a table can tell them apart.
GMCP_REAGENTS = {
    "ginseng": "ginseng",
    "black_pearl": "black pearls",
    "spider_web": "spider web",
    "goldenrod": "goldenrod",
    "mandrake": "mandrake",
    "pine_needle": "pine needles",
    "nightshade": "nightshade",
    "bloodmoss": "bloodmoss",
}


def gmcp_reagents(data):
    """Guild.State.reagents -> {gs-screen name: count}. Unknown wire keys are
    dropped rather than guessed at, so a mud-side rename shows up as a
    missing reagent, never as a bogus tracker entry."""
    out = {}
    if not isinstance(data, dict):
        return out
    for key, val in data.items():
        name = GMCP_REAGENTS.get(key)
        if name and isinstance(val, int):
            out[name] = val
    return out


def gmcp_powers(rows):
    """Guild.Powers.memorized rows -> {power: remaining_uses}.

    `tier` is the globe cost per use, matching the `(n)` the powers table
    prints - verified equal for all 25 powers in the capture - and is
    dropped here because nothing consumes it yet."""
    out = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        name, amt = row.get("name"), row.get("amount")
        if isinstance(name, str) and isinstance(amt, int):
            out[name.strip().lower()] = amt
    return out
