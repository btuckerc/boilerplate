---
name: solidcraft
description: Parametric 3D CAD with SolidCraft (solidcraft-cli, on nous) - model, change or check a part or assembly, export STEP, STL or 3MF for CAD or printing. Not slicing or driving a printer.
---

# SolidCraft

`solidcraft-cli` is the headless CLI and MCP server of SolidCraft
(github.com/tangency-labs/solidcraft, Apache-2.0/MIT), a parametric CAD engine. It is installed
on nous only: `~/.local/bin/solidcraft-cli` links to `~/.local/opt/solidcraft/<version>/`.
From another host, run it over `ssh nous`. Model renders use the R9700 GPU. The
`radv is not a conformant Vulkan implementation` warning on stderr is harmless.

## Read its own guides first

The binary carries agent guides that match its version. Use them, not memory:

- `solidcraft-cli skill` lists them: modeling, editing, checking, mechanisms, sheetmetal,
  reporting.
- Before the first build, read `solidcraft-cli skill solidcraft-modeling` and
  `solidcraft-cli skill solidcraft-modeling reference.md` (its "Command scripts" section covers
  the shell path).
- `solidcraft-cli commands --id solid.extrude` prints one command's schema. Never list them
  all: the full catalog is over 100 KB.

## Shell (default)

A script is a JSON batch: `{"commands":[{"command":ID,"params":{...}}]}`.

```
solidcraft-cli eval part.json                     # build and measure, write nothing
solidcraft-cli run part.json --out part.step --out part.3mf --save part.sc
solidcraft-cli run --in part.sc --param L=120 --out long.step
```

Work out the expected volume and bounding box first, then compare them with `eval`'s
`volume_mm3`, `bbox` and `faces` before writing files. A wrong placement still reports
success: `solid.box` starts at the origin corner unless given `center`. Keep the script and
the `.sc` design in the project's repo.

## MCP (only for an interactive session)

It is not registered in any harness by default, because its tool list alone is 18 KB. For a
Claude Code session that needs screenshots or step-by-step editing, add it to that project
only, and remove it when done:

```
claude mcp add -s local solidcraft -- solidcraft-cli mcp --headless --allow-path "$PWD"
claude mcp remove -s local solidcraft
```

The server reaches only the open design's folder, its own scratch folder and each
`--allow-path` folder, which must already exist. `screenshot {"source":"model","view":"iso"}`
returns a PNG. Other harnesses use the shell path.

## Upgrade

Read the release notes first: command schemas change between releases. Then, in a new empty
directory, with `V` set to the version:

```
gh release download v$V -R tangency-labs/solidcraft -p "solidcraft-cli-$V-linux-x86_64.tar.gz" -p SHA256SUMS.txt
grep "solidcraft-cli-$V-linux-x86_64.tar.gz" SHA256SUMS.txt | sha256sum -c
tar xzf solidcraft-cli-$V-linux-x86_64.tar.gz -C ~/.local/opt/solidcraft
mv ~/.local/opt/solidcraft/solidcraft-cli-$V-linux-x86_64 ~/.local/opt/solidcraft/$V
ln -sfn ~/.local/opt/solidcraft/$V/solidcraft-cli ~/.local/bin/solidcraft-cli
solidcraft-cli --version
```

Rerun a known script with `eval`, then remove the old version's directory.
