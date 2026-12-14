"""
katmud_scripts.py - user hooks for KatMUD. #reload to refresh.

Hooks: on_connect(client) | on_line(client, clean) |
       on_command(client, cmd) | on_mip(client, tag, data) |
       on_vitals(client, v) | on_tick(client)

Useful state: client.vars (dict, also via #var), client.rounds,
client.in_combat, client.vitals, client.vitals_max, client.room,
client.room_vnum, client.send_line(cmd), client.process_input(cmd),
client.write_local(txt).

CONTENTS
  1. Shadow-portal automation. ONE portal at a time; psummon spends
     one of a per-reset allowance (the P:n/m readout). The script
     reads P:n/m wherever it appears in output and refuses to summon
     at 0 remaining or while a portal is already open.
     TROUBLESHOOTING: #var psdebug = 1 prints WHY each rule did or
     didn't fire (rate-limited).
  2. Bot framework. Define paths in BOTS below, then:
        #var bot = train      start
        #var bot = off        stop (also: 0, or empty)
     The bot skips any room containing an online player (roster from
     'players 3s' / 'players local') OR anything in SKIP_ALWAYS -
     disguises, retitled shorts, and the like.
"""

import re
import time

# ---------------------------------------------------------- portals
PORTAL_OUT = "steps through the shadow portal."
PORTAL_BACK = "steps back into the shadow portal."
# The MUD's refusal when a portal is already open. SUBSTRING match -
# verify the exact wording with #log and trim this if it differs.
PORTAL_DENIED = "already have a portal"
PSUMMON_COOLDOWN = 30          # seconds between automatic psummons
PORTAL_LIFETIME = 120          # assume the portal gone after this long
PSUMMON_FRESH_PCT = 90         # rule 1: enemy above this = worth it
PSUMMON_LONG_PCT = 40          # rule 2: long fight, enemy above this
ROUNDS_STALE_SECS = 10         # a frozen round counter = no fight (~5 rounds)
ROUND_SECS = 2.0               # one 3s combat round
# Once a portal has been TIMED (portal_secs - its length depends on guild
# level and skills, so it is measured, never assumed): only cast when the
# fight looks set to last at least this share of a portal.
PSUMMON_MIN_SHARE = 0.5

# P:5/8 style readout: 5 psummon uses left of 8 this reset. Parsed
# from ANY output line it appears in (hpbar, score, etc.).
_PORTAL_USES_RE = re.compile(r"\bP:\s*(\d+)\s*/\s*(\d+)")


def _portal_guild(client):
    """Shadow portals / psummon are a 3s-BLADESINGER mechanic only. Without
    this gate the auto-summon below ran for EVERY character/guild (it spammed
    'psummon' at mobs that have no portals), because on_vitals is global."""
    return (str(getattr(client, "mud", "")).lower() == "3s"
            and str(getattr(client, "guild", "")).lower() == "bladesingers")


def _portal_open(client):
    client.vars["portals_active"] = 1
    client.vars["_portals_t"] = time.time()
    client.vars["_portal_room"] = getattr(client, "room_vnum", None)


def _portal_closed(client):
    client.vars["portals_active"] = 0
    client.vars["portal_count"] = 0
    client.vars.pop("_portal_out_t", None)   # never time an abandoned one


def _psdebug(client, msg):
    if not client.vars.get("psdebug"):
        return
    now = time.time()
    if now - client.vars.get("_psdebug_t", 0) < 5:
        return
    client.vars["_psdebug_t"] = now
    client.write_local(f"[psdebug] {msg}", "#888899")


def on_command(client, cmd):
    word = cmd.strip().lower()
    if word == "floorsweep":
        _sweep_start(client)
        return False
    if word == "floorsweep off":
        _sweep_stop(client, "stopped")
        return False
    if word == "wildsgrab":
        _grab_start(client)
        return False
    if word == "wildsgrab off":
        client._wilds_stop(None)
        _grab_stop(client, "stopped")
        return False
    if _sf2_command(client, cmd):
        return False                      # ours - never send it to the mud
    # Manual psummon also marks the portal open (optimistically; the
    # arrival lines confirm, the denial line corrects).
    if _portal_guild(client) and cmd.strip().startswith("psummon"):
        _portal_open(client)
    return None


def _portal_active(client):
    """Open flag with a lifetime fallback: if we never saw the copies
    leave (different text, left the room, log scrolled), stop
    believing in a ghost portal after PORTAL_LIFETIME seconds."""
    if not client.vars.get("portals_active", 0):
        return False
    # GAME FACT: the portal is destroyed the moment you
    # leave its room - so one opened elsewhere must not block a cast here.
    if client.vars.get("_portal_room") != getattr(client, "room_vnum", None):
        _portal_closed(client)
        return False
    if time.time() - client.vars.get("_portals_t", 0) > PORTAL_LIFETIME:
        _portal_closed(client)
        client.write_local("[portal assumed expired (lifetime)]",
                           "#aa88cc")
        return False
    return True


def _try_psummon(client, reason):
    now = time.time()
    if now - client.vars.get("_psummon_t", 0) < PSUMMON_COOLDOWN:
        _psdebug(client, "blocked: cooldown")
        return
    uses = client.vars.get("psummon_left")
    if uses is not None and int(uses) <= 0:
        _psdebug(client, "blocked: 0 psummon uses left this reset")
        return
    if not client.vars.get("portals_available", 1):
        _psdebug(client, "blocked: portals_available = 0")
        return
    client.vars["_psummon_t"] = now
    client.write_local(f"[auto-psummon: {reason}]", "#aa88cc")
    client.send_line("psummon")     # deadman-respecting: NOT manual
    if client.deadman_tripped:
        client.write_local("[psummon NOT sent: deadman tripped]",
                           "#ff5555")
    _portal_open(client)


def _age_guild(client):
    """`evoke age` is a 3s ELEMENTAL ability. on_vitals is global, so without
    this gate it would be sent by every character of every guild - the same
    bug the portal gate below exists to prevent."""
    return (str(getattr(client, "mud", "")).lower() == "3s"
            and str(getattr(client, "guild", "")).lower() == "elementals")


def evoke_age_rearm(client, _v=None):
    """Fight over -> arm the once-per-fight evoke again.

    A client hook, called from the GMCP Char.Combat empty snapshot - the
    one explicit end-of-fight marker MIP never had.

    GAME FACT: `evoke age` costs 1,000 LINK ENERGY -
    against a balance of 162 MILLION, so a second cast in one fight is
    effectively spam rather than waste. That inverts the usual caution: the
    failure worth avoiding is MISSING a fight, not repeating one. Hence the
    enemy-change re-arm below, which would be reckless for a genuinely
    expensive ability.

    Note link energy is the elementals' LETHAL-at-0 pool (see
    elemental.info_lines), so this is cheap, not free. Deliberately NOT
    gated on a link-energy floor: at the observed balance that guard would
    never fire, and GMCP Guild.Info carries the live figure if it ever
    needs adding.
    """
    client.vars["_age_armed"] = True


def _try_evoke_age(client):
    """ONE `evoke age` per fight, as early in it as possible.

    Hung off in_combat rather than "did I attack", so it covers a fight you
    did not start and one you are not tanking - in_combat is set from the
    FFF enemy field either way.

    ONE attempt, success or not (by design): a failed cast
    is lost for that fight rather than retried. That needs no success signal
    to stop it and so cannot spam, which a retry loop could if the mob
    simply cannot be aged.
    """
    if not _age_guild(client) or not client.evoke_age_auto:
        return
    if not client.in_combat:
        evoke_age_rearm(client)
        return
    # A DIFFERENT enemy means a different fight, even if in_combat never
    # dropped in between - back-to-back aggro would otherwise leave the
    # second fight un-aged. Safe to be eager here only because a redundant
    # cast costs 1,000 link energy out of millions; see evoke_age_rearm.
    enemy = str((client.vitals or {}).get("enemy") or "")
    if enemy and enemy != client.vars.get("_age_enemy"):
        client.vars["_age_enemy"] = enemy
        evoke_age_rearm(client)
    if not client.vars.get("_age_armed", True):
        return
    client.vars["_age_armed"] = False
    client.write_local("[auto: evoke age]", "#aa88cc")
    client.send_line("evoke age")   # deadman-respecting: NOT manual


def _fight_stopped(client):
    """True when in_combat is stale - the fight ended and nothing said so.

    The mud does not always send a fight-over packet, so `client.rounds` and
    `in_combat` can keep a finished fight's values indefinitely: no `K~~`, no
    `N~0`, nothing to clear them. Rule 1 ("round 5+, enemy still at 100%")
    then reads a fight that has STOPPED exactly like one that is going badly,
    and fires - e.g. sprinting ~400 rooms out of the anthole psummoned
    standing in town, still carrying an earlier fight's round 12.
    Note the count does NOT come from the aggro mob passed on the way out:
    that one never engaged, which is why nothing cleared the old values.

    GAME FACT: combat rounds tick only while blows are
    actually exchanged. Sprint past an aggro mob - it never swings, you never
    swing - and no rounds accrue at all. (If an abandoned fight kept ticking,
    a 3k bladesinger could farm combat age, which its high-end damage output
    is based on exclusively, by running from an aggro mob and idling for a
    year.) That is what makes the counter's MOVEMENT worth reading: frozen for
    ROUNDS_STALE_SECS means no blows are landing, wherever you are standing,
    and someone who fights while retreating is never suppressed because their
    counter is still moving.

    Its VALUE, though, is never trustworthy - client.py:9285 assigns it from
    FFF's N field wholesale, and the same field is documented to carry the
    ATTACKER's fight duration on the GMCP side (an orc reported 1253). So
    this gate also counts the movements it has WATCHED, in `_ticks`, and the
    rules in on_vitals read that instead of the raw number. Without it this
    gate merely DELAYED the misfire to the destination room: arriving changes
    the counter, and a change was all the staleness test needed to call it
    fresh, so the psummon just fired at the end of the sprint instead.

    An earlier version of this note argued the opposite - that N keeps
    ticking while you move - citing `logs/dru-*.log`, a different character
    on a different week. Those were fights still being FOUGHT while moving,
    which the GAME FACT above already covers.
    """
    enemy = str(client.vitals.get("enemy", "") or "")
    seen_before = client.vars.get("_rounds_seen")
    # A COUNTER THAT DROPPED is a new fight even when the name did not
    # change. client.rounds is zeroed by the kill-text branch
    # (client.py:12369), so a drop can only mean the last fight ended.
    #
    # Live 2026-09-20: the Angarboda training grounds hold nothing but
    # "A giant elite recruit in training", so the name NEVER changed
    # between mobs and _ticks accumulated across every one the bot
    # killed - "114 rounds fought" against a Char.Combat that said round
    # 2. Rule 1 ("round 5+, enemy still fresh") therefore fired on round
    # ~1 of every fight, spending a limited psummon_left each time.
    #
    # NOT fixed by reading Char.Combat.rounds instead: that is the
    # ATTACKER's fight duration (an orc reported 1253), which is the
    # original sin _ticks exists to avoid. See the docstring above.
    restarted = (seen_before is not None and client.rounds < seen_before)
    if enemy != client.vars.get("_ticks_enemy") or restarted:
        # A different enemy is a different fight: nothing has been watched
        # for it yet, and THIS packet's counter value is a first sight, not
        # a movement, so it must not be counted as one.
        client.vars["_ticks_enemy"] = enemy
        client.vars["_ticks"] = 0
        client.vars.pop("_cond_start", None)
        client.vars["_rounds_seen"] = client.rounds
        client.vars["_rounds_t"] = 0.0
    seen = client.vars.get("_rounds_seen")
    if client.rounds != seen:
        client.vars["_rounds_seen"] = client.rounds
        # Freshness has to come from an OBSERVED tick, never from first
        # sight: both reported misfires landed on the first vitals packet
        # after a sprint, where treating an unseen counter as fresh is
        # exactly the wrong call. Until it is seen to MOVE, assume no fight.
        # Costs at most one round of delay in a real one.
        client.vars["_rounds_t"] = time.time() if seen is not None else 0.0
        client.vars["_ticks"] = client.vars.get("_ticks", 0) + 1
    if time.time() - client.vars["_rounds_t"] > ROUNDS_STALE_SECS:
        _psdebug(client, f"blocked: round counter frozen at {client.rounds} "
                         "- the fight is over")
        return True
    return False


def on_combat_start(client):
    """Party mode: ONE psummon as each fight starts, none after. In a party
    you are often not tanking, so nothing hits you, no Char.Vitals arrives
    and on_vitals never runs - this fires off the client's in_combat
    transition instead. Not during a manual speedwalk, so sprinting past an
    aggro mob does not spend a use."""
    if not (_portal_guild(client) and client.party_on()):
        return
    if client._combat_mid_sprint() or _portal_active(client):
        return
    _try_psummon(client, "party mode, fight started")


def on_vitals(client, v):
    _try_evoke_age(client)

    if not _portal_guild(client):
        return                            # not a 3s bladesinger: no portals
    if not client.in_combat:
        return
    if getattr(client, "party_on", lambda: False)():
        return                            # party: on_combat_start's one only
    if _fight_stopped(client):
        return
    active = _portal_active(client)
    cond = v.get("enemycond", 100)    # 100 = not reported yet this fight
    # How many rounds we have WATCHED pass against this enemy. Both rules
    # read this instead of client.rounds, which is not a count the client
    # keeps: client.py:9285 ASSIGNS it from FFF's N wholesale, so the mud
    # can hand us any number at any time and no client-side reset survives
    # the next packet. That is why efdd1b0, e556a16 and 8a918b3 each failed
    # to stop the same misfire, and why the staleness gate only DELAYED it
    # to the destination room - arriving changes the counter, and a change
    # was all that gate needed to call it fresh.
    ticks = client.vars.get("_ticks", 0)
    _psdebug(client, f"ticks={ticks} rounds={client.rounds} cond={cond}% "
                     f"portal={'open' if active else 'closed'} "
                     f"copies={client.vars.get('portal_count', 0)} "
                     f"uses={client.vars.get('psummon_left', '?')}")
    # Where this enemy's health stood when we first looked, so a mob that
    # arrived pre-damaged does not inflate the kill rate below.
    # Paired with the tick it was read on: the fight's very first packet
    # never gets this far (_fight_stopped holds it as a first sight).
    start, tick0 = client.vars.setdefault("_cond_start", (cond, ticks))
    secs = client.vars.get("portal_secs")
    if secs:
        # A portal has been timed this session, so judge the cast on the
        # fight itself: is enough of it LEFT to be worth a use? Kill rate
        # is health lost per round WATCHED; the 5-round minimum stays (it
        # is what keeps a mob merely run past from ever qualifying).
        lost = start - cond
        left = cond * (ticks - tick0) / lost if lost > 0 else float("inf")
        need = PSUMMON_MIN_SHARE * secs / ROUND_SECS
        if ticks >= 5 and not active:
            if left >= need:
                _try_psummon(client, f"{ticks} rounds fought, enemy at "
                                     f"{cond}%, ~{left:.0f} rounds left")
            else:
                _psdebug(client, f"blocked: ~{left:.0f} rounds left, "
                                 f"need {need:.0f}")
        return
    # No portal timed yet: the fixed rules get the first one up.
    # Rule 1: round 5+, enemy barely hurt, no portal open -> summon.
    if (ticks >= 5 and not active
            and cond > PSUMMON_FRESH_PCT):
        _try_psummon(client, f"{ticks} rounds fought, fresh enemy "
                             f"({cond}%)")
    # Rule 2: long fight, enemy still healthy, portal expired -> again.
    elif (ticks > 20 and not active
            and cond > PSUMMON_LONG_PCT):
        _try_psummon(client, f"long fight ({ticks} rounds), "
                             f"enemy at {cond}%")


# ---------------------------------------------------------- botting
#
# Area bots: give a PATH to walk and the NAMES of killable mobs.
# In each room the bot:
#   1. waits a beat for the room text to arrive,
#   2. SKIPS the room if an online player is standing in it, or if
#      any SKIP_ALWAYS phrase appears in the room,
#   3. kills mobs matching your keywords (verified: if combat does not
#      start within a few seconds, the mob was not there - move on),
#   4. re-looks after each kill for more matches, then walks on.
#
# Players are recognized by name. The roster comes from the local
# player list ('players 3s' on port 3200, 'players local' on 3000 -
# plain 'who' on either mud lists BOTH muds and would skip for people
# a whole game away). Refreshed every WHO_REFRESH seconds, so someone
# logging in mid-lap is caught on the next refresh.
#
# SKIP_ALWAYS catches what the roster can't: guild disguises and
# retitle gear. Case-insensitive substring match against every line
# of room text. Add your own.
#
#   #var bot = recruits     start        #var bot = off    stop

SKIP_ALWAYS = [
    "big black wolf",            # disguised guild member
    "dread pirate roberts",      # retitle gear
    "avatar of lucanus",         # retitle gear
]

BOTS = {
    "recruits": {
        "path": ("e s e e e e e n w w w w w n e e e e e n w w w sw w s w").split(),   # the loop, one move per entry
        "kill": ["recruit"],            # mob keywords: kill <keyword>
        "loop": True,        # restart the path when it finishes
        "delay": 2.0,        # seconds between moves
        "stop_pct": 35,      # stop the bot below this hp% (0 = never)
        "stop_cmd": "",      # command on low-hp stop, e.g. "go camp"
        "max_kills": 8,      # per room, guards against re-look loops
        "after_kill": "get plate",    # optional command sent when a fight ends
        "skip": [],          # extra skip phrases, merged with SKIP_ALWAYS
        "resume_on": "Fully refreshed you end your revalrie.",
                             # hold after a kill until this text
                             # arrives ("" = don't wait). VERIFY the
                             # exact wording against a #log first.
        "resume_timeout": 90,   # give up waiting after this many secs
    },
}

SCAN_TIME = 1.5        # seconds to let room text arrive before deciding
KILL_TIMEOUT = 5.0     # combat must start within this, else no mob
WHO_REFRESH = 120      # seconds between roster refreshes
WHO_CAPTURE = 3.0      # seconds of output treated as roster after asking

# Words that can start a roster or room line but are never players.
_NOT_NAMES = {
    "the", "a", "an", "you", "there", "this", "that", "it", "two",
    "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "total", "totals", "players", "welcome", "name", "level", "idle",
    "guild", "obvious", "exits", "north", "south", "east", "west",
    "up", "down", "wiz", "avg",
}

_bot = {
    "name": "", "i": 0, "state": "idle", "until": 0.0,
    "lines": [], "kills": 0, "regen_done": False,
    "players": set(), "who_t": 0.0, "who_until": 0.0,
}


def _bot_stop(client, msg, color="#aa88cc"):
    client.vars["bot"] = "off"
    _bot.update(name="", i=0, state="idle", lines=[], kills=0)
    client.write_local(f"[bot: {msg}]", color)


def _hp_pct(client):
    hpmax = max(client.vitals.get("hpmax", 0),
                client.vitals_max.get("hp", 0))
    if not hpmax:
        return None
    return client.vitals.get("hp", 0) * 100.0 / hpmax


def _bot_active(client):
    return _bot["name"] and str(client.vars.get("bot", "")).strip() \
        .lower() == _bot["name"]


def _players_cmd(client):
    """Local-player list per mud. Plain 'who' shows BOTH 3k and 3s."""
    port = int(client.port or 0)
    if port == 3200:
        return "players 3s"
    if port == 3000:
        return "players local"
    return "who"


def _refresh_who(client, now):
    _bot["who_t"] = now
    _bot["who_until"] = now + WHO_CAPTURE
    client.send_line(_players_cmd(client))


def _capture_who_line(client, text):
    words = text.split()
    if not words:
        return
    # 'players' output prefixes some names with '-' (e.g. -Griddlorg)
    name = words[0].strip(".,:;!?()[]-")
    if (3 <= len(name) <= 15 and name[0].isupper() and name.isalpha()
            and name.lower() not in _NOT_NAMES):
        me = str(client.character or "").lower()
        if name.lower() != me:
            _bot["players"].add(name.lower())


def _occupant_here(client, bot):
    """Return a reason string if the room must be skipped: a roster
    name starts a line, or a skip phrase appears anywhere."""
    skips = [s.lower() for s in SKIP_ALWAYS + list(bot.get("skip", []))]
    for line in _bot["lines"]:
        low = line.lower()
        for phrase in skips:
            if phrase in low:
                return f"'{phrase}'"
        words = line.split()
        if not words:
            continue
        first = words[0].strip(".,:;!?()[]-").lower()
        if first in _bot["players"]:
            return words[0]
    return None


def _bot_send_move(client, bot, now):
    if _bot["i"] >= len(bot["path"]):
        if bot.get("loop"):
            _bot["i"] = 0
        else:
            _bot_stop(client, "path complete")
            return
    move = bot["path"][_bot["i"]]
    _bot["i"] += 1
    _bot["kills"] = 0
    _bot["lines"] = []
    _bot["state"] = "scan"
    _bot["until"] = now + max(bot.get("delay", 2.0), SCAN_TIME)
    client.process_input(move)


def _bot_evaluate_room(client, bot, now):
    reason = _occupant_here(client, bot)
    if reason:
        client.write_local(f"[bot: {reason} is here - moving on]",
                           "#ffaa55")
        _bot_send_move(client, bot, now)
        return
    if _bot["kills"] < bot.get("max_kills", 8):
        low = [ln.lower() for ln in _bot["lines"]
               if "corpse" not in ln.lower()
               and "remains" not in ln.lower()]
        for kw in bot.get("kill", []):
            if any(kw.lower() in ln for ln in low):
                _bot["kills"] += 1
                _bot["lines"] = []
                _bot["regen_done"] = False
                _bot["state"] = "kill_wait"
                _bot["until"] = now + KILL_TIMEOUT
                client.send_line(f"kill {kw}")
                return
    _bot_send_move(client, bot, now)


def on_line(client, text):
    _sf2_line(client, text)
    # Portal-use allowance: read P:n/m wherever it shows up.
    m = _PORTAL_USES_RE.search(text)
    if m:
        client.vars["psummon_left"] = int(m.group(1))
        client.vars["psummon_max"] = int(m.group(2))
    # Bot: collect room text while scanning; harvest roster names.
    if _bot["name"]:
        now = time.time()
        if now < _bot["who_until"]:
            _capture_who_line(client, text)
        elif _bot["state"] == "scan":
            _bot["lines"].append(text)
        if _bot["state"] in ("fight", "regen"):
            bot = BOTS.get(_bot["name"], {})
            resume = bot.get("resume_on", "")
            if resume and resume in text:
                _bot["regen_done"] = True
    # One portal at a time. Arrivals/departures of the copies bracket
    # its life; the denial line corrects an optimistic guess.
    if PORTAL_OUT in text:
        if not client.vars.get("portal_count", 0):
            client.vars["_portal_out_t"] = time.time()   # first copy out
        client.vars["portal_count"] = client.vars.get("portal_count", 0) + 1
        _portal_open(client)
    elif PORTAL_BACK in text:
        n = client.vars.get("portal_count", 0) - 1
        client.vars["portal_count"] = max(0, n)
        if client.vars["portal_count"] == 0:
            # Time the portal we just watched from first copy out to last
            # copy back: that is this character's duration.
            out_t = client.vars.pop("_portal_out_t", None)
            if out_t and n == 0:
                client.vars["portal_secs"] = time.time() - out_t
            _portal_closed(client)
            client.write_local("[portal closed]", "#aa88cc")
    elif PORTAL_DENIED in text:
        # We summoned into an already-open portal: keep it marked
        # open and refresh the lifetime clock so rule 2 waits.
        _portal_open(client)
        _psdebug(client, "MUD says portal already open")


# ------------------------------------------------- Street Fighter II
#
# The SFII arcade (3s) is a menu-driven gauntlet, not a place you walk:
#
#     enter cabinet -> select <difficulty> -> choose <fighter>
#     then per opponent:  enter <name> -> challenge <name> -> kill <name>
#     ...and you are teleported back to the hub when they die.
#
# Run it with     sf2 hard guile            (difficulty, then fighter)
#                 sf2 deadly ryu
# Stop it with    sf2 off
# Status          sf2
#
# `progress` is the ONLY source of truth. The script never remembers who it
# has beaten, so the area's mid-run reset bug needs no detection: the names
# simply reappear as [ ] and get fought again. That also means a fight that
# somehow does not register just gets repeated rather than skipped.
SF2_PROGRESS_WINDOW = 1.0     # seconds to collect the `progress` reply
# 0 = NO deadline, the convention _arm_post_kill_resume already uses. It was
# 180s, which is 90 rounds at the 3s 2s round - squarely INSIDE the normal
# range for these fights (30-150 rounds on Din depending on weapon mastery:
# a mastered wc100 sword mows through, an undedicated guild sword takes 150;
# a tankier character takes longer still). So it fired on healthy runs more
# often than on broken ones, and when it fired it killed a working gauntlet
# mid-fight and left you in the opponent's room with the bot switched off.
# The thing it guarded is cheap by comparison: the `fight` state SENDS
# NOTHING, so a missed teleport just sits there checking a room number until
# `sf2 off`. Same call as post_kill_resume_timeout - an
# indefinite wait beats a finite number that is wrong.
SF2_FIGHT_TIMEOUT = 0         # >0 = give up on one opponent after this long
SF2_STEP_DELAY = 1.0          # gap between sends

# `progress` lists an opponent as "  [X] CHUN-LI" (beaten) or "  [ ] KEN".
SF2_ENTRY_RE = re.compile(r"^\s*\[([ Xx])\]\s*(\S.*?)\s*$")
SF2_HEADER = "=== TOURNAMENT PROGRESS ==="

# Only M. Bison's name is inconsistent, and it is inconsistent THREE WAYS -
# each command wants a different spelling (GAME FACT, user 2026-09-12):
#
#     enter m.bison        a dot, no space
#     challenge m bison    a space, no dot
#     kill bison           the bare name
#
# On top of that `progress` prints him as M_BISON in one section and
# "M. BISON - CHAMPION!" in the other, so the LISTED name is a fourth
# spelling again. Rather than enumerate them, match "bison" anywhere in the
# listed name and map to the fixed triple.
# Everyone else works exactly as listed, lowercased, for all three commands
# (chun-li, e-honda, ...).
#
# SCOPE: this triple is confirmed on the HARD difficulty only - which is the
# MEDIUM tier, not the top one, despite the name. A wiz was asked to fix
# the inconsistency and was told it was done, but apparently only on the top
# difficulty, which has not been checked yet. So if the top difficulty is
# ever run and the gauntlet dies at the arena door, THIS TABLE IS THE FIRST
# SUSPECT: the names may be normalised there. `_sf2["difficulty"]` is already
# tracked, so keying the table by difficulty is the fix - deliberately NOT
# done now, with one confirmed difficulty and no capture of the other.
SF2_ALIASES = (("bison", ("m.bison", "m bison", "bison")),)

_sf2 = {"on": False, "state": "idle", "difficulty": "", "fighter": "",
        "target": "", "until": 0.0, "lines": [], "last_target": "",
        "repeats": 0, "deadline": 0.0, "hub": None}


def _sf2_names(listed):
    """progress name -> (enter name, challenge name, kill name)."""
    low = listed.strip().lower()
    for needle, cmds in SF2_ALIASES:
        if needle in low:
            return cmds
    return low, low, low


def _sf2_stop(client, why, colour="#aa88cc"):
    _sf2.update(on=False, state="idle", target="", lines=[])
    client.vars["sf2"] = "off"
    client.write_local("[sf2] " + why, colour)


def _sf2_line(client, text):
    """Collect the `progress` reply while the read window is open."""
    if not _sf2["on"] or _sf2["state"] != "read":
        return
    if SF2_HEADER in text:
        _sf2["lines"] = []
        return
    m = SF2_ENTRY_RE.match(text)
    if m:
        _sf2["lines"].append((m.group(1).strip() == "", m.group(2)))


def _sf2_pending(entries):
    """First opponent still to beat, or None. `entries` is [(pending, name)].
    Order is the mud's own: world warriors first, then each boss as it
    unlocks, so 'first pending' is always the right next fight."""
    for pending, name in entries:
        if pending:
            return name
    return None


def _sf2_command(client, cmd):
    """`sf2 <difficulty> <fighter>` | `sf2 off` | `sf2`. Returns True if this
    was ours, so on_command can swallow it instead of sending it to the mud."""
    parts = cmd.strip().split()
    if not parts or parts[0].lower() != "sf2":
        return False
    args = [a.lower() for a in parts[1:]]
    if not args:
        if _sf2["on"]:
            client.write_local(
                "[sf2] running: %s / %s - state %s%s"
                % (_sf2["difficulty"], _sf2["fighter"], _sf2["state"],
                   (", on " + _sf2["target"]) if _sf2["target"] else ""),
                "#aa88cc")
        else:
            client.write_local("[sf2] not running. Usage: "
                               "sf2 <difficulty> <fighter> | sf2 off",
                               "#aa88cc")
        return True
    if args[0] in ("off", "stop", "0"):
        if _sf2["on"]:
            _sf2_stop(client, "stopped")
        else:
            client.vars["sf2"] = "off"
            client.write_local("[sf2] not running.", "#aa88cc")
        return True
    if len(args) != 2:
        client.write_local("[sf2] usage: sf2 <difficulty> <fighter>, "
                           "e.g. 'sf2 hard guile'", "#ff5555")
        return True
    client.vars["sf2"] = " ".join(args)
    return True


def _sf2_tick(client):
    name = str(client.vars.get("sf2", "") or "").strip().lower()
    if name in ("", "0", "off"):
        if _sf2["on"]:
            _sf2.update(on=False, state="idle", target="", lines=[])
        return
    now = time.time()

    if not _sf2["on"]:
        parts = name.split()
        if len(parts) != 2:
            _sf2_stop(client, "usage: #var sf2 = <difficulty> <fighter>, "
                              "e.g. 'hard guile'", "#ff5555")
            return
        _sf2.update(on=True, state="init", difficulty=parts[0],
                    fighter=parts[1], target="", lines=[], last_target="",
                    repeats=0, until=now)
        client.write_local("[sf2] starting: %s / %s" % (parts[0], parts[1]),
                           "#aa88cc")
        return

    if now < _sf2["until"]:
        return

    st = _sf2["state"]

    if st == "init":
        # Sent as three separate lines rather than one chain so a refusal is
        # visible in the log against the command that caused it.
        client.send_line("enter cabinet")
        client.send_line("select " + _sf2["difficulty"])
        client.send_line("choose " + _sf2["fighter"])
        _sf2.update(state="ask", until=now + SF2_STEP_DELAY)
        return

    if st == "ask":
        # We are standing in the hub whenever we can run `progress`, so this
        # is the moment to learn which room "back at the start" means. Each
        # difficulty has its own hub (Hard is 49666).
        if getattr(client, "room_vnum", None):
            _sf2["hub"] = client.room_vnum
        client.send_line("progress")
        _sf2.update(state="read", lines=[],
                    until=now + SF2_PROGRESS_WINDOW)
        return

    if st == "read":
        entries = list(_sf2["lines"])
        if not entries:
            _sf2_stop(client, "no `progress` output - are we in the hub?",
                      "#ff5555")
            return
        nxt = _sf2_pending(entries)
        if nxt is None:
            _sf2_stop(client, "tournament complete - %d opponent(s) beaten"
                      % len(entries), "#66cc66")
            return
        # Spin guard: the same opponent twice running means the fight is not
        # registering (dead but not credited, wrong name, refused entry).
        if nxt == _sf2["last_target"]:
            _sf2["repeats"] += 1
            if _sf2["repeats"] >= 2:
                _sf2_stop(client, "stuck on %s - it never registers as beaten"
                          % nxt, "#ff5555")
                return
        else:
            _sf2["repeats"] = 0
        _sf2.update(target=nxt, last_target=nxt, state="enter",
                    until=now)
        return

    if st == "enter":
        ent, _chal, _kill = _sf2_names(_sf2["target"])
        client.write_local("[sf2] next: %s" % _sf2["target"], "#aa88cc")
        client.send_line("enter " + ent)
        _sf2.update(state="challenge", until=now + SF2_STEP_DELAY)
        return

    if st == "challenge":
        _ent, chal, _kill = _sf2_names(_sf2["target"])
        client.send_line("challenge " + chal)
        _sf2.update(state="kill", until=now + SF2_STEP_DELAY)
        return

    if st == "kill":
        # the KILL spelling, not the challenge one - they differ for Bison
        _ent, _chal, kill = _sf2_names(_sf2["target"])
        client.send_line("kill " + kill)
        # `until` paces the poll; `deadline` bounds the whole fight. Setting
        # until to the timeout would have parked the script for the full
        # SF2_FIGHT_TIMEOUT before it ever looked at whether the fight ended.
        # A deadline of 0 means none at all - see SF2_FIGHT_TIMEOUT.
        _sf2.update(state="fight", until=now + SF2_STEP_DELAY,
                    deadline=(now + SF2_FIGHT_TIMEOUT
                              if SF2_FIGHT_TIMEOUT > 0 else 0))
        return

    if st == "fight":
        # The fight is over when the mud TELEPORTS US BACK to the hub - the
        # room where `progress` and `enter <fighter>` work. That is the
        # authoritative signal: `in_combat` going false would also fire if we
        # fled or the kill never registered, leaving us stranded in the
        # opponent's room sending `progress` at nothing.
        if _sf2["deadline"] and now >= _sf2["deadline"]:
            _sf2_stop(client, "%s took longer than %ds - stopping"
                      % (_sf2["target"], int(SF2_FIGHT_TIMEOUT)), "#ff5555")
            return
        hub, here = _sf2["hub"], getattr(client, "room_vnum", None)
        if hub is not None and here is not None:
            back = (here == hub)
        else:                       # no room data - fall back to combat state
            back = not client.in_combat
        # Still hold for the guild's post-kill routine (corpse cascade, mw,
        # revalrie) so `progress` does not interleave with it.
        if not back or client._post_kill_holding():
            _sf2["until"] = now + SF2_STEP_DELAY
            return
        _sf2.update(state="ask", until=now + SF2_STEP_DELAY)
        return


# ------------------------------------------------------- floor sweep
#
# Sprint every charted room on the current floor (same area, no up/down
# exits) and stop the moment GMCP Room.Contents lists an item whose name
# contains SWEEP_ITEM. One move per Room.Contents packet: no look, no
# scan delay. Contents is sent once per room, right after Room.Info, so
# when the item shows up we are still standing in that room.
#
#   floorsweep        start from the room you are in
#   floorsweep off    stop

SWEEP_ITEM = "centipedal helm of thought"
SWEEP_STEP_MS = 0       # pause after each room before the next move
SWEEP_STALL_S = 5.0     # no new room this long -> resend (failed move)

_sweep = {"on": False, "adj": {}, "left": set(), "vnum": None, "sent": 0.0}


def _sweep_stop(client, msg, color="#aa88cc"):
    _sweep.update(on=False, adj={}, left=set())
    client.write_local(f"[floorsweep: {msg}]", color)


def _sweep_start(client):
    db, start = client.mapdb, client.room_vnum
    if db is None or start is None:
        client.write_local("[floorsweep: no map or not located]", "#ff5555")
        return
    room = db.get_room(start)
    if room is None:
        client.write_local(f"[floorsweep: {start} not charted]", "#ff5555")
        return
    adj = {}
    for e in db.conn.execute(
            "SELECT e.* FROM exits e JOIN rooms a ON a.vnum=e.from_vnum "
            "JOIN rooms b ON b.vnum=e.to_vnum WHERE a.area_id=? "
            "AND b.area_id=? AND e.wait_seconds=0",
            (room["area_id"], room["area_id"])):
        d = e["direction"].lower()
        if d.startswith("u") or d.startswith("d"):
            continue                      # u, d, up..., down...
        adj.setdefault(e["from_vnum"], []).append(e)
    seen, todo = {start}, [start]         # the floor = what we can reach
    while todo:
        for e in adj.get(todo.pop(), []):
            if e["to_vnum"] not in seen:
                seen.add(e["to_vnum"])
                todo.append(e["to_vnum"])
    _sweep.update(on=True, adj=adj, left=seen, vnum=start)
    client.write_local(f"[floorsweep: {len(seen)} rooms, looking for "
                       f"'{SWEEP_ITEM}']", "#aa88cc")
    _sweep["left"].discard(start)
    _sweep_next(client)


def _sweep_next(client):
    """Walk one step toward the nearest unvisited room (BFS)."""
    if not _sweep["on"]:
        return
    cur = _sweep["vnum"]
    prev, todo, goal = {cur: None}, [cur], None
    while todo and goal is None:
        nxt = []
        for u in todo:
            for e in _sweep["adj"].get(u, []):
                v = e["to_vnum"]
                if v in prev:
                    continue
                prev[v] = (u, e)
                if v in _sweep["left"]:
                    goal = v
                    break
                nxt.append(v)
            if goal is not None:
                break
        todo = nxt
    if goal is None:
        n = len(_sweep["left"])
        _sweep_stop(client, "floor done, item not found" +
                    (f" ({n} rooms unreachable)" if n else ""), "#ffaa55")
        return
    while prev[goal][0] != cur:           # back up to the first step
        goal = prev[goal][0]
    for c in client._edge_cmds(prev[goal][1]):
        client.send_line(c)
    _sweep["sent"] = time.time()


# ------------------------------------------------------- wilds grab
#
# Walk every walkable cell of the Shaman Wilds once and `get all` in each.
# Rides the client's Wilds walker: each move waits only for its own room
# line (that is how the position is tracked) - no added pause, no look.
# Needs a known position: type shmap first if Wilds says it is unknown.
#
#   wildsgrab        start from where you stand
#   wildsgrab off    stop (Wilds stop / #stop / Esc also halt the walk)

from katmud_lib import wilds as _wilds

_grab = {"on": False, "left": set()}


def _grab_stop(client, msg, color="#aa88cc"):
    _grab.update(on=False, left=set())
    client.write_local(f"[wildsgrab: {msg}]", color)


def _grab_start(client):
    grid, pos = client._wilds_grid(), client._wilds_pos
    if not client._wilds_on or not grid or pos is None:
        client.write_local("[wildsgrab: need to be in the Shaman Wilds with "
                           "a known position - type shmap]", "#ff5555")
        return
    client._wilds_stop(None)
    left = {(x, y) for y, row in enumerate(grid)
            for x, ch in enumerate(row) if ch not in ("=", "H")}
    _grab.update(on=True, left=left)
    client.write_local(f"[wildsgrab: {len(left)} cells]", "#aa88cc")
    _grab_here(client)


def _grab_here(client):
    """Standing on a cell: get all, then head for the nearest unswept one."""
    if not _grab["on"]:
        return
    pos = client._wilds_pos
    if pos is None:
        _grab_stop(client, "position lost - type shmap, then wildsgrab",
                   "#ff5555")
        return
    if pos in _grab["left"]:
        _grab["left"].discard(pos)
        client.send_line("get all")
    hit = _wilds.nearest(client._wilds_grid(), pos,
                         lambda c: c in _grab["left"])
    if hit is None:
        n = len(_grab["left"])
        _grab_stop(client, "done" + (f" ({n} cells unreachable)" if n else ""),
                   "#55ff55")
        return
    client._wilds_route = hit[1]
    client._wilds_done = lambda: _grab_here(client)
    client._wilds_next()


def on_gmcp(client, pkg, data):
    if not _sweep["on"] or not isinstance(data, dict):
        return
    if pkg == "Room.Info" and isinstance(data.get("num"), int):
        _sweep["vnum"] = data["num"]
        _sweep["left"].discard(data["num"])
    elif pkg == "Room.Contents":
        for it in data.get("items") or []:
            if it.get("type") == "item" and \
                    SWEEP_ITEM in str(it.get("name", "")).lower():
                _sweep_stop(client, f"FOUND '{it.get('name')}' in room "
                            f"{_sweep['vnum']} - you are standing in it",
                            "#55ff55")
                return
        client.root.after(SWEEP_STEP_MS, lambda: _sweep_next(client))


def _sweep_tick(client):
    if _sweep["on"] and time.time() - _sweep["sent"] > SWEEP_STALL_S:
        _sweep_next(client)


def on_tick(client):
    _sweep_tick(client)
    _sf2_tick(client)
    name = str(client.vars.get("bot", "") or "").strip().lower()
    if name in ("", "0", "off"):
        if _bot["name"]:
            _bot.update(name="", state="idle", lines=[])
        return
    bot = BOTS.get(name)
    if bot is None:
        _bot_stop(client, f"no such bot '{name}'", "#ff5555")
        return
    now = time.time()

    if _bot["name"] != name:                 # fresh start
        _bot.update(name=name, i=0, kills=0, lines=[],
                    state="scan", until=now + SCAN_TIME)
        _bot["players"] = set()
        _refresh_who(client, now)
        client.write_local(
            f"[bot: '{name}' started - {len(bot['path'])} moves, "
            f"killing: {', '.join(bot.get('kill', [])) or 'nothing'}]",
            "#aa88cc")
        return                               # scan the room we are in

    pct = _hp_pct(client)
    stop_pct = bot.get("stop_pct", 0)
    if stop_pct and pct is not None and pct < stop_pct:
        if bot.get("stop_cmd"):
            client.process_input(bot["stop_cmd"])
        _bot_stop(client, f"hp {pct:.0f}% < {stop_pct}% - stopping",
                  "#ff5555")
        return

    if now - _bot["who_t"] > WHO_REFRESH:
        _refresh_who(client, now)

    if client.in_combat:
        _bot["state"] = "fight"
        return

    state = _bot["state"]
    if state == "fight":                     # combat just ended
        bot_after = bot.get("after_kill", "")
        if bot_after:
            client.process_input(bot_after)
        if bot.get("resume_on") and not _bot["regen_done"]:
            _bot["state"] = "regen"          # hold for the refresh text
            _bot["until"] = now + bot.get("resume_timeout", 90)
            return
        _bot["lines"] = []
        _bot["state"] = "scan"
        _bot["until"] = now + SCAN_TIME
        client.send_line("look")             # re-scan for more mobs
        return
    if state == "regen":
        if _bot["regen_done"] or now >= _bot["until"]:
            if not _bot["regen_done"]:
                client.write_local("[bot: refresh text never came - "
                                   "resuming anyway]", "#888899")
            _bot["regen_done"] = False
            _bot["lines"] = []
            _bot["state"] = "scan"
            _bot["until"] = now + SCAN_TIME
            client.send_line("look")
        return
    if now < _bot["until"]:
        return
    if state == "scan":
        _bot_evaluate_room(client, bot, now)
    elif state == "kill_wait":               # combat never started
        client.write_local("[bot: no such mob here - moving on]",
                           "#888899")
        _bot_send_move(client, bot, now)


def on_connect(client):
    _portal_closed(client)
    client.vars["bot"] = "off"
