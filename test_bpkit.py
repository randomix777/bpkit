"""Tests for bpkit. Run with: python -m pytest, or python test_bpkit.py."""

import copy
import json
import sys

import bpkit


def tiny_blueprint() -> dict:
    """A blueprint holding every kind of `quality` bpkit classifies."""
    return {
        "blueprint": {
            "item": "blueprint",
            "label": "test",
            "icons": [{"signal": {"name": "roboport", "type": "item", "quality": "legendary"}, "index": 1}],
            "entities": [
                {
                    "entity_number": 1,
                    "name": "substation",
                    "position": {"x": 0, "y": 0},
                    "quality": "legendary",
                },
                {
                    "entity_number": 2,
                    "name": "requester-chest",
                    "position": {"x": 2, "y": 0},
                    "quality": "rare",
                    "request_filters": {
                        "sections": [
                            {
                                "index": 1,
                                "filters": [{"index": 1, "name": "iron-plate", "count": 10, "quality": "epic"}],
                            }
                        ]
                    },
                },
                {
                    "entity_number": 3,
                    "name": "decider-combinator",
                    "position": {"x": 4, "y": 0},
                    "control_behavior": {
                        "circuit_condition": {
                            "first_signal": {"name": "signal-A", "type": "virtual", "quality": "uncommon"}
                        }
                    },
                },
            ],
            "wires": [],
        }
    }


def test_round_trip():
    document = tiny_blueprint()
    restored = bpkit.decode(bpkit.encode(document))
    assert restored == document


def test_version_character_is_preserved():
    document = tiny_blueprint()
    string = bpkit.encode(document, version="1")
    assert string.startswith("1")
    assert bpkit.decode(string) == document


def test_quality_sites_are_classified():
    counts = bpkit.quality_sites(tiny_blueprint())
    assert counts["entity"] == 2
    assert counts["filters"] == 1
    assert counts["icons"] == 1
    assert counts["signals"] == 1


def test_strip_entity_keeps_filters_and_signals():
    document = tiny_blueprint()
    removed = bpkit.strip_quality(document, {"entity"})

    assert removed == 2
    assert bpkit.quality_sites(document) == {"filters": 1, "icons": 1, "signals": 1}
    # The filter still asks for its quality - only the buildings changed.
    assert document["blueprint"]["entities"][1]["request_filters"]["sections"][0]["filters"][0][
        "quality"
    ] == "epic"


def test_strip_all_leaves_nothing():
    document = tiny_blueprint()
    removed = bpkit.strip_quality(document, {"entity", "filters", "icons", "signals", "other"})

    assert removed == 5
    assert not bpkit.quality_sites(document)


def test_strip_touches_no_other_key():
    document = tiny_blueprint()
    before = copy.deepcopy(document)
    bpkit.strip_quality(document, {"entity"})

    def diff(left, right, path=""):
        out = []
        if isinstance(left, dict) and isinstance(right, dict):
            for key in set(left) | set(right):
                if key not in left or key not in right:
                    out.append(path + "/" + key)
                else:
                    out += diff(left[key], right[key], path + "/" + key)
        elif isinstance(left, list) and isinstance(right, list):
            for index, (a, b) in enumerate(zip(left, right)):
                out += diff(a, b, f"{path}[{index}]")
        elif left != right:
            out.append(path)
        return out

    assert all(path.endswith("/quality") for path in diff(before, document))


def test_entities_walks_nested_books():
    book = {
        "blueprint_book": {
            "item": "blueprint-book",
            "blueprints": [
                {"index": 0, "blueprint": tiny_blueprint()["blueprint"]},
                {"index": 1, "blueprint_book": {"item": "blueprint-book", "blueprints": [
                    {"index": 0, "blueprint": tiny_blueprint()["blueprint"]}
                ]}},
            ],
        }
    }
    assert len(list(bpkit.entities(book))) == 6


def test_decode_rejects_garbage():
    for text in ("", "   ", "eJx9", "XeJx9", "0AAAAAAA"):
        try:
            bpkit.decode(text)
        except ValueError:
            continue
        raise AssertionError(f"decoded junk: {text!r}")


def test_decode_is_tolerant():
    string = bpkit.encode(tiny_blueprint())
    expected = bpkit.decode(string)

    wrapped = "\n".join(string[i : i + 80] for i in range(0, len(string), 80))
    assert bpkit.decode(wrapped) == expected

    url_safe = string[0] + string[1:].replace("+", "-").replace("/", "_")
    assert bpkit.decode(url_safe) == expected


if __name__ == "__main__":
    failures = 0
    for name, function in sorted(globals().items()):
        if not name.startswith("test_") or not callable(function):
            continue
        try:
            function()
            print(f"  PASS  {name}")
        except AssertionError as error:
            failures += 1
            print(f"  FAIL  {name}: {error}")
    sys.exit(1 if failures else 0)
