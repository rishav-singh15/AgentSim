# S21: what this case shows

- Code under test: the pinned bridge, unmodified, profile B
- Model events are scripted. Playback is a model of the platform, not a recording.
- Stimulus: 139 scripted events, platform rule set `meet`, 240 ms blocks, 50 ms pacing

## What failed

**L1-task** — the pump of a closed session ends by itself.
The pump still waits on the queue of a session that has closed. Category: bridge. Scope: pump-1.

| ms | record |
|---:|---|
| 20 | task.spawn |
| 1545 | task.residual · pump waiting on sdk.queue:1 |

**L3-listen** — after a provider hang-up, received speech reaches a new session.
25 frames arrived after the provider hung up and none reached a live session. Category: bridge. Scope: u1@310.

| ms | record |
|---:|---|
| 80 | socket.text · control 1 · meeting_ready |
| 665 | speech.begin · u1 (turn) |
| 725 | pcm.receive · audio 1 |

**L5-cause** — a normal hang-up is not reported as an error.
A normal hang-up was logged as RuntimeError. Category: bridge. Scope: audio 1.

| ms | record |
|---:|---|
| 1545 | log · error: [%s] Audio endpoint error: %s |

## What it cannot say

- Whether a real provider produces this event order, or how often it happens in calls.
- What a participant actually heard: playback here is modelled.

## Run it again

```
uv run --no-sync agentsim replay cases/closed-session-not-recognised/9e77ae6125e7/original --strict
```
