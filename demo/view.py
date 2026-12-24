"""Everything the demo computes, without a line of user interface.

Reads the exported data, checks it against its checksums, and turns recorded cases into
plain rows and charts. It never runs the bridge and never fetches anything.
"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_right
from math import ceil
from pathlib import Path
from typing import Any

import altair as alt

#: Rows stay inside their layers, so that the drawing and the moving cursor are separate things.
alt.data_transformers.consolidate_datasets = False

DATA = Path(__file__).resolve().parent / "data"
CASE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")
MAX_JSON = 4_000_000
MAX_ZIP = 2_000_000

INK, SOFT, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
PARTICIPANT, REPLY, OLD = "#257de0", "#00a07d", "#e5601f"
ARMS = {"random": "#008a17", "swarm": "#e0609a", "adaptive": "#6a4ce2"}
FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif'

LANES = ("Participant", "Provider sends", "Waiting in bridge", "On the way", "Heard in the call", "Connections")
WHO = {
    "participant": "Participant",
    "provider": "Provider",
    "bridge": "Bridge",
    "platform": "Platform",
    "connection": "Connection",
    "fault": "Planted fault",
}


class DataError(RuntimeError):
    """The data shipped with the demo is missing or does not match its checksums."""


# -- reading -----------------------------------------------------------------------------------


def _read(path: Path, limit: int, want: str | None = None) -> bytes:
    if not path.is_file() or path.is_symlink():
        raise DataError(f"{path.name} is missing")
    if path.stat().st_size > limit:
        raise DataError(f"{path.name} is larger than expected")
    data = path.read_bytes()
    if want is not None and hashlib.sha256(data).hexdigest() != want:
        raise DataError(f"{path.name} does not match its checksum")
    return data


def load_index(root: Path = DATA) -> dict[str, Any]:
    index: dict[str, Any] = json.loads(_read(root / "index.json", MAX_JSON))
    if index.get("schema_version") != 1:
        raise DataError("index.json has an unknown version")
    for entry in index["cases"]:
        if not CASE_ID.match(entry["id"]):
            raise DataError("index.json names an unsafe case id")
    return index


def load_case(entry: dict[str, Any], root: Path = DATA) -> dict[str, Any]:
    case: dict[str, Any] = json.loads(_read(root / "cases" / f"{entry['id']}.json", MAX_JSON, entry["sha256"]))
    return case


def load_download(entry: dict[str, Any], root: Path = DATA) -> bytes:
    return _read(root / "cases" / f"{entry['id']}.zip", MAX_ZIP, entry["zip_sha256"])


def load_study(index: dict[str, Any], root: Path = DATA) -> dict[str, Any]:
    study: dict[str, Any] = json.loads(_read(root / "study.json", MAX_JSON, index["study_sha256"]))
    return study


# -- one recording --------------------------------------------------------------------------------


def window(case: dict[str, Any]) -> list[float]:
    """The part worth looking at first: from just before the first marker to after the last."""
    low, high = case["range"]
    times = [m["at"] for m in case["markers"]] + [s["end"] for s in case["heard"] if s["old"]]
    times += [case["chain"][-1]["at"]] if case["chain"] else []
    if not times:
        return [low, high]
    since = max(0.0, min(times))
    fresh = [s["start"] for s in case["heard"] if not s["old"] and s["start"] >= since]
    answers = [s["end"] for s in case["model"] if s["start"] >= since]
    if fresh:
        times.append(min(fresh) + 250)
    elif answers:  # an answer that nobody hears belongs in the picture too
        times.append(min(answers) + 50)
    left, right = max(low, min(times) - 200), min(high, max(times) + 150)
    if right - left < 400:  # short recordings: as much as there is, up to 400 ms
        right = min(high, left + 400)
        left = max(low, right - 400)
    return [left, right]


def level(steps: list[list[float]], t: float) -> float:
    """The value of a step function at one instant."""
    place = bisect_right([s[0] for s in steps], t) - 1
    return float(steps[place][1]) if place >= 0 else 0.0


def waiting(case: dict[str, Any], low: float, high: float) -> list[dict[str, float]]:
    """Audio in the session's queue and in the bridge's buffer: at both edges and at every change between."""
    changes = {s[0] for s in case["queued"]} | {s[0] for s in case["staged"]}
    times = [low, *sorted(t for t in changes if low < t < high), high]
    return [{"at": t, "queued": level(case["queued"], t), "staged": level(case["staged"], t)} for t in times]


def state_at(case: dict[str, Any], t: float) -> dict[str, str]:
    """What each part of the system holds at one instant, in words."""
    talking = [s["who"] for s in case["speech"] if s["start"] <= t < s["end"]]
    lost = any(s["start"] <= t < s["end"] for s in case["unheard"])
    sending = [s["reply"] for s in case["model"] if s["start"] <= t <= s["end"]]
    flying = [m for m in case["messages"] if m["sent"] <= t and (m["received"] is None or t < m["received"])]
    flying = [m for m in flying if m["received"] is not None or m["fate"] == "delivered"]
    heard = [s for s in case["heard"] if s["start"] <= t < s["end"]]
    if not heard:
        audible = "nothing"
    elif heard[0]["old"]:
        audible = f"old reply {heard[0]['reply']}"
    else:
        audible = f"reply {heard[0]['reply']}"
    amounts = {"queued": level(case["queued"], t), "staged": level(case["staged"], t)}
    held = ", ".join(f"{ms:.0f} ms {where}" for where, ms in amounts.items() if ms)
    return {
        "Participant": " and ".join(talking) + " talking" + (", reaching nobody" * lost) if talking else "silent",
        "Provider": f"sending reply {sending[0]}" if sending else "idle",
        "In the bridge": held or "nothing",
        "On the way": ", ".join(
            "clear" if m["kind"] == "clear" else f"{m['audio_ms']:.0f} ms {m['kind']}" for m in flying
        )
        or "nothing",
        "Heard in the call": audible,
    }


def moments(case: dict[str, Any]) -> list[tuple[float, str]]:
    """Markers with everything that happens at the same instant on one line."""
    out: dict[float, list[str]] = {}
    for m in case["markers"]:
        out.setdefault(m["at"], []).append(m["name"])
    return [(at, ", ".join(names)) for at, names in sorted(out.items())]


def neighbour(case: dict[str, Any], t: float, step: int) -> float:
    """The next or previous marker, or the same time when there is none."""
    times = [at for at, _ in moments(case)]
    later = [x for x in times if x > t + 1e-6]
    earlier = [x for x in times if x < t - 1e-6]
    if step > 0:
        return later[0] if later else t
    return earlier[-1] if earlier else t


def rescore(case: dict[str, Any], yield_ms: float, reaction_ms: float) -> list[dict[str, Any]]:
    """The two time limits applied to the recorded times. Nothing is executed again."""
    limits = {"R3-yield": yield_ms, "R3-clear": reaction_ms}
    out = []
    for v in case["verdicts"]:
        limit = limits.get(v["rule"])
        if limit is None or v["measured_ms"] is None or v["limit_ms"] is None:
            continue
        out.append(
            {
                "rule": v["rule"],
                "measured": v["measured_ms"],
                "limit": limit,
                "status": "PASS" if v["measured_ms"] <= limit else "FAIL",
                "changed": limit != v["limit_ms"],
            }
        )
    return out


def plain(reason: str) -> str:
    """A recorded reason without its closing code word and full stop."""
    return re.sub(r" \([a-z-]+\)$", "", reason.rstrip("."))


def headline(case: dict[str, Any]) -> str:
    """One sentence about what was heard."""
    old = [s for s in case["heard"] if s["old"]]
    if old:
        total, end = sum(s["end"] - s["start"] for s in old), max(s["end"] for s in old)
        went = "went on for" if abs(total - end) < 1 else "was still heard"
        return f"The old reply {went} {end:.0f} ms after the cut-in."
    answers = [s["start"] for s in case["heard"]]
    turns = [s["end"] for s in case["speech"]]
    if answers and turns and min(answers) >= max(turns):
        return f"The agent answered {min(answers) - max(turns):.0f} ms after the participant had finished."
    return "No old reply was heard."


def table_rows(case: dict[str, Any], low: float, high: float) -> list[dict[str, Any]]:
    return [
        {"Time (ms)": row["at"], "Where": WHO[row["who"]], "What happened": row["what"]}
        for row in case["table"]
        if low <= row["at"] <= high
    ]


# -- the timeline ------------------------------------------------------------------------------------


def _lane(name: str) -> int:
    """Lanes are numbered from the top; the axis runs the other way."""
    return len(LANES) - 1 - LANES.index(name)


def _bar(name: str, start: float, end: float, kind: str, text: str, thick: float = 0.36) -> dict[str, Any]:
    middle = _lane(name) + 0.5
    return {
        "start": start,
        "end": end,
        "low": middle - thick / 2,
        "high": middle + thick / 2,
        "kind": kind,
        "text": text,
        "lane": name,
        "length": round(end - start, 1),
    }


#: Height of each thin line inside its lane.
CONNECTIONS = {"control socket": 0.16, "audio socket": -0.12, "provider session": -0.4}


def bars(case: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [
        _bar("Participant", s["start"], s["end"], "participant", f"{s['who']} ({s['intent']})") for s in case["speech"]
    ]
    for s in case["unheard"]:
        row = _bar(
            "Participant", s["start"], max(s["end"], s["start"] + 4), "unheard", "speech that reached nobody", 0.1
        )
        row["low"], row["high"] = row["low"] - 0.3, row["high"] - 0.3
        rows.append(row)
    rows += [
        _bar(
            "Provider sends", s["start"], s["end"], "reply", f"reply {s['reply']}, {s['audio_ms']:.0f} ms of audio", 0.2
        )
        for s in case["model"]
    ]
    for s in case["heard"]:
        kind = "old" if s["old"] else "reply"
        rows.append(
            _bar("Heard in the call", s["start"], s["end"], kind, f"{'old ' if s['old'] else ''}reply {s['reply']}")
        )
    for s in case["connections"]:
        row = _bar("Connections", s["start"], s["end"], "link", s["name"], 0.07)
        row["low"] += CONNECTIONS[s["name"]]
        row["high"] += CONNECTIONS[s["name"]]
        rows.append(row)
    return rows


def _stale(case: dict[str, Any], message: dict[str, Any]) -> bool:
    """Audio of a reply that had been interrupted before this message was sent."""
    old = {s["reply"] for s in case["heard"] if s["old"]}
    first = {r: min((s["start"] for s in case["model"] if s["reply"] == r), default=0) for r in message["replies"]}
    return message["sent"] > 0 and any(r in old or at < 0 for r, at in first.items())


def flights(case: dict[str, Any]) -> list[dict[str, Any]]:
    """One slanted line per message, from sent (top of its lane) to received (bottom)."""
    top, bottom = _lane("On the way") + 0.82, _lane("On the way") + 0.18
    rows = []
    for number, m in enumerate(case["messages"]):
        kind = "clear" if m["kind"] == "clear" else "old" if m["kind"] == "audio" and _stale(case, m) else "reply"
        carries = f" of reply {' and '.join(m['replies'])}" if m["replies"] else ""
        text = (
            "clear the queue"
            if m["kind"] == "clear"
            else f"{m['audio_ms']:.0f} ms{carries}"
            if m["audio_ms"]
            else "chat"
        )
        end = m["received"] if m["received"] is not None else m["sent"]
        for at, y in ((m["sent"], top), (end, bottom if m["received"] is not None else top)):
            rows.append(
                {"id": number, "at": at, "y": y, "kind": kind, "text": text, "fate": m["fate"], "sent": m["sent"]}
            )
    return sorted(rows, key=lambda r: r["kind"] == "clear")  # drawn last, so it stays visible


CURSOR = "cursor"
LANE_PX = 46
STRIP = (-10, -32, -54, -76)  # pixels above the plot, for marks that would otherwise overlap
ROOM = 0.085  # of the width: enough for a number on a phone


def numbered(case: dict[str, Any], low: float, high: float) -> list[dict[str, Any]]:
    """The marks inside a window, with their numbers and the row in which each has room."""
    shown = [(at, name) for at, name in moments(case) if low <= at <= high]
    room, last, out = ROOM * (high - low), [low - 2 * (high - low)] * len(STRIP), []
    for k, (at, name) in enumerate(shown):
        row = next((r for r in range(len(STRIP)) if at - last[r] >= room), len(STRIP) - 1)
        last[row] = at
        out.append({"number": str(k + 1), "at": at, "name": name, "row": row})
    return out


def _mark_rules(marks: list[dict[str, Any]]) -> alt.Chart:
    return alt.Chart(alt.Data(values=marks)).mark_rule(color=AXIS, strokeWidth=1).encode(x="at:Q")


def _mark_numbers(marks: list[dict[str, Any]]) -> list[alt.Chart]:
    layers = []
    tip = [alt.Tooltip("name:N", title="Mark"), alt.Tooltip("at:Q", title="At (ms)", format=".1f")]
    for row in sorted({m["row"] for m in marks}):
        base = alt.Chart(alt.Data(values=[m for m in marks if m["row"] == row]))
        disc = base.mark_point(filled=True, size=330, color=INK, opacity=1, stroke="white", strokeWidth=1.5)
        text = base.mark_text(color="white", fontSize=12, fontWeight="bold")
        place = {"x": "at:Q", "y": alt.value(STRIP[row])}
        layers += [disc.encode(**place, tooltip=tip), text.encode(**place, text="number:N", tooltip=tip)]
    return layers


def _connection_names(low: float) -> alt.Chart:
    """Which of the three thin lines is which connection."""
    middle = _lane("Connections") + 0.5
    rows = [{"at": low, "y": middle + dy, "name": name.split()[0]} for name, dy in CONNECTIONS.items()]
    return (
        alt.Chart(alt.Data(values=rows))
        .mark_text(align="left", baseline="bottom", dx=3, dy=-1, fontSize=10, color=SOFT)
        .encode(x="at:Q", y="y:Q", text="name:N")
    )


def timeline(case: dict[str, Any], span: list[float], yield_ms: float | None = None) -> dict[str, Any]:
    """Six aligned lanes on one plot, so that a single cursor crosses all of them.

    The drawing is the same at every instant. Only the cursor moves, and it reads its place
    from the data named ``CURSOR``: see ``with_cursor``. Playing would stutter otherwise,
    because building this takes longer than a frame.
    """
    low, high = span
    x = alt.X(
        "start:Q",
        scale=alt.Scale(domain=[low, high], nice=False, clamp=True),
        axis=alt.Axis(title=f"milliseconds after {case['zero']}", grid=True, gridColor=GRID, tickCount=8),
    )
    names = " : ".join(f"datum.value == {_lane(n) + 0.5} ? '{n}'" for n in LANES) + " : ''"
    y = alt.Y(
        "low:Q",
        scale=alt.Scale(domain=[0, len(LANES)], nice=False),
        axis=alt.Axis(
            values=[k + 0.5 for k in range(len(LANES))],
            labelExpr=names,
            labelOverlap=False,
            title=None,
            grid=False,
            ticks=False,
        ),
    )
    colour = alt.Color(
        "kind:N",
        scale=alt.Scale(
            domain=["participant", "reply", "old", "clear", "link", "unheard"],
            range=[PARTICIPANT, REPLY, OLD, INK, AXIS, INK],
        ),
        legend=None,
    )
    inside = f"datum.end >= {low} && datum.start <= {high}"
    spans = (
        alt.Chart(alt.Data(values=bars(case)))
        .mark_bar(cornerRadius=2)
        .encode(
            x=x,
            x2="end:Q",
            y=y,
            y2="high:Q",
            color=colour,
            tooltip=[
                alt.Tooltip("lane:N", title="Lane"),
                alt.Tooltip("text:N", title="What"),
                alt.Tooltip("start:Q", title="From (ms)", format=".1f"),
                alt.Tooltip("end:Q", title="To (ms)", format=".1f"),
            ],
        )
        .transform_filter(inside)
    )
    # Old audio is also outlined and named, so that it never depends on colour alone.
    named = (
        alt.Chart(alt.Data(values=[r for r in bars(case) if r["kind"] == "old"]))
        .mark_rule(strokeDash=[3, 2], strokeWidth=1.5, color=INK)
        .encode(x=x, x2="end:Q", y=alt.Y("high:Q"))
        .transform_filter(inside)
    )
    base = _lane("Waiting in bridge") + 0.14
    amounts = waiting(case, low, high)
    tallest = max([a["queued"] + a["staged"] for a in amounts] + [case["chunk_ms"]])
    steps = [
        {
            "at": a["at"],
            "base": base,
            "staged": base + 0.7 * a["staged"] / tallest,
            "all": base + 0.7 * (a["staged"] + a["queued"]) / tallest,
        }
        for a in amounts
    ]
    shape = {"interpolate": "step-after", "color": REPLY}
    data = alt.Chart(alt.Data(values=steps))
    held = [
        data.mark_area(**shape, opacity=0.18).encode(x="at:Q", y="all:Q", y2="base:Q"),
        data.mark_area(**shape, opacity=0.45).encode(x="at:Q", y="staged:Q", y2="base:Q"),
        data.mark_line(**shape, strokeWidth=1.5).encode(x="at:Q", y="all:Q"),
    ]
    moving = alt.Chart(alt.Data(values=flights(case))).transform_filter(f"datum.at >= {low} && datum.at <= {high}")
    tips = [
        alt.Tooltip("text:N", title="Message"),
        alt.Tooltip("sent:Q", title="Sent (ms)", format=".1f"),
        alt.Tooltip("fate:N", title="Then"),
    ]
    width = alt.condition("datum.kind == 'clear'", alt.value(1.5), alt.value(3.5))
    lines = moving.mark_line().encode(x="at:Q", y="y:Q", detail="id:N", color=colour, strokeWidth=width, tooltip=tips)
    shapes = alt.Shape(
        "kind:N", scale=alt.Scale(domain=["reply", "old", "clear"], range=["circle", "square", "diamond"]), legend=None
    )
    size = alt.condition("datum.kind == 'clear'", alt.value(55), alt.value(80))
    dots = moving.mark_point(filled=True, opacity=1).encode(
        x="at:Q", y="y:Q", color=colour, shape=shapes, size=size, tooltip=tips
    )
    marks = numbered(case, low, high)
    layers = [_mark_rules(marks), *held, spans, _connection_names(low), named, lines, dots]
    top = STRIP[max((m["row"] for m in marks), default=0)]
    if yield_ms is not None and low <= yield_ms <= high:
        top -= 20
        limit = alt.Chart(alt.Data(values=[{"at": yield_ms, "name": f"limit {yield_ms:.0f} ms"}]))
        side = {"align": "right", "dx": -4} if yield_ms > high - 0.3 * (high - low) else {"align": "left", "dx": 4}
        layers.append(limit.mark_rule(color=SOFT, strokeWidth=1.5, strokeDash=[6, 4]).encode(x="at:Q"))
        layers.append(
            limit.mark_text(**side, color=SOFT, fontSize=12).encode(x="at:Q", y=alt.value(top), text="name:N")
        )
    layers.append(alt.Chart(alt.NamedData(CURSOR)).mark_rule(color=INK, strokeWidth=2).encode(x="at:Q"))
    layers += _mark_numbers(marks)
    drawing: dict[str, Any] = (
        alt.layer(*layers)
        .properties(
            # The host fits everything into this height, so it has to include the strip and the axis.
            height=len(LANES) * LANE_PX + 58 - top,
            background="white",
            padding={"left": 4, "right": 12, "top": 4, "bottom": 4},
        )
        .configure_view(stroke=None)
        .configure_axis(
            labelFont=FONT, titleFont=FONT, labelColor=INK, titleColor=SOFT, labelFontSize=13, titleFontSize=12
        )
        .configure_axis(domainColor=AXIS, labelLimit=140, titleFontWeight="normal")
        .configure_text(font=FONT)
        .to_dict()
    )
    return drawing


def with_cursor(drawing: dict[str, Any], at: float) -> dict[str, Any]:
    return drawing | {"datasets": {CURSOR: [{"at": at}]}}


def describe_chart(case: dict[str, Any]) -> str:
    """The timeline in one paragraph, for people who cannot see it."""
    parts = [f"Timeline of {case['title']}. {headline(case)}"]
    parts += [f"At {at:.0f} ms: {names}." for at, names in moments(case)]
    return " ".join(parts)


# -- the comparison -------------------------------------------------------------------------------------


def arms_of(tables: dict[str, Any]) -> list[str]:
    """Baselines first, in the order of the colours."""
    return [arm for arm in ARMS if arm in tables["arms"]]


def curve_rows(experiment: dict[str, Any]) -> list[dict[str, Any]]:
    curves = experiment["tables"]["curves"]
    return [
        {"arm": arm, "cpu": t, "mean": m, "low": lo, "high": hi}
        for arm, c in curves.items()
        for t, m, lo, hi in zip(c["cpu_s"], c["mean"], c["low"], c["high"], strict=True)
    ]


def apart(ends: list[dict[str, Any]], least: float) -> list[dict[str, Any]]:
    """Heights for the names at the line ends, moved apart where they would overlap."""
    out: list[dict[str, Any]] = []
    for r in sorted(ends, key=lambda r: r["mean"]):
        out.append({**r, "label": max(r["mean"], out[-1]["label"] + least) if out else r["mean"]})
    return out


def discovery(experiment: dict[str, Any]) -> alt.LayerChart:
    """Families found against processor time, with a band over blocks and a name at each end."""
    tables = experiment["tables"]
    rows, arms = curve_rows(experiment), arms_of(tables)
    end, primary = tables["horizon_cpu_s"], tables["primary_cpu_s"]
    scale = alt.Scale(domain=arms, range=[ARMS[a] for a in arms])
    colour = alt.Color("arm:N", scale=scale, legend=None)  # the lines carry their names
    base = alt.Chart(alt.Data(values=rows))
    x = alt.X(
        "cpu:Q",
        title="processor seconds per block",
        scale=alt.Scale(domain=[0, end], nice=False),
        axis=alt.Axis(grid=False, tickCount=5),
    )
    top = max(r["high"] for r in rows)
    y = alt.Y("mean:Q", title="failures found", scale=alt.Scale(domain=[0, ceil(top)], nice=False))
    band = base.mark_area(opacity=0.12).encode(
        x=x,
        y=alt.Y("low:Q", title="failures found"),
        y2="high:Q",
        color=colour,
    )
    line = base.mark_line(strokeWidth=2).encode(
        x=x,
        y=y,
        color=colour,
        tooltip=[
            alt.Tooltip("arm:N", title="Search"),
            alt.Tooltip("cpu:Q", title="CPU s", format=".1f"),
            alt.Tooltip("mean:Q", title="Failures found", format=".2f"),
            alt.Tooltip("low:Q", title="95% from", format=".2f"),
            alt.Tooltip("high:Q", title="to", format=".2f"),
        ],
    )
    ends = apart([{**r, "name": f"{r['arm']} {r['mean']:.1f}"} for r in rows if r["cpu"] == end], 0.07 * ceil(top))
    last = alt.Chart(alt.Data(values=ends))
    dots = last.mark_point(filled=True, size=70, opacity=1).encode(x="cpu:Q", y="mean:Q", color=colour)
    names = last.mark_text(align="left", dx=10, color=INK, fontSize=13, font=FONT).encode(
        x="cpu:Q", y="label:Q", text="name:N"
    )
    layers = [band, line, dots, names]
    if primary < end:
        mark = alt.Chart(alt.Data(values=[{"cpu": primary, "name": f"main comparison, {primary:g} s"}]))
        layers.append(mark.mark_rule(color=SOFT, strokeDash=[6, 4]).encode(x="cpu:Q"))
        layers.append(
            mark.mark_text(align="left", dx=6, color=SOFT, fontSize=12, font=FONT).encode(
                x="cpu:Q", y=alt.datum(0.4), text="name:N"
            )
        )
    return _plain(alt.layer(*layers).properties(height=300, padding={"left": 4, "right": 90, "top": 6, "bottom": 4}))


def _plain(chart: Any) -> Any:
    soft = {"labelColor": SOFT, "titleColor": SOFT, "gridColor": GRID, "domainColor": AXIS, "tickColor": AXIS}
    return (
        chart.properties(background="white")
        .configure_view(stroke=None)
        .configure_axis(
            labelFont=FONT, titleFont=FONT, titleFontWeight="normal", labelFontSize=12, titleFontSize=12, **soft
        )
        .configure_legend(labelFont=FONT, labelFontSize=13, labelColor=INK, symbolStrokeWidth=3)
    )
