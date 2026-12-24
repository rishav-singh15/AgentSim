# Reproducing the results

## What you need

- Linux on x86-64 with glibc. This is the only combination that was tested.
- [uv](https://docs.astral.sh/uv/) and Git. Python 3.12 is installed by uv if it is missing.
- Network once, for the locked packages and the public bridge repository. After setup, nothing here uses the network.
- About 1 GB of disk space.

The bridge has no licence, so it is not included. `setup` fetches it from its own repository at the pinned commit, or accepts a checkout you already have and are allowed to use. Either way every file is checked against `upstream.lock.json`.

## Set up

From a clone or from the extracted ZIP:

```
uv sync --locked --group dev --group analysis
uv run --no-sync agentsim setup --fetch-upstream
uv run --no-sync agentsim doctor
```

`doctor` must end with `Ready.` It also prints the environment that recorded traces are tied to.

With an existing checkout: `agentsim setup --upstream PATH`.

## Check it

| Command | What it shows |
|---|---|
| `uv run --no-sync agentsim demo` | the matched pair: agent first, participant first |
| `uv run --no-sync agentsim regress --index examples/index.json` | the shipped examples behave as recorded |
| `uv run --no-sync agentsim regress` | every reviewed failure still fails, and stops failing with its repair |
| `uv run --no-sync agentsim replay examples/mutant --strict` | one labelled synthetic fault, record by record |
| `uv run --no-sync pytest -q` | the whole test suite |
| `uv run --no-sync agentsim bench --config configs/smoke.toml` | a small campaign, about 15 seconds |

Tests that need the bridge are skipped with the word `BLOCKED` when it is not set up. Set `AGENTSIM_REQUIRE_UPSTREAM=1` to turn that into a failure. `AGENTSIM_COLD_REPLAYS=100` runs the long version of the cold-start test.

Exit codes: 0 done, 1 a violation nobody has reviewed, 2 unusable input, 3 something missing here, 4 a replay did not match, 5 no valid run.

## What "the same" means

*Strict* replay needs the recorded environment: bridge and SDK files, Python version, NumPy, operating system, architecture, C library and hash seed. Then every record must match, and it stops at the first that does not. Without `--strict` the case also runs elsewhere and the difference is reported as an untested environment. The hash seed was varied in tests and made no difference; it is fixed anyway.

Times in traces are virtual. They do not depend on how fast the machine is.

## Rebuild the tables

```
uv run --no-sync agentsim analyze experiments/results/study
uv run --no-sync agentsim analyze experiments/results/mutants
uv run --no-sync agentsim analyze experiments/results/ablation
uv run --no-sync agentsim analyze experiments/results/deep
uv run --no-sync agentsim analyze experiments/results/pacing
uv run --no-sync agentsim analyze experiments/results/repairs
```

Each command reads the raw rows, recomputes every table and fails if the result differs from the shipped summary. `scripts/verify_release.py` does this for all of them and also compares the tables in the report, the demo data and every checksum.

## Run the studies again

```
uv run --no-sync agentsim bench --config configs/study.toml --out runs/study
```

| File | Time on the recorded machine (2 cores at 2.1 GHz) |
|---|---|
| `study.toml` | 44 minutes |
| `deep.toml` | 32 minutes |
| `ablation.toml` | 22 minutes |
| `repairs.toml` | 9 minutes |
| `mutants.toml` | 6 minutes |
| `pacing.toml` | 30 seconds |

`scripts/benchmark.py confirm experiments/results/study` runs every find that a campaign was credited with again and checks that its repair removes it. `scripts/benchmark.py overhead` measures what the probes cost. `scripts/bridge_coverage.py` lists which lines of the bridge the cases execute; it takes a minute.

A stopped campaign continues with the next unfinished block when the same command is given again. The configuration, the engine, the rules and the search code must be unchanged, or it refuses.

The budget is processor time, so a faster or slower machine completes a different number of cases and may find a family earlier or later. Expect similar rates, not identical counts. To repeat exactly what was recorded, use a stored witness: every first find carries the choices that generated it and the digest of its trace.

## Build the cases again

`scripts/build_cases.py` holds the choices that first produced each shipped failure. Delete a folder under `cases/` or `examples/` and run it to record and reduce the case afresh. On the recorded environment the result is byte for byte the same.

## When something fails

| Message | Meaning |
|---|---|
| `the pinned bridge is not set up here` | run `agentsim setup` |
| `differs from the pin` | a file of the checkout was changed; fetch it again |
| `strict replay needs the recorded environment` | the named component differs; leave out `--strict` |
| `replay mismatch: record N differs` | the code did something else; the first difference and what came before it are printed |
| `isolation self-test failed` | the sandbox could not be proven; nothing was run |

## Another version of the bridge

```
uv run --no-sync agentsim compare cases/<family>/<case>/minimal --upstream PATH
```

This runs the recorded stimulus on another checkout, in the pinned environment, and lists what still fails, what no longer does and what is new. The recorded case is not changed.
