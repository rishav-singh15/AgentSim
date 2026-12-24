# Scenarios

A scenario is a small graph of external events: who speaks, what the scripted provider sends, which connection drops. It never scripts what the bridge does. `scenarios/*.json` holds the definitions; `src/agentsim/world/compiler.py` turns one plus its parameters into a concrete case.

Common ground, unless a scenario changes it: 48 kHz speech in 20 ms frames, 24 kHz replies in 20 ms chunks, 240 ms blocks, no pacing, 20 ms on every link, speech noticed 40 ms after it reaches the provider. These are test settings, not measurements of a platform.

## In the search study

| ID | Stratum | What happens |
|---|---|---|
| S01 | A | A participant cuts in while a reply is playing |
| S02 | A | A participant is already talking when the reply becomes ready |
| S04 | A | The interruption lands right at the batching threshold |
| S08 | A | Block and chunk sizes around the threshold |
| S11 | A | The interruption waits behind queued audio |
| S07 | B | Interrupt, answer, interrupt again |
| S09 | B | The control socket is slow |
| S10 | B | Jitter and stalls on every leg |
| S12 | B | Control drops within 10 ms of the interruption |
| S13 | B | Control reconnects with reply audio still staged |
| S14 | C | Both channels end while the reply is still being generated |
| S18 | C | One task is cancelled while it waits |
| S21 | C | The provider connection dies and a new session starts |
| S23 | C | The session fails to start once, then the peer comes back |
| S05 | D | Two people interrupt at almost the same moment |
| S06 | D | A backchannel against a deliberate cut-in of the same length |
| S15 | D | A tool call overlaps an interruption |
| S16 | D | Whose audio is ignored |

Up to three optional episodes can be mixed in: a second speaker, jitter, an extra tool call, a second interruption, a control disconnect, pacing, a slower provider, or an extra reply at the end.

## Outside the study

| ID | What it is for |
|---|---|
| S00 | The worked fixture from the design: the last chunk of a block and the interruption arrive together, in both orders |
| S03 | Reply audio that arrives after the interruption. Whether a provider sends it is not known, so it is a challenge, not a finding |
| S17 | The same tool decision executed twice after a lost session. The repetition is scripted |
| S19 | The same speech in each documented frame format |
| S20 | A reply generated around admission |
| S22 | What the SDK asks the provider to keep (profile T) |
| S24 | One reply and one speaker, where only the moment of speech moves. Used for the demo pair and the pacing sweep |
| C01–C07 | Healthy controls: no interruption, silence, a short reply, a clean reconnect |

S00, S23 and S24 were added during implementation. S23 came from reading the bridge's registration code; S24 replaces an awkward use of S11 for the pacing sweep.

## What the scripts may not do

- Nothing is scheduled before the event it depends on. A provider notices speech only after audio of that speech reached it.
- Messages on one connection never overtake each other. Jitter delays, it does not reorder.
- Every fault is tied to a wait that exists in the real code: a send, a connect, a close, a receive, a queue read or a pacing sleep. Anything else is refused.
- Each case ends with quiet time and, where it makes sense, a new reply that a healthy agent would deliver.
