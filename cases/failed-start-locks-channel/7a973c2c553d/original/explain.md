# S23: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 49 scripted events, platform rule set `meet`, 240 ms blocks, 0 ms pacing

## What failed

**L2-registry** — a socket whose handler has ended is not registered.
The handler ended but its socket stayed registered; 1 reconnect(s) were refused. Category: bridge. Scope: control 1.

| ms | record |
|---:|---|
| 300 | socket.bind · control 2 · refused |

**L3-recover** — a viable new reply is heard within the recovery budget.
No sample of the new reply was played (dead-socket). Category: bridge. Scope: Y1.

| ms | record |
|---:|---|
| 280 | socket.accept · control 2 |
| 480 | speech.begin · u1 (turn) |
| 800 | pcm.receive · audio 1 |
| 800 | model.input |
| 1090 | model.emit · Y1 · audio |
| 1090 | sdk.enqueue · Y1 · audio |
| 1090 | bridge.consume · Y1 · audio, control open, 5280 samples staged |
| 1090 | helper.call · control 1 |
| 1090 | send.attempt · control 1 · sendaudio #2 with Y1 |
| 1090 | send.error · control 1 |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 1280 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.
- Undecided here: L1-context, L1-task.

## Run it again

```
uv run --no-sync agentsim replay cases/failed-start-locks-channel/7a973c2c553d/original --strict
```
