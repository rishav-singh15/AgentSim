# S23: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 7 scripted events, platform rule set `meet`, 240 ms blocks, 0 ms pacing

## What failed

**L2-registry** — a socket whose handler has ended is not registered.
The handler ended but its socket stayed registered. Category: bridge. Scope: control 1.

| ms | record |
|---:|---|
| 20 | handler.exit · control 1 · returned, still registered: yes |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 120 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.
- Undecided here: L1-context, L1-task.

## Run it again

```
uv run --no-sync agentsim replay cases/failed-start-locks-channel/7a973c2c553d/minimal --strict
```
