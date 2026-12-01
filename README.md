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
- Requires Python 3.10 or later. No dependencies.
