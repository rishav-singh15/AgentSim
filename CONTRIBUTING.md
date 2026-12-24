# Contributing

## Set up and check

```
uv sync --locked --group dev --group analysis
uv run --no-sync agentsim setup --fetch-upstream
uv run --no-sync ruff check . && uv run --no-sync ruff format --check .
uv run --no-sync mypy src/agentsim
AGENTSIM_REQUIRE_UPSTREAM=1 uv run --no-sync pytest -q
```

Without the bridge, the tests that need it are skipped and say `BLOCKED`. That is not a pass.

This is a small project without a support promise. The fastest way to an answer is a case that someone else can replay.

## Ground rules

- **Never copy upstream code.** The bridge has no licence. Refer to it by file and line. A test compares this repository with the pinned files.
- **Never tune a rule to a result.** If a rule changes, raise `REVISION` in `oracles.py`, add a hand-scored history to `tests/test_oracle.py`, and score the recorded cases again.
- **A new failure is a question first.** Most candidates in this project turned out to be errors in the harness. Trace it, check the matching assumption against the real library, and only then look at the bridge.
- **No private material.** No call recordings, names, addresses, tokens or URLs that carry one.

## Adding a scenario

1. Describe it in `scenarios/*.json`: what happens, what a healthy agent would do, what the evidence is worth.
2. Add its shape in `world/compiler.py`. Tie each event to what causes it; the compiler refuses events that come before their cause.
3. Add a healthy version of the same story to the tests.

Changing scenarios, features or policies changes the search. Results from before and after must not be mixed; the campaign runner refuses to continue an old run.

## Reviewing a failure

A failure family is counted only when all of these are written down in `cases/index.json` and the case's `review.json`:

1. the mechanism, with file and line at the pinned commit;
2. a recorded case that fails the same way three times from a cold start;
3. a reduced case, and what is left in it;
4. a twin of that case without the trigger that passes, or a sentence saying why none can exist;
5. one repair in `tests/support/repairs.py` that removes the failure and nothing else;
6. the statement it breaks, and what is *not* shown.

Say who reviewed it. One person's review is worth having and is not independent confirmation.

## Changing a file format

Edit the model in `contracts.py`, run `python -m agentsim.contracts --write .`, and commit both. Recorded cases must stay readable; if that is impossible, raise the schema version.
