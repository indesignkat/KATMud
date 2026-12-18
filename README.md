# KatMUD v7

A desktop MUD client for 3Scapes, written in Python and Tkinter. KatMUD
reads the MUD's GMCP feed and the guild prompts, so it knows your
guild's pools and status the way you do. It draws them as bars and
status lines and takes over the chores each guild makes you repeat. It
also builds its own map as you play, and uses that map to walk, chart
areas, and run hunting bots.

Note that this client has been extensively tested in Angels (divine
only), Bladesingers, Elementals, Gentech, Necromancers, Shaman, and
Vikings. Other guilds have functionality, but not as deep. Further 
optimization for them will come as soon as I can tear myself away 
from my preferred character(s) long enough to playtest them.

## Features

### The client

- **Vitals bars** for HP, SP, guild pools and your current enemy,
  plus an info pane with guild status, tracked items and encumbrance.
- **Character picker.** Launch any character, or make a desktop
  shortcut straight to one. Passwords are kept in Windows Credential
  Manager or the macOS Keychain, never in the client.
- **Layered settings**: Set for all, the whole MUD, one guild, one
  character, or one character in one guild. `Gswap` switches guilds
  live, with no relaunch.
- **Aliases and triggers.** Aliases take arguments (`%1`-`%9`, `%*`).
  Triggers are regular expressions and can play a sound, fire only in a
  party or only solo, and have a cooldown. A trigger that starts looping
  is shut off automatically.
- **Chat pane** for channels and tells, tell sounds, gags, chat-only
  gags, `#ignore` for a player you'd rather not hear, and `Highlight`
  to colour any word.
- **Speedwalks** (`;15el8esr(open gate)q`), numpad movement (without 
  having to turn NumLock off), rebindable keys, and timed steps with 
  `#wait`.
- **Smart dictionary.** Tab completes the word you are typing from the
  commands you actually use, and when the MUD refuses a command it
  suggests the closest one you meant.
- **Scrollback that keeps up.** While you're scrolled back, a live strip
  at the bottom keeps showing new text. `Ctrl+F` searches the output,
  `Ctrl+F` again searches back further.
- **Safety.** A deadman timer stops all automation after a set idle
  time, `Esc` is a panic stop, and `#stop` kills everything at once.
  Your idle time, deadman time remaining, uptime and next reboot timers
  are all shown along the top of the screen.
- **Reminders**, one-shot or repeating, shared across characters.
- **Phone alerts.** Give the client an ntfy topic, and it pushes an
  alert to the ntfy app on your phone when a hunt spots the mob you
  told it to watch for.
- **Logging.** `#log` records everything to a file, and `#kills`
  covers kills (see below). `#raw` shows you all the GMCP data coming
  in from the MUD.
- **Live code reload.** Python script hooks let you add your own 
  automation, and `#hotswap` loads code changes into a running
  client.

### Mapping

- Builds a SQLite map from the room numbers 3Scapes sends, so an 
  errant move immediately auto-corrects from GMCP data. Client ships
  with the map charted so far.
- `Toggle charting` then move normally to add to the map database.
  You can sprint/speedwalk without worry about mis-charted rooms.
  `Explore` charts the rest of an area on its own, and you can 
  `Toggle flat` to have it stick to cardinal directions only.
  `Chart <entry>` charts a whole area from its entrance and walks back.
- Special exits (doors, passwords, delays) are charted once with
  `Mapfix`, then the plain direction key does the right thing.
- `Go` walks anywhere on the map. Give it a room vnum (`Go 18690`),
  or a landmark: any room you've saved with `#landmark add <name>`
  (`Go bank`). `toguild` walks to your guild hall. `Toggle areadetail`
  to always see the available exits and their room vnums in a side
  panel.
- The minimap shows the rooms around you. Click a room on it to walk
  there.
- Toggles save across connections, per character. Set once and forget
  or toggle back later at your discretion.

### Automation

- **`Bot` and `Hunt`** roam an area and fight: `Bot` fights whatever
  attacks you, `Hunt` attacks everything it finds. Both skip rooms with
  other players. `Hunt <target>` kills only one kind of mob. (`Hunt 
  zombie` to avoid the sentries in Aegis, for example.)
- **`Fence <dir>`** hunts everywhere in the current area except the
  given direction, for those areas that have a much bigger or 
  non-combat mob at the entrance, or down...
- **`Run`** follows a fixed route from a file, kills, loots and loops.
- **`Find <text>`** walks an area until it finds a mob or item lying 
  in the room that matches the given text.
- **Zone runners** for places a normal map can't handle: `Chaossea`
  to find a cube and charm, `Chaossea fight` to farm all the way to 
  the bottom, `Cube` to navigate the masked-exit cubes in hell, and 
  `Battle` for the Warfields battles.
- **After a fight**: `Corpse` runs your loot routine, with solo and
  party versions, and it fires on your merc's kills too. Save routines
  as presets and switch between them on the fly: `Corpse preset save
  <name>`, then `Corpse preset <name>`. The bots wait until you're
  rested before moving on (`Toggle rest`).
- **During a fight**: `Combat` runs a start-of-fight routine, plus
  conditional steps such as "if the fight passes 5 rounds and the
  enemy is still above 50%, do this".
- **`Panic`** sends a command, or a `/` chain of them, every second a
  vital is past a threshold: `Panic hp 99% rejuvenate`, `Panic gp1 >80%
  meditate always`. Combat-only unless you add `always`.

### Records and tracking

- **Kill log**: every kill goes to `logs/kills.tsv` with XP, rounds,
  and the token and soul it paid. `#kills` gives statistics per
  character or for all of them, and a Kill Tracker window lists your
  best XP per mob by area. Open a mob to see the rooms you've killed
  it in, then double-click one to walk back there.
- **Crafting**: a live Crafting panel with build timers, items ready to
  collect, tokens, souls and skills, plus alerts for each.

### VAF powers

These two need a character who owns the matching VAF power, which is
bought with real money:

- **Mob database** (needs `vscan1`): filled automatically from your 
  `vscan1` reports. `Scan` shows any of your characters what's known
  about the mobs in your room or area.
- **Damage meter** (needs `numbers`): `#dmg` shows damage per round
  and per hit.

### Guild support

Every guild gets its own bars and status line. These guilds have more:

- **Angels**: Essence, Possession Health and Consecration bars.
  Auto-consecrate when Essence drops below the level you set
  (`Consecrate <pct>`) and then ceases when Essence is >=95%.
- **Bards**: Karma and Voice bars.
- **Bladesingers**: Nekra and Sokra bars. Auto-blur, so charges are
  never wasted at reset (`Toggle blur`).
- **Changelings**: Protoplasm and Stamina bars, with form, flux,
  bioplasts and intrinsics on the status line. The `Agent` keeps you in
  your levelling form, morphs to a tank form when stamina runs low, and
  flees when it has to (needs more testing).
- **Cyborgs**: Power and Heat bars, SI level and progress.
- **Druids**: Will bar, and a status line led by Pain (which drives
  your Will cost), with what you're casting, Focus, cast queue, Raud,
  Essence, and every maintained spell with rounds left.
- **Elementals**: Energy and Consistency bars. Warns when negation
  isn't covering a damage type, shows active defences and ability
  counters, and an Elemental Status window shows your next size and
  emit plateau.
- **Fremen**: Water and Cycling Water bars, limberness, and GXP from
  the last round.
- **Gentech**: PU and SPU bars, plus CPC, reset, Edna, Efield,
  Tactical, Stabilize and Rested timers and your efficiency ratings.
- **Juggernauts**: Stim and Heat bars, suit level, clan powers,
  missiles, jump jets and low light.
- **Knights**: Stamina, Strain and Mount bars. The status line shows
  your stance, Second Wind, Morale and fight length, and warns in
  capitals when you've forgotten to `prepare`.
- **Mages**: Umbra and Concentration bars, bridges, imbues and school
  spells left with their reset percentages, the guild reset and your
  active protections.
- **Monks**: Chi and Peace bars, Ancient Energy count and recharge,
  chi focus and combat method.
- **Necromancers**: NP bar and the Status/Creation bar. `Track` any
  power or reagent and get a warning when it runs low. `Reagents`
  restocks everything in one go. `Toggle necroguard` keeps con,
  protection and veil up. The bots never attack your own follower.
- **Shamans**: Vis and Vis Major bars, Fervor and claw chain, ley line
  and realm discord, and `Track` for skills. In the Wilds the client
  keeps your position, and `Wilds gather` walks to the nearest cell
  off cooldown and gathers. `Go hall` takes you back to the exit.
- **Vikings**: the deepest support. A Viking Status window with twelve
  tabs (Stats, Skills, Trade, Production, Farm, People, Goods, Map,
  Bonds, Raids, Sea, Colony), and info-pane lines for voyages, raids
  and the war campaign. `Missionlist` picks the missions that pay the
  most net daler within your stock and daily quota, and `VNlist` does
  the same for newbie errands. `VN` runs an errand start to finish,
  `Herds` buys every tagged livestock lineage, `Vskills` refreshes
  training costs, and `Go` works in the biome to navigate to 
  settlements or back to Midgard.
- **Warders**: STS and Favor/Boil bars, Void, blocking and wards.

**Jedi, Priests, Sii and Witches** have guild files so `Hunt` attacks
correctly, but their guild pools aren't wired up yet.

## Install

Python 3.10+ from python.org (Tkinter included). One optional but
strongly recommended dependency:

    pip install keyring

Without it, passwords cannot be stored and the client prompts on
every connect.

## Run

    katmud.pyw                 -> character picker
    katmud.pyw 3s-din          -> that profile directly
                                  (make per-character shortcuts)

The picker spawns each client as a detached process and exits. A
crash in one character can never take down another. Startup failures
land in logs/crash.log (pythonw has no console).

## Running on macOS (untested)

The client is plain Python + Tkinter, so it should run on a Mac, but
it has only ever been played on Windows. The Mac-specific pieces -
tell sounds (via the built-in `afplay`), right-click / Ctrl-click
menus, Cmd +/- font size, and the Menlo monospace font - were written
without a Mac to test on.

1. Install Python 3.10+ from python.org. Use that installer, not
   Homebrew's Python: it bundles a working Tk.
2. In Terminal:

        pip3 install keyring
        cd /path/to/KATMud
        python3 katmud.pyw

   Passwords go in the macOS Keychain. The first time the client
   saves or reads one, macOS may ask whether Python can use the
   Keychain - "Always Allow" stops it asking again.

Expect cosmetic rough edges: macOS ignores background colours on
standard Tk buttons, so some coloured buttons may show grey. If you
run it on a Mac, reports of what looks or works wrong are very
welcome - screenshots plus the contents of logs/crash.log help most.

## Configuration

Settings live in JSON layers, loaded in this order. A later layer
wins, and an entry with the same name REPLACES the earlier one (it
does not merge):

    global.json                                everyone
    muds/3s/mud.json                           the whole mud
    muds/3s/guilds/<guild>.json                one guild
    characters/<character>.json                one character name
    characters/<character>-3s-<guild>.json     one character in one
                                               guild

Put each thing in the narrowest layer that fits. Guild-specific
settings (e.g. a corpse routine) belong in the last one, so they
don't follow the character into a different guild when you gswap.

Tools > Aliases & Triggers and Tools > Keybindings can write to any
layer, and hand-editing the files is fine too - unknown keys and
their order are preserved.

`#help` lists commands in the client; **docs/COMMANDS.md** is the full
reference for every command KatMUD recognizes.
