# Rules: what is checked, and what a result means

MeetStream's article on testing meeting agents lists five properties a meeting agent should have. AgentSim does not check those sentences directly. It checks smaller statements that can be decided from a trace, and says how far each one reaches.

| Property in the article | What AgentSim checks | What stays open |
|---|---|---|
| I1. Every run ends in one outcome, reported once | L1-context, L1-task: sessions and tasks are cleaned up | The platform's own outcome report is outside the bridge |
| I2. The agent never speaks after leaving | L2-stale-send, L2-wrong-close, L2-registry | Whether the bot rejoins a meeting |
| I3. An interrupted agent stops in time, and the unheard part is not treated as heard | R3-clear, R3-stage, R3-yield, R3-restart, R3-hold, R3-history, L3-recover, L3-listen | What a person really heard, and what the provider really kept |
| I4. A tool acts once per decision | I4-local, against a local test tool | Effects in real systems |
| I5. Every outcome names its real cause | L5-cause: a normal hang-up is not logged as an error | The platform's cause codes |

## Results

A rule gives one result per obligation, not one per run.

- **PASS**: the obligation arose, everything needed was observed, and it held.
- **FAIL**: the obligation arose and a specific record proves that it was broken.
- **NA**: the situation the rule is about did not occur.
- **UNKNOWN**: it occurred, but the run ended too early or the profile cannot see enough.
- **INVALID**: the trace contradicts itself. Nothing is concluded from it, and it is never counted.

Results are never averaged into a score.

Each failure also carries a **category**, which says who could have prevented it:

| Category | Meaning |
|---|---|
| bridge | the pinned bridge, or the SDK as the bridge uses it |
| contract | a documented platform rule the bridge does not follow |
| assumption | depends on platform behaviour that is not documented |
| script | the scripted provider was slow, or never sent a signal |
| transport | a scripted delay or a lost connection |

Only the first can lead to a counted failure family, and only after review.

## The clock

Times are whole microseconds of virtual time. Playback is computed in ticks of 1/12 µs, so that every sample of an 8, 16, 24, 32 or 48 kHz stream falls on a whole tick. Limits are inclusive: exactly on time is on time.

| Moment | Meaning |
|---|---|
| `u` | a participant starts to speak (known, because it is scripted) |
| `q` | the SDK puts the interruption in the session's queue |
| `h` | the bridge's pump takes it out |
| `s` | the clear command has been sent |
| `c`, `k` | the platform receives it, and its queue is empty |
| `y` | the last sample of the old reply has finished playing |

**Worked example.** A 240 ms block starts playing at 100 ms. The participant speaks at `u` = 150, `q` = 175, `h` = 200, `s` = 205, `c` = `k` = 230, and 10 ms that the device had already taken finish at `y` = 240. The bridge reacted in `s` − `q` = 30 ms and the agent yielded in `y` − `u` = 90 ms. If old audio comes back from 410 to 430 ms, the yield becomes 280 ms, although the clear was just as fast. `tests/test_oracle.py` contains exactly this case.

## Limits used

| Limit | Value | Source |
|---|---:|---|
| Yield, `y` − `u` | 250 ms | this study's choice |
| Reaction, `s` − `q` | 100 ms | this study's choice |
| Recovery of a new reply | 1 s plus configured batching and delays | this study's choice |
| Truncation tolerance | 1 ms | the SDK rounds to milliseconds |

MeetStream publishes no numbers for these. Changing a limit changes which cases fail R3-clear, R3-yield and L3-recover. None of the counted families in this project depends on a time limit.

## The rules

| Rule | Obligation | Evidence |
|---|---|---|
| R3-clear | an interruption event leads to a sent clear within the reaction budget | bridge |
| R3-stage | audio staged for a superseded reply is never sent afterwards | bridge |
| R3-yield | no superseded audio plays past the yield budget | modelled playback |
| R3-restart | no superseded audio is queued again after an effective clear | modelled playback |
| R3-hold | no older reply starts playing under a participant who is talking | modelled playback |
| R3-history | the provider is not asked to keep more audio than was played | SDK estimate |
| L1-context | every entered session context is exited exactly once | bridge |
| L1-task | the pump of a closed session ends by itself | bridge and SDK |
| L2-stale-send | a closed session's pump sends nothing more | bridge |
| L2-wrong-close | only the owner of a session closes it | bridge |
| L2-registry | a socket whose handler has ended is not registered | bridge |
| L3-recover | a viable new reply is heard within the recovery budget | modelled playback |
| L3-listen | after a provider hang-up, received speech reaches a new session | bridge and SDK |
| L5-cause | a normal hang-up is not reported as an error | bridge log |
| I4-local | one tool decision commits one effect | local tool ledger |
| C-format | speech in a documented frame format reaches the model | documented contract |
| C-identity | people are heard and the agent's own audio is not | bridge configuration |
| C-admission | audio sent before admission is not silently lost | documented contract |

### Cases that are deliberately not failures

- **R3-clear** is NA when there is no control connection to clear on, or when it was lost in the same instant. That is reported separately, not blamed on the reaction time. A delay the script itself imposed is subtracted before a late clear is attributed to the bridge.
- **R3-yield** is NA when nothing of the old reply was playing at the onset, and for a second speaker who joins an interruption already under way. Backchannels ("mm-hm") and the agent's own echo raise no obligation at all.
- **R3-hold** fails with category *script* when nobody had told the bridge that a participant was talking. The bridge has no voice detection of its own.
- **R3-history** is UNKNOWN except in profile T. Even there it compares a request with modelled playback. What the provider actually kept is never known.
- **L3-recover** is NA before admission, while the platform has no control connection, while a tool runs, or when the new reply is itself interrupted.
- **L3-listen** needs at least two frames after the hang-up, because the first may be spent on noticing it.

## Why the audio can be trusted as evidence

Every reply is synthetic PCM that identifies itself: each reply has its own amplitude band, and a short ramp shows the position. After the real bridge has batched and resampled it, the samples still say which reply they came from. A separate ledger follows the bytes through the bridge's buffer. A trace is only judged when the two agree, sample for sample, and when a second, independent computation of playback gives the same result as the simulated platform.

## Signatures and families

A failure has a signature: rule, revision, clause, trigger, role, transition, category and, for platform rules, the platform. It holds no times, seeds or identifiers. One cause can produce several signatures, so counts of signatures are not counts of defects. `cases/index.json` maps signatures to reviewed *families* and records the reasons. A family is counted only if it was located in the source, reproduced from a cold start, reduced, compared with a twin that lacks the trigger, and removed by one repair. One counted family has no such twin, because every session that ends shows it.
