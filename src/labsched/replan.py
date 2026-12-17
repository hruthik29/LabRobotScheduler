"""Recovering a run without starting over.

Two things go wrong in a real cell. An arm or instrument breaks down for a while, and steps take
longer than planned. Both leave a run half done: some actions have happened and cannot change,
some are under way, the rest can still be planned again.

`breakdown` builds that state. Actions under way finish, except a step inside the instrument that
broke, which has to be done again once it is repaired (a spin that stops halfway is not a spin).
Then there are three ways to carry on:

- push later: keep the old plan's order and arms, and start each action as soon as it can
  (what a controller with no planner does)
- replan: solve again from here, keeping what happened
- steady replan: the same finish time and time over windows, changing as few actions as possible

`execute` carries a plan out when real durations differ from planned ones, and can replan
whenever an action finishes more than a set time late.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from . import cpsat
from .dispatch import Actual, Follow, Run, greedy, simulate
from .model import Downtime, Entry, Model, Plan, makespan


@dataclass(frozen=True)
class Breakdown:
    resource: str
    at: int
    lasts: int


def windows_over(model: Model, plan: Plan) -> tuple[int, int]:
    """How many timing windows a plan breaks, and by how many seconds in total."""
    broken, seconds = 0, 0
    for w in model.windows:
        if w.before in plan and w.after in plan:
            gap = plan[w.after].start - plan[w.before].end - w.limit
            if gap > 0:
                broken += 1
                seconds += gap
    return broken, seconds


def reordered(model: Model, old: Plan, new: Plan, done: Plan) -> int:
    """Moves still to come that switch arm, or come after a different move on their arm than in
    the old plan. Everything sliding later in the same order counts as no change."""

    def order(plan: Plan) -> dict[str, tuple[str, str]]:
        seq: dict[str, list[tuple[int, str]]] = {}
        for aid, e in plan.items():
            if model.actions[aid].kind == "move":
                seq.setdefault(e.arm, []).append((e.start, aid))
        out = {}
        for arm, moves in seq.items():
            moves.sort()
            for i, (_, aid) in enumerate(moves):
                out[aid] = (arm, moves[i - 1][1] if i else "")
        return out

    before, after = order(old), order(new)
    return sum(1 for aid in after if aid not in done and after[aid] != before[aid])


def breakdown(model: Model, plan: Plan, bd: Breakdown) -> tuple[Plan, list[Downtime]]:
    """What has happened by `bd.at` (if the plan ran to time), and when `bd.resource` is down."""
    h = model.handling
    done = {aid: e for aid, e in plan.items() if e.start < bd.at}
    down_from = bd.at
    for aid, e in list(done.items()):
        act = model.actions[aid]
        if act.kind == "move":
            if e.arm == bd.resource and e.end > bd.at:
                down_from = max(down_from, e.end)  # the arm finishes the move it is making
            if act.at == bd.resource and e.end > bd.at:
                down_from = max(down_from, e.end)  # a batch on its way in is put down first
            if act.src == bd.resource and e.start + h > bd.at:
                down_from = max(down_from, e.start + h)
        elif act.at == bd.resource and e.end > bd.at:
            del done[aid]  # interrupted: run it again after the repair
    until = bd.at + bd.lasts
    return done, ([Downtime(bd.resource, down_from, until)] if until > down_from else [])


@dataclass
class Recovery:
    done: Plan
    downtime: list[Downtime]
    pushed: Run
    replanned: cpsat.Result
    steady: cpsat.Result


def _hint(
    model: Model, plan: Plan, prefix: Plan, now: int, downtime: list[Downtime] | None = None
) -> Plan | None:
    """The old plan pushed later with arms that never wait holding a batch: a plan the solver
    can start from."""
    run = simulate(
        model, Follow(plan, model, hold=False), prefix=prefix, now=now, downtime=downtime or []
    )
    return None if run.deadlock else run.plan


def recover(
    model: Model,
    plan: Plan,
    bd: Breakdown,
    *,
    time_limit: float = 20.0,
    steady_limit: float = 10.0,
    workers: int = 8,
) -> Recovery:
    done, downs = breakdown(model, plan, bd)
    pushed = simulate(model, Follow(plan, model), prefix=done, now=bd.at, downtime=downs)
    hint = _hint(model, plan, done, bd.at, downs) or (None if pushed.deadlock else pushed.plan)
    if hint is None:
        hint = greedy(model, prefix=done, now=bd.at, downtime=downs).plan
    first = cpsat.solve(
        model,
        time_limit=time_limit,
        workers=workers,
        downtime=downs,
        frozen=done,
        now=bd.at,
        hint=hint,
    )
    calm = first
    if first.plan is not None and steady_limit > 0:
        calm = cpsat.steady(
            model,
            plan if pushed.deadlock else pushed.plan,
            first,
            time_limit=steady_limit,
            workers=workers,
            downtime=downs,
            frozen=done,
            now=bd.at,
        )
    return Recovery(done, downs, pushed, first, calm)


# ---------------------------------------------------------------- timing noise


def noise(
    model: Model, seed: int, *, move: float = 0.10, step: float = 0.05, slip: float = 0.03
) -> Actual:
    """Real durations: moves vary by about 10%, fixed-length steps by about 5%, and now and then
    (3% of actions) something takes 1.3 to 2 times as long: a failed grip, a recount. Steps with
    a range of lengths, like incubation, end when the plan says."""
    rng = random.Random(seed)
    factor: dict[str, float] = {}
    for aid, act in model.actions.items():
        sigma = move if act.kind == "move" else (0.0 if act.min_s < act.max_s else step)
        f = rng.lognormvariate(0.0, sigma) if sigma else 1.0
        if sigma and rng.random() < slip:
            f *= rng.uniform(1.3, 2.0)
        factor[aid] = f

    def actual(aid: str, planned: int) -> int:
        act = model.actions[aid]
        if act.kind == "process":
            if act.min_s < act.max_s:
                return planned
            planned = act.min_s  # what really happens does not depend on the latest guess
        return max(1, round(planned * factor[aid]))

    return actual


@dataclass
class Execution:
    trace: Plan
    deadlock: bool
    replans: int
    solve_seconds: list[float] = field(default_factory=list)


def execute(
    model: Model,
    plan: Plan,
    actual: Actual,
    *,
    replan: bool,
    late: int = 60,
    time_limit: float = 3.0,
    workers: int = 4,
    max_replans: int = 25,
    margin: int = 0,
) -> Execution:
    """Carry `plan` out with real durations. With `replan`, whenever an action finishes more than
    `late` seconds after the current plan said, plan the rest again from that moment."""
    current = plan
    last = -1
    replans = 0
    spent: list[float] = []
    while True:
        run = simulate(model, Follow(current, model), actual=actual)
        if not replan or run.deadlock or replans >= max_replans:
            return Execution(run.plan, run.deadlock, replans, spent)
        trigger = min(
            (
                e.end
                for aid, e in run.plan.items()
                if e.end > last and e.end - current[aid].end > late
            ),
            default=None,
        )
        if trigger is None:
            return Execution(run.plan, run.deadlock, replans, spent)
        # What the planner knows at `trigger`: what has started, and its best guess for when
        # actions still under way will finish.
        known: Plan = {}
        holding: set[str] = set()
        for aid, e in run.plan.items():
            if e.start >= trigger:
                continue
            if e.end <= trigger:
                known[aid] = e
            else:
                guess = max(trigger, e.start + current[aid].end - current[aid].start)
                known[aid] = Entry(e.start, guess, e.arm)
                if model.actions[aid].kind == "move":
                    holding.add(aid)
        hint = _hint(model, current, known, trigger)
        if hint is None:
            rest = simulate(model, Follow(current, model), prefix=known, now=trigger)
            hint = None if rest.deadlock else rest.plan
        result = cpsat.solve(
            model,
            time_limit=time_limit,
            workers=workers,
            frozen=known,
            now=trigger,
            hint=hint,
            holding=holding,
            margin=margin,
        )
        spent.append(result.seconds)
        replans += 1
        last = trigger
        if result.plan is not None:
            current = result.plan


def finish(model: Model, plan: Plan) -> int:
    return makespan(model, plan)
