# Architecture

AgentSim runs the public MeetStream bridge, unmodified, inside a process where time does not pass by itself. Everything outside the bridge is scripted; everything the bridge does is recorded.

```mermaid
flowchart LR
  subgraph C[Controller, Python 3.12]
    G[Generator and search policies] --> K[Compiler]
    K --> IPC1[Case]
    IPC2[Trace] --> L[Ledger]
    L --> M[Monitors]
    M --> R[Replay, reduction, review]
  end
  subgraph W[Worker process, no network]
    direction TB
    V[Virtual clock and scheduler]
    P[Scripted meeting platform]
    B["Real bridge: handlers, pump, buffer, resampler"]
    S["Real SDK session"]
    X[Scripted provider]
    P <--> |in-memory WebSockets| B
    B <--> S
    S <--> X
    V -.-> P
    V -.-> X
  end
  IPC1 ==> V
  W ==> IPC2
```

## What is real and what is not

| Part | Status |
|---|---|
| Both socket handlers, `RealtimeMeetingBridge`, its pump, buffer, resampling and outbound messages | real, at the pinned commit |
| `RealtimeRunner`, `RealtimeSession`, tool execution, event mapping | real, the pinned SDK |
| WebSockets between platform and bridge | real Starlette objects over in-memory channels |
| The provider behind the SDK's model interface | scripted |
| Tools | local, deterministic, with a commit ledger |
| Meeting platform and playback | a model of documented rules, with undocumented choices named in the settings |

Integration profiles: **B** is the picture above. **B-lite** replaces the SDK session with a small double and is used only to cross-check B. **T** adds the SDK's own playback tracker for one question. **W** runs the original application on a real server with real sockets over loopback; it is used in tests, and one variant uses the SDK's own OpenAI websocket client against a local server.

## Time

The worker's event loop has a clock that moves only when told to. When every task is waiting and each wait has a known cause, the scheduler releases the next scripted event, or jumps to the next timer. If a task waits on something the harness cannot name, the run is invalid. Events that fall on the same instant and could happen in either order are a *choice*. Choices are drawn from the case's own numbers and recorded, so a replay takes the same ones or stops.

## Evidence

The worker writes one record per observable step: a frame received, an event queued, a buffer changed, a message sent, a socket closed. Probes only watch; tests compare runs with and without them. The controller rebuilds the byte ledger and playback from those records, refuses traces that contradict themselves, and only then applies the [rules](invariants.md).

A sealed case is a directory:

| File | Content |
|---|---|
| `case.json` | the stimulus, complete |
| `choices.jsonl` | every tie and how it was resolved |
| `events.jsonl` | the trace |
| `verdicts.json` | results per obligation |
| `coverage.json`, `media.json` | behavioural features, and how the audio was generated |
| `explain.md` | the case in plain words, with one command to repeat it |
| `manifest.json`, `SHA256SUMS` | versions, environment and checksums |

*Replay* runs the real code again and compares every record. *Rescore* applies today's rules to a recorded trace and executes nothing. *Compare* runs the same stimulus on another checkout. They are separate commands because they prove different things.

## Isolation

The worker starts with an environment built from nothing, so no key or `.env` file can reach it. An audit hook refuses connections, name lookups, subprocesses and new threads, and proves that it does before the first case. On Linux the process also gets a network namespace without interfaces. Upstream files are checked against 29 pinned digests at every start. One run can leave nothing for the next: garbage is collected only between cases, and an aborted run retires its process.

## Search

One generator, three ways to use it. *Random* draws every field anew. *Swarm* switches off a random half of the optional episodes for a slice of the budget. *Adaptive* keeps cases that behaved in a new way and changes the choices that produced them. None of them sees a verdict. See [the report](report.md) for how they compare.

## Source map

| Path | Role |
|---|---|
| `src/agentsim/worker.py` | the isolated run, both halves of it |
| `src/agentsim/runtime/` | virtual clock, scheduler, task registry, guards, named random streams |
| `src/agentsim/bridge/` | loading the pinned code, sockets, scripted provider, probes |
| `src/agentsim/world/` | scenario compiler, audio, platform model, fault points |
| `src/agentsim/evidence/` | trace, ledger, rules, replay, reduction, families, redaction, regression |
| `src/agentsim/search/` | features, policies, campaigns, fixed sweeps, statistics, tables |
| `tests/support/` | independent reference queue, order enumerator, labelled faults, repairs |

Decisions and their alternatives: [real code](adr/001-boundary.md), [virtual clock](adr/002-clock.md), [separate evidence](adr/003-evidence.md), [read-only demo](adr/004-public-demo.md).
