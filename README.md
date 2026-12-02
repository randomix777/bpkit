# bpkit

Read and edit [Factorio](https://factorio.com) blueprint strings outside the
game: inspect what a blueprint contains, remove quality levels, convert
between string and JSON.

A blueprint string is one version character followed by base64 of a zlib
stream holding JSON, so this is small on purpose. The value is in the
`strip-quality` scopes: a blueprint uses the word `quality` in six unrelated
places, and turning a book of legendary builds into something a fresh save
can place must not damage the rest.

```sh
# What is in here, and where does quality appear?
python bpkit.py info fulgora-mall.txt

# Removes only each entity's own quality - the default, and the one that
# matters for "I just landed and only have lightning rods".
python bpkit.py strip-quality fulgora-mall.txt -o normal.txt

# Now it can be bought with normal-quality materials.
python bpkit.py strip-quality fulgora-mall.txt --scope all -o flat.txt

# String <-> JSON, for anything this tool does not cover.
python bpkit.py decode blueprint.txt -o blueprint.json
python bpkit.py encode blueprint.json -o blueprint.txt
```

## Replacing an entity

`replace` swaps an entity for smaller ones that tile the same tiles, keeping
every other position, number and wire untouched - so the result pastes
straight over the original layout:

```sh
# The case this was written for: one legendary lightning collector becomes
# four normal rods covering its exact 2x2 footprint, with quality dropped.
python bpkit.py replace fulgora.txt \
    --from lightning-collector --to lightning-rod --strip-quality entity \
    -o fulgora-normal.txt
```

It refuses a pair that cannot tile exactly (a 2x2 collector cannot hold 3x3
solar panels) rather than approximating, and only the first replacement keeps
the source's entity number, so wires that named it still resolve.

Entity sizes come from a `data.json` if you pass `--data`, otherwise from a
small built-in table. Anything it does not know is an error, not a guess:

```sh
python bpkit.py replace bp.txt --from substation --to accumulator \
    --data ../factorio-blueprint-editor/packages/exporter/data/output/data.json
```

## Verifying a string with the real game

`verify` hands the string to Factorio itself and reports what the game says.
It is the only authority: a document can match every schema here and still be
refused, which is how a fluid name in a requester chest's filters slipped past
every local check and made a whole book fail to import.

```sh
python bpkit.py verify base.txt --per-stage
```

```text
ok      document
ok      slot 0: 1. Stage1 Landing
ok      slot 1: 2. Stage2 Power
CHANGED slot 2: 3. Stage3 Fluid  (imported but something was dropped or moved)
ok      slot 3: 4. Stage4 Longtail
ok      slot 4: 5. Oil Upstream

1 target(s) did not import cleanly
```

The three verdicts are the game's own `import_stack` return values:

| code | meaning |
| ---- | ------- |
| `0`  | imported cleanly |
| `-1` | imported, but something was dropped or moved |
| `1`  | refused outright |

What `-1` usually means in practice:

- a fluid name in a requester or buffer chest's filters - filters take items
  only, fluids must arrive by pipe
- an entity the current mod set does not have
- a filter or setting the game had to drop

`--per-stage` opens a book and checks each entry on its own, so a failure names
the stage instead of the whole book. The book is still checked first: a book can
import while a stage inside it cannot.

This runs the game headless against a throwaway user directory and mod, so your
own profile, mods and blueprint library are never read or written. Point it at a
binary with `--factorio` or `$FACTORIO_BIN`; otherwise it looks in the usual
Steam locations.

## Checking the snap grid

A blueprint that repeats on a lattice but declares no `snap-to-grid` drifts a
little on every paste: the game falls back to the bounding box, which is
normally larger than the lattice because corner entities overhang it. Two
tiles of drift per copy is enough to land a lightning rod on its neighbour.

`snap` measures the lattice from the entity positions and compares it with
what the blueprint declares:

```sh
python bpkit.py snap base.txt --data data.json           # fix it
python bpkit.py snap base.txt --check                    # report only, exit 1
```

```text
bounds: 40 x 42 tiles  (x -20..19, y -21..20)
  substation: x every 18 (span 36, 3 stops), y every 18 (span 36, 3 stops)
  roboport: x every 36 (span 36, 2 stops), y every 36 (span 36, 2 stops)

declared snap-to-grid: none
  x: no snap grid declared, but the contents repeat every 36 tiles while the
     bounds are 40 - copies would drift 4 each
  y: no snap grid declared, but the contents repeat every 36 tiles while the
     bounds are 42 - copies would drift 6 each
```

The fix writes `snap-to-grid` 36x36 with absolute snapping, so copies step
exactly one block. A bounds/period mismatch on its own is not reported as a
fault: a blueprint is normally wider than the lattice it repeats on.

## Linting a blueprint for copy faults

Some faults are invisible in one copy and appear the moment it is pasted
twice. `lint` checks for those, and exits 1 so it can gate CI:

```sh
python bpkit.py lint base.txt --data data.json --min-spacing 12 --reach 15
```

```text
ok    snap-to-grid 36x36 matches the lattice
ok    substation: closest pair after tiling is 18.0 tiles
ok    roboport: closest pair after tiling is 36.0 tiles
ok    lightning-rod: closest pair after tiling is 17.0 tiles
ok    coverage: every protected tile within 12.73 of 15
      bounds 40 x 42 tiles
```

The seam check is the one that matters most. Two rods 34 tiles apart inside
one copy look fine, but a 36-tile grid makes the right one and the next copy's
left one 2 tiles apart:

```text
FAIL  lightning-rod: closest pair after tiling is 2.0 tiles, under the 12 asked for
```

## What the snapping fields mean

`python bpkit.py grid` prints this:

- **`snap-to-grid`** - the tile size a copy steps by. `36x36` means the next
  copy starts 36 tiles right and down.
- **`position-relative-to-grid`** - the *anchor*, not a size: which world tile
  the grid's origin sits on. Written only under absolute snapping; relative
  snapping omits it and hangs the grid off wherever you click.
- **`absolute-snapping`** - `true` ties the grid to the world, so a copy lands
  on the same lattice wherever the base is. `false` hangs it off the copy you
  dragged out, so two copies can end up on different lattices.

A blueprint showing `X 1, Y 2` is an anchor. Any anchor is equivalent as long
as the size matches the spacing the contents repeat on - which is exactly what
`snap --check` measures.

Fields omitted at their defaults, per Factorio 2.0.77 in factorio-blueprint-
editor's `tools/oracle/fixtures/blueprint-snapping.json`: a grid with no
declared size, absolute snapping false, an anchor of `{0, 0}`.

## Quality scopes

`quality` appears on entities, on item filters, on icons, on circuit signals,
on blueprint parameter conditions and on planner filters. `info` counts each
kind, and `strip-quality --scope` takes one or more of them:

| Scope        | What it is |
| ------------ | ---------- |
| `entity`     | The building's own quality. Removed by default. |
| `filters`    | Item filters asking for a quality, on chests, inserters and logistic sections. |
| `icons`      | The quality badge on a blueprint's icon. |
| `signals`    | Quality of a circuit signal, e.g. in a decider condition. |
| `parameters` | A blueprint parameter's `quality-condition`. |
| `planners`   | Upgrade and deconstruction planner filters. |
| `other`      | A kind this tool does not classify. Counted, never guessed at. |
| `all`        | Every scope above, `other` included. |

Removing `entity` alone keeps every filter and signal asking for the quality
it named, which is what you want when the blueprints are fine but the
buildings in them are not yet craftable.

## Notes

- The base64 alphabet is the standard one, not the digits-first variant that
  some Factorio tooling documents. Verified against 16 real blueprints.
- Input is tolerant: wrapped lines, the URL-safe alphabet and stray characters
  from a chat client all decode, and 16/16 test blueprints round-trip
  byte-identically.
- Grid alignment is not a rule this tool invented: an entity whose footprint is
  an odd number of tiles sits on a half tile (`x.5`), an even one on a whole
  tile (`x.0`), per axis. Measured over 350k entities in the test corpus.
  `replace` derives it from the size rather than being told.
- `verify` needs a Factorio installation and runs it headless. Nothing else
  does; every other command is pure Python with no dependencies and no network.
- Check a string with `verify` before shipping it. Local checks prove a
  document is shaped like a blueprint, not that the game will load it.
- Requires Python 3.10 or later. No dependencies.
