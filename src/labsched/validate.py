"""Checks a plan before any robot moves. Plain Python, sharing no code with the solvers.

Every rule a plan has to keep:

- every action is planned once, steps in each batch run in order, nothing starts before its batch
  arrives
- each move uses an arm that can reach both ends, and takes as long as that arm needs
- each step runs between its shortest and longest time
- the cells' timing windows: a step starts soon enough after the step before it ends
- an arm does one move at a time
- an instrument never holds more batches than it has room for, counting batches waiting inside
- two arms are never at the same instrument at once (where they could collide)
- nothing uses an arm or instrument while it is down
- actions that already happened stay as they happened
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from .model import NEVER, Downtime, Entry, Model, Plan, clock

KINDS = (
    "missing",
    "order",
    "release",
    "reach",
    "duration",
    "window",
    "arm",
    "capacity",
    "collision",
    "downtime",
    "frozen",
)


@dataclass(frozen=True)
class Violation:
    kind: str
    text: str


def _overlap(a0: int, a1: int, b0: int, b1: int) -> bool:
    return a0 < b1 and b0 < a1


def accesses(model: Model, plan: Plan) -> dict[str, list[tuple[int, int, str, str]]]:
    """When each arm's gripper is at each instrument: (start, end, move, arm)."""
    h = model.handling
    out: dict[str, list[tuple[int, int, str, str]]] = defaultdict(list)
    for aid, e in plan.items():
        act = model.actions[aid]
        if act.kind == "move":
            out[act.src].append((e.start, e.start + h, aid, e.arm))
            out[act.at].append((e.end - h, e.end, aid, e.arm))
    return out


def occupancy(model: Model, plan: Plan) -> dict[str, list[tuple[int, int, str]]]:
    """When each batch takes up a place at each instrument: (from, until, batch)."""
    h = model.handling
    out: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    for s in model.stays:
        if (s.enter and s.enter not in plan) or (s.leave and s.leave not in plan):
            continue
        start = plan[s.enter].end - h if s.enter else 0
        end = plan[s.leave].start + h if s.leave else NEVER
        out[s.at].append((start, end, s.batch))
    return out


def validate(
    model: Model,
    plan: Plan,
    *,
    downtime: Iterable[Downtime] = (),
    frozen: Plan | None = None,
    exact: bool = True,
) -> list[Violation]:
    """All the rules `plan` breaks. `exact=False` checks a record of what actually happened,
    where steps and moves may have run longer than planned."""
    found: list[Violation] = []

    def bad(kind: str, text: str) -> None:
        found.append(Violation(kind, text))

    missing = [a for a in model.actions if a not in plan]
    for aid in missing[:5]:
        bad("missing", f"{aid} ({model.actions[aid].label}) is not planned")
    if missing:
        return found
    for aid in plan:
        if aid not in model.actions:
            bad("missing", f"{aid} is not part of this process")

    for aid, e in plan.items():
        act = model.actions[aid]
        span = e.end - e.start
        if act.kind == "move":
            opt = act.option(e.arm)
            if opt is None:
                bad("reach", f"{aid}: arm {e.arm or '(none)'} cannot carry {act.label}")
            elif exact and span != opt.duration:
                bad("duration", f"{aid}: {act.label} takes {opt.duration} s on {e.arm}, not {span}")
            elif not exact and span < model.handling * 2:
                bad("duration", f"{aid}: {act.label} lasts only {span} s")
        elif exact and not act.min_s <= span <= act.max_s:
            bad("duration", f"{aid}: {act.label} must last {act.min_s}-{act.max_s} s, not {span}")
        elif span < 0:
            bad("duration", f"{aid}: {act.label} ends before it starts")

    for batch, chain in model.chains.items():
        first = plan[chain[0]]
        if first.start < model.release[batch]:
            bad("release", f"{batch} starts at {clock(first.start)}, before it arrives")
        for a, b in zip(chain, chain[1:], strict=False):
            if plan[b].start < plan[a].end:
                bad(
                    "order",
                    f"{b} ({model.actions[b].label}) starts at {clock(plan[b].start)}, before "
                    f"{a} ({model.actions[a].label}) ends at {clock(plan[a].end)}",
                )

    for w in model.windows:
        gap = plan[w.after].start - plan[w.before].end
        if gap > w.limit:
            bad(
                "window",
                f"{w.batch}: {w.label} took {gap // 60} min {gap % 60} s, over the "
                f"{w.limit // 60} min limit by {gap - w.limit} s",
            )

    by_arm: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    for aid, e in plan.items():
        if model.actions[aid].kind == "move":
            by_arm[e.arm].append((e.start, e.end, aid))
    for arm, moves in by_arm.items():
        moves.sort()
        for (_, e0, a0), (s1, _, a1) in zip(moves, moves[1:], strict=False):
            if s1 < e0:
                bad("arm", f"arm {arm} is asked to do {a0} and {a1} at once, at {clock(s1)}")

    for place, stays in occupancy(model, plan).items():
        cap = model.capacity[place]
        if len(stays) <= cap:
            continue
        events = sorted(
            [(s, 1, i) for i, (s, _, _) in enumerate(stays)]
            + [(e, -1, i) for i, (_, e, _) in enumerate(stays)]
        )
        inside: set[int] = set()
        for t, change, i in events:
            if change < 0:
                inside.discard(i)
                continue
            inside.add(i)
            if len(inside) > cap:
                names = ", ".join(sorted(stays[j][2] for j in inside))
                bad("capacity", f"{place} holds {cap} but has {names} at {clock(t)}")
                break

    for place, visits in accesses(model, plan).items():
        visits.sort()
        for i, (_, e0, a0, arm0) in enumerate(visits):
            for s1, _, a1, arm1 in visits[i + 1 :]:
                if s1 >= e0:
                    break
                if arm1 != arm0:
                    bad(
                        "collision",
                        f"arms {arm0} and {arm1} are both at {place} at {clock(s1)} ({a0}, {a1})",
                    )

    downs = list(downtime)
    if downs:
        reach = accesses(model, plan)
        for d in downs:
            for aid, e in plan.items():
                act = model.actions[aid]
                if frozen and aid in frozen:
                    continue
                if act.kind == "move" and e.arm == d.resource:
                    if _overlap(e.start, e.end, d.start, d.end):
                        bad("downtime", f"{aid} uses arm {d.resource} while it is down")
                elif (
                    act.kind == "process"
                    and act.at == d.resource
                    and _overlap(e.start, e.end, d.start, d.end)
                ):
                    bad("downtime", f"{aid} runs {act.label} while {d.resource} is down")
            for s, e2, aid, _ in reach.get(d.resource, []):
                if not (frozen and aid in frozen) and _overlap(s, e2, d.start, d.end):
                    bad("downtime", f"{aid} reaches into {d.resource} while it is down")

    for aid, want in (frozen or {}).items():
        got: Entry | None = plan.get(aid)
        if got != want:
            bad("frozen", f"{aid} already happened at {clock(want.start)} and cannot change")
    return found
