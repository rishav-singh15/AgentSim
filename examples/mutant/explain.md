# S24: what this case shows

**Synthetic fault M04.** This is not behaviour of the upstream bridge.

- Code under test: the pinned bridge with one labelled fault, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 125 scripted events, platform rule set `meet`, 240 ms blocks, 0 ms pacing

## What failed

**R3-yield** — no superseded audio plays past the yield budget.
Superseded audio kept playing for 340 ms (restart-stale-forward) (measured 340 ms, limit 250 ms). Category: bridge. Scope: u1.

| ms | record |
|---:|---|
| 20 | model.connect |
| 570 | speech.begin · u1 (interrupt) |
| 610 | pcm.receive · audio 1 |
| 610 | model.input |
| 650 | model.recognize |
| 650 | model.emit · X · audio_interrupted |
| 650 | sdk.enqueue · X · audio_interrupted |
| 650 | bridge.consume · X · audio_interrupted, control open, 0 samples staged |
| 650 | helper.call · control 1 |
| 650 | send.attempt · control 1 · sendaudio #9 with X |

**R3-restart** — no superseded audio is queued again after an effective clear.
Audio of the interrupted reply was queued again after the clear. Category: bridge. Scope: X@307.

| ms | record |
|---:|---|
| 20 | model.connect |
| 570 | speech.begin · u1 (interrupt) |
| 610 | pcm.receive · audio 1 |
| 610 | model.input |
| 650 | model.recognize |
| 650 | model.emit · X · audio_interrupted |
| 650 | sdk.enqueue · X · audio_interrupted |
| 650 | bridge.consume · X · audio_interrupted, control open, 0 samples staged |
| 650 | helper.call · control 1 |
| 650 | send.attempt · control 1 · sendaudio #9 with X |
| 670 | peer.deliver · control 1 · #9 |

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 20 | task.spawn |
| 2210 | task.residual · pump waiting on sdk.queue:1 |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 2210 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.
- Undecided here: R3-history.

## Run it again

```
uv run --no-sync agentsim replay examples/mutant --strict
```
