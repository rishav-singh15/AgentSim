"""Strict controller-side models and the JSON Schemas generated from them.

``python -m agentsim.contracts --write .`` regenerates the committed schemas; the
test suite fails when they drift. The worker never imports this module.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, StringConstraints, model_validator

from agentsim.evidence.oracles import RULES
from agentsim.wire import EVENT_KINDS, MAX_TIME_US

Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,95}$")]
Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12,64}$")]
Time = Annotated[int, Field(ge=0, le=MAX_TIME_US)]
Count = Annotated[int, Field(ge=0)]
Channel = Literal["control", "audio"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


# -- case ------------------------------------------------------------------------------


class NoFields(Strict):
    pass


class SocketOpen(Strict):
    channel: Channel
    epoch: Annotated[int, Field(ge=1)]


class SocketText(Strict):
    channel: Channel
    epoch: Annotated[int, Field(ge=1)]
    body: dict[str, str | int | bool | None]


class SocketDrop(Strict):
    channel: Channel
    epoch: Annotated[int, Field(ge=1)]
    code: Annotated[int, Field(ge=1000, le=4999)]
    in_flight: Literal["deliver", "lose"]
    notice_us: Time


class Speech(Strict):
    utt: Id


class Capture(Strict):
    utt: Id
    speaker: Id
    start: Count
    samples: Annotated[int, Field(gt=0)]
    hz: Literal[16000, 24000, 32000, 48000]
    format: Literal["01", "04", "legacy"]


class ModelAudio(Strict):
    gen: Annotated[int, Field(ge=1)]
    item: Id
    start: Count
    samples: Annotated[int, Field(gt=0)]
    late: bool


class ModelItem(Strict):
    gen: Annotated[int, Field(ge=1)]
    item: Id


class ModelRecognize(Strict):
    gen: Annotated[int, Field(ge=1)]
    utt: Id
    mode: Literal["closed", "open"]
    done_after_us: Time


class ModelTool(Strict):
    gen: Annotated[int, Field(ge=1)]
    call: Id
    name: Literal["sim_lookup"]
    arguments: Annotated[str, StringConstraints(max_length=400)]
    tool_decision: Id
    after_item: Id | None


class ModelLost(Strict):
    gen: Annotated[int, Field(ge=1)]
    mode: Literal["ok", "away", "error"]


class FaultSendDelay(Strict):
    channel: Literal["control"]
    command: Literal["any", "sendaudio", "interrupt", "sendmsg"]
    nth: Annotated[int, Field(ge=1)]
    delay_us: Annotated[int, Field(gt=0, le=MAX_TIME_US)]
    mode: Literal["return", "deliver", "both"]


class FaultConnect(Strict):
    attempt: Annotated[int, Field(ge=1)]
    delay_us: Time
    error: Literal["refused", "timeout", "rejected"] | None


class FaultClose(Strict):
    gen: Annotated[int, Field(ge=1)]
    delay_us: Time


class FaultIngest(Strict):
    gen: Annotated[int, Field(ge=1)]
    nth: Annotated[int, Field(ge=1)]
    error: Literal["closed_ok", "going_away", "not_connected", "no_close_frame", "other"]


class FaultCancel(Strict):
    role: Literal["handler.control", "handler.audio", "pump"]
    epoch: Annotated[int, Field(ge=1)]


PAYLOADS: dict[str, type[Strict]] = {
    "socket.open": SocketOpen,
    "socket.text": SocketText,
    "socket.drop": SocketDrop,
    "meeting.admit": NoFields,
    "speech.begin": Speech,
    "speech.end": Speech,
    "pcm.capture": Capture,
    "model.audio": ModelAudio,
    "model.done": ModelItem,
    "model.interrupt": ModelItem,
    "model.recognize": ModelRecognize,
    "model.tool": ModelTool,
    "model.lost": ModelLost,
    "fault.send_delay": FaultSendDelay,
    "fault.connect": FaultConnect,
    "fault.close": FaultClose,
    "fault.ingest": FaultIngest,
    "fault.cancel": FaultCancel,
}

Anchor = Annotated[list[str | int], Field(min_length=2, max_length=2)]


class Node(Strict):
    """One exogenous stimulus. ``parents`` lists ``[anchor, offset_us]`` pairs."""

    key: Id
    kind: Literal[tuple(PAYLOADS)]  # type: ignore[valid-type]
    parents: list[Anchor]
    stream: Id | None
    epoch: int | None
    earliest_us: Time
    latest_us: Time | None
    payload: dict[str, Any]
    unit: Annotated[str, StringConstraints(max_length=96)]
    required: bool

    @model_validator(mode="after")
    def _payload_matches_kind(self) -> Node:
        PAYLOADS[self.kind].model_validate(self.payload, strict=True)
        for anchor, offset in self.parents:
            if not isinstance(anchor, str) or isinstance(offset, bool) or not isinstance(offset, int):
                raise ValueError(f"{self.key}: a parent is [anchor, offset_us]")
            if offset < 0:
                raise ValueError(f"{self.key}: negative offset from {anchor}")
        return self


class Item(Strict):
    band: Annotated[int, Field(ge=0, lt=15)]
    response: Id
    turn: Count
    gen: Annotated[int, Field(ge=1)]
    samples: Annotated[int, Field(gt=0)]
    viable: bool


class Speaker(Strict):
    band: Annotated[int, Field(ge=0, lt=15)]
    id: Id
    name: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    role: Literal["human", "self", "configured"]


class Utterance(Strict):
    speaker: Id
    turn: Count
    intent: Literal["interrupt", "backchannel", "side", "echo", "turn"]


class Media(Strict):
    recipe: Literal["agentsim-ramp-v1"]
    items: dict[Id, Item]
    speakers: dict[Id, Speaker]
    utterances: dict[Id, Utterance]


class PeerModel(Strict):
    start_buffer_us: Time
    clear_us: Time
    commit_us: Time
    on_disconnect: Literal["retain", "discard"]


class Link(Strict):
    audio_in_us: Time
    control_in_us: Time
    control_out_us: Time
    jitter: dict[Literal["audio_in", "control_in", "control_out"], list[Time]]


class Finale(Strict):
    order: Literal["control_first", "audio_first", "tie"]
    gap_us: Time
    settle_us: Time


class Limits(Strict):
    virtual_us: Time
    drain_us: Time
    records: Annotated[int, Field(gt=0, le=200_000)]
    turns: Annotated[int, Field(gt=0, le=1_000_000)]


class Budgets(Strict):
    yield_us: Time
    reaction_us: Time
    recover_us: Time
    epsilon_us: Time


class Settings(Strict):
    chunk_ms: Annotated[int, Field(ge=40, le=2000)]
    pace_ms: Annotated[int, Field(ge=0, le=500)]
    platform: Literal["meet", "zoom", "teams", "permissive"]
    peer: PeerModel
    link: Link
    finale: Finale
    limits: Limits
    budgets: Budgets


class Genome(Strict):
    scenario: Id
    params: dict[Id, int | str]
    features: list[Id]
    ties: list[Count]
    tie_seed: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class Assertions(Strict):
    rules: list[Literal[tuple(RULES)]]  # type: ignore[valid-type]
    goal: list[Id]


class Case(Strict):
    schema_version: Literal[1]
    case_id: Hex
    scenario: Id
    stratum: Literal["A", "B", "C", "D", "diagnostic", "control"]
    profile: Literal["B", "B-lite", "T"]
    settings: Settings
    media: Media
    graph: Annotated[list[Node], Field(min_length=1, max_length=5000)]
    ties: list[Count]
    tie_seed: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    assertions: Assertions
    genome: Genome | None
    notes: list[str]


# -- run evidence ------------------------------------------------------------------------


class Choice(Strict):
    site: Id
    occurrence: Count
    domain_hash: Hex
    available_keys: list[str]
    selected_key: str
    raw_draw: Count
    reason: Literal["tape", "stream"]


#: Payload fields a monitor relies on, by record kind.
EVENT_PAYLOAD_FIELDS: dict[str, tuple[str, ...]] = {
    "bridge.consume": ("type", "control_open", "depth", "staged"),
    "buffer.append": ("buf", "bytes", "before", "after"),
    "buffer.drop": ("buf", "bytes", "before", "after"),
    "buffer.flush": ("buf", "bytes", "before", "after"),
    "buffer.remove": ("buf", "bytes", "before", "after"),
    "handler.exit": ("outcome", "client_state", "application_state", "still_registered"),
    "log": ("logger", "level", "template"),
    "model.connect": ("attempt", "outcome"),
    "model.emit": ("type",),
    "model.input": ("samples", "content", "utt"),
    "model.lost": ("mode",),
    "model.recognize": ("utt", "mode"),
    "pcm.receive": ("utt", "speaker", "samples", "hz", "format", "unread"),
    "peer.deliver": ("msg", "command"),
    "peer.lost": ("msg", "reason"),
    "peer.reject": ("msg", "command", "reason", "samples"),
    "queue.add": ("msg", "samples", "hz", "start_ticks", "end_ticks"),
    "queue.clear": ("msg", "reason", "cut_ticks", "msgs_dropped", "samples_dropped"),
    "registry": ("control", "audio", "session", "contexts", "staged", "depth"),
    "render.span": ("msg", "samples", "of", "start_ticks", "end_ticks", "reason"),
    "run.end": ("termination", "unreleased", "suppressed"),
    "sdk.enqueue": ("type",),
    "send.attempt": ("msg", "command"),
    "send.block": ("msg", "delay_us"),
    "send.error": ("msg", "error"),
    "send.return": ("msg",),
    "socket.bind": ("result", "holder_before"),
    "socket.drop": ("code", "in_flight", "notice_us"),
    "socket.text": ("command", "unread"),
    "speech.begin": ("utt", "speaker", "intent", "turn"),
    "task.cancel": ("role", "waiting_on"),
    "task.residual": ("role", "waiting_on", "session_closed"),
    "timer.arm": ("until_us",),
    "tool.begin": ("call", "tool_decision"),
    "tool.commit": ("call", "tool_decision"),
}


class EventRecord(Strict):
    """One line of ``events.jsonl``. Unknown optional identities are null."""

    v: Literal[1]
    i: Annotated[int, Field(ge=1)]
    t_us: Time
    microstep: Count
    kind: Literal[tuple(EVENT_KINDS)]  # type: ignore[valid-type]
    origin: Literal["world", "platform", "peer", "model", "sdk", "bridge", "tool"]
    bot: Id | None
    generation: int | None
    channel: Channel | None
    epoch: int | None
    direction: Literal["in", "out"] | None
    seq: int | None
    parents: list[int]
    task: str | None
    item: Id | None
    decision: str | None
    payload: dict[str, Any]

    @model_validator(mode="after")
    def _shape(self) -> EventRecord:
        if any(p >= self.i or p < 1 for p in self.parents):
            raise ValueError(f"record {self.i} has a parent that is not earlier")
        missing = [f for f in EVENT_PAYLOAD_FIELDS.get(self.kind, ()) if f not in self.payload]
        if missing:
            raise ValueError(f"record {self.i} ({self.kind}) lacks {', '.join(missing)}")
        return self


class VerdictRecord(Strict):
    rule: Literal[(*RULES, "ledger")]  # type: ignore[valid-type]
    revision: Literal[1]
    scope: str
    status: Literal["PASS", "FAIL", "UNKNOWN", "NA", "INVALID"]
    clause: str
    category: Literal["", "bridge", "contract", "script", "transport", "assumption"]
    anchor_ids: list[int]
    witness_ids: list[int]
    measured: int | float | None
    threshold: int | float | None
    units: Literal["us"] | None
    reason: str
    detail: dict[str, Any]
    signature: str | None

    @model_validator(mode="after")
    def _fail_needs_witness(self) -> VerdictRecord:
        if (self.status == "FAIL") != (self.signature is not None):
            raise ValueError("a signature belongs to a failure, and only to a failure")
        if self.status == "FAIL" and not self.witness_ids:
            raise ValueError(f"{self.rule} failed without a witness")
        return self


class Fingerprint(Strict):
    """What has to match before two traces may be compared byte for byte."""

    bridge_sha: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    source_digest: Hex
    sdk_digest: Hex
    target_lock: Hex
    python: str
    implementation: str
    system: str
    machine: str
    libc: str
    byteorder: Literal["little", "big"]
    numpy: str
    resampler: str
    loop: str
    hash_seed: str


class Manifest(Strict):
    schema_version: Literal[1]
    run_id: Hex
    case_id: Hex
    lane: Annotated[str, StringConstraints(pattern=r"^(upstream|mutant:M[0-9]{2})$")]
    profile: Literal["B", "B-lite", "T"]
    agentsim_version: str
    engine_digest: Hex
    oracle_revision: int
    fingerprint: Fingerprint
    replay_level: Literal["D0", "D1"]
    termination: Literal["complete", "bound"]
    trace_digest: Hex
    choices_digest: Hex
    verdict_digest: Hex
    files: dict[str, Hex]


class Witness(Strict):
    """Where something was first seen, with everything needed to run that case again."""

    attempt: Count
    ordinal: Count
    cpu_ns: Count
    wall_ns: Count
    genome: Genome
    trace_digest: Hex


class InvalidRun(Strict):
    attempt: Count
    reason: str


class CellRuns(Strict):
    """One entry per attempt in ``cost_us``, one per valid case in the other columns."""

    cost_us: list[Count]
    scenario: list[Count]
    signatures: list[list[Count]]
    fresh: list[Count]
    mask: list[int]


class CampaignCell(Strict):
    """One arm on one stratum or fault inside one block. Which signatures share a cause is
    decided in review and joined later; it is never written back here."""

    experiment_id: Id
    block: Count
    policy: Literal["random", "swarm", "adaptive", "no-novelty", "uniform-parent", "no-timing", "flat-progress"]
    lane: Annotated[str, StringConstraints(pattern=r"^(upstream|mutant:M[0-9]{2})$")]
    stratum: Id
    templates: list[Id]
    budget_ns: Count
    spent_ns: Count
    overrun_ns: Count
    wall_ns: Count
    policy_ns: Count
    ended: Literal["budget", "killed", "wall"]
    attempts: Count
    valid: Count
    invalid: list[InvalidRun]
    bounded: list[Count]
    rejected_proposals: Count
    goals: Count
    coverage: dict[str, Count]
    coverage_at: dict[str, dict[str, Count]]
    signatures: list[str]
    first: dict[str, Witness]
    kill: Witness | None
    shared_candidates: Count
    masks: list[list[Id]]
    mask_ns: list[Count]
    runs: CellRuns
    traces: Annotated[str, StringConstraints(pattern=r"^([0-9a-f]{8})*$")]

    @model_validator(mode="after")
    def _columns_line_up(self) -> CampaignCell:
        if self.attempts != self.valid + len(self.invalid) or len(self.runs.cost_us) != self.attempts:
            raise ValueError("attempts do not add up")
        columns = (self.runs.scenario, self.runs.signatures, self.runs.fresh, self.runs.mask)
        if any(len(c) != self.valid for c in columns) or len(self.traces) != 8 * self.valid:
            raise ValueError("a column does not match the number of valid cases")
        if set(self.first) != set(self.signatures):
            raise ValueError("every signature needs a first witness")
        return self


class ResultBundle(Strict):
    schema_version: Literal[1]
    experiment_id: Id
    protocol_digest: Hex
    lanes: list[str]
    attempted: Count
    completed: Count
    censored: Count
    invalid_by_reason: dict[str, Count]
    family_registry_digest: Hex
    analysis_version: str
    raw_row_digest: Hex
    tables: dict[str, Any]


Stage = Literal["simulator", "challenge", "modelled", "local-observation", "adjudicated"]


class Reduction(Strict):
    original_events: Count
    minimal_events: Count
    removable_left: Count
    one_minimal: bool
    unresolved_deletions: list[str]
    tests: Count
    unresolved_tests: Count
    stopped_early: bool


class CleanTwin(Strict):
    """The minimal case with the suspected trigger taken away and every other time kept."""

    removed: list[str]
    changed: dict[str, dict[str, int | str]]
    means: str
    family_still_seen: Literal[False]


class CaseReview(Strict):
    """What was checked before a mechanism was allowed to count. One per shipped witness."""

    schema_version: Literal[1]
    family: Id
    signature: str
    lane: Literal["upstream"]
    reviewer: str
    origin: str
    genome: Genome
    located: list[str]
    cold_replays: dict[Literal["original", "minimal"], Count]
    reduction: Reduction
    #: A sentence instead of a twin when every possible stimulus contains the trigger.
    clean_twin: CleanTwin | str
    repair: Id
    repair_removes_it: Literal[True]
    repair_adds: list[str]
    conclusion: Stage
    doubts: str


class PooledWitness(Strict):
    genome: Genome
    trace_digest: Hex


class CampaignReview(Strict):
    """One row of ``reviews.jsonl``: a distinct failure pooled over all arms of a campaign.
    Neither the arm, the block nor the time of discovery is shown to the reviewer."""

    lane: str
    signature: str
    family: Id | None
    #: ``planted-fault``: seen only while a labelled fault was active, so not a failure of the bridge.
    stage: Stage | Literal["unreviewed", "planted-fault"]
    counted: bool
    witness: PooledWitness


class ReviewFile(RootModel[CaseReview | CampaignReview]):
    """``cases/*/*/review.json`` and the rows of ``experiments/results/*/reviews.jsonl``."""


SCHEMAS: dict[str, type[BaseModel]] = {
    "case.schema.json": Case,
    "event.schema.json": EventRecord,
    "manifest.schema.json": Manifest,
    "verdict.schema.json": VerdictRecord,
    "result.schema.json": ResultBundle,
}


#: Lives with the experiments, not with the record schemas.
REVIEW_SCHEMA = "review-schema.json"


def schema_document(name: str) -> dict[str, Any]:
    document = (ReviewFile if name == REVIEW_SCHEMA else SCHEMAS[name]).model_json_schema()
    document["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    document["$id"] = f"urn:agentsim:{name.removesuffix('.json').removesuffix('.schema').removesuffix('-schema')}:1"
    if name == "event.schema.json":
        document["allOf"] = [
            {
                "if": {"properties": {"kind": {"const": kind}}},
                "then": {"properties": {"payload": {"required": list(fields)}}},
            }
            for kind, fields in sorted(EVENT_PAYLOAD_FIELDS.items())
        ]
    return document


def schema_text(name: str) -> str:
    return json.dumps(schema_document(name), indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Regenerate the committed JSON Schemas.")
    parser.add_argument("--write", type=Path, required=True, metavar="ROOT", help="the project directory")
    args = parser.parse_args(argv)
    for directory, names in (("schemas", list(SCHEMAS)), ("experiments", [REVIEW_SCHEMA])):
        (args.write / directory).mkdir(parents=True, exist_ok=True)
        for name in names:
            (args.write / directory / name).write_text(schema_text(name), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
