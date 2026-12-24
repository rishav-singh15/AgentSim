# Source audit

What was tested, where it came from, and which outside statements the project relies on. Checked on 23 December 2026.

## The code under test

| Item | Value |
|---|---|
| Repository | [meetstream-ai/meetstream-agent](https://github.com/meetstream-ai/meetstream-agent) |
| Commit | [`f6a2f9426764c1ea5308818ac59e9b9148362044`](https://github.com/meetstream-ai/meetstream-agent/tree/f6a2f9426764c1ea5308818ac59e9b9148362044), 22 November 2026, the newest on `main` when checked (30 commits) |
| Files | 29, each pinned by SHA-256 in `upstream.lock.json` |
| Environment | upstream's own `uv.lock`, installed with `--locked` into a separate environment; Python 3.12 |
| SDK | `openai-agents` 0.2.11; the installed realtime files are byte-identical to tag [`v0.2.11`](https://github.com/openai/openai-agents-python/tree/v0.2.11) |
| Resampling | NumPy interpolation. SciPy is not in the lock, and the worker refuses to start if it appears |
| Upstream's own tests | 14 passed, unchanged, without network |

The checkout is never modified. Every worker start compares all pinned digests and refuses to run on a difference.

## How much of it runs

`scripts/bridge_coverage.py` counts the lines of the bridge that cases execute. For every scenario it runs the plain form and 100 random cases, 3,232 in all, none of them invalid:

| File | What it holds | Lines with code | Executed |
|---|---|---:|---:|
| `app/realtime/pipeline.py` | sessions, pump, buffer, tool counter | 281 | 78% |
| `app/meetstream/ws_handlers.py` | both socket handlers | 91 | 84% |
| `app/meetstream/audio.py` | frame formats and resampling | 47 | 87% |
| `app/meetstream/outbound.py` | every message to the platform | 58 | 100% |

What the cases do not reach in these files: typed chat messages, the meeting's own `interrupt` command, replies in text, the debug page, and error branches that need malformed input. Of `app/agent.py` they run the definition of the agent, but neither its sample tools nor the connection to tool servers. Routes, tokens and the web server are left out because cases connect to the handlers directly. Those run in upstream's own tests and in the nine cases that are repeated on the original app with a real server.

## Rights

The repository has no licence file and no licence in its metadata. Its README calls it open source and suggests that users add a licence. That is not a grant. So this project:

- contains no upstream source, no excerpts and no patches; a test compares every line of this repository with the pinned files;
- fetches the checkout only when the user runs `agentsim setup --fetch-upstream`, or uses one they already have;
- refers to upstream code by file and line number.

If the maintainers add a licence, this can be simplified.

## Two facts about the pinned revision

**The provider protocol it uses has been retired.** The bridge selects no model, so the SDK's default applies: `gpt-4o-realtime-preview` with the beta header. OpenAI's [deprecation page](https://developers.openai.com/api/docs/deprecations) lists that model as shut down on 7 May 2026 and the beta interface on 12 May 2026. The pinned bridge therefore probably cannot talk to the hosted service today. This was not tried. It does not change the results here, which concern the bridge's own logic with a scripted provider, but a live test would need an updated SDK first.

**Two SDK behaviours have changed since.** A session's event iterator now ends when the session is closed ([0.17.1](https://github.com/openai/openai-agents-python/releases/tag/v0.17.1)), and audio that arrives after an interruption is now discarded ([0.19.3](https://github.com/openai/openai-agents-python/releases/tag/v0.19.3)). An upgrade should remove the stranded-pump family and the late-audio challenge described in the [report](report.md). That was not tested.

## Outside statements used

| Statement | Source | Used for |
|---|---|---|
| Zoom and Teams hold audio after `interrupt` until `resume_audio`; Meet does not | [Meeting control](https://docs.meetstream.ai/guides/websockets/meeting-control-patterns) | playback rules per platform |
| On Meet, commands sent before `meeting_ready` are dropped | same page | S20 |
| Audio arrives as type `0x01` at 48 kHz, or as `0x04` with a rate field | [Audio streaming](https://docs.meetstream.ai/guides/websockets/real-time-audio-streaming) | S19 |
| A server close with code 1008 or 1011 is treated as an agent failure | same pages | severity of refused reconnects |
| A bot has one session, torn down when both sockets have disconnected | upstream README, "session lifecycle" | L1, L3 |
| Five properties an agent should have, and simulation as a direction | [Testing AI Meeting Agents at Scale](https://meetstream.ai/blog/testing-ai-meeting-agents/), 9 December 2026 | the questions asked |
| A realtime session lasts at most 60 minutes | [OpenAI guide](https://developers.openai.com/api/docs/guides/realtime-conversations) | context for provider hang-ups |
| Close code 1001 means the endpoint is going away, such as a server going down | [RFC 6455, 7.4.1](https://datatracker.ietf.org/doc/html/rfc6455#section-7.4.1) | S21 |

## Not documented, as far as could be found

Each of these is a named setting or a separate scenario, never a silent assumption.

- What the platform does with queued audio when the control connection drops.
- How long a device keeps playing after a clear.
- Whether the provider can send audio of a reply after it has reported an interruption.
- Which close code the provider uses when a session reaches its time limit, or during a restart. Public reports confirm that sessions end at the limit; none that was found names the code.
- How often control connections drop during calls.

## Measured instead of assumed

Two details of the pinned `websockets` client matter and were measured against a local server:

| Provider side | SDK reader | Every later send raises | Bridge resets the session |
|---|---|---|---|
| closes with 1000 | ends silently | "received 1000 (OK)…" | yes |
| closes with 1001 | ends silently | "received 1001 (going away)…" | **no** |
| closes with 1008 or 1011 | raises, becomes an exception event | the same error again | yes, through that event |
| vanishes | raises, becomes an exception event | "no close frame received or sent" | yes, through that event |

After a connection is dead, closing it returns at once, and two callers closing a live connection finish together. The scripted provider follows both. `tests/integration/test_asgi.py` repeats the table with the real bridge and the SDK's real client.
