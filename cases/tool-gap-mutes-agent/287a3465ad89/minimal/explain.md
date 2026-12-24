# S04: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 12 scripted events, platform rule set `meet`, 240 ms blocks, 0 ms pacing

## What failed

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 20 | task.spawn |
| 780 | task.residual · pump waiting on sdk.queue:1 |

**L3-recover** — a viable new reply is heard within the recovery budget.
No sample of the new reply was played (tool-depth-stuck). Category: bridge. Scope: Y.

| ms | record |
|---:|---|
| 20 | model.connect |
| 180 | speech.begin · u1 (interrupt) |
| 200 | pcm.receive · audio 1 |
| 200 | model.input |
| 680 | model.emit · Y · audio |
| 680 | sdk.enqueue · Y · audio |
| 680 | bridge.consume · Y · audio, control open, 0 samples staged |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 780 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.

## Run it again

```
uv run --no-sync agentsim replay cases/tool-gap-mutes-agent/287a3465ad89/minimal --strict
```
