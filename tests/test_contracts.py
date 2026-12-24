"""V7 support: documents are strict, schemas are current, and frames are bounded."""

from __future__ import annotations

import copy
import io
import json
import struct
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from agentsim.config import Paths, load_toml, resolve
from agentsim.contracts import REVIEW_SCHEMA, SCHEMAS, CampaignCell, Case, EventRecord, schema_text
from agentsim.evidence.oracles import RULES
from agentsim.wire import (
    EVENT_KINDS,
    MAX_FRAME_BYTES,
    WireError,
    canonical,
    event_from_dict,
    event_from_row,
    event_to_dict,
    loads,
    read_frame,
    safe_id,
    write_frame,
)
from agentsim.world.compiler import SHAPES, compile_case, default_settings, plain_genome
from tests.test_stats import cell

ROOT = Path(__file__).parent.parent


@pytest.mark.parametrize("name", [*sorted(SCHEMAS), REVIEW_SCHEMA])
def test_committed_schemas_are_current(name: str) -> None:
    directory = ROOT / ("experiments" if name == REVIEW_SCHEMA else "schemas")
    assert (directory / name).read_text(encoding="utf-8") == schema_text(name), (
        "run: uv run --no-sync python -m agentsim.contracts --write ."
    )


def test_defaults_file_and_compiler_agree(paths: Paths) -> None:
    assert load_toml(paths.configs / "defaults.toml")["settings"] == default_settings()
    assert resolve(paths)["settings"] == default_settings()


def test_every_scenario_has_a_shape_and_known_rules(catalog: dict) -> None:
    assert set(catalog) == set(SHAPES)
    for spec in catalog.values():
        assert set(spec["rules"]) <= set(RULES), spec["id"]
        assert spec["title"] and spec["expects"] and spec["evidence"] and spec["basis"], spec["id"]
        Case.model_validate(compile_case(plain_genome(spec["id"]), catalog))


@pytest.fixture
def case(catalog: dict) -> dict[str, Any]:
    return compile_case(plain_genome("S01"), catalog)


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.__setitem__("extra", 1),
        lambda c: c["settings"].__setitem__("chunk_ms", "240"),
        lambda c: c["settings"].__setitem__("chunk_ms", 240.0),
        lambda c: c["graph"][0].__setitem__("kind", "socket.exec"),
        lambda c: c["graph"][0]["payload"].__setitem__("path", "/etc/passwd"),
        lambda c: c["graph"][0].__setitem__("earliest_us", -1),
        lambda c: c.__setitem__("schema_version", 2),
        lambda c: c["assertions"]["rules"].append("R9-imaginary"),
    ],
    ids=["unknown field", "text for a number", "float for an integer", "unknown event", "extra payload field",
         "negative time", "future schema", "unknown rule"],
)  # fmt: skip
def test_cases_are_strict(case: dict[str, Any], change: Any) -> None:
    broken = copy.deepcopy(case)
    change(broken)
    with pytest.raises(ValidationError):
        Case.model_validate(broken)


def test_events_round_trip_and_need_their_fields() -> None:
    row = [3, 10, 1, "send.block", "peer", "b1", 1, "control", 1, "out", 2, [1, 2], "pump-1", None, None,
           {"msg": 2, "delay_us": 5, "fault": "slow"}]  # fmt: skip
    document = event_to_dict(event_from_row(row))
    EventRecord.model_validate(document)
    assert list(event_from_dict(document)) == row
    del document["payload"]["delay_us"]
    with pytest.raises(ValidationError):
        EventRecord.model_validate(document)
    assert all(isinstance(text, str) and text for text in EVENT_KINDS.values()), "every record kind is explained"


def test_campaign_rows_must_add_up() -> None:
    good = cell(0, "random", "A", {})
    CampaignCell.model_validate(good)
    for change in (
        lambda c: c.__setitem__("attempts", 9),
        lambda c: c["runs"]["fresh"].pop(),
        lambda c: c.__setitem__("traces", "0" * 31),
        lambda c: c["signatures"].append("never witnessed"),
    ):
        bad = copy.deepcopy(good)
        change(bad)
        with pytest.raises(ValidationError):
            CampaignCell.model_validate(bad)


# -- the wire ---------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ['{"a":1,"a":2}', '{"a":NaN}', "[Infinity]"])
def test_ambiguous_json_is_refused(text: str) -> None:
    with pytest.raises(WireError):
        loads(text)


json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-(2**53), 2**53) | st.text(max_size=20),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner, max_size=4),
    max_leaves=12,
)


@given(json_values)
def test_canonical_form_is_stable_and_lossless(value: Any) -> None:
    data = canonical(value)
    assert loads(data) == value
    assert canonical(loads(data)) == data


@given(json_values)
def test_frames_round_trip(value: Any) -> None:
    stream = io.BytesIO()
    write_frame(stream, value)
    stream.seek(0)
    assert read_frame(stream) == value


def test_an_oversized_frame_is_refused_before_it_is_read() -> None:
    class Endless(io.BytesIO):
        def read(self, size: int = -1) -> bytes:  # type: ignore[override]
            assert size <= 4, "nothing beyond the length may be read"
            return super().read(size)

    with pytest.raises(WireError, match="announced a frame"):
        read_frame(Endless(struct.pack(">I", MAX_FRAME_BYTES + 1)))


def test_a_truncated_frame_is_an_error() -> None:
    with pytest.raises((EOFError, WireError)):
        read_frame(io.BytesIO(struct.pack(">I", 10) + b"{}"))


@pytest.mark.parametrize("name", ["", "../x", "a b", "a/b", "x" * 97, ".hidden"])
def test_unsafe_identifiers(name: str) -> None:
    with pytest.raises(WireError):
        safe_id(name)


def test_no_pickle_or_dynamic_code_in_the_package() -> None:
    for path in (ROOT / "src").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for word in ("import pickle", "import marshal", "import dill", "yaml.load(", "eval("):
            assert word not in text, f"{path.name} uses {word}"


def test_configs_parse(paths: Paths) -> None:
    from agentsim.search.campaign import load_plan
    from agentsim.search.sweep import is_sweep, load_sweep

    catalog = paths.catalog()
    for path in sorted(paths.configs.glob("*.toml")):
        if path.name == "defaults.toml":
            continue
        document = load_sweep(path, catalog) if is_sweep(path) else load_plan(path, catalog)
        assert document["id"] == path.stem, "the file name and the experiment id must match"
        json.dumps(document)
