# Live validation

**Status: not run.** No account was used, no bot was created, no meeting was joined and no money was spent. Everything in this repository is simulation. This page describes how the project's owner could check the most useful assumptions in one short call.

## What one call could settle

1. **Does Zoom or Teams really stay silent after `interrupt` until `resume_audio` is sent?** The documentation says so, and the bridge never sends it. If true, the agent is silent for good after the first interruption or tool call. This is the most valuable single check.
2. Which frame type arrives, `0x01` or `0x04`, and at which rate.
3. How long playback continues after a clear.
4. The order of `ready`, admission and `meeting_ready`.

One call can refute an assumption or show one possible order. It cannot establish how often something happens, and it cannot validate timing in general.

## Before starting

- **Updated SDK.** The pinned bridge uses a provider interface that OpenAI has retired ([source audit](source-audit.md)). Use a local scripted model on the bridge's model seam, or treat a migrated bridge as a different version with its own results.
- **Consent.** Everyone in the test meeting agrees beforehand to the bot, to what is captured and to when it is deleted. Use a private test room, synthetic tones, no personal conversation.
- **Cost.** Set a cap. MeetStream's [pricing page](https://meetstream.ai/pricing/) listed $0.35 per bot hour and a $5 signup credit on 23 December 2026. Check the current price and the account's balance first.
- **No faults.** AgentSim's delays, disconnects and provider hang-ups stay offline. A live call is only observed.

## Steps for the operator

1. Create a MeetStream API key in your own dashboard. Keep it out of files, URLs and shell history.
2. Generate a fresh `BRIDGE_SECRET` and one short-lived session token with the bridge's own token command. The same token is used for the control and the audio socket.
3. Run the bridge on a host you control, over TLS, with the debug page off. Check both socket URLs with a throwaway token first.
4. Send one request to create one bot, following the [current API schema](https://docs.meetstream.ai/openapi.json). If the answer is unclear, look up the bot before trying again; do not send the request twice.
5. Admit the bot. Observe the handshakes, the frame types and one normal exchange. If agreed, interrupt the agent once.
6. Record only what is needed: local times, direction, message type, sample counts, acknowledgement types and errors. No audio, no transcript, no names, no URLs.
7. Remove the bot, confirm that it has stopped, check the cost, revoke the token and the key, and delete the captures as agreed. Removing a bot does not by itself delete stored data.

## Bringing it back

Shift times to zero and replace every identifier. Turn the observed *inputs* into a case, let the simulated bridge produce its own outputs, and compare: handshake order, frame mix, which commands were sent, in which order. Never copy an observed output into the expectation. A capture derived from a real call is not published without a separate agreement, even when it looks anonymous.
