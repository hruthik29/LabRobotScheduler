"""The planning model: a process and a robot cell, turned into actions a solver can schedule.

A batch is one bag of cells. It visits instruments in the order its process lists, and a robot
arm carries it between them. Living cells cannot wait long between some steps, so a step can say
it must start `within` so many minutes of the previous step ending.

`compile_problem` turns that description into a flat list of actions per batch, alternating
moves and process steps. Along the way it works out which arms can make each move (from where the
arms stand and how far they reach), how long each move takes, and where a batch has to be handed
from one arm to another on a shelf. It refuses a process that the cell cannot run in time.
"""

from __future__ import annotations

import heapq
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NEVER = 10**9  # an end time for something that never ends inside the plan


class ProblemError(ValueError):
    """The process cannot run in this cell, or the input is malformed."""


# ---------------------------------------------------------------- input


@dataclass(frozen=True)
class Instrument:
    name: str
    x: float
    y: float
    capacity: int = 1
    kind: str = "instrument"  # "instrument", "storage" (start and end) or "handoff" (a shelf)


@dataclass(frozen=True)
class Arm:
    name: str
    x: float
    y: float
    reach: float


@dataclass(frozen=True)
class Step:
    name: str
    at: str
    min_s: int
    max_s: int
    within_s: int | None = None  # must start this soon after the previous step ends


@dataclass(frozen=True)
class Batch:
    name: str
    process: str
    release_s: int = 0
    start: str = "store"
    end: str = "out"


@dataclass(frozen=True)
class Problem:
    instruments: dict[str, Instrument]
    arms: dict[str, Arm]
    processes: dict[str, tuple[Step, ...]]
    batches: tuple[Batch, ...]
    speed: float = 0.25  # metres a second
    handling_s: int = 10  # seconds to pick up or to put down


def _minutes(value: Any) -> tuple[int, int]:
    lo, hi = (value, value) if isinstance(value, int | float) else value
    return round(float(lo) * 60), round(float(hi) * 60)


def problem_from_dict(data: dict[str, Any]) -> Problem:
    layout = data["layout"]
    instruments = {
        i["name"]: Instrument(
            i["name"], i["x"], i["y"], i.get("capacity", 1), i.get("kind", "instrument")
        )
        for i in layout["instruments"]
    }
    arms = {a["name"]: Arm(a["name"], a["x"], a["y"], a["reach"]) for a in layout["arms"]}
    processes = {}
    for name, steps in data["processes"].items():
        parsed = []
        for s in steps:
            lo, hi = _minutes(s["minutes"])
            within = None if s.get("within") is None else round(float(s["within"]) * 60)
            parsed.append(Step(s["step"], s["at"], lo, hi, within))
        processes[name] = tuple(parsed)
    batches = tuple(
        Batch(
            b["name"],
            b["process"],
            round(float(b.get("release", 0)) * 60),
            b.get("from", "store"),
            b.get("to", "out"),
        )
        for b in data["batches"]
    )
    return Problem(
        instruments,
        arms,
        processes,
        batches,
        layout.get("speed", 0.25),
        layout.get("handling", 10),
    )


def load_problem(path: str | Path) -> Problem:
    return problem_from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


# ---------------------------------------------------------------- compiled model


@dataclass(frozen=True)
class Option:
    arm: str
    duration: int


@dataclass(frozen=True)
class Action:
    id: str
    batch: str
    kind: str  # "move" or "process"
    label: str
    at: str  # the instrument for a process step, the destination for a move
    src: str = ""  # where a move picks up
    options: tuple[Option, ...] = ()
    min_s: int = 0
    max_s: int = 0

    def option(self, arm: str) -> Option | None:
        return next((o for o in self.options if o.arm == arm), None)


@dataclass(frozen=True)
class Window:
    """`after` must start no more than `limit` seconds after `before` ends."""

    batch: str
    before: str
    after: str
    limit: int
    label: str


@dataclass(frozen=True)
class Stay:
    """A batch sitting at one place, from the moment it is put down until it is picked up."""

    batch: str
    at: str
    enter: str | None  # the move that brings it (None: it starts here)
    leave: str | None  # the move that takes it away (None: it ends here)


@dataclass(frozen=True)
class Model:
    actions: dict[str, Action]
    chains: dict[str, tuple[str, ...]]
    windows: tuple[Window, ...]
    stays: tuple[Stay, ...]
    capacity: dict[str, int]
    release: dict[str, int]
    handling: int
    arms: tuple[str, ...]
    shared: frozenset[str]  # instruments more than one arm can reach, where arms could collide
    problem: Problem = field(repr=False, compare=False)

    def final(self, batch: str) -> str:
        return self.chains[batch][-1]


def _dist(ax: float, ay: float, bx: float, by: float) -> float:
    return math.hypot(ax - bx, ay - by)


def reaches(arm: Arm, inst: Instrument) -> bool:
    return _dist(arm.x, arm.y, inst.x, inst.y) <= arm.reach + 1e-9


def move_seconds(p: Problem, arm: Arm, src: Instrument, dst: Instrument) -> int:
    """Pick up, travel and put down. The travel includes getting from the arm's base to the
    pick-up point, a fixed allowance in place of tracking where the arm last stopped."""
    metres = _dist(arm.x, arm.y, src.x, src.y) + _dist(src.x, src.y, dst.x, dst.y)
    return 2 * p.handling_s + math.ceil(metres / p.speed)


def move_options(p: Problem, src: str, dst: str) -> tuple[Option, ...]:
    a, b = p.instruments[src], p.instruments[dst]
    found = [
        Option(arm.name, move_seconds(p, arm, a, b))
        for arm in p.arms.values()
        if reaches(arm, a) and reaches(arm, b)
    ]
    return tuple(sorted(found, key=lambda o: (o.duration, o.arm)))


def route(p: Problem, src: str, dst: str) -> list[str]:
    """The quickest chain of places from src to dst, handing over only on shelves."""
    if src == dst:
        return [src]
    best: dict[str, int] = {src: 0}
    previous: dict[str, str] = {}
    queue = [(0, src)]
    while queue:
        cost, here = heapq.heappop(queue)
        if here == dst:
            break
        if cost > best[here] or (here != src and p.instruments[here].kind != "handoff"):
            continue
        for there in p.instruments:
            if there == here:
                continue
            opts = move_options(p, here, there)
            if not opts:
                continue
            total = cost + opts[0].duration
            if total < best.get(there, NEVER):
                best[there] = total
                previous[there] = here
                heapq.heappush(queue, (total, there))
    if dst not in previous:
        raise ProblemError(f"no arm can carry a batch from {src} to {dst}, even via a shelf")
    path = [dst]
    while path[-1] != src:
        path.append(previous[path[-1]])
    return path[::-1]


def compile_problem(p: Problem) -> Model:
    for name, inst in p.instruments.items():
        if inst.capacity < 1:
            raise ProblemError(f"{name} must hold at least one batch")
    actions: dict[str, Action] = {}
    chains: dict[str, tuple[str, ...]] = {}
    windows: list[Window] = []
    stays: list[Stay] = []
    for batch in p.batches:
        if batch.process not in p.processes:
            raise ProblemError(f"{batch.name} uses an unknown process {batch.process!r}")
        chain: list[str] = []
        here, last_step = batch.start, None
        stops = [*p.processes[batch.process], None]
        for step in stops:
            target = batch.end if step is None else step.at
            if target not in p.instruments:
                raise ProblemError(f"{batch.name} goes to an unknown place {target!r}")
            path = route(p, here, target)
            fastest = 0
            for src, dst in zip(path, path[1:], strict=False):
                opts = move_options(p, src, dst)
                aid = f"{batch.name}.{len(chain):02d}"
                actions[aid] = Action(aid, batch.name, "move", f"{src} -> {dst}", dst, src, opts)
                chain.append(aid)
                fastest += opts[0].duration
            if step is not None:
                aid = f"{batch.name}.{len(chain):02d}"
                actions[aid] = Action(
                    aid,
                    batch.name,
                    "process",
                    step.name,
                    step.at,
                    min_s=step.min_s,
                    max_s=step.max_s,
                )
                if step.within_s is not None and last_step is not None:
                    if fastest > step.within_s:
                        raise ProblemError(
                            f"{batch.process}: {step.name} must start within "
                            f"{step.within_s // 60} min of the step before, but the quickest "
                            f"route from {here} to {step.at} takes {fastest} s"
                        )
                    windows.append(
                        Window(
                            batch.name,
                            last_step,
                            aid,
                            step.within_s,
                            f"{actions[last_step].label} to {step.name}",
                        )
                    )
                chain.append(aid)
                last_step = aid
            here = target
        chains[batch.name] = tuple(chain)
        moves = [a for a in chain if actions[a].kind == "move"]
        stays.append(Stay(batch.name, batch.start, None, moves[0]))
        for enter, leave in zip(moves, moves[1:], strict=False):
            stays.append(Stay(batch.name, actions[enter].at, enter, leave))
        stays.append(Stay(batch.name, batch.end, moves[-1], None))
    shared = frozenset(
        name
        for name, inst in p.instruments.items()
        if sum(reaches(arm, inst) for arm in p.arms.values()) > 1
    )
    return Model(
        actions=actions,
        chains=chains,
        windows=tuple(windows),
        stays=tuple(stays),
        capacity={n: i.capacity for n, i in p.instruments.items()},
        release={b.name: b.release_s for b in p.batches},
        handling=p.handling_s,
        arms=tuple(p.arms),
        shared=shared,
        problem=p,
    )


# ---------------------------------------------------------------- plans


@dataclass(frozen=True)
class Entry:
    start: int
    end: int
    arm: str = ""


Plan = dict[str, Entry]


@dataclass(frozen=True)
class Downtime:
    """An arm or instrument that cannot be used from `start` until `end`."""

    resource: str
    start: int
    end: int


def makespan(model: Model, plan: Plan) -> int:
    return max(plan[model.final(b)].end for b in model.chains)


def plan_to_json(model: Model, plan: Plan, **extra: Any) -> dict[str, Any]:
    rows = []
    for aid, e in sorted(plan.items(), key=lambda kv: (kv[1].start, kv[0])):
        act = model.actions[aid]
        row: dict[str, Any] = {"id": aid, "batch": act.batch, "kind": act.kind}
        row.update({"what": act.label, "start": e.start, "end": e.end})
        if e.arm:
            row["arm"] = e.arm
        rows.append(row)
    return {**extra, "makespan": makespan(model, plan), "actions": rows}


def plan_from_json(data: dict[str, Any]) -> Plan:
    return {r["id"]: Entry(r["start"], r["end"], r.get("arm", "")) for r in data["actions"]}


def clock(seconds: int) -> str:
    sign = "-" if seconds < 0 else ""
    s = abs(seconds)
    return f"{sign}{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
