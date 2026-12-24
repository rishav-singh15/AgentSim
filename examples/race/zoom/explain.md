# S24: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 125 scripted events, platform rule set `zoom`, 240 ms blocks, 0 ms pacing

## What failed

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 20 | task.spawn |
| 1990 | task.residual · pump waiting on sdk.queue:1 |

**L3-recover** — a viable new reply is heard within the recovery budget.
No sample of the new reply was played (held-without-resume). Category: contract. Scope: Y.

| ms | record |
|---:|---|
| 20 | model.connect |
| 570 | speech.begin · u1 (interrupt) |
| 1090 | pcm.receive · audio 1 |
| 1090 | model.input |
| 1490 | model.emit · Y · audio |
| 1490 | sdk.enqueue · Y · audio |
| 1490 | bridge.consume · Y · audio, control open, 5280 samples staged |
| 1490 | helper.call · control 1 |
| 1490 | send.attempt · control 1 · sendaudio #9 with Y |
| 1510 | peer.deliver · control 1 · #9 |
| 1510 | peer.reject · sendaudio #9: held |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 1990 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.
- Undecided here: R3-history.

## Run it again

```
uv run --no-sync agentsim replay examples/race/zoom --strict
```
