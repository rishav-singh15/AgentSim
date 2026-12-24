# A ninety-second demonstration

For a screen recording or a live walk-through. Everything shown is recorded evidence, and every number can be read on the screen. Nothing here needs a network connection.

## Before recording

- Start the demo locally ([deployment](deployment.md)) and open it in a clean browser window, 16:9, about 1280 pixels wide, with no other tabs.
- Open a terminal in the project folder, large type. Run the replay command once, so that the files are warm.
- Record the terminal part separately and say that it is a recording if it is cut in.
- Nothing on the screen may show a name, a token or a private address. The demo itself contains none.

## Script

| Seconds | On the screen | Say |
|---|---|---|
| 0–12 | First page, *Agent first*. The timeline with the speech bar and the clear. | "Someone starts talking while the agent is answering. The model, the bridge and the meeting can each be at a different point of the same sentence." |
| 12–25 | Switch to *Participant first* and back. Point at the bridge revision. | "This is MeetStream's public bridge at f6a2f94, its real code, with scripted events. Agent first, it has to stop. Participant first, it has to wait. Only the moment of speech differs." |
| 25–42 | Block size 40 ms, then pause 50 ms. *Next mark* until the clear. | "Smaller blocks, and a pause after each. The bridge is told at 80 milliseconds. The interruption waits behind queued audio, so the clear leaves at 1105. What is heard is simulated. The wait is the bridge's own." |
| 42–57 | *What went wrong*, the failure about hang-ups. *As found*, then *Reduced*. | "And this fails with default settings. The provider hangs up with code 1001. A random case with 139 events comes down to nine. Everything said afterwards goes into a dead session." |
| 57–70 | Terminal: the replay command from the page. | "This runs the same nine events through the real code again and compares every record. Identical." |
| 70–83 | *Which search finds more*. The curve and the sentence above it. | "I also asked whether a cleverer search finds these sooner. Forty paired rounds, equal processor time. It did not: 3.8 of 7 against 4.9 for plain random testing." |
| 83–90 | Back to the case. | "The cases and the method are in the repository. Which of these situations do you actually see in calls?" |

The terminal command:

```
uv run --no-sync agentsim replay cases/closed-session-not-recognised/9e77ae6125e7/minimal --strict
```

The narration is 188 words, about 90 seconds at an unhurried pace. The steps were checked against the app; nobody has timed it aloud yet.

## If a question comes up

| Question | Short answer |
|---|---|
| Is this a real call? | No. Real bridge code, scripted events, modelled playback. |
| Does it happen in production? | Not known. It shows what the code does when these events happen. |
| Did you change the bridge? | No. Its files are checked against pinned digests before every run. |
| Why not ship the bridge with it? | It has no licence. The setup command fetches it from its own repository. |
| Is the adaptive search better? | No. It found fewer known failures than random testing in the same time, and noticed planted faults later. |
