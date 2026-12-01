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
"""

from __future__ import annotations

import argparse
import base64
import collections
import json
import math
import sys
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

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except ValueError as error:
        print(f"bpkit: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
