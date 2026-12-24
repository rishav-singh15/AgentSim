"""Scoped verdicts over one sealed trace.

A verdict is about one obligation. PASS needs a triggered obligation and a complete
observation; FAIL needs a finite witness; NA means nothing triggered it; UNKNOWN means
something needed to decide is missing; INVALID means the apparatus broke. Statuses are
never averaged into a score.

Every failure names a *category*, because most of them are not the bridge's doing:

``bridge``       the local code did it, given what it was told
``contract``     the bridge does not follow a documented platform rule
``script``       the scripted provider or participant timing forces it
``transport``    a scripted network delay forces it
``assumption``   it depends on an undocumented platform behaviour the case assumes

No monitor sees the search policy, the scenario's purpose or a test transform's name.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from agentsim.evidence.ledger import Message, Notice, View
from agentsim.wire import TICKS_PER_US, Event

REVISION = 1
STATUSES = ("PASS", "FAIL", "UNKNOWN", "NA", "INVALID")

#: rule -> (what it checks, evidence scope)
RULES: dict[str, tuple[str, str]] = {
    "R3-clear": ("an interruption event leads to a sent clear within the reaction budget", "bridge"),
    "R3-stage": ("audio staged for a superseded reply is never sent afterwards", "bridge"),
    "R3-yield": ("no superseded audio plays past the yield budget", "modelled playback"),
    "R3-restart": ("no superseded audio is queued again after an effective clear", "modelled playback"),
    "R3-hold": ("no older reply starts playing under a participant who is talking", "modelled playback"),
    "R3-history": ("the provider is not asked to keep more audio than was played", "SDK estimate"),
    "L1-context": ("every entered session context is exited exactly once", "bridge"),
    "L1-task": ("the pump of a closed session ends by itself", "bridge and SDK"),
    "L2-stale-send": ("a closed session's pump sends nothing more", "bridge"),
    "L2-wrong-close": ("only the owner of a session closes it", "bridge"),
    "L2-registry": ("a socket whose handler has ended is not registered", "bridge"),
    "L3-recover": ("a viable new reply is heard within the recovery budget", "modelled playback"),
    "L3-listen": ("after a provider hang-up, received speech reaches a new session", "bridge and SDK"),
    "L5-cause": ("a normal hang-up is not reported as an error", "bridge log"),
    "I4-local": ("one tool decision commits one effect", "local tool ledger"),
    "C-format": ("speech in a documented frame format reaches the model", "documented contract"),
    "C-identity": ("people are heard and the agent's own audio is not", "bridge configuration"),
    "C-admission": ("audio sent before admission is not silently lost", "documented contract"),
}

Verdict = dict[str, Any]


def _verdict(
    rule: str,
    status: str,
    *,
    scope: str = "",
    clause: str = "",
    trigger: str = "",
    role: str = "",
    transition: str = "",
    category: str = "",
    platform: str = "",
    anchors: tuple[int, ...] = (),
    witnesses: tuple[int, ...] = (),
    measured: float | None = None,
    threshold: float | None = None,
    reason: str = "",
    detail: dict[str, Any] | None = None,
) -> Verdict:
    signature = None
    if status == "FAIL":
        signature = "|".join((f"{rule}@{REVISION}", clause, trigger, role, transition, category, platform))
    return {
        "rule": rule,
        "revision": REVISION,
        "scope": scope,
        "status": status,
        "clause": clause,
        "category": category,
        "anchor_ids": sorted(set(anchors)),
        "witness_ids": sorted(set(witnesses)),
        "measured": measured,
        "threshold": threshold,
        "units": "us" if measured is not None else None,
        "reason": reason,
        "detail": detail or {},
        "signature": signature,
    }


# -- shared helpers -----------------------------------------------------------------


def _overlap(intervals: list[tuple[int, int]], left: int, right: int) -> int:
    return sum(max(0, min(b, right) - max(a, left)) for a, b in intervals)


def _pump_waits(v: View, task: str | None) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """(pacing sleeps, scripted send blocks) of one pump task, as time intervals."""
    fired = {e.parents[0]: e.t_us for e in v.of("timer.fire") if e.parents}
    pacing = [(e.t_us, fired.get(e.i, e.payload["until_us"])) for e in v.of("timer.arm") if e.task == task]
    blocked = []
    for e in v.of("send.block"):
        message = v.messages[e.payload["msg"]]
        if message.task == task:
            end = message.returned or message.error
            blocked.append((e.t_us, end.t_us if end is not None else e.t_us + e.payload["delay_us"]))
    return pacing, blocked


def _complete(v: View) -> bool:
    end = v.of("run.end")
    return bool(end) and end[-1].payload["termination"] == "complete"


def _session_over(v: View, gen: int | None, i: int) -> Event | None:
    """The moment this session started closing, if it did."""
    return next((e for e in v.of("session.exit_begin") if e.generation == gen and e.i > i), None)


def _handler_exit(v: View, channel: str | None, epoch: int | None) -> Event | None:
    return next((e for e in v.of("handler.exit") if e.channel == channel and e.epoch == epoch), None)


# -- interruption ---------------------------------------------------------------------


def _r3_clear(v: View) -> Iterator[Verdict]:
    budget = v.settings["budgets"]["reaction_us"]
    for n in v.notices:
        q, scope = n.enqueue, f"{n.item}@{n.enqueue.i}"
        h = n.consume
        if h is None:
            over = _session_over(v, q.generation, 0)
            if over is not None:
                yield _verdict(
                    "R3-clear",
                    "NA",
                    scope=scope,
                    anchors=(q.i, over.i),
                    reason="the session closed before the pump reached the interruption",
                )
            else:
                yield _verdict(
                    "R3-clear",
                    "FAIL",
                    scope=scope,
                    clause="never-handled",
                    trigger="interrupt",
                    role="pump",
                    transition="queued",
                    category="bridge",
                    anchors=(q.i,),
                    witnesses=(q.i,),
                    reason="the interruption stayed in the session queue",
                )
            continue
        if not h.payload["control_open"]:
            yield _verdict(
                "R3-clear",
                "NA",
                scope=scope,
                anchors=(q.i, h.i),
                reason="there was no control connection to clear on",
                detail={"availability": "control-absent"},
            )
            continue
        if n.clear is None and _just_lost(v, h):
            yield _verdict(
                "R3-clear",
                "NA",
                scope=scope,
                anchors=(q.i, h.i),
                reason="the control connection had just been lost",
                detail={"availability": "control-just-lost"},
            )
            continue
        if n.clear is None:
            yield _verdict(
                "R3-clear",
                "FAIL",
                scope=scope,
                clause="missing-clear",
                trigger="interrupt",
                role="control",
                transition="handled",
                category="bridge",
                anchors=(q.i, h.i),
                witnesses=(h.i,),
                reason="no clear was attempted",
            )
            continue
        s = n.clear.returned
        if n.clear.error is not None:
            dead = n.clear.error.payload["error"] == "RuntimeError"
            yield _verdict(
                "R3-clear",
                "FAIL",
                scope=scope,
                clause="rejected-send",
                trigger="interrupt",
                role="dead-handler" if dead else "lost-connection",
                transition="sent",
                category="bridge" if dead else "transport",
                anchors=(q.i, h.i, n.clear.attempt.i),
                witnesses=(n.clear.error.i,),
                reason="the clear was refused by the socket",
            )
            continue
        if s is None:
            yield _verdict(
                "R3-clear",
                "UNKNOWN",
                scope=scope,
                anchors=(q.i, h.i),
                reason="the clear was still blocked when the run ended",
            )
            continue
        measured = s.t_us - q.t_us
        pacing, blocked = _pump_waits(v, h.task)
        paced = _overlap(pacing, q.t_us, s.t_us)
        forced = _overlap(blocked, q.t_us, s.t_us)
        detail = {
            "queue_wait_us": h.t_us - q.t_us,
            "handling_us": n.clear.attempt.t_us - h.t_us,
            "send_us": s.t_us - n.clear.attempt.t_us,
            "pacing_us": paced,
            "scripted_block_us": forced,
        }
        if measured <= budget:
            yield _verdict(
                "R3-clear",
                "PASS",
                scope=scope,
                anchors=(q.i, h.i, s.i),
                measured=measured,
                threshold=budget,
                detail=detail,
            )
        else:
            local = measured - forced > budget
            yield _verdict(
                "R3-clear",
                "FAIL",
                scope=scope,
                clause="late-clear",
                trigger="interrupt",
                role="pump",
                transition="queued-behind-audio" if h.t_us > q.t_us else "sent",
                category="bridge" if local else "transport",
                anchors=(q.i, h.i, s.i),
                witnesses=(s.i,),
                measured=measured,
                threshold=budget,
                detail=detail,
                reason="the interruption waited behind paced audio" if local else "a scripted send delay held the pump",
            )


def _just_lost(v: View, h: Event) -> bool:
    """The peer is gone, but the bridge's handler has not read the disconnect yet."""
    last = next(
        (e for e in reversed(v.of("socket.drop", "socket.bind")) if e.i < h.i and e.channel == "control"),
        None,
    )
    return last is not None and last.kind == "socket.drop"


def _r3_stage(v: View) -> Iterator[Verdict]:
    """Staged audio must not outlive the event that superseded it."""
    reported: set[tuple[str, int]] = set()
    for c in v.consumes:
        if c.i not in v.staged_at:
            continue
        ended = c.payload["type"] == "audio_end"
        staged = [s for s in v.staged_at[c.i] if not ended or s.item == c.item]
        scope = f"{c.item}@{c.i}"
        if not staged:
            yield _verdict("R3-stage", "NA", scope=scope, anchors=(c.i,), reason="nothing was staged")
            continue
        old = {(s.item, s.append_i) for s in staged}
        escaped: Message | None = None
        for m in v.audio_messages():
            if m.attempt.i <= c.i or m.source == c.i:
                continue
            if any((s.item, s.append_i) in old for s in m.spans):
                escaped = m
                break
        if escaped is None:
            yield _verdict(
                "R3-stage",
                "PASS",
                scope=scope,
                anchors=(c.i,),
                detail={"staged_samples": sum(s.size for s in staged)},
            )
            continue
        if (staged[0].item, escaped.msg) in reported:
            continue
        reported.add((staged[0].item, escaped.msg))
        mixed = any(v.item_turn(s.item) > v.item_turn(staged[0].item) for s in escaped.spans)
        gap = not c.payload["control_open"]
        leaked = sum(s.size for s in escaped.spans if (s.item, s.append_i) in old)
        yield _verdict(
            "R3-stage",
            "FAIL",
            scope=scope,
            clause="surviving-tail",
            trigger=("end" if ended else "interrupt") + ("-while-disconnected" if gap else ""),
            role="staging-buffer",
            transition="mixed-into-next-reply" if mixed else "sent-alone",
            category="bridge",
            anchors=(c.i,),
            witnesses=(escaped.attempt.i,),
            detail={"leaked_samples": leaked, "delivered": escaped.delivered is not None},
            reason=f"{leaked} samples staged before the reply was superseded were sent later",
        )


def _stale_after_clear(v: View, n: Notice) -> list[tuple[Message, str]]:
    """Messages queued after this clear that still carry the interrupted reply or an older one."""
    if n.queue_clear is None or n.item is None:
        return []
    turn = v.item_turn(n.item)
    found = []
    for e in v.of("queue.add"):
        if e.i <= n.queue_clear.i:
            continue
        m = v.messages[e.payload["msg"]]
        stale = [s for s in m.spans if v.item_turn(s.item) <= turn]
        if stale:
            late = all(s.enqueue_i > n.enqueue.i for s in stale)
            found.append((m, "late-chunk" if late else "stale-forward"))
    return found


def _r3_restart(v: View) -> Iterator[Verdict]:
    for n in v.notices:
        scope = f"{n.item}@{n.enqueue.i}"
        if n.queue_clear is None:
            yield _verdict(
                "R3-restart",
                "NA",
                scope=scope,
                anchors=(n.enqueue.i,),
                reason="no clear took effect on the platform",
            )
            continue
        stale = _stale_after_clear(v, n)
        if not stale:
            status = "PASS" if _complete(v) else "UNKNOWN"
            yield _verdict("R3-restart", status, scope=scope, anchors=(n.enqueue.i, n.queue_clear.i))
            continue
        message, source = stale[0]
        assert message.delivered is not None
        yield _verdict(
            "R3-restart",
            "FAIL",
            scope=scope,
            clause="requeued-after-clear",
            trigger=source,
            role="platform-queue",
            transition="queued",
            category="script" if source == "late-chunk" else "bridge",
            anchors=(n.enqueue.i, n.queue_clear.i),
            witnesses=(message.delivered.i,),
            detail={"messages": len(stale)},
            reason="audio of the interrupted reply was queued again after the clear",
        )


def _utterances(v: View, intents: tuple[str, ...]) -> Iterator[tuple[str, dict[str, Any], Event]]:
    speakers = v.case["media"]["speakers"]
    for e in v.of("speech.begin"):
        info = v.case["media"]["utterances"][e.payload["utt"]]
        if info["intent"] in intents and speakers[info["speaker"]]["role"] == "human":
            yield e.payload["utt"], info, e


def _episodes(v: View) -> Iterator[tuple[str, dict[str, Any], Event, bool]]:
    """Deliberate interruptions, earliest first. Overlapping ones of the same turn are one episode."""
    ends = {e.payload["utt"]: e.t_us for e in v.of("speech.end")}
    until: dict[int, int] = {}
    for utt, info, begin in _utterances(v, ("interrupt",)):
        joined = begin.t_us < until.get(info["turn"], -1)
        until[info["turn"]] = max(until.get(info["turn"], -1), ends.get(utt, begin.t_us))
        yield utt, info, begin, joined


def _yield_cause(v: View, utt: str, begin: Event) -> tuple[str, str, dict[str, Any]]:
    """(cause, category, timing split) for an interruption that yielded too late."""
    heard = next((e for e in v.of("model.input") if e.payload["utt"] == utt), None)
    if heard is None:
        received = [e for e in v.of("pcm.receive") if e.payload["utt"] == utt]
        if not received:
            return "no-audio-channel", "transport", {}
        documented = received[0].payload["format"] == "04"
        return "not-heard", "contract" if documented else "bridge", {}
    seen = v.first("model.recognize", utt=utt)
    if seen is None:
        return "not-signalled", "script", {}
    notice = next((n for n in v.notices if n.enqueue.i > seen.i), None)
    if notice is None:
        return "no-interrupt-event", "script", {}
    h = notice.consume
    split = {"notice_us": notice.enqueue.t_us - begin.t_us}
    if h is None:
        return "session-ended", "script", split
    if not h.payload["control_open"]:
        return "clear-unreachable", "assumption", split
    if notice.clear is None and _just_lost(v, h):
        return "clear-unreachable", "assumption", split
    if notice.clear is not None and notice.clear.error is not None:
        dead = notice.clear.error.payload["error"] == "RuntimeError"
        return "clear-rejected", "bridge" if dead else "transport", split
    if notice.clear is None or notice.clear.returned is None:
        return "clear-not-sent", "bridge", split
    stale = _stale_after_clear(v, notice)
    if stale:
        return f"restart-{stale[0][1]}", "script" if stale[0][1] == "late-chunk" else "bridge", split
    s = notice.clear.returned
    _, blocked = _pump_waits(v, h.task)
    local = s.t_us - notice.enqueue.t_us - _overlap(blocked, notice.enqueue.t_us, s.t_us)
    split |= {"local_us": local}
    if notice.queue_clear is None:
        return "clear-lost", "transport", split
    split |= {"transport_us": notice.queue_clear.t_us - s.t_us}
    if local > v.settings["budgets"]["reaction_us"]:
        return "queued-behind-audio", "bridge", split
    if split["notice_us"] >= split["transport_us"]:
        return "slow-notice", "script", split
    return "slow-delivery", "transport", split


def _r3_yield(v: View) -> Iterator[Verdict]:
    budget = v.settings["budgets"]["yield_us"]
    for utt, info, begin, joined in _episodes(v):
        if joined:
            yield _verdict(
                "R3-yield",
                "NA",
                scope=utt,
                anchors=(begin.i,),
                reason="part of an interruption that was already under way",
            )
            continue
        onset = begin.t_us * TICKS_PER_US
        stale = [s for s in v.played if v.item_turn(s.item) < info["turn"] and s.right > onset]
        if not any(s.left <= onset for s in stale):
            yield _verdict(
                "R3-yield",
                "NA",
                scope=utt,
                anchors=(begin.i,),
                reason="no superseded reply was playing at the onset",
            )
            continue
        last = max(stale, key=lambda s: s.right)
        measured = (last.right - onset) / TICKS_PER_US
        if last.right - onset <= budget * TICKS_PER_US:
            yield _verdict(
                "R3-yield",
                "PASS" if _complete(v) else "UNKNOWN",
                scope=utt,
                anchors=(begin.i,),
                measured=measured,
                threshold=budget,
            )
            continue
        cause, category, split = _yield_cause(v, utt, begin)
        message = v.messages[last.msg]
        yield _verdict(
            "R3-yield",
            "FAIL",
            scope=utt,
            clause="late-yield",
            trigger=cause,
            role="platform-queue",
            transition="played",
            category=category,
            anchors=(begin.i,),
            witnesses=(message.attempt.i,),
            measured=measured,
            threshold=budget,
            detail=split,
            reason=f"superseded audio kept playing for {measured / 1000:.0f} ms ({cause})",
        )


def _r3_hold(v: View) -> Iterator[Verdict]:
    for utt, info, begin in _utterances(v, ("interrupt", "turn")):
        onset = begin.t_us * TICKS_PER_US
        ended = next((e for e in v.of("speech.end") if e.payload["utt"] == utt), None)
        end = ended.t_us * TICKS_PER_US if ended is not None else onset
        older = [i for i in v.case["media"]["items"] if v.item_turn(i) < info["turn"] and i in v.sound]
        for item in older:
            starts = [s for s in v.played if s.item == item]
            first = min(starts, key=lambda s: s.left) if starts else None
            if first is not None and first.left < onset:
                continue
            scope = f"{utt}/{item}"
            if first is None or first.left >= end:
                yield _verdict(
                    "R3-hold",
                    "PASS",
                    scope=scope,
                    anchors=(begin.i,),
                    reason="the older reply did not start while the participant was talking",
                )
                continue
            message = v.messages[first.msg]
            told = next(
                (
                    n
                    for n in v.notices
                    if n.consume is not None and n.consume.i < message.attempt.i and n.consume.i > begin.i
                ),
                None,
            )
            yield _verdict(
                "R3-hold",
                "FAIL",
                scope=scope,
                clause="started-under-speech",
                trigger="signal-ignored" if told else "no-signal",
                role="platform-queue",
                transition="played",
                category="bridge" if told else "script",
                anchors=(begin.i,),
                witnesses=(message.attempt.i,),
                measured=(first.left - onset) / TICKS_PER_US,
                threshold=0,
                reason="the reply began under the participant; the bridge had not been told"
                if not told
                else "the reply began although an interruption had been handled",
            )


def _r3_history(v: View) -> Iterator[Verdict]:
    requests = [e for e in v.of("model.command") if e.payload.get("type") == "truncate"]
    if not requests:
        if v.notices:
            yield _verdict(
                "R3-history",
                "UNKNOWN",
                scope="session",
                reason="this profile has no view of what the provider keeps",
            )
        return
    slack = v.settings["budgets"]["epsilon_us"]
    for e in requests:
        item = e.item or ""
        notice = next((n for n in v.notices if n.item == item), None)
        spans = sorted(s for s in v.played if s.item == item)
        heard = sum(s.right - s.left for s in spans) / TICKS_PER_US
        asked = e.payload["audio_end_ms"] * 1000
        over = asked - heard
        generated = sum(x.payload["samples"] for x in v.sound.get(item, [])) * 1_000_000 / 24000
        detail = {
            "requested_us": asked,
            "played_us": heard,
            "generated_us": generated,
            "beyond_generated_us": max(0.0, asked - generated),
        }
        anchors = (e.i,) if notice is None else (e.i, notice.enqueue.i)
        if over <= slack:
            yield _verdict(
                "R3-history",
                "PASS",
                scope=item,
                anchors=anchors,
                measured=over,
                threshold=slack,
                detail=detail,
            )
        else:
            yield _verdict(
                "R3-history",
                "FAIL",
                scope=item,
                clause="over-retention",
                trigger="interrupt",
                role="truncate-request",
                transition="requested",
                category="bridge",
                anchors=anchors,
                witnesses=(e.i,),
                measured=over,
                threshold=slack,
                detail=detail,
                reason="the SDK asked the provider to keep audio nobody had heard; the provider's answer is unknown",
            )


# -- lifecycle ----------------------------------------------------------------------------


def _l1_context(v: View) -> Iterator[Verdict]:
    exits = [e.generation for e in v.of("session.exit")]
    for start in v.of("session.start"):
        count = exits.count(start.generation)
        scope = f"session {start.generation}"
        if count == 1:
            yield _verdict("L1-context", "PASS", scope=scope, anchors=(start.i,))
            continue
        registry = v.of("registry")[-1] if v.of("registry") else None
        if count == 0 and (registry is None or registry.payload["control"] or registry.payload["audio"]):
            yield _verdict(
                "L1-context",
                "UNKNOWN",
                scope=scope,
                anchors=(start.i,),
                reason="a channel was still registered at the end",
            )
            continue
        yield _verdict(
            "L1-context",
            "FAIL",
            scope=scope,
            clause="never-exited" if count == 0 else "exited-twice",
            trigger="both-channels-gone",
            role="session",
            transition="closing",
            category="bridge",
            anchors=(start.i,),
            witnesses=(registry.i if registry else start.i,),
            reason="a session context was entered and not left" if count == 0 else "a context was left twice",
        )


def _l1_task(v: View) -> Iterator[Verdict]:
    residual = {e.task: e for e in v.of("task.residual") if e.payload["role"] == "pump"}
    for spawn in v.of("task.spawn"):
        if spawn.payload["role"] != "pump":
            continue
        scope = f"{spawn.task}"
        left = residual.get(spawn.task)
        if left is None:
            yield _verdict("L1-task", "PASS", scope=scope, anchors=(spawn.i,))
        elif left.payload["session_closed"]:
            closing = next((e for e in v.of("session.exit_begin") if e.generation == spawn.generation), None)
            unbound = closing is not None and any(
                e.task == closing.task and e.i < closing.i for e in v.of("socket.unbind")
            )
            yield _verdict(
                "L1-task",
                "FAIL",
                scope=scope,
                clause="stranded-pump",
                trigger="last-channel-gone" if unbound else "provider-send-failed",
                role="pump",
                transition="waiting-on-closed-queue",
                category="bridge",
                anchors=(spawn.i,),
                witnesses=(left.i,),
                reason="the pump still waits on the queue of a session that has closed",
            )
        else:
            yield _verdict(
                "L1-task",
                "UNKNOWN",
                scope=scope,
                anchors=(spawn.i, left.i),
                reason="the session was still open when the run ended",
            )


def _l2_stale_send(v: View) -> Iterator[Verdict]:
    """Audio a session produced must not leave after that session has closed, whoever sends it."""
    closed = {e.generation: e for e in v.of("session.closed") if e.generation is not None}
    pumps = {e.task: e.generation for e in v.of("task.spawn") if e.payload["role"] == "pump"}
    for gen, end in closed.items():
        scope = f"session {gen}"
        late = [
            m
            for m in v.audio_messages()
            if m.attempt.i > end.i and m.error is None and any(v.item_gen(s.item) == gen for s in m.spans)
        ]
        if not late:
            yield _verdict("L2-stale-send", "PASS", scope=scope, anchors=(end.i,))
            continue
        first = late[0]
        own = pumps.get(first.task) == gen
        yield _verdict(
            "L2-stale-send",
            "FAIL",
            scope=scope,
            clause="sent-after-close",
            trigger="old-pump-still-sending" if own else "buffer-inherited-by-next-session",
            role="pump" if own else "staging-buffer",
            transition="sending",
            category="bridge",
            anchors=(end.i,),
            witnesses=(first.attempt.i,),
            detail={"messages": len(late)},
            reason=f"{len(late)} message(s) carried audio of a session that had already closed",
        )


def _l2_wrong_close(v: View) -> Iterator[Verdict]:
    pumps = {e.task: e.generation for e in v.of("task.spawn") if e.payload["role"] == "pump"}
    for e in v.of("session.exit_begin"):
        owner = pumps.get(e.task) if e.task else None
        scope = f"session {e.generation}"
        if owner is not None and owner != e.generation:
            yield _verdict(
                "L2-wrong-close",
                "FAIL",
                scope=scope,
                clause="closed-by-old-pump",
                trigger="late-exit",
                role="pump",
                transition="closing",
                category="bridge",
                witnesses=(e.i,),
                reason=f"the pump of session {owner} closed session {e.generation}",
            )
        else:
            yield _verdict("L2-wrong-close", "PASS", scope=scope, anchors=(e.i,))


def _l2_registry(v: View) -> Iterator[Verdict]:
    for e in v.of("handler.exit"):
        scope = f"{e.channel} {e.epoch}"
        refused = [
            b
            for b in v.of("socket.bind")
            if b.channel == e.channel
            and b.payload["result"] == "refused"
            and b.payload["holder_before"] == e.epoch
            and b.i > e.i
        ]
        if e.payload["still_registered"]:
            bind = next((b for b in v.of("socket.bind") if b.channel == e.channel and b.epoch == e.epoch), None)
            cancelled = e.payload["outcome"] == "cancelled"
            yield _verdict(
                "L2-registry",
                "FAIL",
                scope=scope,
                clause="dead-socket-registered",
                trigger="cancelled-while-binding" if cancelled else "session-start-failed",
                role=f"{e.channel}-registry",
                transition="handler-ended",
                category="bridge",
                anchors=(e.i, bind.i if bind else e.i),
                witnesses=(refused[0].i if refused else e.i,),
                detail={"refused_reconnects": len(refused)},
                reason="the handler ended but its socket stayed registered"
                + (f"; {len(refused)} reconnect(s) were refused" if refused else ""),
            )
        else:
            yield _verdict("L2-registry", "PASS", scope=scope, anchors=(e.i,))
    # A registration must also not be lost while its handler is alive.
    for e in v.of("socket.unbind"):
        if e.payload["holder_before"] is not None and e.payload["holder_before"] != e.epoch:
            after = next(
                (
                    x
                    for x in v.of("socket.bind", "socket.unbind", "registry", "handler.exit")
                    if x.i > e.i and x.channel in (e.channel, None)
                ),
                None,
            )
            holder = e.payload["holder_before"]
            alive = _handler_exit(v, e.channel, holder)
            now = None
            if after is not None:
                now = after.payload.get("holder_before", after.payload.get(str(e.channel)))
            if (alive is None or (after is not None and alive.i > after.i)) and now != holder:
                yield _verdict(
                    "L2-registry",
                    "FAIL",
                    scope=f"{e.channel} {holder}",
                    clause="live-socket-forgotten",
                    trigger="stale-unbind",
                    role=f"{e.channel}-registry",
                    transition="unbound",
                    category="bridge",
                    witnesses=(e.i,),
                    reason="an old socket's clean-up removed the live connection",
                )


def _l3_recover(v: View) -> Iterator[Verdict]:
    budget = v.settings["budgets"]["recover_us"]
    link = v.settings["link"]
    admitted = next(iter(v.of("meeting.admit")), None)
    for item, info in v.case["media"]["items"].items():
        if not info["viable"]:
            continue
        if item not in v.sound:
            spoken = next((e for e in v.of("model.emit") if e.item == item and e.payload["type"] == "audio"), None)
            if spoken is not None:
                yield _verdict(
                    "L3-recover",
                    "FAIL",
                    scope=item,
                    clause="never-heard",
                    trigger="session-not-listening",
                    role="new-reply",
                    transition="lost",
                    category="bridge",
                    anchors=(spoken.i,),
                    witnesses=(spoken.i,),
                    reason="the provider spoke, but the registered session had stopped listening",
                )
            continue
        chunks = v.sound[item]
        first = chunks[0]
        if admitted is None or admitted.i > first.i:
            yield _verdict("L3-recover", "NA", scope=item, anchors=(first.i,), reason="the bot was not admitted yet")
            continue
        if not _peer_connected(v, first.i):
            yield _verdict(
                "L3-recover",
                "NA",
                scope=item,
                anchors=(first.i,),
                reason="the platform had no control connection to be heard on",
            )
            continue
        running = [
            e
            for e in v.of("tool.begin")
            if e.i < first.i and not any(c.parents == [e.i] and c.i < first.i for c in v.of("tool.commit"))
        ]
        if running:
            yield _verdict(
                "L3-recover",
                "NA",
                scope=item,
                anchors=(first.i, running[0].i),
                reason="a tool was still running",
            )
            continue
        need = v.settings["chunk_ms"] * 24
        have, filled = 0, chunks[-1]
        for e in chunks:
            have += e.payload["samples"]
            if have >= need:
                filled = e
                break
        else:
            done = next((e for e in v.enqueues.values() if e.item == item and e.payload["type"] == "audio_end"), None)
            filled = done or filled
        jitter = max(link["jitter"].get("control_out", [0]) or [0])
        blocked = sum(e.payload["delay_us"] for e in v.of("send.block"))
        extension = (filled.t_us - first.t_us) + link["control_out_us"] + jitter + blocked
        extension += v.settings["peer"]["start_buffer_us"] + v.settings["peer"]["clear_us"]
        threshold = budget + extension
        spans = [s for s in v.played if s.item == item]
        if spans:
            start = min(s.left for s in spans)
            measured = start / TICKS_PER_US - first.t_us
            if measured <= threshold:
                yield _verdict(
                    "L3-recover",
                    "PASS",
                    scope=item,
                    anchors=(first.i,),
                    measured=measured,
                    threshold=threshold,
                )
                continue
        tool = next((e for e in v.of("tool.begin") if e.i > first.i and e.t_us <= first.t_us + threshold), None)
        if tool is not None:
            yield _verdict(
                "L3-recover",
                "NA",
                scope=item,
                anchors=(first.i, tool.i),
                reason="a tool started inside the recovery window",
            )
            continue
        if spans:
            yield _verdict(
                "L3-recover",
                "FAIL",
                scope=item,
                clause="heard-late",
                trigger="backlog",
                role="new-reply",
                transition="played",
                category="bridge",
                anchors=(first.i,),
                witnesses=(first.i,),
                measured=measured,
                threshold=threshold,
                reason="the new reply started later than the recovery budget",
            )
            continue
        interrupted = next((n for n in v.notices if n.item == item and n.enqueue.t_us - first.t_us < threshold), None)
        if interrupted is not None:
            yield _verdict(
                "L3-recover",
                "NA",
                scope=item,
                anchors=(first.i, interrupted.enqueue.i),
                reason="the new reply was itself interrupted",
            )
            continue
        lost = _connection_lost(v, first.i, first.t_us + threshold)
        if lost is not None:
            yield _verdict(
                "L3-recover",
                "NA",
                scope=item,
                anchors=(first.i, lost.i),
                reason="the control connection was lost again",
            )
            continue
        cause, category, witness = _silence_cause(v, item, first)
        yield _verdict(
            "L3-recover",
            "FAIL",
            scope=item,
            clause="never-heard",
            trigger=cause,
            role="new-reply",
            transition="lost",
            category=category,
            platform=v.settings["platform"] if category == "contract" else "",
            anchors=(first.i,),
            witnesses=(witness,),
            threshold=threshold,
            reason=f"no sample of the new reply was played ({cause})",
        )


def _l3_listen(v: View) -> Iterator[Verdict]:
    """Speech received after the provider hung up must reach a live session.

    The first frame may be spent on noticing the loss, so at least two are needed. Speech that
    the filter or the decoder drops on purpose belongs to the compatibility rules instead.
    """
    speakers = v.case["media"]["speakers"]
    frames: dict[str, list[Event]] = {}
    for e in v.of("pcm.receive"):
        if not e.payload["unread"] and e.payload["format"] != "04":
            frames.setdefault(e.payload["utt"], []).append(e)
    reached: dict[str, Event] = {}
    for e in v.of("model.input"):
        if e.payload["utt"]:
            reached.setdefault(e.payload["utt"], e)
    for utt, received in frames.items():
        if speakers[v.case["media"]["utterances"][utt]["speaker"]]["role"] != "human":
            continue
        first, last = received[0], received[-1]
        lost = next((e for e in reversed(v.of("model.lost")) if e.i < last.i), None)
        if lost is None:
            continue
        scope, anchors = f"{utt}@{lost.i}", (lost.i, first.i)
        heard = reached.get(utt)
        if heard is not None:
            if heard.i > lost.i:
                yield _verdict(
                    "L3-listen",
                    "PASS",
                    scope=scope,
                    anchors=anchors,
                    measured=max(0, heard.t_us - max(first.t_us, lost.t_us)),
                )
            continue
        late = [e for e in received if e.i > lost.i]
        if len(late) < 2:
            yield _verdict("L3-listen", "NA", scope=scope, anchors=anchors, reason="too little speech after the loss")
            continue
        gone = _handler_exit(v, "audio", late[0].epoch)
        if gone is not None and gone.i < late[1].i:
            yield _verdict("L3-listen", "NA", scope=scope, anchors=anchors, reason="the audio channel ended too")
            continue
        if not _complete(v):
            yield _verdict("L3-listen", "UNKNOWN", scope=scope, anchors=anchors, reason="the run was cut short")
            continue
        replaced = any(e.i > lost.i and e.generation == lost.generation for e in v.of("session.exit_begin")) and any(
            e.i > lost.i and e.t_us <= last.t_us for e in v.of("session.start")
        )
        yield _verdict(
            "L3-listen",
            "FAIL",
            scope=scope,
            clause="speech-lost",
            trigger="new-session-deaf" if replaced else f"hang-up-not-recognised-{lost.payload['mode']}",
            role="session",
            transition="received",
            category="bridge",
            anchors=anchors,
            witnesses=(late[1].i,),
            detail={"frames": len(late)},
            reason=f"{len(late)} frames arrived after the provider hung up and none reached a live session",
        )


def _peer_connected(v: View, i: int) -> bool:
    """The platform holds a control connection at record ``i`` and has introduced itself on it.

    A ``ready`` that was still travelling when its connection dropped does not count.
    """
    up = False
    gone: set[int | None] = set()
    for e in v.of("socket.open", "socket.drop", "socket.text"):
        if e.i > i:
            break
        if e.channel != "control":
            continue
        if e.kind == "socket.text":
            up = up or (e.payload["command"] == "ready" and e.epoch not in gone)
        else:
            up = False
            if e.kind == "socket.drop":
                gone.add(e.epoch)
    return up


def _connection_lost(v: View, i: int, until_us: float) -> Event | None:
    return next(
        (
            e
            for e in v.of("socket.drop")
            if e.channel == "control"
            and e.i > i
            and e.t_us <= until_us
            and e.decision is not None
            and not e.decision.startswith("finale")
        ),
        None,
    )


def _silence_cause(v: View, item: str, first: Event) -> tuple[str, str, int]:
    messages = [m for m in v.audio_messages() if any(s.item == item for s in m.spans)]
    if messages:
        rejected = next((m for m in messages if m.rejected is not None), None)
        if rejected is not None and rejected.rejected is not None:
            reason = rejected.rejected.payload["reason"]
            if reason == "held":
                return "held-without-resume", "contract", rejected.rejected.i
            if reason == "not_admitted":
                return "before-admission", "contract", rejected.rejected.i
            return f"platform-{reason}", "transport", rejected.rejected.i
        failed = next((m for m in messages if m.error is not None), None)
        if failed is not None and failed.error is not None:
            dead = failed.error.payload["error"] == "RuntimeError"
            return (
                ("dead-socket" if dead else "lost-connection"),
                ("bridge" if dead else "transport"),
                failed.error.i,
            )
        cleared = next((e for e in v.of("queue.clear") if messages[0].msg in e.payload["msgs_dropped"]), None)
        if cleared is not None:
            return "cleared-before-playing", "script", cleared.i
        return "lost-in-transit", "transport", messages[-1].attempt.i
    consumed = [e for e in v.consumes if e.item == item and e.payload["type"] == "audio"]
    if consumed and all(e.payload["depth"] > 0 for e in consumed):
        return "tool-depth-stuck", "bridge", consumed[0].i
    refused = next(
        (e for e in reversed(v.of("socket.bind")) if e.channel == "control" and e.payload["result"] == "refused"),
        None,
    )
    if refused is not None:
        holder = _handler_exit(v, "control", refused.payload["holder_before"])
        if holder is None or holder.i > refused.i:
            return "reconnect-refused-while-old-socket-lingers", "assumption", refused.i
    if consumed and not any(e.payload["control_open"] for e in consumed):
        return "bridge-has-no-control-socket", "bridge", consumed[0].i
    if not consumed:
        busy = any(e.task and e.task.startswith("pump") and e.i > first.i for e in v.of("timer.arm"))
        return ("queued-behind-audio" if busy else "pump-stopped"), "bridge", first.i
    return "staged-never-sent", "bridge", consumed[-1].i


def _l5_cause(v: View) -> Iterator[Verdict]:
    for drop in v.of("socket.drop"):
        if drop.payload["code"] != 1000:
            continue
        exit_ = _handler_exit(v, drop.channel, drop.epoch)
        if exit_ is None:
            continue
        scope = f"{drop.channel} {drop.epoch}"
        logged = next(
            (
                e
                for e in v.of("log")
                if drop.i < e.i < exit_.i
                and e.task == exit_.task
                and e.payload["level"] == "error"
                and "endpoint error" in e.payload["template"]
            ),
            None,
        )
        if logged is not None:
            yield _verdict(
                "L5-cause",
                "FAIL",
                scope=scope,
                clause="normal-close-logged-as-error",
                trigger="close-1000",
                role=f"{drop.channel}-handler",
                transition="handler-ended",
                category="bridge",
                anchors=(drop.i, exit_.i),
                witnesses=(logged.i,),
                reason=f"a normal hang-up was logged as {logged.payload.get('error', 'an error')}",
            )
        else:
            yield _verdict("L5-cause", "PASS", scope=scope, anchors=(drop.i, exit_.i))


def _i4_local(v: View) -> Iterator[Verdict]:
    commits: dict[str, list[Event]] = {}
    for e in v.of("tool.commit"):
        commits.setdefault(e.payload["tool_decision"], []).append(e)
    for decision, found in commits.items():
        if len(found) == 1:
            yield _verdict("I4-local", "PASS", scope=decision, anchors=(found[0].i,))
        else:
            yield _verdict(
                "I4-local",
                "FAIL",
                scope=decision,
                clause="repeated-effect",
                trigger="new-session",
                role="tool",
                transition="committed",
                category="script",
                anchors=(found[0].i,),
                witnesses=(found[1].i,),
                reason=f"one scripted decision committed {len(found)} effects; nothing in the bridge deduplicates",
            )


# -- compatibility --------------------------------------------------------------------------


def _compat(v: View) -> Iterator[Verdict]:
    speakers = v.case["media"]["speakers"]
    heard: dict[str, int] = {}
    for e in v.of("model.input"):
        if e.payload["utt"]:
            heard[e.payload["utt"]] = heard.get(e.payload["utt"], 0) + 1
    frames: dict[str, list[Event]] = {}
    for e in v.of("pcm.receive"):
        if not e.payload["unread"]:
            frames.setdefault(e.payload["utt"], []).append(e)
    for utt, received in frames.items():
        info = v.case["media"]["utterances"][utt]
        speaker = speakers[info["speaker"]]
        layout = received[0].payload["format"]
        hz = received[0].payload["hz"]
        count = heard.get(utt, 0)
        anchors, scope = (received[0].i,), utt
        if layout == "04":
            if count:
                yield _verdict("C-format", "PASS", scope=scope, anchors=anchors)
            else:
                yield _verdict(
                    "C-format",
                    "FAIL",
                    scope=scope,
                    clause="frames-ignored",
                    trigger=f"type-04-{hz}",
                    role="decoder",
                    transition="received",
                    category="contract",
                    anchors=anchors,
                    witnesses=(received[0].i,),
                    reason=f"{len(received)} documented 0x04 frames were dropped by the decoder",
                )
            continue
        yield _verdict("C-format", "PASS" if count else "NA", scope=scope, anchors=anchors)
        if speaker["role"] != "human":
            yield _verdict(
                "C-identity",
                "PASS" if not count else "FAIL",
                scope=scope,
                anchors=anchors,
                clause="" if not count else "echo-accepted",
                trigger=speaker["role"],
                role="speaker-filter",
                transition="received",
                category="bridge",
                witnesses=anchors if count else (),
            )
        elif count:
            yield _verdict("C-identity", "PASS", scope=scope, anchors=anchors)
        elif _audio_session_alive(v, received[0].i):
            yield _verdict(
                "C-identity",
                "FAIL",
                scope=scope,
                clause="person-ignored",
                trigger="name-substring",
                role="speaker-filter",
                transition="received",
                category="bridge",
                anchors=anchors,
                witnesses=(received[0].i,),
                reason=f"every frame from {received[0].payload['name']!r} was filtered out",
            )


def _audio_session_alive(v: View, i: int) -> bool:
    """False when input was lost to a failing session rather than to the filter."""
    return not any(
        e.payload["logger"].endswith("pipeline") and "send to Realtime failed" in e.payload["template"]
        for e in v.of("log")
    ) and not any(e.i < i for e in v.of("model.lost"))


def _admission(v: View) -> Iterator[Verdict]:
    early = [
        e for e in v.of("peer.reject") if e.payload["reason"] == "not_admitted" and e.payload["command"] == "sendaudio"
    ]
    if early:
        yield _verdict(
            "C-admission",
            "FAIL",
            scope="call",
            clause="sent-before-admission",
            trigger="early-reply",
            role="new-reply",
            transition="lost",
            category="contract",
            witnesses=(early[0].i,),
            detail={"messages": len(early), "samples": sum(e.payload["samples"] for e in early)},
            reason=f"{len(early)} audio message(s) were sent before the bot was admitted",
        )


MONITORS: tuple[Callable[[View], Iterator[Verdict]], ...] = (
    _r3_clear,
    _r3_stage,
    _r3_yield,
    _r3_restart,
    _r3_hold,
    _r3_history,
    _l1_context,
    _l1_task,
    _l2_stale_send,
    _l2_wrong_close,
    _l2_registry,
    _l3_recover,
    _l3_listen,
    _l5_cause,
    _i4_local,
    _compat,
    _admission,
)


def judge(view: View) -> list[Verdict]:
    """All verdicts for one trace. A trace that does not add up yields only INVALID."""
    if view.problems:
        return [
            _verdict("ledger", "INVALID", scope="trace", reason=problem, detail={}) for problem in view.problems[:5]
        ]
    return [verdict for monitor in MONITORS for verdict in monitor(view)]


def failures(verdicts: list[Verdict]) -> list[str]:
    """Distinct failure signatures, sorted."""
    return sorted({v["signature"] for v in verdicts if v["status"] == "FAIL"})
