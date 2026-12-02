#!/usr/bin/env python3
"""bpkit - read and edit Factorio blueprint strings outside the game.

A blueprint string is one version character followed by base64 of a zlib
stream holding JSON:

    "0" + base64(zlib(json, 9))

That is all `decode` and `encode` do. The rest of the tool exists because a
blueprint carries the word "quality" in six unrelated places, and removing
one kind must not damage the others:

    entities[] .......................... the entity's own quality
    ...filters[] ........................ item filters asking for a quality
    icons[] > signal .................... the icon's quality
    ...signal / first_signal / items[].id  circuit signal qualities
    parameters[] > quality-condition .... blueprint parameter conditions
    upgrade_planner / deconstruction .... planner filters

Measured over the committed corpus in factorio-blueprint-editor
(test-blueprints, 16 files): 28,848 `quality` keys across those kinds, with
4,589 next to entities. `strip-quality --scope entity` is the one that turns
a book of legendary builds into something a fresh save can place.

`replace` answers the other half of that: swapping an entity for cheaper ones
without moving anything else, which needs the same two measurements - the axis
parity a footprint implies, and how many smaller entities tile it.

`snap` is the third: a blueprint whose contents repeat on a lattice but which
declares no `snap-to-grid` gets tiled on its bounding box, and since corner
entities overhang that box by a couple of tiles, every pasted copy lands a
little short. Two tiles per copy is enough to put a lightning rod on its
neighbour, and nothing in the string says so.

`verify` is the fourth and the one to reach for first: it hands the string to
the real game and reports its verdict. Everything above checks that a document
is shaped like a blueprint; only the game knows whether it will load. A fluid
name in a requester chest's filters passes every local check and makes the whole
book fail to import, which is exactly why this exists.
"""

from __future__ import annotations

import argparse
import base64
import collections
import functools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from typing import Any, Iterator

#: The version character every current blueprint string starts with. Preserved
#: from the decoded string when re-encoding; only used as a default otherwise.
DEFAULT_VERSION = "0"

#: zlib level. 9 is what Factorio itself and the editor at
#: fbe.factorygamefan.com produce, and it keeps strings shortest.
COMPRESS_LEVEL = 9

SCOPES = ("entity", "filters", "icons", "signals", "parameters", "planners")


def decode(string: str) -> dict[str, Any]:
    """Decode a blueprint string to its JSON document.

    Tolerant on purpose, the way the editor's own decoder is: whitespace from
    a wrapped chat message and the URL-safe alphabet (`-`, `_`) both appear in
    the wild and neither is worth a hard failure.
    """
    cleaned = "".join(string.split())
    if not cleaned:
        raise ValueError("empty blueprint string")

    # The version character is not base64 and is not part of the stream.
    version, payload = cleaned[0], cleaned[1:]
    if version not in "0123456789":
        raise ValueError(
            f"unexpected version character {version!r}; "
            "a blueprint string starts with a digit"
        )

    payload = payload.replace("-", "+").replace("_", "/")
    payload = "".join(c for c in payload if c in _BASE64_ALPHABET)
    payload += "=" * (-len(payload) % 4)

    try:
        raw = zlib.decompress(base64.b64decode(payload))
    except (zlib.error, ValueError) as error:
        raise ValueError(f"not a blueprint string: {error}") from error

    return json.loads(raw)


def encode(document: dict[str, Any], version: str = DEFAULT_VERSION) -> str:
    """Encode a JSON document back to a blueprint string."""
    raw = json.dumps(document, separators=(",", ":")).encode()
    return version + base64.b64encode(zlib.compress(raw, COMPRESS_LEVEL)).decode()


_BASE64_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
)


def walk(node: Any, path: tuple[str | int, ...] = ()) -> Iterator[tuple[tuple, Any]]:
    """Yield `(path, value)` for every node, depth first.

    `path` names the route from the document root, with list indexes as ints,
    so a caller can tell an entity's own `quality` from one inside a filter.
    """
    yield path, node
    if isinstance(node, dict):
        for key, child in node.items():
            yield from walk(child, path + (key,))
    elif isinstance(node, list):
        for index, child in enumerate(node):
            yield from walk(child, path + (index,))


def quality_scope(path: tuple[str | int, ...]) -> str:
    """Which kind of `quality` sits at this path.

    Anything unclassified is reported as "other" rather than guessed at, so
    `info` can show a kind this tool does not yet know about instead of
    silently stripping or silently keeping it.

    `path` ends at the object that *holds* the quality, so its last segment is
    that object's key - `signal`, `first_signal`, or an int for a list entry.
    The order of the checks is the point: an icon's signal is a signal too,
    and the entity-vs-filter-vs-icon split has to win before that.
    """
    if not path:
        return "other"
    key = path[-1]
    parent = path[-2] if len(path) >= 2 else None

    if parent == "entities":
        return "entity"
    if "icons" in path or key == "icon":
        return "icons"
    if parent in ("filters", "entity_filters") or key == "filter":
        return "filters"
    if key in ("signal", "first_signal", "second_signal", "id") or parent == "outputs":
        return "signals"
    if key == "quality-condition" or "parameters" in path:
        return "parameters"
    if parent == "mappers" or "upgrade_planner" in path:
        return "planners"
    return "other"


def quality_sites(document: dict[str, Any]) -> collections.Counter[str]:
    """Count the `quality` keys of a document by scope."""
    counts: collections.Counter[str] = collections.Counter()
    for path, node in walk(document):
        if isinstance(node, dict) and "quality" in node:
            counts[quality_scope(path)] += 1
    return counts


def strip_quality(document: dict[str, Any], scopes: set[str]) -> int:
    """Delete `quality` from every site in `scopes`. Returns how many went."""
    removed = 0
    for path, node in walk(document):
        if not isinstance(node, dict) or "quality" not in node:
            continue
        if quality_scope(path) in scopes:
            del node["quality"]
            removed += 1
    return removed


def entities(document: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield `(blueprint label, entity)` for every entity in the document.

    A blueprint book nests, and so does a book's book, so this walks by path
    rather than assuming one level of `blueprints`.
    """
    for path, node in walk(document):
        if not isinstance(node, dict) or "entities" not in node:
            continue
        label = node.get("label") or "Blueprint"
        for entity in node["entities"]:
            yield label, entity


def bounds(document: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """The blueprint's extent as `(min_x, min_y, max_x, max_y)`, tiles."""
    xs: list[float] = []
    ys: list[float] = []
    for _, entity in entities(document):
        position = entity.get("position")
        if not position:
            continue
        xs.append(position["x"])
        ys.append(position["y"])
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def blueprints(document: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield every blueprint object holding `entities`, books included."""
    for _, node in walk(document):
        if isinstance(node, dict) and "entities" in node:
            yield node


#: Tile footprints for the entities this tool is asked about most. A blueprint
#: string does not record an entity's size - only its prototype does - so
#: `replace` needs either a data.json (`--data`) or one of these. Only the
#: prototypes below are guesses; anything else needs `--data`.
FALLBACK_FOOTPRINTS: dict[str, tuple[int, int]] = {
    "accumulator": (2, 2),
    "big-electric-pole": (2, 2),
    "cargo-bay": (4, 4),
    "lightning-collector": (2, 2),
    "lightning-rod": (1, 1),
    "medium-electric-pole": (1, 1),
    "roboport": (4, 4),
    "small-electric-pole": (1, 1),
    "substation": (2, 2),
    "solar-panel": (3, 3),
}


class Footprints:
    """Tile footprint lookup: `--data`'s collision boxes, else a fallback."""

    def __init__(self, data: dict[str, Any] | None) -> None:
        self._entities = (data or {}).get("entities", {})

    def get(self, name: str) -> tuple[int, int]:
        prototype = self._entities.get(name)
        if prototype is not None:
            box = prototype.get("collision_box")
            if box:
                # Collision boxes are inset by 0.15 on each side, so the tile
                # footprint is the box plus 0.3, rounded.
                width = box[1][0] - box[0][0] + 0.3
                height = box[1][1] - box[0][1] + 0.3
                return round(width), round(height)

        fallback = FALLBACK_FOOTPRINTS.get(name)
        if fallback is not None:
            return fallback

        raise ValueError(
            f"don't know the size of {name!r}; pass --data pointing at a "
            "factorio data.json (packages/exporter/data/output/data.json in "
            "factorio-blueprint-editor), or add it to FALLBACK_FOOTPRINTS"
        )


def tile_box(position: dict[str, float], size: tuple[int, int], direction: int = 0) -> tuple[int, int, int, int]:
    """The tiles an entity covers, as `(min_x, min_y, max_x, max_y)` inclusive.

    A `W`-tile entity centred at `x` covers the `W` tiles starting at
    `floor(x - W/2)`, which is why an odd footprint lands on a half tile and
    an even one on a whole tile: that is the same statement.
    """
    width, height = size
    # Directions 4 (east) and 12 (west) turn the footprint a quarter turn.
    if direction in (4, 12):
        width, height = height, width
    min_x = math.floor(position["x"] - width / 2)
    min_y = math.floor(position["y"] - height / 2)
    return min_x, min_y, min_x + width - 1, min_y + height - 1


def centres(minimum: int, maximum: int, size: int) -> list[float]:
    """Centres of the `size`-wide cells tiling `minimum..maximum` inclusive.

    `minimum + size/2` is an integer for an even `size` and a half tile for
    an odd one, so whatever this returns already obeys the grid's parity rule.
    """
    span = maximum - minimum + 1
    if span % size:
        raise ValueError(
            f"a {span}-tile span cannot be tiled by {size}-tile entities"
        )
    return [minimum + offset + size / 2 for offset in range(0, span, size)]


def replace_entities(
    document: dict[str, Any],
    source_name: str,
    target_name: str,
    footprints: Footprints,
    only: set[tuple[float, float]] | None = None,
) -> tuple[int, int, list[str], set[int]]:
    """Replace every `source_name` entity with `target_name` entities that tile
    the same tiles. Returns `(replaced, added, notes, kept_numbers)`.

    The source entity's number is kept for the first replacement, so every
    wire that pointed at it still resolves. The rest get fresh numbers. A
    target that cannot tile the source's box exactly is refused rather than
    approximated: a blueprint that has quietly moved its own walls is worse
    than one that failed to load.
    """
    replaced = 0
    added = 0
    notes: list[str] = []
    kept_numbers: set[int] = set()

    for blueprint in blueprints(document):
        entities = blueprint["entities"]
        targets = [
            entity
            for entity in entities
            if entity.get("name") == source_name
            and (only is None or (entity["position"]["x"], entity["position"]["y"]) in only)
        ]
        if not targets:
            continue

        source_size = footprints.get(source_name)
        target_size = footprints.get(target_name)

        next_number = max((entity["entity_number"] for entity in entities), default=0) + 1
        for source in targets:
            box = tile_box(source["position"], source_size, source.get("direction", 0))
            min_x, min_y, max_x, max_y = box
            xs = centres(min_x, max_x, target_size[0])
            ys = centres(min_y, max_y, target_size[1])

            for index, (x, y) in enumerate((x, y) for x in xs for y in ys):
                entity = {
                    "entity_number": source["entity_number"] if index == 0 else next_number,
                    "name": target_name,
                    "position": {"x": x, "y": y},
                    "direction": source.get("direction", 0),
                }
                if index != 0:
                    next_number += 1
                    added += 1
                    entities.append(entity)
                else:
                    # Replace in place, keeping the list order so a diff of the
                    # JSON stays readable.
                    entities[entities.index(source)] = entity
                    kept_numbers.add(entity["entity_number"])
            replaced += 1
            notes.append(
                f"  {source_name} at ({source['position']['x']:g},{source['position']['y']:g})"
                f" -> {len(xs) * len(ys)}x {target_name}"
                f" over x {min_x}..{max_x}, y {min_y}..{max_y}"
            )

    return replaced, added, notes, kept_numbers


def wires_touching(document: dict[str, Any], numbers: set[int]) -> int:
    """How many wire endpoints name one of `numbers`."""
    count = 0
    for blueprint in blueprints(document):
        for wire in blueprint.get("wires", []):
            if wire[0] in numbers:
                count += 1
            if wire[2] in numbers:
                count += 1
    return count


def lattice(values: list[float]) -> tuple[float, float, int] | None:
    """The regular spacing a set of positions sits on, as
    `(spacing, span, count)`, or None when it is not one lattice.

    Positions are compared in half tiles, so a mix of whole and half tile
    coordinates stays exact. The span is `last - first`, which is the period
    at which copies of this pattern continue it without a seam: substations
    at -18, 0 and 18 give a span of 36, and the next block's first substation
    lands at 36, one 18-tile spacing past the last.

    `span % spacing` is not a check to skip: a set like 18, 36 and 1 does not
    sit on one lattice, and pretending it does is how a snap grid ends up
    one tile wide.
    """
    scaled = sorted({round(value * 2) for value in values})
    if len(scaled) < 2:
        return None
    steps = [b - a for a, b in zip(scaled, scaled[1:])]
    step = functools.reduce(math.gcd, steps)
    if step == 0:
        return None
    spacing = step / 2
    span = (scaled[-1] - scaled[0]) / 2
    if span % spacing:
        return None
    return spacing, span, len(scaled)


def lattice_candidates(
    document: dict[str, Any], minimum_spacing: float = 4.0
) -> dict[str, dict[str, tuple[float, float, int]]]:
    """Per entity name, the lattice its instances sit on, per axis.

    Only names with at least two instances at distinct coordinates on an axis
    contribute; a single entity says nothing about a repeating pattern.

    `minimum_spacing` filters out incidental alignment. A handful of
    lightning rods scattered round a base happen to share some axis 1 or 2
    tiles apart, and feeding that into the vote lets a decorative row win the
    "coarsest lattice" election over the substation grid that actually repeats.
    A repeating structure (substations, roboports, solar rows) is spaced by
    its own footprint, never by a single tile.
    """
    positions: dict[str, dict[str, list[float]]] = collections.defaultdict(
        lambda: {"x": [], "y": []}
    )
    for _, entity in entities(document):
        position = entity.get("position")
        if not position:
            continue
        positions[entity["name"]]["x"].append(position["x"])
        positions[entity["name"]]["y"].append(position["y"])

    found: dict[str, dict[str, tuple[float, float, int]]] = {}
    for name, axes in positions.items():
        per_axis = {}
        for axis in ("x", "y"):
            result = lattice(axes[axis])
            if result is not None and result[0] >= minimum_spacing:
                per_axis[axis] = result
        if per_axis:
            found[name] = per_axis
    return found


def entity_bounds(document: dict[str, Any], footprints: "Footprints") -> dict[str, tuple[int, int]] | None:
    """The tile bounding box of every entity in the document, per axis."""
    corners: dict[str, list[int]] = {"x": [], "y": []}
    for _, entity in entities(document):
        position = entity.get("position")
        if not position:
            continue
        try:
            size = footprints.get(entity["name"])
        except ValueError:
            # An unknown prototype still has a position; assume 1x1 so a
            # missing size cannot make the bounds lie about being smaller.
            size = (1, 1)
        min_x, min_y, max_x, max_y = tile_box(position, size, entity.get("direction", 0))
        corners["x"] += [min_x, max_x]
        corners["y"] += [min_y, max_y]
    if not corners["x"]:
        return None
    return {"x": (min(corners["x"]), max(corners["x"])), "y": (min(corners["y"]), max(corners["y"]))}


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _write(path: str | None, text: str) -> None:
    if path in (None, "-"):
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        return
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text if text.endswith("\n") else text + "\n")


def _parse_scopes(value: str) -> set[str]:
    if value == "all":
        # "other" is included on purpose: `strip-quality --scope all` is the
        # one that will not leave a stray quality behind anywhere.
        return set(SCOPES) | {"other"}
    scopes = {part.strip() for part in value.split(",") if part.strip()}
    unknown = scopes - set(SCOPES) - {"other"}
    if unknown:
        raise SystemExit(f"unknown scope(s): {', '.join(sorted(unknown))}")
    return scopes


def command_replace(args: argparse.Namespace) -> int:
    data = None
    if args.data:
        with open(args.data, encoding="utf-8") as handle:
            data = json.load(handle)
    footprints = Footprints(data)

    document = decode(_read(args.source))
    if args.source_name == args.target_name:
        raise ValueError("--from and --to name the same entity")

    only = None
    if args.at:
        only = set()
        for pair in args.at.split():
            x, _, y = pair.partition(",")
            only.add((float(x), float(y)))

    replaced, added, notes, kept_numbers = replace_entities(
        document, args.source_name, args.target_name, footprints, only
    )
    if not replaced:
        raise ValueError(f"no {args.source_name} entities to replace")

    # The two changes go together often enough - "I only have normal-quality
    # rods" - that doing it here saves re-encoding the whole document twice.
    dropped = 0
    if args.strip_quality:
        dropped = strip_quality(document, _parse_scopes(args.strip_quality))

    kept = wires_touching(document, kept_numbers)
    _write(args.output, encode(document))

    plural = "" if replaced == 1 else "s"
    print(
        f"replaced {replaced} {args.source_name}{plural} with "
        f"{replaced + added} {args.target_name} entities (+{added} new)",
        file=sys.stderr,
    )
    for note in notes:
        print(note, file=sys.stderr)
    if dropped:
        print(f"  removed {dropped} quality keys ({args.strip_quality})", file=sys.stderr)
    if kept:
        print(f"  {kept} wire endpoint(s) still name a replaced entity", file=sys.stderr)
    return 0


def command_snap(args: argparse.Namespace) -> int:
    data = None
    if args.data:
        with open(args.data, encoding="utf-8") as handle:
            data = json.load(handle)
    footprints = Footprints(data)

    document = decode(_read(args.source))
    found = lattice_candidates(document)
    if not found:
        raise ValueError("nothing in this blueprint repeats, so there is no lattice to snap to")

    bounds = entity_bounds(document, footprints)
    if bounds is None:
        raise ValueError("no positioned entities")

    # The lattice a blueprint is *meant* to repeat on: the coarsest span any
    # prototype sits on. Substations at 18 apart span 36; roboports at 36
    # span 36. A row of rods spaced 17 spans 34 and is not a multiple of 18
    # - and it does not need to be. The rods are contents, not structure:
    # they repeat with the blueprint whatever their own spacing, because the
    # 36-tile copy step carries them along. Requiring every spacing to divide
    # the span made a perfectly tileable blueprint fail its own check, which
    # is the bug this branch replaces.
    #
    # So the vote is over the spans, and the largest is the period. A span
    # that is not a multiple of another is still fine; it just means that
    # prototype does not itself line up with the period, which is legal.
    best: dict[str, float] = {}
    for axis in ("x", "y"):
        options = [axes[axis] for axes in found.values() if axis in axes]
        if not options:
            continue
        best[axis] = max(option[1] for option in options)

    width = bounds["x"][1] - bounds["x"][0] + 1
    height = bounds["y"][1] - bounds["y"][0] + 1

    print(f"bounds: {width} x {height} tiles"
          f"  (x {bounds['x'][0]}..{bounds['x'][1]}, y {bounds['y'][0]}..{bounds['y'][1]})")
    for name, axes in sorted(found.items(), key=lambda kv: -len(kv[1])):
        parts = []
        for axis in ("x", "y"):
            if axis in axes:
                spacing, span, count = axes[axis]
                parts.append(f"{axis} every {spacing:g} (span {span:g}, {count} stops)")
        print(f"  {name}: {', '.join(parts)}")

    declared = document.get("blueprint", {}).get("snap-to-grid")
    target_x = best.get("x", width)
    target_y = best.get("y", height)

    print()
    if declared:
        print(f"declared snap-to-grid: {declared.get('x'):g}x{declared.get('y'):g}")
    else:
        print("declared snap-to-grid: none")

    # A blueprint's bounding box is normally LARGER than the lattice it
    # repeats on - the corner roboports of a substation grid overhang it. So
    # "bounds != period" is not a fault on its own, and reporting it as one
    # was wrong: it fires on a correctly snapped blueprint every time.
    # The fault is (a) no declared grid while the contents repeat, or (b) a
    # declared grid that disagrees with the lattice.
    problems = []
    for axis in ("x", "y"):
        want = best.get(axis)
        if want is None:
            continue
        size = width if axis == "x" else height
        if declared is None:
            problems.append(
                f"  {axis}: no snap grid declared, but the contents repeat every"
                f" {want:g} tiles while the bounds are {size}"
                f" - copies would drift {abs(want - size):g} each"
            )
        elif declared.get(axis) != want:
            problems.append(
                f"  {axis}: declared {declared.get(axis):g} but the contents repeat"
                f" every {want:g}"
            )

    for problem in problems:
        print(problem)

    if not problems:
        print("ok: the declared grid matches the lattice")
        return 0

    if args.check:
        return 1

    # Write the grid the lattice implies. Absolute snapping anchors it to the
    # world, and the offset nudges the anchor back to where the source was, so
    # the blueprint does not shift.
    blueprint = document["blueprint"]
    blueprint["snap-to-grid"] = {"x": target_x, "y": target_y}
    blueprint["absolute-snapping"] = True
    blueprint["position-relative-to-grid"] = {
        "x": target_x / 2,
        "y": target_y / 2,
    }
    _write(args.output, encode(document))
    print(f"\nfixed: snap-to-grid {target_x:g}x{target_y:g}")
    return 0


def command_lint(args: argparse.Namespace) -> int:
    """Check what a pasted copy of this blueprint will do.

    Three failures that a blueprint string cannot show on its own, and that
    only appear once it is placed twice:

    - The declared grid disagrees with the spacing the contents repeat on, so
      copies drift a little each time.
    - A repeated entity lands too close to its own copy in the neighbouring
      block. Symmetric layouts are the usual victim: a ring whose own gaps are
      fine can still leave 3 tiles between its right edge and the next copy's
      left edge.
    - A rod's protection does not reach the structures it is supposed to cover.
    """
    data = None
    if args.data:
        with open(args.data, encoding="utf-8") as handle:
            data = json.load(handle)
    footprints = Footprints(data)

    document = decode(_read(args.source))
    failures = 0

    def fail(message: str) -> None:
        nonlocal failures
        failures += 1
        print(f"FAIL  {message}")

    def ok(message: str) -> None:
        print(f"ok    {message}")

    # --- 1. the grid the contents imply --------------------------------
    found = lattice_candidates(document)
    declared = None
    for blueprint in blueprints(document):
        declared = blueprint.get("snap-to-grid")
        break

    best: dict[str, float] = {}
    for axis in ("x", "y"):
        options = [axes[axis] for axes in found.values() if axis in axes]
        if not options:
            continue
        span = max(option[1] for option in options)
        if any(span % option[0] for option in options):
            continue
        best[axis] = span

    bounds = entity_bounds(document, footprints)
    if declared is None and best:
        fail(
            "no snap-to-grid declared, but the contents repeat every "
            + " and ".join(f"{axis} {value:g}" for axis, value in sorted(best.items()))
            + " - copies will drift"
        )
    elif declared is not None:
        wrong = [
            f"{axis} declared {declared.get(axis):g} but the contents repeat every {value:g}"
            for axis, value in best.items()
            if declared.get(axis) != value
        ]
        if wrong:
            for message in wrong:
                fail(message)
        else:
            ok(f"snap-to-grid {declared.get('x'):g}x{declared.get('y'):g} matches the lattice")

    # --- 2. spacing of repeated entities across the seam ---------------
    period_x = (declared or {}).get("x") or best.get("x")
    period_y = (declared or {}).get("y") or best.get("y")

    by_name: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    for _, entity in entities(document):
        position = entity.get("position")
        if position:
            by_name[entity["name"]].append((position["x"], position["y"]))

    minimum = args.min_spacing
    for name, points in by_name.items():
        if len(points) < 2 or period_x is None or period_y is None:
            continue
        closest = None
        for a in points:
            for b in points:
                for kx in (-1, 0, 1):
                    for ky in (-1, 0, 1):
                        if (a[0], a[1]) == (b[0] + period_x * kx, b[1] + period_y * ky):
                            continue
                        distance = math.hypot(a[0] - (b[0] + period_x * kx),
                                              a[1] - (b[1] + period_y * ky))
                        if closest is None or distance < closest:
                            closest = distance
        if closest is None:
            continue
        if closest < minimum:
            fail(
                f"{name}: closest pair after tiling is {closest:.1f} tiles, "
                f"under the {minimum:g} this run asked for"
            )
        else:
            ok(f"{name}: closest pair after tiling is {closest:.1f} tiles")

    # --- 3. does a rod cover what it is meant to protect ----------------
    if args.reach:
        reach = float(args.reach)
        rods = [point for name in args.reach_from for point in by_name.get(name, [])]
        if not rods:
            fail(f"no {' or '.join(args.reach_from)} found to measure coverage from")
        else:
            protected = set()
            for name, points in by_name.items():
                if name in args.reach_from:
                    continue
                for x, y in points:
                    try:
                        size = footprints.get(name)
                    except ValueError:
                        continue
                    min_x, min_y, max_x, max_y = tile_box({"x": x, "y": y}, size)
                    protected |= {
                        (tx, ty)
                        for tx in range(min_x, max_x + 1)
                        for ty in range(min_y, max_y + 1)
                    }
            worst, uncovered = 0.0, []
            for tile in protected:
                distance = min(
                    math.hypot(tile[0] + 0.5 - (rx + period_x * kx),
                               tile[1] + 0.5 - (ry + period_y * ky))
                    for rx, ry in rods
                    for kx in (-1, 0, 1) for ky in (-1, 0, 1)
                )
                worst = max(worst, distance)
                if distance > reach:
                    uncovered.append(tile)
            if uncovered:
                fail(
                    f"{len(uncovered)} protected tile(s) out of reach of a "
                    f"{args.reach_from[0]}; furthest {worst:.2f} of {reach:g}"
                )
            else:
                ok(f"coverage: every protected tile within {worst:.2f} of {reach:g}")

    if bounds:
        width = bounds["x"][1] - bounds["x"][0] + 1
        height = bounds["y"][1] - bounds["y"][0] + 1
        print(f"      bounds {width} x {height} tiles")

    return 1 if failures else 0


def command_grid(args: argparse.Namespace) -> int:
    """Explain the three snapping fields, the way the game measures them.

    Taken from factorio-blueprint-editor's oracle fixture
    `tools/oracle/fixtures/blueprint-snapping.json`, recorded against Factorio
    2.0.77: the game writes `snap-to-grid` when a grid is set, writes
    `position-relative-to-grid` only under absolute snapping, and omits each
    field at its own default. The editor's `Blueprint.ts` encodes that same
    finding; this prints it.
    """
    print("snap-to-grid        the tile size a copy steps by. Both width and")
    print("                    height are given; 36x36 means one copy starts 36")
    print("                    tiles right and down of the last.")
    print()
    print("position-relative-to-grid")
    print("                    ONLY written under absolute snapping. It is the")
    print("                    anchor: which world tile the grid's origin sits on.")
    print("                    Relative snapping omits it and anchors the grid")
    print("                    to wherever you click.")
    print()
    print("absolute-snapping   true  - the grid is tied to the world, so a copy")
    print("                             placed beside another lands on the same")
    print("                             lattice wherever the base is.")
    print("                    false - the grid hangs off the position of the")
    print("                             copy you dragged out. Two copies can land")
    print("                             on different lattices.")
    print()
    print("A blueprint showing 1 and 2 under X and Y is an anchor, not a size.")
    print("The size is the 36x36 above it. Any anchor is equivalent as long as")
    print("the size matches the spacing the contents repeat on - which is what")
    print("`bpkit.py snap --check` measures.")
    return 0


def command_verify(args: argparse.Namespace) -> int:
    """Import a blueprint string with the real game and report its verdict.

    The game's `LuaItemStack.import_stack` returns 0 on a clean import, -1 when
    it imported but had to drop or adjust something, and 1 when it failed
    outright. That is the only authority on whether a string is valid: the
    JSON can match the schema and still be refused, which is exactly how a
    fluid name in a requester chest's filters slipped through every check here
    and made the whole book fail to import.

    This runs the game headless against a throwaway user directory and a
    throwaway mod, so the player's own profile, mods and blueprints are never
    touched.
    """
    binary = args.factorio or _find_factorio()
    if binary is None:
        raise ValueError(
            "no Factorio binary found; pass --factorio PATH"
        )

    document = decode(_read(args.source))
    targets = _verify_targets(document, args.per_stage)
    if not targets:
        raise ValueError("nothing to verify")

    with tempfile.TemporaryDirectory(prefix="bpkit-verify-") as directory:
        mods = os.path.join(directory, "mods")
        os.makedirs(os.path.join(mods, "bpcheck"))
        with open(os.path.join(mods, "bpcheck", "info.json"), "w", encoding="utf-8") as handle:
            json.dump({
                "name": "bpcheck",
                "version": "0.0.1",
                "title": "bpcheck",
                "author": "bpkit",
                "factorio_version": "2.1",
                "dependencies": ["base"],
            }, handle)

        # One Lua literal per target, escaped by json.dumps - a blueprint string
        # is base64 so it contains no quotes, but the labels do.
        entries = ",\n".join(
            f"  [{json.dumps(label)}] = {json.dumps(value)}"
            for label, value in targets
        )
        control = f"""local STRINGS = {{
{entries}
}}

local function run()
    local out = {{}}
    local inventory = game.create_inventory(1)
    for label, source in pairs(STRINGS) do
        local stack = inventory[1]
        stack.clear()
        local ok, code = pcall(function() return stack.import_stack(source) end)
        if not ok then
            table.insert(out, label .. "\\tERROR\\t" .. tostring(code))
        else
            table.insert(out, label .. "\\t" .. tostring(code))
        end
    end
    helpers.write_file("result.tsv", table.concat(out, "\\n") .. "\\n")
end

script.on_init(function()
    local ok, err = pcall(run)
    if not ok then
        helpers.write_file("result.tsv", "FATAL\\tERROR\\t" .. tostring(err) .. "\\n")
    end
    script.finish_test(true)
end)
"""
        with open(os.path.join(mods, "bpcheck", "control.lua"), "w", encoding="utf-8") as handle:
            handle.write(control)

        scenario = os.path.join(directory, "scenarios", "bpcheck")
        os.makedirs(scenario)
        with open(os.path.join(scenario, "control.lua"), "w", encoding="utf-8") as handle:
            handle.write("script.on_init(function() end)\n")

        config = os.path.join(directory, "config.ini")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write(
                "[path]\n"
                "read-data=__PATH__system-read-data__\n"
                f"write-data={directory}\n"
            )

        completed = subprocess.run(
            [binary, "--config", config, "--mod-directory", mods,
             "--test-scenario", "bpcheck", "--test-ticks", "120"],
            capture_output=True, text=True, timeout=300,
        )

        result_path = os.path.join(directory, "script-output", "result.tsv")
        if not os.path.exists(result_path):
            tail = (completed.stdout or "")[-1500:] + (completed.stderr or "")[-500:]
            raise ValueError(f"the game produced no result; output was:\n{tail}")
        with open(result_path, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]

    # 0 clean, -1 imported with changes, 1 refused, ERROR means the call threw.
    failures = 0
    for line in sorted(lines):
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        label, code = parts[0], parts[1]
        detail = parts[2] if len(parts) > 2 else ""
        if code == "0":
            print(f"ok      {label}")
        elif code == "-1":
            failures += 1
            print(f"CHANGED {label}  (imported but something was dropped or moved)")
        else:
            failures += 1
            print(f"FAILED  {label}  code={code} {detail}")

    if failures:
        print(f"\n{failures} target(s) did not import cleanly")
        return 1
    print("\nall targets imported cleanly")
    return 0


def _find_factorio() -> str | None:
    """Locate a Factorio binary: $FACTORIO_BIN, then the usual Steam paths."""
    override = os.environ.get("FACTORIO_BIN")
    if override and os.path.exists(override):
        return override

    candidates = [
        r"D:\Program Files (x86)\Steam\steamapps\common\Factorio\bin\x64\Factorio.exe",
        r"C:\Program Files (x86)\Steam\steamapps\common\Factorio\bin\x64\Factorio.exe",
        r"C:\Program Files\Steam\steamapps\common\Factorio\bin\x64\Factorio.exe",
        "/Applications/factorio.app/Contents/MacOS/factorio",
        os.path.expanduser("~/.steam/steam/steamapps/common/Factorio/bin/x64/factorio"),
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate

    # Last resort: ask Steam where it keeps its library folders.
    for root in (r"C:\Program Files (x86)\Steam", "D:/SteamLibrary", "C:/Program Files/Steam"):
        library = os.path.join(root, "steamapps", "common", "Factorio", "bin", "x64", "Factorio.exe")
        if os.path.exists(library):
            return library
    return None


def _verify_targets(document: dict[str, Any], per_stage: bool) -> list[tuple[str, str]]:
    """The `(label, blueprint string)` pairs to hand to the game.

    With `--per-stage` a book is opened up and each entry verified on its own,
    so a failure names the stage rather than the whole book. The book itself is
    always verified first: a book can import while a single stage inside it
    cannot, and that difference is the useful part of the answer.
    """
    targets: list[tuple[str, str]] = [("document", encode(document))]

    if not per_stage:
        return targets

    book = document.get("blueprint_book")
    if not isinstance(book, dict):
        return targets

    for entry in book.get("blueprints", []):
        index = entry.get("index")
        if "blueprint" in entry:
            inner = entry["blueprint"]
            label = inner.get("label") or f"entry {index}"
            targets.append((f"slot {index}: {label}", encode({"blueprint": inner})))
        elif "blueprint_book" in entry:
            inner = entry["blueprint_book"]
            label = inner.get("label") or f"entry {index}"
            targets.append((f"slot {index}: {label} (book)",
                            encode({"blueprint_book": inner})))
    return targets


def command_info(args: argparse.Namespace) -> int:
    document = decode(_read(args.source))
    counts = quality_sites(document)
    entity_counts = collections.Counter(entity["name"] for _, entity in entities(document))

    print(f"entities: {sum(entity_counts.values())}")
    for name, count in entity_counts.most_common():
        print(f"  {count:5d}  {name}")

    box = bounds(document)
    if box:
        min_x, min_y, max_x, max_y = box
        print(f"extent: {max_x - min_x:g} x {max_y - min_y:g} tiles"
              f"  (x {min_x:g}..{max_x:g}, y {min_y:g}..{max_y:g})")

    if not counts:
        print("quality: none")
    else:
        print(f"quality: {sum(counts.values())} keys")
        for scope, count in counts.most_common():
            print(f"  {count:5d}  {scope}")
    return 0


def command_strip_quality(args: argparse.Namespace) -> int:
    scopes = _parse_scopes(args.scope)
    document = decode(_read(args.source))

    if args.dry_run:
        counts = collections.Counter(
            quality_scope(path)
            for path, node in walk(document)
            if isinstance(node, dict) and "quality" in node and quality_scope(path) in scopes
        )
        print(f"would remove {sum(counts.values())} quality keys")
        for scope, count in counts.most_common():
            print(f"  {count:5d}  {scope}")
        return 0

    removed = strip_quality(document, scopes)
    _write(args.output, encode(document))
    print(f"removed {removed} quality keys ({', '.join(sorted(scopes))})", file=sys.stderr)
    return 0


def command_decode(args: argparse.Namespace) -> int:
    document = decode(_read(args.source))
    _write(args.output, json.dumps(document, indent=args.indent, ensure_ascii=False))
    return 0


def command_encode(args: argparse.Namespace) -> int:
    with open(args.source, encoding="utf-8") as handle:
        document = json.load(handle)
    _write(args.output, encode(document, args.version))
    return 0


def command_transcode(args: argparse.Namespace) -> int:
    """Re-encode in place: normalises compression and drops junk characters."""
    _write(args.output, encode(decode(_read(args.source)), args.version))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bpkit",
        description="Read and edit Factorio blueprint strings.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    info = subcommands.add_parser("info", help="counts, extent and quality sites")
    info.add_argument("source", help="blueprint .txt file, or - for stdin")
    info.set_defaults(handler=command_info)

    strip = subcommands.add_parser(
        "strip-quality",
        help="remove quality keys, by scope (default: entity)",
    )
    strip.add_argument("source", help="blueprint .txt file, or - for stdin")
    strip.add_argument("-o", "--output", help="write here instead of stdout")
    strip.add_argument(
        "--scope",
        default="entity",
        help=f"comma-separated: {', '.join(SCOPES)}, other, or all"
        " (default: entity - the entity's own quality only)",
    )
    strip.add_argument("--dry-run", action="store_true", help="count, change nothing")
    strip.set_defaults(handler=command_strip_quality)

    decode_cmd = subcommands.add_parser("decode", help="blueprint string to JSON")
    decode_cmd.add_argument("source", help="blueprint .txt file, or - for stdin")
    decode_cmd.add_argument("-o", "--output")
    decode_cmd.add_argument("--indent", type=int, default=2)
    decode_cmd.set_defaults(handler=command_decode)

    encode_cmd = subcommands.add_parser("encode", help="JSON to blueprint string")
    encode_cmd.add_argument("source", help="JSON file")
    encode_cmd.add_argument("-o", "--output")
    encode_cmd.add_argument("--version", default=DEFAULT_VERSION)
    encode_cmd.set_defaults(handler=command_encode)

    transcode = subcommands.add_parser("transcode", help="re-encode a blueprint string")
    transcode.add_argument("source", help="blueprint .txt file, or - for stdin")
    transcode.add_argument("-o", "--output")
    transcode.add_argument("--version", default=DEFAULT_VERSION)
    transcode.set_defaults(handler=command_transcode)

    replace = subcommands.add_parser(
        "replace",
        help="swap an entity for smaller ones that tile the same tiles",
    )
    replace.add_argument("source", help="blueprint .txt file, or - for stdin")
    replace.add_argument("--from", dest="source_name", required=True,
                         help="entity to remove, e.g. lightning-collector")
    replace.add_argument("--to", dest="target_name", required=True,
                         help="entity to place, e.g. lightning-rod")
    replace.add_argument("-o", "--output", help="write here instead of stdout")
    replace.add_argument("--data",
                         help="a factorio data.json, for entity sizes "
                              "(packages/exporter/data/output/data.json)")
    replace.add_argument("--at", metavar="X,Y X,Y ...",
                         help="only replace the ones at these positions")
    replace.add_argument("--strip-quality", metavar="SCOPES",
                         help="also remove quality keys, same syntax as "
                              "strip-quality --scope (e.g. entity, or all)")
    replace.set_defaults(handler=command_replace)

    snap = subcommands.add_parser(
        "snap",
        help="check or fix snap-to-grid against the spacing the blueprint repeats on",
    )
    snap.add_argument("source", help="blueprint .txt file, or - for stdin")
    snap.add_argument("-o", "--output", help="write the fixed blueprint here")
    snap.add_argument("--data",
                      help="a factorio data.json, for entity sizes")
    snap.add_argument("--check", action="store_true",
                      help="report only; exit 1 when the grid is wrong")
    snap.set_defaults(handler=command_snap)

    lint = subcommands.add_parser(
        "lint",
        help="check a blueprint for faults that only appear once copied",
    )
    lint.add_argument("source", help="blueprint .txt file, or - for stdin")
    lint.add_argument("--data", help="a factorio data.json, for entity sizes")
    lint.add_argument(
        "--min-spacing", type=float, default=0.0,
        help="fail when a repeated entity's copies come closer than this",
    )
    lint.add_argument(
        "--reach", type=float,
        help="fail when a protected tile is further than this from a rod",
    )
    lint.add_argument(
        "--reach-from", nargs="+", default=["lightning-rod"],
        metavar="NAME",
        help="the entity that does the protecting (default: lightning-rod)",
    )
    lint.set_defaults(handler=command_lint)

    verify = subcommands.add_parser(
        "verify",
        help="import the string with the real game and report its verdict",
    )
    verify.add_argument("source", help="blueprint .txt file, or - for stdin")
    verify.add_argument(
        "--factorio",
        help="path to the Factorio binary (default: $FACTORIO_BIN, then the "
             "usual Steam locations)",
    )
    verify.add_argument(
        "--per-stage", action="store_true",
        help="open a book and verify each entry separately, so a failure "
             "names the stage",
    )
    verify.set_defaults(handler=command_verify)

    grid = subcommands.add_parser(
        "grid",
        help="explain snap-to-grid, absolute and relative snapping",
    )
    grid.set_defaults(handler=command_grid)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except ValueError as error:
        print(f"bpkit: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
