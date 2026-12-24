# S24: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 125 scripted events, platform rule set `meet`, 40 ms blocks, 50 ms pacing

## What failed

**R3-clear** — an interruption event leads to a sent clear within the reaction budget.
The interruption waited behind paced audio (measured 1025 ms, limit 100 ms). Category: bridge. Scope: X@289.

| ms | record |
|---:|---|
| 20 | model.connect |
| 570 | speech.begin · u1 (interrupt) |
| 610 | pcm.receive · audio 1 |
| 610 | model.input |
| 650 | model.recognize |
| 650 | model.emit · X · audio_interrupted |
| 650 | sdk.enqueue · X · audio_interrupted |
| 1675 | bridge.consume · X · audio_interrupted, control open, 0 samples staged |
| 1675 | helper.call · control 1 |
| 1675 | send.attempt · control 1 · interrupt #33 |
| 1675 | send.return · control 1 · #33 |

**R3-yield** — no superseded audio plays past the yield budget.
Superseded audio kept playing for 1115 ms (queued-behind-audio) (measured 1115 ms, limit 250 ms). Category: bridge. Scope: u1.

| ms | record |
|---:|---|
| 80 | socket.text · control 1 · meeting_ready |
| 465 | model.emit · X · audio |
| 465 | sdk.enqueue · X · audio |
| 1625 | bridge.consume · X · audio, control open, 480 samples staged |
| 1625 | helper.call · control 1 |
| 1625 | send.attempt · control 1 · sendaudio #32 with X |

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 20 | task.spawn |
| 2535 | task.residual · pump waiting on sdk.queue:1 |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 2535 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.
- Undecided here: R3-history.

## Run it again

```
uv run --no-sync agentsim replay examples/race/paced-blocks-40 --strict
```
