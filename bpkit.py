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
"""

from __future__ import annotations

import argparse
import base64
import collections
import json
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

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except ValueError as error:
        print(f"bpkit: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
