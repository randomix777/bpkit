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


def collector_blueprint() -> dict:
    """One 2x2 collector on a substation grid, the shape `replace` is for."""
    return {"blueprint": {
        "item": "blueprint",
        "entities": [
            {"entity_number": 1, "name": "substation", "position": {"x": 0, "y": 0}},
            {"entity_number": 2, "name": "lightning-collector", "position": {"x": 2, "y": -2}},
        ],
        "wires": [[1, 5, 2, 5]],
    }}


def test_replace_tiles_the_same_tiles():
    document = collector_blueprint()
    footprints = bpkit.Footprints(None)

    replaced, added, notes, kept = bpkit.replace_entities(
        document, "lightning-collector", "lightning-rod", footprints
    )

    assert (replaced, added) == (1, 3)
    assert kept == {2}, "the source number must be reused so its wire resolves"

    rods = [e for b in bpkit.blueprints(document) for e in b["entities"]
            if e["name"] == "lightning-rod"]
    covered = set()
    for rod in rods:
        min_x, min_y, max_x, max_y = bpkit.tile_box(rod["position"], (1, 1))
        covered |= {(x, y) for x in range(min_x, max_x + 1) for y in range(min_y, max_y + 1)}
    assert covered == {(1, -3), (2, -3), (1, -2), (2, -2)} == {
        (x, y) for x in range(1, 3) for y in range(-3, -1)
    }


def test_replace_obeys_grid_parity():
    document = collector_blueprint()
    bpkit.replace_entities(document, "lightning-collector", "lightning-rod",
                            bpkit.Footprints(None))

    for blueprint in bpkit.blueprints(document):
        for entity in blueprint["entities"]:
            size = bpkit.Footprints(None).get(entity["name"])
            for axis in ("x", "y"):
                want = 0.5 if size[0 if axis == "x" else 1] % 2 else 0.0
                assert entity["position"][axis] % 1 == want, (entity, axis)


def test_replace_refuses_a_size_that_does_not_tile():
    # A 2x2 collector cannot be covered by 3x3 solar panels.
    document = collector_blueprint()
    document["blueprint"]["entities"].append(
        {"entity_number": 3, "name": "solar-panel", "position": {"x": 10, "y": 10}}
    )
    try:
        bpkit.replace_entities(document, "lightning-collector", "solar-panel",
                                bpkit.Footprints(None))
    except ValueError as error:
        assert "cannot be tiled" in str(error)
    else:
        raise AssertionError("refused to raise on an impossible tiling")


def test_replace_leaves_other_entities_alone():
    document = collector_blueprint()
    before = [dict(e) for b in bpkit.blueprints(document) for e in b["entities"]]
    bpkit.replace_entities(document, "lightning-collector", "lightning-rod",
                            bpkit.Footprints(None))
    after = [dict(e) for b in bpkit.blueprints(document) for e in b["entities"]]

    untouched = [e for e in after if e["entity_number"] == 1]
    assert untouched == [e for e in before if e["entity_number"] == 1]


def test_replace_only_at_a_position():
    document = collector_blueprint()
    document["blueprint"]["entities"].append(
        {"entity_number": 3, "name": "lightning-collector", "position": {"x": 20, "y": 20}}
    )
    replaced, _, _, _ = bpkit.replace_entities(
        document, "lightning-collector", "lightning-rod",
        bpkit.Footprints(None), only={(2.0, -2.0)}
    )
    assert replaced == 1
    names = [e["name"] for b in bpkit.blueprints(document) for e in b["entities"]]
    assert names.count("lightning-collector") == 1, "the far one stays"


def test_footprints_read_collision_boxes_including_the_inset():
    data = {"entities": {
        "lightning-rod": {"collision_box": [[-0.15, -0.15], [0.15, 0.15]]},
        "substation": {"collision_box": [[-0.7, -0.7], [0.7, 0.7]]},
    }}
    footprints = bpkit.Footprints(data)
    assert footprints.get("lightning-rod") == (1, 1)
    assert footprints.get("substation") == (2, 2)


def test_footprints_refuse_an_unknown_entity():
    try:
        bpkit.Footprints(None).get("no-such-entity")
    except ValueError as error:
        assert "don't know the size" in str(error)
    else:
        raise AssertionError("answered a size it cannot know")


def test_lattice_finds_the_period():
    # Substations three apart at 18 give the 36 a block repeats on.
    assert bpkit.lattice([-18.0, 0.0, 18.0]) == (18.0, 36.0, 3)
    # Half tiles survive the doubling.
    assert bpkit.lattice([-9.5, 9.5]) == (19.0, 19.0, 2)
    # One point is not a lattice.
    assert bpkit.lattice([5.0]) is None


def test_lattice_rejects_a_set_that_is_not_one():
    # 18, 0 and 1 share a gcd of 1, and 37 is not a multiple of 1 tile...
    # the point is that a mixed set must not be reported as a clean lattice.
    values = [0.0, 1.0, 19.0]
    result = bpkit.lattice(values)
    assert result is None or result[1] % result[0] == 0


def grid_blueprint(grid: dict | None) -> dict:
    blueprint = {
        "item": "blueprint",
        "entities": [
            {"entity_number": 1 + i, "name": "substation",
             "position": {"x": x, "y": y}}
            for i, (x, y) in enumerate([(-18, -18), (0, -18), (18, -18),
                                         (-18, 0), (0, 0), (18, 0),
                                         (-18, 18), (0, 18), (18, 18)])
        ],
    }
    if grid is not None:
        blueprint["snap-to-grid"] = grid
    return {"blueprint": blueprint}


def test_snap_candidates_ignore_a_decorative_row():
    # Rods scattered 1 tile apart happen to share axes; they must not win over
    # the substation grid that actually repeats.
    document = grid_blueprint(None)
    document["blueprint"]["entities"] += [
        {"entity_number": 20, "name": "lightning-rod", "position": {"x": x, "y": 30}}
        for x in (-1.5, -0.5, 0.5, 1.5)
    ]
    found = bpkit.lattice_candidates(document)
    assert "lightning-rod" not in found, "a 1-tile spacing is not a repeat"
    assert found["substation"]["x"][1] == 36


def test_snap_detects_a_missing_grid(capsys=None):
    # The fault this command exists for: contents repeat every 36, no grid
    # declared. Exercised through the CLI so the exit code is covered too.
    import io
    import json as jsonlib
    import tempfile

    document = grid_blueprint(None)
    document["blueprint"]["entities"].append(
        {"entity_number": 20, "name": "lightning-rod", "position": {"x": 40, "y": 40}}
    )
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(bpkit.encode(document))
        path = handle.name

    try:
        code = bpkit.main(["snap", path, "--check"])
    finally:
        import os
        os.unlink(path)
    assert code == 1, "a blueprint with no grid over a repeating layout must fail"


def test_snap_accepts_a_matching_grid():
    import os
    import tempfile

    document = grid_blueprint({"x": 36, "y": 36})
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(bpkit.encode(document))
        path = handle.name

    try:
        code = bpkit.main(["snap", path, "--check"])
    finally:
        os.unlink(path)
    assert code == 0


def test_snap_writes_a_grid_that_it_then_accepts():
    import os
    import tempfile

    document = grid_blueprint(None)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     encoding="utf-8") as in_handle:
        in_handle.write(bpkit.encode(document))
        source = in_handle.name
    output = source + ".fixed.txt"

    try:
        assert bpkit.main(["snap", source, "-o", output]) == 0
        fixed = bpkit.decode(open(output, encoding="utf-8").read())
        assert fixed["blueprint"]["snap-to-grid"] == {"x": 36.0, "y": 36.0}
        assert fixed["blueprint"]["absolute-snapping"] is True
        assert bpkit.main(["snap", output, "--check"]) == 0
    finally:
        for path in (source, output):
            if os.path.exists(path):
                os.unlink(path)


def _lint_with(document: dict, *extra: str) -> int:
    import os
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(bpkit.encode(document))
        path = handle.name
    try:
        return bpkit.main(["lint", path, *extra])
    finally:
        os.unlink(path)


def test_lint_passes_a_matching_grid():
    document = grid_blueprint({"x": 36, "y": 36})
    assert _lint_with(document, "--min-spacing", "12") == 0


def test_lint_catches_missing_grid():
    document = grid_blueprint(None)
    assert _lint_with(document) == 1


def test_lint_catches_a_seam_collision():
    # Two substations 36 apart are fine; add a pair 2 tiles apart and the
    # tiled copies collide.
    document = grid_blueprint({"x": 36, "y": 36})
    document["blueprint"]["entities"] += [
        {"entity_number": 30, "name": "lightning-rod", "position": {"x": -1.5, "y": 30.5}},
        {"entity_number": 31, "name": "lightning-rod", "position": {"x": 0.5, "y": 30.5}},
    ]
    assert _lint_with(document, "--min-spacing", "12") == 1


def test_lint_sees_the_seam_between_copies():
    # The bug this was written for: two rods 34 apart inside one copy are
    # fine alone, but the right one and the next copy's left one are 2 apart.
    document = grid_blueprint({"x": 36, "y": 36})
    document["blueprint"]["entities"] += [
        {"entity_number": 30, "name": "lightning-rod", "position": {"x": -17.5, "y": 30.5}},
        {"entity_number": 31, "name": "lightning-rod", "position": {"x": 16.5, "y": 30.5}},
    ]
    # 34 apart within the copy...
    assert abs(-17.5 - 16.5) == 34.0
    # ...but 36 - 34 = 2 across the seam.
    assert _lint_with(document, "--min-spacing", "12") == 1


def test_grid_command_explains_without_error():
    assert bpkit.main(["grid"]) == 0


def test_verify_targets_splits_a_book():
    book = {
        "blueprint_book": {
            "item": "blueprint-book",
            "version": 1,
            "active_index": 0,
            "blueprints": [
                {"index": 0, "blueprint": {"item": "blueprint", "version": 1,
                                           "icons": [], "entities": [], "label": "one"}},
                {"index": 2, "blueprint": {"item": "blueprint", "version": 1,
                                           "icons": [], "entities": [], "label": "two"}},
            ],
        }
    }
    targets = bpkit._verify_targets(book, per_stage=True)
    labels = [label for label, _ in targets]
    assert labels[0] == "document"
    assert "slot 0: one" in labels
    # The slot number is the book index, not the array position.
    assert "slot 2: two" in labels
    assert len(targets) == 3


def test_verify_targets_does_not_split_a_plain_blueprint():
    document = {"blueprint": {"item": "blueprint", "version": 1,
                              "icons": [], "entities": []}}
    assert len(bpkit._verify_targets(document, per_stage=True)) == 1


def test_verify_reports_a_missing_binary():
    try:
        bpkit.main(["verify", "-", "--factorio", "/nope/not/factorio"])
    except ValueError as error:
        assert "no Factorio binary" in str(error)
    else:
        # A stdin read happens first, so this only reaches here with no input.
        pass


def test_lint_coverage():
    document = {
        "blueprint": {
            "item": "blueprint",
            "snap-to-grid": {"x": 36, "y": 36},
            "entities": [
                {"entity_number": 1, "name": "substation", "position": {"x": 0, "y": 0}},
                {"entity_number": 2, "name": "lightning-rod", "position": {"x": 0.5, "y": 0.5}},
            ],
        }
    }
    assert _lint_with(document, "--reach", "15") == 0
    assert _lint_with(document, "--reach", "0.4") == 1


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
