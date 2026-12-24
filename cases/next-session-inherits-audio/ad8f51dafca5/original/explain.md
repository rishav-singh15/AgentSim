# S14: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 95 scripted events, platform rule set `meet`, 240 ms blocks, 50 ms pacing

## What failed

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 20 | task.spawn |
| 1635 | task.residual · pump waiting on sdk.queue:1 |

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-2.

| ms | record |
|---:|---|
| 745 | task.spawn |
| 1635 | task.residual · pump waiting on sdk.queue:2 |

**L2-stale-send** — a closed session's pump sends nothing more.
1 message(s) carried audio of a session that had already closed. Category: bridge. Scope: session 1.

| ms | record |
|---:|---|
| 80 | socket.text · control 1 · meeting_ready |
| 520 | model.emit · X · audio |
| 520 | sdk.enqueue · X · audio |
| 520 | bridge.consume · X · audio, control open, 5280 samples staged |
| 520 | helper.call · control 1 |
| 520 | send.attempt · control 1 · sendaudio #5 with X |
| 535 | peer.deliver · control 1 · #5 |
| 535 | queue.add · #5 |
| 780 | render.start · #5 |
| 1075 | model.emit · Y · audio |
| 1075 | sdk.enqueue · Y · audio |
| 1075 | bridge.consume · Y · audio, control open, 5280 samples staged |
| 1075 | helper.call · control 2 |
| 1075 | send.attempt · control 2 · sendaudio #8 with X, ?, Y |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 545 | log · error: [%s] Audio endpoint error: %s |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 2.

| ms | record |
|---:|---|
| 1635 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.

## Run it again

```
uv run --no-sync agentsim replay cases/next-session-inherits-audio/ad8f51dafca5/original --strict
```
