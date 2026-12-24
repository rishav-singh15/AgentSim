# S13: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 69 scripted events, platform rule set `meet`, 240 ms blocks, 200 ms pacing

## What failed

**R3-stage** — audio staged for a superseded reply is never sent afterwards.
5280 samples staged before the reply was superseded were sent later. Category: bridge. Scope: X@81.

| ms | record |
|---:|---|
| 26 | model.connect |
| 397.433 | speech.begin · u1 (interrupt) |
| 415.979 | socket.accept · control 2 |
| 438.433 | pcm.receive · audio 1 |
| 438.433 | model.input |
| 478.433 | model.recognize |
| 697.433 | speech.end |
| 897.433 | model.emit · Y · audio |
| 897.433 | sdk.enqueue · Y · audio |
| 897.433 | bridge.consume · Y · audio, control open, 5280 samples staged |
| 897.433 | helper.call · control 2 |
| 897.433 | send.attempt · control 2 · sendaudio #4 with X, ?, Y |

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 26 | task.spawn |
| 1877.43 | task.residual · pump waiting on sdk.queue:1 |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 1877.43 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.
- Undecided here: R3-history.

## Run it again

```
uv run --no-sync agentsim replay cases/staged-audio-survives-gap/cb81f97b1810/original --strict
```
