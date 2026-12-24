# Report

AgentSim 0.1.0, 23 December 2026. Written for Rishav Singh by an AI agent that also built the harness, planted the faults and reviewed the findings. Nobody else has reviewed it yet, and MeetStream has not seen it.

## Summary

AgentSim runs the public MeetStream bridge (commit `f6a2f94`) and the SDK session it uses, unmodified, on a virtual clock, while scripts play the meeting and the speech model. Every run can be repeated record by record.

**Findings.** Seven failures in how the bridge handles disconnects, provider hang-ups, failed starts and session changes. The two with the largest effect: after a hang-up with close code 1001 nobody in the meeting is heard any more, and after one failed session start the bot cannot reconnect on that channel. Each failure is located in the source, reduced to between 6 and 15 scripted events, and removed by a small test repair.

**Search.** In a study with a protocol fixed beforehand, feedback-guided search found *fewer* of these failures than plain random search in the same processor time: 3.77 against 4.92 of 7 per block (difference −1.15, 95% interval −1.43 to −0.88, 40 paired blocks). It also covered less behaviour and noticed planted faults later. Four reduced versions of the policy did no better, so mutating earlier cases is the likely cause, not the way they are scored.

**Pacing.** With 40 ms blocks and a 50 ms pause after each, an interruption can wait 1.2 seconds behind queued audio. The bridge's default settings are not affected.

**Not shown.** No real call was made. The provider's events are scripted and playback is modelled, so how often these situations occur, and what people would have heard, is unknown. All seven failures were found and reviewed by the agent that wrote the harness.

## 1. The question

A voice agent in a meeting produces speech faster than it is spoken. At any moment part of its answer is waiting: in the SDK's queue, in the bridge's buffer, on a socket, or at the meeting platform. When a participant starts to talk, all of it has to go, in the right order, while connections may be dropping. Whether that works depends on orderings that are hard to provoke in a live call and impossible to repeat.

MeetStream describes [five properties](https://meetstream.ai/blog/testing-ai-meeting-agents/) an agent should have and names simulation as a way to test them. Its public [bridge](https://github.com/meetstream-ai/meetstream-agent) is small enough to be run whole. So the question has two parts:

1. Which orderings make the unmodified bridge break an obligation that its own code or documentation states?
2. Does a search that learns from behaviour reach those orderings sooner than plain random testing?

## 2. Earlier work, and what is different here

**FEST** ([Li, Desai and Padhye, NSDI 2026](https://www.usenix.org/system/files/conference/nsdi26/nsdi26spring_li_prepub.pdf)) is the model for the adaptive policy. It tests distributed designs written in P. It records the random integers that produced a schedule, changes a few of them, and keeps schedules whose order of events differs from what was seen before, scored by how far they satisfy a scenario. The authors report better coverage on most of 94 test cases and lower coverage on some, partly because feedback costs time.

AgentSim borrows the idea of mutating generating choices and rewarding unusual behaviour. It is not a replication, and the differences matter:

| | FEST | Here |
|---|---|---|
| Subject | designs in P, any enabled machine may run next | real Python code; only stimuli, ties and faults are chosen |
| Similarity | order of event types per receiver | that, plus state transitions, a few cross-stream orders and binned time gaps |
| Mutation | of the integers behind a schedule | of named fields: a time, a size, a tie, an episode |
| Exploration | feedback on top of a schedule generator | the same, plus 20% fresh random cases and a corpus of at most 128 |
| Guarantees | those of the generator below it | none |

**[Swarm testing](https://agroce.github.io/issta12.pdf)** (Groce and others, ISSTA 2012) switches features off at random, because some features hide others. It is the second baseline. **[CHESS](https://www.microsoft.com/en-us/research/wp-content/uploads/2016/02/tr-2007-149.pdf)** controls threads at blocking calls; here the event loop is controlled instead. **[FoundationDB](https://apple.github.io/foundationdb/testing.html)** and **[TigerBeetle](https://docs.tigerbeetle.com/concepts/safety/)** simulate whole systems built for it; the bridge was not, so only its edges are replaced. The reducer follows **[delta debugging](https://www.st.cs.uni-saarland.de/publications/files/zeller-tse-2002.pdf)** (Zeller and Hildebrandt, 2002) on causal groups instead of characters. The design of the comparison follows **[Klees and others](https://arxiv.org/pdf/1808.09700)**: many repetitions, a fair baseline, and causes counted instead of crashes.

## 3. What runs

The [architecture](architecture.md) and [source audit](source-audit.md) have the details. In short: both socket handlers, the event pump, batching, resampling and every outbound message are the bridge's own, and so are the SDK's session and tool code. The provider and the meeting are scripts. Playback is a model of the platform's documentation. The clock moves only when every task is waiting for something the harness can name. A sample of 3,232 cases executes 78% to 100% of the lines in the four files that matter here; [what is left out](source-audit.md#how-much-of-it-runs) is listed.

A bot's session, as the code intends it:

```mermaid
stateDiagram-v2
  [*] --> Empty
  Empty --> Starting: first channel is ready
  Starting --> Active: provider connected
  Starting --> Failed: provider refused
  Active --> Active: one channel lost or bound
  Active --> Closing: last channel gone, pump ended, or dead send noticed
  Closing --> Empty: provider connection closed
  Failed --> Empty: channel released
  Empty --> [*]
```

Five of the seven findings are about an arrow in this picture. After *Failed* the channel is not released. *Closing* leaves the pump running: it waits forever, may go on speaking, and may stage audio for the next session. A dead send is not always noticed.

Playback at the platform, as documented:

```mermaid
stateDiagram-v2
  [*] --> Joining
  Joining --> Ready: admitted
  Ready --> Playing: audio
  Playing --> Ready: queue empty, or clear on Meet
  Playing --> Held: clear on Zoom or Teams
  Ready --> Held: clear on Zoom or Teams
  Held --> Ready: resume_audio
```

## 4. How a result could be wrong

| Threat | What is done about it |
|---|---|
| Another version, or a patched one, is tested | 29 source digests are compared at every worker start; the checkout is never written to |
| Real time or a real connection leaks in | the clock is virtual, sockets, subprocesses and threads are refused, and the worker proves that before its first case |
| Something is waiting that the harness does not control | the run is invalid; it is never counted as clean |
| Probes change what they observe | the same cases are run with and without probes; commands, audio and end state are identical. Probes cost 13 to 16% of processor time (three measurements, 400 cases each), which every search pays alike |
| One case influences the next | order of cases reversed, fresh processes, aborted runs in between: digests unchanged |
| The script acts late or early | an independent calculation of the due time for more than 10,000 scripted actions; all on time |
| The scripted provider behaves unlike the real client | its hang-ups were measured on the SDK's own websocket client and then copied |
| Audio is attributed to the wrong reply | samples identify their reply; a separate byte ledger must agree, or the trace is refused |
| The playback model is wrong in the harness | a second implementation, written separately, computes the same spans |
| The in-memory sockets differ from real ones | nine cases on the original app and a real server send byte-identical messages |
| Rules share their mistake with the faults | rules never see fault labels; each rule has hand-written passing, failing and undecidable traces |
| A family is a misreading | counter-checks: a twin without the trigger, and a repair that removes it |

Checks of this kind found mistakes in the harness itself, and those are worth knowing about. Unread exceptions from an aborted run surfaced in the next one, until garbage collection was moved between cases. The scripted provider first raised the wrong error after an abnormal loss; measuring the real client corrected it, and that measurement is how the finding about close code 1001 was made. A connection that became ready after its own drop was briefly counted as healthy, which produced a false failure.

## 5. One case by hand

The recording in the README, `examples/race/paced-blocks-40`, can be recomputed with a pencil. Times are in milliseconds from the start of the run.

| Step | Calculation | Recorded |
|---|---|---:|
| The provider sends 1,200 ms of speech as 20 ms chunks, one every 5 ms, starting at 170 | first block of 40 ms is complete at 170 + 5 | 175 |
| The bridge sends a block, then pauses 50 ms. There are 1,200 / 40 = 30 blocks | last block leaves at 175 + 29 × 50 | 1,625 |
| The participant starts to speak | 570 | 570 |
| One 20 ms frame, 20 ms on the link, 40 ms until the provider notices | 570 + 20 + 20 + 40 | 650 |
| The interruption waits in the same queue as the audio, so it is handled after the last pause | 175 + 30 × 50 | 1,675 |
| Clear sent, counted from the start of speech | 1,675 − 570 | 1,105 |
| Last old block arrives after 20 ms and plays for 40 ms | 1,625 + 20 + 40 − 570 | 1,115 |

The bridge knew at 650 and acted at 1,675. The difference is the pause, applied to audio that nobody wanted any more. Pacing is off by default.

## 6. The bridge under test

### 6.1 Seven counted failures

Counted means: local to the bridge and its SDK, found in the source, reproduced from a cold start, reduced, and removed by one repair. They were found during development and reviewed before the study. `cases/index.json` has the full record of each, `cases/<family>/` the evidence.

| Family | Mechanism | Another explanation, and why it was rejected |
|---|---|---|
| **pump-outlives-session** | The pump waits on the SDK's queue. In this SDK version closing the session does not end that wait, and the bridge does not cancel the task. | The harness stopped too early? The queue belongs to a closed session and nothing writes to it any more. |
| **failed-start-locks-channel** | A socket is registered before the session is started. If the start fails, the handler ends without clearing it, and every reconnect is refused with code 1008. | An effect of in-memory sockets? The same happens on a real server: three of three reconnects refused. |
| **closed-session-not-recognised** | After a failed send the bridge looks for three phrases in the error text. The text for close code 1001 has none of them, and the SDK's reader ends silently for that code. The dead session stays. | A wrong idea of the provider? The error texts were measured with the SDK's real client against a local server. |
| **old-pump-speaks-after-close** | Closing a session does not stop its pump. What is queued there is sent on the current control socket. | Was it already on its way? No: these sends start after the session was closed. |
| **tool-gap-mutes-agent** | A counter goes up when a tool starts and down when it ends, but only while a control socket exists. If the end falls into a gap, all later audio is discarded. | Meant as protection? The comment there describes the counter as covering the call itself. |
| **staged-audio-survives-gap** | Staged audio is dropped or flushed only while a control socket exists. After a gap the rest of the old reply is joined to the next one. | Late audio from the provider? The bytes were staged before the interruption. |
| **next-session-inherits-audio** | Closing clears the buffer, then waits for the provider. The old pump stages more audio during that wait, and the next session sends it. | Late audio again? It belongs to the closed session and leaves on the new one. |

### 6.2 Seen and not counted

| What | Why it is not counted |
|---|---|
| On Zoom and Teams nothing is heard after the first clear, because `resume_audio` is never sent | Follows from the platform's documentation, not observed on a platform. If the documentation is right, this matters more than everything above |
| With pacing on, the clear waits behind queued audio | Depends on a setting that is off by default, and on a time limit chosen here |
| Frames of type `0x04` are ignored | A documented format the bridge does not read. Whether it is sent to this bridge is not known |
| People whose name contains "ai" or "bot" are ignored | The default name filter is a substring match. It is configuration, though a surprising one |
| Audio generated before admission is lost | Documented for Meet; nothing was observed on a platform |
| The SDK asks the provider to keep more of a reply than was played | The request is visible, what the provider keeps is not |
| Late chunks of an interrupted reply are sent on | It is not known whether a provider sends them |
| A normal hang-up is logged as an error | A nuisance in the log |

### 6.3 What happens when the causes are removed

The same random cases ran on the unmodified bridge and with small repairs switched on in the test environment. The repairs are not proposed patches. They test the explanations.

<!-- tables:repairs -->
#### Counted families: cases that show them, unmodified → changed

| Family | `repair:all`, 6,000 cases | `repair:P1`, 2,000 cases | `repair:P2`, 2,000 cases | `repair:P3`, 2,000 cases | `repair:P4`, 2,000 cases |
|:---|---:|---:|---:|---:|---:|
| pump-outlives-session | 5547 → 0 | 1847 → 1847 | 1840 → 1968 | 1848 → 0 | 1848 → 1852 |
| staged-audio-survives-gap | 409 → 0 | 127 → 0 | 142 → 142 | 133 → 133 | 131 → 131 |
| failed-start-locks-channel | 333 → 0 | 111 → 111 | 111 → 0 | 111 → 111 | 111 → 111 |
| closed-session-not-recognised | 53 → 0 | 18 → 18 | 15 → 15 | 16 → 16 | 17 → 0 |
| tool-gap-mutes-agent | 34 → 0 | 8 → 0 | 6 → 6 | 10 → 10 | 10 → 10 |
| old-pump-speaks-after-close | 12 → 0 | 9 → 9 | 4 → 4 | 4 → 0 | 3 → 12 |
| next-session-inherits-audio | – | 1 → 1 | – | – | 1 → 1 |
<!-- end tables -->

P1 keeps the buffer and the tool counter in order without a control socket. P2 releases a channel when its session fails to start. P3 stops the pump when its session closes. P4 recognises a closed connection by its type instead of its text.

With all four, none of the seven failures appears in 6,000 cases. Each single repair removes the failures it was written for and no other. Two numbers rise, and both follow from the repairs: a channel that is released can start a session, which then ends and leaves its pump (P2), and a dead session that is recognised is replaced, so its old pump talks into the new one (P4).

The rarest failure did not occur in the samples for P3. Its finds in the campaigns fill that gap. Every case that a campaign was credited with was run again afterwards: 2,250 different runs on the bridge, 25 credited finds of the rarest failure among them. All gave the identical trace, and all lost the failure when its repair was switched on.

## 7. Search policies compared

The [protocol](../experiments/protocol.md) was written and committed before the first block. All arms share one generator, the same first cases and the same processor time, and none sees a verdict. The unit is a block.

### 7.1 Families found (H1) and behaviour covered (H2)

<!-- tables:study -->
#### Effort: 40 blocks, 20 CPU s per arm and block

| Arm | Attempts | Valid | Invalid | Time-bounded | CPU s | Overrun s | Cases per CPU s | Policy share | Wall s |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| random | 31,174 | 31,174 | 0 | 198 | 800 | 2.2 | 39.0 | 0.3% | 799 |
| swarm | 31,889 | 31,889 | 0 | 187 | 800 | 2.1 | 39.9 | 0.3% | 798 |
| adaptive | 27,698 | 27,698 | 0 | 153 | 800 | 2.8 | 34.6 | 7.2% | 799 |

#### Families found within 4 CPU s

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| families, adaptive minus random | 3.77 | 4.92 | -1.15 | -1.43 to -0.88 | 1/8/31 | <0.0001 |

#### Each family: blocks out of 40 that found it by 4 CPU s → by 20 CPU s, and mean CPU s to find it (misses count as 20)

| Family | random: blocks | swarm: blocks | adaptive: blocks | random: mean CPU s | swarm: mean CPU s | adaptive: mean CPU s |
|:---|---:|---:|---:|---:|---:|---:|
| pump-outlives-session | 40 → 40 | 40 → 40 | 40 → 40 | 0.09 | 0.09 | 0.09 |
| failed-start-locks-channel | 40 → 40 | 40 → 40 | 40 → 40 | 0.33 | 0.33 | 0.34 |
| staged-audio-survives-gap | 40 → 40 | 40 → 40 | 38 → 40 | 0.62 | 0.57 | 0.90 |
| closed-session-not-recognised | 35 → 40 | 33 → 40 | 13 → 33 | 1.94 | 2.00 | 8.43 |
| tool-gap-mutes-agent | 20 → 40 | 8 → 33 | 8 → 22 | 5.48 | 10.37 | 13.00 |
| old-pump-speaks-after-close | 22 → 36 | 12 → 29 | 12 → 21 | 5.99 | 11.32 | 12.87 |
| next-session-inherits-audio | 0 → 2 | 0 → 3 | 0 → 1 | 19.96 | 19.68 | 19.67 |

#### Mean number of families by budget

| CPU s per arm and block | random | swarm | adaptive |
|:---|---:|---:|---:|
| 2 | 4.17 | 3.98 | 3.50 |
| 4 | 4.92 | 4.33 | 3.77 |
| 5 | 5.12 | 4.50 | 3.95 |
| 10 | 5.55 | 5.03 | 4.38 |
| 20 | 5.95 | 5.62 | 4.92 |

#### Behaviour covered at 20 CPU s, distinct within a block

| Kind of feature | random | swarm | adaptive |
|:---|---:|---:|---:|
| cross | 28 | 27 | 26 |
| order | 217 | 208 | 206 |
| timelines | 714 | 701 | 451 |
| timing | 62 | 61 | 54 |
| transition | 1,783 | 1,415 | 1,264 |

#### Sensitivity of the primary result, adaptive minus random

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| same elapsed time (1 s per stratum) | 3.77 | 4.92 | -1.15 | -1.43 to -0.88 | 1/8/31 | <0.0001 |
| same number of valid cases (24 per stratum) | 3.58 | 4.22 | -0.65 | -0.97 to -0.35 | 4/13/23 | 0.0006 |

#### Exploratory

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| area under the discovery curve, adaptive minus random | 4.24 | 5.28 | -1.04 | -1.27 to -0.81 | 5/0/35 | <0.0001 |
| families at the full budget, adaptive minus random | 4.92 | 5.95 | -1.02 | -1.30 to -0.75 | 1/10/29 | <0.0001 |
<!-- end tables -->

**Adaptive search did worse.** Within 4 CPU seconds it found 3.77 of the seven families per block, random search 4.92. The difference is −1.15 (95% interval −1.43 to −0.88). Adaptive search was ahead in 1 block, level in 8 and behind in 31. H1 fails, and in the opposite direction.

This does not hang on one choice. With five times the budget the difference is −1.02. After the same number of cases it is −0.65, so the time spent on feedback explains only a part of it. H2 points the same way: in 20 CPU seconds adaptive search covered 1,264 distinct state transitions per block against 1,783, and 206 event orders against 217.

*A likely reason.* Three families make almost all of the difference. Each needs one or two particular settings from a short list, at about the right time: close code 1001, a pause and a hang-up, a tool call and a disconnect. A fresh draw has a fair chance at every setting, every time. A mutated case keeps most of its parent's. The coverage fits this: adaptive search ran 11% fewer cases but saw 37% fewer distinct timelines. The explanation was not tested on its own.

Swarm search lies in between. Switching episodes off hides failures that need two of them together. The one that needs a tool call *and* a disconnect was found by 4 CPU seconds in 8 of 40 blocks, against 20 for random search.

`next-session-inherits-audio` needs a pause, a slow close and a quick reconnect together, and turned up in only 6 of the 120 arm-blocks. Section 7.5 gives it more time.

None of the 90,761 cases was invalid, and 538 reached the time bound. They showed 44 different failure signatures. All of them belong to families that had been reviewed before the study, so it brought no new kind of failure.

### 7.2 Planted faults (H3)

Eight faults were planted one at a time. They are a test of the tests: their rates say nothing about defects in the bridge.

<!-- tables:mutants -->
#### Effort: 40 blocks, up to 5 CPU s per arm, block and fault

| Arm | Attempts | Valid | Invalid | Time-bounded | CPU s | Overrun s | Cases per CPU s | Policy share | Wall s |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| random | 1,366 | 1,366 | 0 | 5 | 44 | 0.0 | 30.9 | 0.1% | 44 |
| swarm | 2,319 | 2,319 | 0 | 6 | 65 | 0.0 | 35.6 | 0.2% | 65 |
| adaptive | 3,220 | 3,220 | 0 | 13 | 89 | 0.0 | 36.0 | 2.5% | 89 |

#### Each planted fault: blocks out of 40 that detected it by 1 CPU s → by 5 CPU s, and mean CPU s to detect it (misses count as 5)

| Fault | random: blocks | swarm: blocks | adaptive: blocks | random: mean CPU s | swarm: mean CPU s | adaptive: mean CPU s |
|:---|---:|---:|---:|---:|---:|---:|
| M06 | 40 → 40 | 40 → 40 | 40 → 40 | 0.06 | 0.06 | 0.08 |
| M05 | 40 → 40 | 40 → 40 | 40 → 40 | 0.08 | 0.08 | 0.08 |
| M01 | 40 → 40 | 40 → 40 | 40 → 40 | 0.10 | 0.10 | 0.10 |
| M02 | 40 → 40 | 40 → 40 | 40 → 40 | 0.10 | 0.09 | 0.10 |
| M04 | 40 → 40 | 40 → 40 | 40 → 40 | 0.10 | 0.10 | 0.10 |
| M03 | 40 → 40 | 40 → 40 | 40 → 40 | 0.13 | 0.12 | 0.16 |
| M08 | 40 → 40 | 40 → 40 | 32 → 40 | 0.21 | 0.24 | 0.65 |
| M07 | 38 → 40 | 29 → 40 | 25 → 40 | 0.34 | 0.83 | 0.97 |

#### Exploratory

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| labelled faults, swarm minus random | 7.72 | 7.95 | -0.23 | -0.38 to -0.07 | 1/29/10 | 0.0117 |
| mean CPU s to detect a fault, adaptive minus random | 0.28 | 0.14 | +0.14 | 0.10 to 0.19 | 34/0/6 | <0.0001 |
<!-- end tables -->

Six of the eight faults are nearly always caught by the first cases, which all arms share, so they cannot tell the arms apart. M07 and M08 can. Every arm found both in every block within 5 CPU seconds, but adaptive search needed longest. Within 1 CPU second per fault it detected 7.42 of the eight on average, random search 7.95: a difference of −0.53 (95% interval −0.72 to −0.33), with no block in its favour. H3 fails as well.

### 7.3 The secondary comparisons, corrected together

<!-- tables:secondary -->
| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p | p, Holm |
|:---|---:|---:|---:|---:|---:|---:|---:|
| families, adaptive minus swarm | 3.77 | 4.33 | -0.55 | -0.85 to -0.25 | 7/9/24 | 0.0027 | 0.0027 |
| families, swarm minus random | 4.33 | 4.92 | -0.60 | -0.90 to -0.33 | 5/12/23 | 0.0003 | 0.0007 |
| labelled faults, adaptive minus random | 7.42 | 7.95 | -0.53 | -0.72 to -0.33 | 0/22/18 | <0.0001 | <0.0001 |
| order features at the full budget, adaptive minus random | 206.35 | 217.20 | -10.85 | -13.30 to -8.35 | 2/2/36 | <0.0001 | <0.0001 |
| transition features at the full budget, adaptive minus random | 1,264.08 | 1,783.33 | -519.25 | -548.05 to -489.82 | 0/0/40 | <0.0001 | <0.0001 |
<!-- end tables -->

All five differences are clear after correction, and in each of them the more elaborate policy comes out behind. The p-values rest on the assumption that the two labels of a pair could be swapped if there were no difference.

### 7.4 Which part of the adaptive policy matters

<!-- tables:ablation -->
#### Effort: 10 blocks, 20 CPU s per arm and block

| Arm | Attempts | Valid | Invalid | Time-bounded | CPU s | Overrun s | Cases per CPU s | Policy share | Wall s |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| random | 7,578 | 7,578 | 0 | 42 | 200 | 0.5 | 37.9 | 0.3% | 200 |
| adaptive | 6,509 | 6,509 | 0 | 44 | 200 | 0.7 | 32.5 | 7.1% | 200 |
| flat-progress | 6,669 | 6,669 | 0 | 25 | 200 | 0.7 | 33.3 | 7.2% | 200 |
| no-novelty | 6,847 | 6,847 | 0 | 71 | 200 | 0.6 | 34.2 | 9.1% | 200 |
| no-timing | 6,728 | 6,728 | 0 | 60 | 200 | 0.8 | 33.6 | 6.6% | 200 |
| uniform-parent | 6,664 | 6,664 | 0 | 45 | 200 | 0.7 | 33.3 | 6.5% | 200 |

#### Families found within 4 CPU s

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| families, adaptive minus random | 3.50 | 5.30 | -1.80 | -2.30 to -1.40 | 0/0/10 | 0.0020 |

#### Each family: blocks out of 10 that found it by 4 CPU s → by 20 CPU s

| Family | random: blocks | adaptive: blocks | flat-progress: blocks | no-novelty: blocks | no-timing: blocks | uniform-parent: blocks |
|:---|---:|---:|---:|---:|---:|---:|
| pump-outlives-session | 10 → 10 | 10 → 10 | 10 → 10 | 10 → 10 | 10 → 10 | 10 → 10 |
| failed-start-locks-channel | 10 → 10 | 10 → 10 | 10 → 10 | 10 → 10 | 10 → 10 | 10 → 10 |
| staged-audio-survives-gap | 10 → 10 | 9 → 10 | 8 → 10 | 9 → 10 | 10 → 10 | 9 → 10 |
| closed-session-not-recognised | 9 → 10 | 4 → 10 | 7 → 10 | 7 → 9 | 3 → 9 | 4 → 10 |
| old-pump-speaks-after-close | 9 → 10 | 0 → 7 | 0 → 6 | 0 → 2 | 1 → 7 | 3 → 5 |
| tool-gap-mutes-agent | 5 → 10 | 2 → 8 | 4 → 7 | 3 → 6 | 2 → 6 | 3 → 6 |
| next-session-inherits-audio | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 |

#### Mean number of families by budget

| CPU s per arm and block | random | adaptive | flat-progress | no-novelty | no-timing | uniform-parent |
|:---|---:|---:|---:|---:|---:|---:|
| 2 | 4.30 | 3.30 | 3.60 | 3.40 | 3.30 | 3.30 |
| 4 | 5.30 | 3.50 | 3.90 | 3.90 | 3.60 | 3.90 |
| 5 | 5.40 | 4.00 | 4.00 | 4.10 | 3.70 | 3.90 |
| 10 | 5.80 | 4.90 | 4.70 | 4.60 | 4.50 | 4.70 |
| 20 | 6.00 | 5.50 | 5.30 | 4.70 | 5.20 | 5.10 |

#### Behaviour covered at 20 CPU s, distinct within a block

| Kind of feature | random | adaptive | flat-progress | no-novelty | no-timing | uniform-parent |
|:---|---:|---:|---:|---:|---:|---:|
| cross | 28 | 27 | 26 | 26 | 26 | 26 |
| order | 218 | 205 | 208 | 204 | 203 | 203 |
| timelines | 694 | 429 | 432 | 423 | 439 | 424 |
| timing | 62 | 55 | 56 | 54 | 57 | 54 |
| transition | 1,762 | 1,253 | 1,246 | 1,230 | 1,244 | 1,224 |

#### Exploratory

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| area under the discovery curve, adaptive minus random | 4.47 | 5.43 | -0.97 | -1.27 to -0.74 | 0/0/10 | 0.0020 |
| families at the full budget, adaptive minus random | 5.50 | 6.00 | -0.50 | -0.80 to -0.20 | 0/5/5 | 0.0625 |
| families, flat-progress minus adaptive | 3.90 | 3.50 | +0.40 | -0.20 to 1.00 | 5/3/2 | 0.3594 |
| families, no-novelty minus adaptive | 3.90 | 3.50 | +0.40 | 0.00 to 0.80 | 5/4/1 | 0.2188 |
| families, no-timing minus adaptive | 3.60 | 3.50 | +0.10 | -0.20 to 0.40 | 2/7/1 | 1.0000 |
| families, uniform-parent minus adaptive | 3.90 | 3.50 | +0.40 | -0.30 to 1.20 | 4/3/3 | 0.4688 |
| transition features, flat-progress minus adaptive | 1,245.80 | 1,252.90 | -7.10 | -66.20 to 57.50 | 5/0/5 | 0.8398 |
| transition features, no-novelty minus adaptive | 1,229.70 | 1,252.90 | -23.20 | -87.10 to 36.90 | 5/0/5 | 0.5117 |
| transition features, no-timing minus adaptive | 1,243.80 | 1,252.90 | -9.10 | -56.40 to 27.60 | 6/0/4 | 0.7773 |
| transition features, uniform-parent minus adaptive | 1,224.10 | 1,252.90 | -28.80 | -62.60 to 2.00 | 3/0/7 | 0.1309 |
<!-- end tables -->

Ten blocks, exploratory. *uniform-parent* ignores the scores when it picks what to mutate, *no-timing* leaves time gaps out of the comparison, *flat-progress* ignores how far a scenario got, and *no-novelty* keeps every case and picks among them evenly, which amounts to mutation without feedback.

All five versions stay between 3.5 and 3.9 families in 4 CPU seconds, where random search finds 5.3. None differs clearly from the full policy. So the scoring is not what holds the policy back, and it does not help either. What the five have in common is that four of five cases are edited copies of earlier ones. That fits the explanation in 7.1.

### 7.5 More time on the rarest failure

<!-- tables:deep -->
#### Effort: 20 blocks, 30 CPU s per arm and block

| Arm | Attempts | Valid | Invalid | Time-bounded | CPU s | Overrun s | Cases per CPU s | Policy share | Wall s |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| random | 30,619 | 30,619 | 0 | 105 | 600 | 0.2 | 51.0 | 0.4% | 597 |
| swarm | 30,344 | 30,344 | 0 | 61 | 600 | 0.2 | 50.6 | 0.4% | 597 |
| adaptive | 22,701 | 22,701 | 0 | 159 | 600 | 0.4 | 37.8 | 14.6% | 597 |

#### Families found within 30 CPU s

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| families, adaptive minus random | 4.55 | 4.75 | -0.20 | -0.60 to 0.15 | 4/10/6 | 0.4648 |

#### Each family: blocks out of 20 that found it by 30 CPU s, and mean CPU s to find it (misses count as 30)

| Family | random: blocks | swarm: blocks | adaptive: blocks | random: mean CPU s | swarm: mean CPU s | adaptive: mean CPU s |
|:---|---:|---:|---:|---:|---:|---:|
| pump-outlives-session | 20 | 20 | 20 | 0.02 | 0.02 | 0.02 |
| failed-start-locks-channel | 20 | 20 | 20 | 0.09 | 0.09 | 0.08 |
| closed-session-not-recognised | 20 | 20 | 20 | 0.51 | 0.49 | 2.66 |
| old-pump-speaks-after-close | 20 | 20 | 20 | 1.46 | 5.03 | 5.43 |
| next-session-inherits-audio | 10 | 3 | 6 | 20.96 | 28.16 | 26.14 |
| staged-audio-survives-gap | 5 | 8 | 5 | 24.68 | 21.71 | 25.42 |
| tool-gap-mutes-agent | 0 | 0 | 0 | 30.00 | 30.00 | 30.00 |

#### Mean number of families by budget

| CPU s per arm and block | random | swarm | adaptive |
|:---|---:|---:|---:|
| 3 | 3.95 | 3.65 | 3.10 |
| 7.5 | 4.15 | 4.05 | 3.75 |
| 15 | 4.55 | 4.20 | 4.15 |
| 30 | 4.75 | 4.55 | 4.55 |

#### Behaviour covered at 30 CPU s, distinct within a block

| Kind of feature | random | swarm | adaptive |
|:---|---:|---:|---:|
| cross | 24 | 23 | 23 |
| order | 207 | 194 | 196 |
| timelines | 967 | 865 | 624 |
| timing | 36 | 32 | 33 |
| transition | 1,580 | 1,195 | 1,274 |

#### Exploratory

| Comparison | Mean of first | Mean of second | Difference | 95% interval | Wins/ties/losses | p |
|:---|---:|---:|---:|---:|---:|---:|
| area under the discovery curve, adaptive minus random | 4.01 | 4.41 | -0.40 | -0.63 to -0.19 | 5/0/15 | 0.0018 |
<!-- end tables -->

The last question was whether feedback pays off when a search runs for longer. Twenty blocks gave every policy 30 CPU seconds on stratum C alone, six times as much as before, on the scenarios that hold the rarest failure. Exploratory.

It does not. Random search found `next-session-inherits-audio` in 10 of 20 blocks, adaptive search in 6 and swarm search in 3. Over all families the gap closes to −0.20 (95% interval −0.60 to 0.15), because the common failures are found by everyone in the end. By then adaptive search spends 15% of its time on its own bookkeeping. `tool-gap-mutes-agent` cannot occur in this stratum.

## 8. Block size and pacing (H4)

One incident, 52 moments at which the participant starts to speak, and every combination of three block sizes, three pauses and two chunk sizes. The provider always produces speech four times faster than it is spoken. These are fixed schedules, not a sample of calls, so the numbers have no error bars.

<!-- tables:pacing -->
#### clear: scenario S24

| chunk_ms | delta_samples | pace_ms | Runs | Told to clear sent, p50 ms | p95 ms | max ms | Onset to silence, p50 ms | p95 ms | max ms |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 40 | 480 | 0 | 52 | 0 | 0 | 0 | 100 | 100 | 100 |
| 40 | 6000 | 0 | 52 | 0 | 0 | 0 | 100 | 100 | 100 |
| 40 | 480 | 10 | 52 | 0 | 8 | 10 | 100 | 107 | 110 |
| 40 | 6000 | 10 | 52 | 0 | 36 | 56 | 100 | 136 | 156 |
| 40 | 480 | 50 | 52 | 726 | 1,161 | 1,188 | 818 | 1,251 | 1,278 |
| 40 | 6000 | 50 | 52 | 744 | 1,183 | 1,229 | 836 | 1,227 | 1,319 |
| 240 | 480 | 0 | 52 | 0 | 0 | 0 | 100 | 100 | 100 |
| 240 | 6000 | 0 | 52 | 0 | 0 | 0 | 100 | 100 | 100 |
| 240 | 480 | 10 | 52 | 0 | 0 | 6 | 100 | 100 | 106 |
| 240 | 6000 | 10 | 52 | 0 | 0 | 2 | 100 | 100 | 102 |
| 240 | 480 | 50 | 52 | 0 | 32 | 46 | 100 | 128 | 146 |
| 240 | 6000 | 50 | 52 | 0 | 29 | 42 | 100 | 129 | 142 |
| 480 | 480 | 0 | 52 | 0 | 0 | 0 | 100 | 100 | 100 |
| 480 | 6000 | 0 | 52 | 0 | 0 | 0 | 100 | 100 | 100 |
| 480 | 480 | 10 | 52 | 0 | 0 | 0 | 100 | 100 | 100 |
| 480 | 6000 | 10 | 52 | 0 | 0 | 6 | 100 | 100 | 106 |
| 480 | 480 | 50 | 52 | 0 | 32 | 37 | 100 | 114 | 137 |
| 480 | 6000 | 50 | 52 | 0 | 26 | 46 | 100 | 122 | 146 |

Share of the same runs within other limits. Settings that meet all of them are left out:

| chunk_ms | delta_samples | pace_ms | Clear ≤ 20 ms | Clear ≤ 50 ms | Clear ≤ 100 ms | Clear ≤ 200 ms | Silent ≤ 100 ms | Silent ≤ 150 ms | Silent ≤ 200 ms | Silent ≤ 250 ms | Silent ≤ 300 ms | Silent ≤ 500 ms |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 40 | 480 | 10 | 100% | 100% | 100% | 100% | 82% | 100% | 100% | 100% | 100% | 100% |
| 40 | 6000 | 10 | 88% | 96% | 100% | 100% | 82% | 96% | 100% | 100% | 100% | 100% |
| 40 | 480 | 50 | 0% | 0% | 0% | 0% | 0% | 0% | 0% | 0% | 0% | 15% |
| 40 | 6000 | 50 | 0% | 0% | 0% | 0% | 0% | 0% | 0% | 0% | 0% | 12% |
| 240 | 480 | 10 | 100% | 100% | 100% | 100% | 98% | 100% | 100% | 100% | 100% | 100% |
| 240 | 6000 | 10 | 100% | 100% | 100% | 100% | 98% | 100% | 100% | 100% | 100% | 100% |
| 240 | 480 | 50 | 90% | 100% | 100% | 100% | 86% | 100% | 100% | 100% | 100% | 100% |
| 240 | 6000 | 50 | 92% | 100% | 100% | 100% | 86% | 100% | 100% | 100% | 100% | 100% |
| 480 | 6000 | 10 | 100% | 100% | 100% | 100% | 98% | 100% | 100% | 100% | 100% | 100% |
| 480 | 480 | 50 | 94% | 100% | 100% | 100% | 91% | 100% | 100% | 100% | 100% | 100% |
| 480 | 6000 | 50 | 92% | 100% | 100% | 100% | 92% | 100% | 100% | 100% | 100% | 100% |

#### history: largest excess of the requested cut over what was played, scenario S22

| chunk_ms | start_buffer_us | speech produced at 1×, ms | speech produced at 2×, ms | speech produced at 4×, ms | speech produced at 8×, ms |
|:---|---:|---:|---:|---:|---:|
| 40 | 0 | 20 | 10 | 5 | 2 |
| 40 | 60000 | 80 | 70 | 65 | 62 |
| 240 | 0 | 220 | 110 | 55 | 28 |
| 240 | 60000 | 280 | 170 | 115 | 88 |
| 480 | 0 | 460 | 230 | 115 | 58 |
| 480 | 60000 | 520 | 290 | 175 | 118 |
<!-- end tables -->

H4 holds, with a sharp edge. Without a pause the clear leaves the bridge the moment it is told. With 240 or 480 ms blocks, even a 50 ms pause costs at most 46 ms. With 40 ms blocks the same pause costs 726 to 744 ms at the median and up to 1.2 seconds, because the bridge then needs 50 ms to send 40 ms of speech and falls further behind with every block. The interruption waits at the end of that queue.

So the rule for a configuration is simple: the pause has to stay below the rate at which blocks are produced. The bridge's defaults, 240 ms and no pause, are safe in this respect.

The last table is about a different part. In profile T the SDK asks the provider to keep the audio that "was played", and it estimates that from the time since the first chunk arrived. It cannot know that the bridge first collects a block and that the link and the platform take time. So it asks for too much, by up to 220 ms at the default block size when speech is produced at the rate it is spoken, and by 460 ms with 480 ms blocks. A platform buffer adds its own length. What the provider does with the request is not visible here.

## 9. Changes from the plan

The project started from a written design. Where the work departed from it:

- **Budget.** Planned were 60 CPU seconds per arm and block. In a pilot every arm had found the same six families by then, so the count could not have told them apart. The study ran 20 seconds, with the main comparison at 4, chosen by a rule that ignores which arm leads.
- **Adaptive policy.** After the first pilot one mistake was corrected: a setting whose values are names could only step to the next name in its list. Nothing else was tuned, although the pilots already showed the policy behind.
- **Time of a find.** It is read as a budget that every stratum gets, not as time on the clock, so it does not depend on the order of strata.
- **Equal numbers of cases.** This comparison cuts the same runs short. It is not a separate campaign.
- **Scenarios.** S00, S23 and S24 were added. S23, a failed session start, came from reading the registration code, and one counted family depends on it.
- **Reduction.** Candidates are tested twice in a warm process instead of two fresh ones. The original and the result are each confirmed three times from a cold start.
- **Choices.** Messages that reach the platform at the same instant are handled in sending order. Their order is not varied.
- **Not done.** A live call, which needs an account, money and the consent of others. The two optional faults M09 and M10. Survival curves: every arm had the full budget, so mean times with misses at the limit say the same.

While some blocks ran, documents were edited and short tests were run on the machine's other core. The arms of a block follow each other within about a minute, in balanced order, so this adds noise and no direction. Throughput varied between 32 and 46 cases per CPU second from block to block.

## 10. Limits

- **One commit, one SDK version, one kind of machine.** The provider interface that this commit uses has been retired, so a current deployment differs at least there.
- **Scripted events.** Every order used here is allowed by the protocols involved. Whether providers and platforms produce it, and how often, was not measured.
- **Parts of the bridge that no case reaches.** Typed chat, the meeting's own `interrupt` command, replies in text, sample tools and tool servers. Nothing here says that they work.
- **Modelled playback.** Whatever depends on it is marked, and none of the seven counted failures does so for its cause. How long a real client keeps playing after a clear is unknown.
- **Known failures.** The study measures how quickly known failures are found again. The scenarios were written by someone who had read the source. This favours every policy, and probably random search most of all.
- **Few, fixed panels.** Seven families and eight faults. Intervals over seeds do not extend to other software.
- **One reviewer**, who also wrote the code. The blinding hid the search policy from the review, not the author from the subject.
- **Processor time on a shared virtual machine.** Both arms of a pair ran within the same minute or so, in balanced order.

## 11. Identifiers

| Item | Value |
|---|---|
| AgentSim | 0.1.0 |
| Bridge | `f6a2f9426764c1ea5308818ac59e9b9148362044` |
| SDK | `openai-agents` 0.2.11, tag commit `f61251621627ec3b5ed92c3e156320c7d21d7b4a` |
| Protocol | committed as `c5ba240` on 23 December 2026, 20:34 (UTC+5:30), before the first block |
| Engine, rules, search code | `b7d9df73…`, `ad1ef32d…`, `4b8e8d72…` ([in full](../experiments/protocol.md)) |
| Machine | virtual machine, 2 cores of an Intel Xeon at 2.10 GHz, 8 GB, Linux 6.18, glibc 2.39 |
| Python | 3.12.3 for both sides; NumPy 2.3.2 beside the bridge |

Raw rows, plans, reviews and checksums are in `experiments/results/`. `agentsim analyze experiments/results/<name>` rebuilds each summary from the rows and fails if it differs. The tables in this file are generated; the release check compares them with the summaries.
