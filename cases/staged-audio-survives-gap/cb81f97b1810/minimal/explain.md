# S13: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 13 scripted events, platform rule set `meet`, 240 ms blocks, 0 ms pacing

## What failed

**R3-stage** — audio staged for a superseded reply is never sent afterwards.
5280 samples staged before the reply was superseded were sent later. Category: bridge. Scope: X@38.

| ms | record |
|---:|---|
| 25 | model.connect |
| 394 | socket.accept · control 2 |
| 396 | speech.begin · u1 (interrupt) |
| 417 | pcm.receive · audio 1 |
| 417 | model.input |
| 417 | model.recognize |
| 427 | model.emit · Y · audio |
| 427 | sdk.enqueue · Y · audio |
| 427 | bridge.consume · Y · audio, control open, 5280 samples staged |
| 427 | helper.call · control 2 |
| 427 | send.attempt · control 2 · sendaudio #4 with X, ?, Y |

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 25 | task.spawn |
| 797 | task.residual · pump waiting on sdk.queue:1 |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 797 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.
- Undecided here: R3-history.

## Run it again

```
uv run --no-sync agentsim replay cases/staged-audio-survives-gap/cb81f97b1810/minimal --strict
```
