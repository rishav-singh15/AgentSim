# S21: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 9 scripted events, platform rule set `meet`, 40 ms blocks, 200 ms pacing

## What failed

**L2-stale-send** — a closed session's pump sends nothing more.
2 message(s) carried audio of a session that had already closed. Category: bridge. Scope: session 1.

| ms | record |
|---:|---|
| 20 | model.connect |
| 20 | model.emit · X · audio |
| 20 | sdk.enqueue · X · audio |
| 20 | bridge.consume · X · audio, control open, 0 samples staged |
| 220 | helper.call · control 1 |
| 220 | send.attempt · control 1 · sendaudio #4 with X |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 720 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.

## Run it again

```
uv run --no-sync agentsim replay cases/old-pump-speaks-after-close/bd5989356f66/minimal --strict
```
