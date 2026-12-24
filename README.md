# AgentSim

**[Open the live demo](https://agentsim-rishav.streamlit.app)**

**Someone cuts in while a voice agent is talking. What keeps playing?**

AgentSim answers that for the public [MeetStream bridge](https://github.com/meetstream-ai/meetstream-agent), the program that connects a meeting bot to a realtime speech model. It runs the bridge's real code offline, on a clock that only moves when told to, while a script plays the meeting and the model. It decides when every event happens, accounts for every audio sample, checks 18 rules, and repeats any run exactly.

![Timeline of a recorded run: a participant cuts in at 0 ms, the bridge is told at 80 ms, but with 40 ms blocks and a 50 ms pause after each the clear is only sent at 1105 ms and the old reply is heard until 1115 ms](docs/images/timeline.png)

*A recorded run, not an illustration. The participant starts at 0 ms and the bridge is told at 80 ms. With 40 ms blocks and a 50 ms pause after each, the interruption waits behind queued audio and the old reply goes on for more than a second. With the bridge's default settings it stops after 100 ms.*

Independent project by Rishav Singh. Not affiliated with, or endorsed by, MeetStream or OpenAI.

## What it found

Seven failures in how the bridge handles interruptions, disconnects and session changes. Each was located in the source, reduced to a few events, and removed by a small test repair.

| What happens | When | Events left |
|---|---|---:|
| Every ended session leaves a task waiting forever | always | 6 |
| One failed session start locks the bot out of that channel | the model connection fails once at the start | 7 |
| The agent goes deaf for the rest of the call | the provider hangs up with close code 1001 | 9 |
| A replaced session keeps talking | its audio was still queued | 9 |
| The agent goes mute for the rest of the call | a tool call ends while the control socket is away | 12 |
| Old audio is spoken into the next reply | the control socket drops during a reply | 13 |
| Old audio is spoken by the next session | slow close, quick reconnect and pacing together | 15 |

Run any of them again:

```
uv run --no-sync agentsim replay cases/closed-session-not-recognised/9e77ae6125e7/minimal --strict
```

`cases/index.json` holds the mechanism, source lines, counter-check and limits of each. Things that depend on the platform or on settings are listed there too, but not counted: for example, [the documentation](https://docs.meetstream.ai/guides/websockets/meeting-control-patterns) says that Zoom and Teams stay silent after a clear until `resume_audio` is sent, and the bridge never sends it.

These are failures of commit [`f6a2f94`](https://github.com/meetstream-ai/meetstream-agent/tree/f6a2f9426764c1ea5308818ac59e9b9148362044) under scripted events. How often such events happen in real calls is not known, and no real call was made.

## Try it

Linux on x86-64, [uv](https://docs.astral.sh/uv/) and Git. Setup needs the network once, to fetch locked packages and the bridge; nothing after that does.

```
uv sync --locked --group dev --group analysis
uv run --no-sync agentsim setup --fetch-upstream
uv run --no-sync agentsim demo
```

`demo` runs two cases that differ only in when the participant starts to speak, and prints the times that matter. It takes about two seconds. Then:

```
uv run --no-sync agentsim regress                         # every shipped failure still fails
uv run --no-sync agentsim replay examples/mutant --strict  # a planted fault, record by record
uv run --no-sync agentsim run --scenario S13 --seed 42     # a random case of one scenario
```

To look at recordings instead of running anything:

```
uv venv demo-env --python 3.12
uv pip install --python demo-env/bin/python -r demo/requirements.txt
demo-env/bin/streamlit run demo/streamlit_app.py
```

## How it works

```mermaid
flowchart LR
  P[Scripted meeting] <--> |in-memory WebSockets| B["Real bridge<br/>handlers, pump, buffer"]
  B <--> S["Real SDK session"]
  S <--> M[Scripted model]
  C([Virtual clock]) -.-> P
  C -.-> M
  B ==> T[(Trace)]
  T --> R[18 rules]
  R --> K[Replay and reduction]
```

| Real | Scripted | Modelled |
|---|---|---|
| Both socket handlers, the event pump, batching, resampling, every outbound message; the SDK's session and tool code | who speaks and when, what the model sends, which connection drops | what the meeting platform plays, from its documentation |

When two events may happen in either order, the harness picks one, writes it down, and takes the same one on replay. If the code waits for something the harness cannot name, the run is invalid and proves nothing. More in [architecture](docs/architecture.md).

## The rules

| Group | Obligation |
|---|---|
| Interruptions | the clear is sent promptly; old audio is not kept, not played on, and not sent again; a new reply does not start under someone who is talking |
| Sessions | each is closed once, by its owner; nothing of it runs or speaks afterwards |
| Recovery | after a disconnect, a hang-up or a tool call, people are heard and the next reply is played |
| Inputs | documented audio formats are heard; people are not mistaken for the agent |

A rule answers PASS, FAIL, NA or UNKNOWN. UNKNOWN is common on purpose: the bridge cannot see what was really heard, or what the model remembers. The five properties that MeetStream [describes for meeting agents](https://meetstream.ai/blog/testing-ai-meeting-agents/) are the starting point; [the mapping and all definitions](docs/invariants.md) are written down.

## Does smarter search find more?

No. Three ways to choose the next case were compared: plain **random**, **swarm** (random subsets of the optional events) and **adaptive** (keep cases that behaved in a new way and change them a little, after [FEST](https://www.usenix.org/system/files/conference/nsdi26/nsdi26spring_li_prepub.pdf)). The [protocol](experiments/protocol.md) was fixed first. Each search then had to find known failures again, in 40 paired rounds with equal processor time.

| Average per round | Random | Swarm | Adaptive |
|---|---:|---:|---:|
| Known failures of the bridge, of 7, within 4 CPU seconds | 4.92 | 4.33 | 3.77 |
| Planted faults, of 8, within 1 CPU second each | 7.95 | 7.72 | 7.42 |

Adaptive minus random is −1.15 failures (95% interval −1.43 to −0.88). It stayed behind with five times the budget and at equal numbers of cases. For a small, cheap harness with scenarios that already aim at the weak spots, plain random cases are the better default.

The planted faults test the tests. They are not faults of the bridge. And the study says how fast *known* failures are found again, not how many are left. Details, ablation and limits are in the [report](docs/report.md#7-search-policies-compared).

## Limits

- One commit of one bridge, with a scripted model and a modelled platform. Nothing here measures a real call.
- Not covered: typed chat, text replies, sample tools and tool servers. [What runs](docs/source-audit.md#how-much-of-it-runs) is measured.
- One reviewer, the AI agent that also wrote the harness. The families are not confirmed by MeetStream.
- The scenarios were written after reading the source, so they are good at reaching known trouble. They say little about what is still unknown.
- The pinned bridge uses a provider interface that OpenAI has since retired. See the [source audit](docs/source-audit.md).
- Tested on one kind of machine only.

## What would come next

- One authorised call, to check the playback model and above all the silence after a clear on Zoom and Teams. The [plan](docs/live-validation.md) is written.
- The provider interface that replaced the retired one, once the bridge uses it.
- Scenarios by someone who has not read the source. They would say more about unknown failures than a better search does.

## More

[Report](docs/report.md) · [Reproducing the results](docs/reproducibility.md) · [Scenarios](docs/scenarios.md) · [Study protocol](experiments/protocol.md) · [Publishing and deployment](docs/deployment.md) · [Checking against one real call](docs/live-validation.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md)

## Licence and attribution

**No licence has been chosen for AgentSim yet.** Until its owner adds one, all rights are reserved. You can read it; please ask before reusing it.

The bridge has no licence, so none of its code is in this repository. [Third-party notes](THIRD_PARTY.md).
