"""The constraint programming solver, built on OR-Tools CP-SAT.

Each action is an interval. A move has one optional interval per arm that can make it, and
exactly one of them is chosen. On top of that:

- each arm's intervals may not overlap (and avoid any time the arm is down)
- at an instrument two arms can reach, the moments a gripper is inside may not overlap
- each instrument holds at most its capacity, counting a batch from the moment it is put down to
  the moment it is picked up, so a batch waiting inside still takes up room
- timing windows are soft, so the solver breaks one only when nothing else works (after a
  breakdown, sometimes nothing does)

The objective, in strict order: as few broken timing windows as possible (each one is a deviation
someone has to investigate), then as few seconds over them, then the earliest finish. After a
breakdown `steady` can keep that result and stay as close as it can to the plan people expect.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from ortools.sat.python import cp_model

from .model import Downtime, Entry, Model, Plan, makespan

Expr = cp_model.LinearExpr | int  # a solver expression, or a number already known

# A broken timing window costs as much as ten minutes over one. Counting breaks alone would let
# the solver ruin one batch by an hour to save four others a few seconds each; counting seconds
# alone would accept many small breaks, each of which is a deviation someone has to write up.
BREAK = 600

STATUS = {
    cp_model.OPTIMAL: "optimal",
    cp_model.FEASIBLE: "feasible",
    cp_model.INFEASIBLE: "infeasible",
    cp_model.MODEL_INVALID: "invalid",
    cp_model.UNKNOWN: "unknown",
}


@dataclass(frozen=True)
class Result:
    plan: Plan | None
    status: str
    makespan: int | None
    broken: int  # timing windows broken
    over: int  # seconds over timing windows, summed
    bound: int  # no plan can finish sooner than this (when `over` is 0)
    seconds: float


def upper_bound(model: Model, downtime: Iterable[Downtime] = (), now: int = 0) -> int:
    """A finish time no sensible plan needs to pass: every batch run one after another."""
    work = 0
    for chain in model.chains.values():
        for aid in chain:
            act = model.actions[aid]
            work += act.max_s if act.kind == "process" else max(o.duration for o in act.options)
    lost = sum(d.end - d.start for d in downtime)
    return max(now, max(model.release.values())) + work + lost + 60


class _Builder:
    def __init__(
        self,
        model: Model,
        horizon: int,
        downtime: list[Downtime],
        frozen: Plan,
        now: int,
        holding: frozenset[str] = frozenset(),
        margin: int = 0,
    ) -> None:
        self.model, self.h, self.frozen, self.now = model, horizon, frozen, now
        self.holding, self.margin = holding, margin
        m = self.m = cp_model.CpModel()
        hd = model.handling
        self.start: dict[str, Expr] = {}
        self.end: dict[str, Expr] = {}
        self.length: dict[str, cp_model.IntVar] = {}
        self.choice: dict[str, dict[str, cp_model.IntVar]] = {}
        arm_ivs: dict[str, list[cp_model.IntervalVar]] = defaultdict(list)

        for aid, act in model.actions.items():
            if aid in frozen and aid in holding:
                # Under way: started, but the arm may have to hold the batch until there is room.
                f = frozen[aid]
                e = m.new_int_var(f.end, max(f.end, horizon), f"e{aid}")
                size = m.new_int_var(f.end - f.start, max(f.end, horizon) - f.start, f"d{aid}")
                self.start[aid], self.end[aid] = f.start, e
                arm_ivs[f.arm].append(m.new_interval_var(f.start, size, e, aid))
                continue
            if aid in frozen:
                f = frozen[aid]
                self.start[aid], self.end[aid] = f.start, f.end
                if act.kind == "move":
                    arm_ivs[f.arm].append(
                        m.new_fixed_size_interval_var(f.start, f.end - f.start, aid)
                    )
                continue
            s = m.new_int_var(now, horizon, f"s{aid}")
            e = m.new_int_var(now, horizon, f"e{aid}")
            self.start[aid], self.end[aid] = s, e
            if act.kind == "process":
                length = m.new_int_var(act.min_s, act.max_s, f"d{aid}")
                m.add(e == s + length)
                self.length[aid] = length
                continue
            lits = {}
            for opt in act.options:
                lit = m.new_bool_var(f"{aid}@{opt.arm}")
                arm_ivs[opt.arm].append(
                    m.new_optional_interval_var(s, opt.duration, e, lit, f"{aid}@{opt.arm}")
                )
                lits[opt.arm] = lit
            m.add_exactly_one(lits.values())
            self.choice[aid] = lits

        for batch, chain in model.chains.items():
            if chain[0] not in frozen:
                m.add(self.start[chain[0]] >= model.release[batch])
            for a, b in zip(chain, chain[1:], strict=False):
                if not (a in frozen and b in frozen):
                    m.add(self.end[a] <= self.start[b])

        self.over: list[Expr] = []
        self.broken: list[Expr] = []
        self.tight: list[Expr] = []  # seconds into the last `margin` seconds of a window
        for w in model.windows:
            if w.before in frozen and w.after in frozen:
                gap = max(0, frozen[w.after].start - frozen[w.before].end - w.limit)
                self.over.append(gap)
                self.broken.append(int(gap > 0))
                continue
            v = m.new_int_var(0, horizon, f"over{w.after}")
            m.add(v >= self.start[w.after] - self.end[w.before] - w.limit)
            br = m.new_bool_var(f"broken{w.after}")
            m.add(v <= horizon * br)
            self.over.append(v)
            self.broken.append(br)
            if margin:
                u = m.new_int_var(0, margin, f"tight{w.after}")
                m.add(u >= self.start[w.after] - self.end[w.before] - (w.limit - margin))
                self.tight.append(u)

        down: dict[str, list[Downtime]] = defaultdict(list)
        for d in downtime:
            down[d.resource].append(d)

        for arm in model.arms:
            ivs = arm_ivs[arm] + [
                m.new_fixed_size_interval_var(d.start, d.end - d.start, f"down{arm}")
                for d in down[arm]
            ]
            if len(ivs) > 1:
                m.add_no_overlap(ivs)

        # Gripper visits: at a shared instrument, or one that goes down, one visit at a time.
        visits: dict[str, list[cp_model.IntervalVar]] = defaultdict(list)
        for aid, act in model.actions.items():
            if act.kind != "move":
                continue
            for place, at in ((act.src, self.start[aid]), (act.at, self.end[aid] - hd)):
                if place in model.shared or place in down:
                    visits[place].append(m.new_fixed_size_interval_var(at, hd, f"v{aid}{place}"))
        for place, ivs in visits.items():
            ivs += [
                m.new_fixed_size_interval_var(d.start, d.end - d.start, f"down{place}")
                for d in down[place]
            ]
            m.add_no_overlap(ivs)

        # Room inside each instrument, including batches waiting to be picked up.
        stays: dict[str, list[cp_model.IntervalVar]] = defaultdict(list)
        for st in model.stays:
            begin = self.end[st.enter] - hd if st.enter else 0
            finish = self.start[st.leave] + hd if st.leave else horizon + hd
            size = m.new_int_var(0, horizon + hd, f"stay{st.batch}{st.at}")
            stays[st.at].append(m.new_interval_var(begin, size, finish, f"in{st.batch}{st.at}"))
        for place, ivs in stays.items():
            cap = model.capacity[place]
            if len(ivs) <= cap:
                continue
            if cap == 1:
                m.add_no_overlap(ivs)
            else:
                m.add_cumulative(ivs, [1] * len(ivs), cap)

        # A step cannot run while its instrument is down.
        for aid, act in model.actions.items():
            if act.kind != "process" or aid in frozen:
                continue
            for d in down.get(act.at, []):
                before = m.new_bool_var(f"before{aid}")
                m.add(self.end[aid] <= d.start).only_enforce_if(before)
                m.add(self.start[aid] >= d.end).only_enforce_if(~before)

        self.finish = m.new_int_var(0, horizon, "makespan")
        for batch in model.chains:
            m.add(self.finish >= self.end[model.final(batch)])
        self.per_second = horizon + 1

    def lateness(self) -> cp_model.LinearExpr:
        """Seconds over timing windows, plus BREAK for each window broken."""
        return cp_model.LinearExpr.weighted_sum(
            [*self.broken, *self.over], [BREAK] * len(self.broken) + [1] * len(self.over)
        )

    def objective(self) -> cp_model.LinearExpr:
        """Lateness first; then, with a margin, time cut close to windows; then the finish."""
        if not self.tight:
            return self.per_second * self.lateness() + self.finish
        per_tight = len(self.tight) * self.margin + 1
        return (
            self.per_second * (per_tight * self.lateness() + cp_model.LinearExpr.sum(self.tight))
            + self.finish
        )

    def hint(self, plan: Plan) -> None:
        for aid, e in plan.items():
            if aid in self.frozen and aid in self.holding:
                end = self.end[aid]
                assert isinstance(end, cp_model.IntVar)
                self.m.add_hint(end, max(e.end, self.frozen[aid].end))
                continue
            if aid in self.frozen or aid not in self.model.actions:
                continue
            start, end = self.start[aid], self.end[aid]
            assert isinstance(start, cp_model.IntVar) and isinstance(end, cp_model.IntVar)
            self.m.add_hint(start, e.start)
            self.m.add_hint(end, e.end)
            if aid in self.length:
                self.m.add_hint(self.length[aid], e.end - e.start)
            for arm, lit in self.choice.get(aid, {}).items():
                self.m.add_hint(lit, arm == e.arm)

    def read(self, solver: cp_model.CpSolver) -> Plan:
        plan: Plan = {}
        for aid, act in self.model.actions.items():
            if aid in self.frozen:
                f = self.frozen[aid]
                if aid in self.holding:
                    f = Entry(f.start, solver.value(self.end[aid]), f.arm)
                plan[aid] = f
                continue
            s, e = solver.value(self.start[aid]), solver.value(self.end[aid])
            arm = ""
            if act.kind == "move":
                arm = next(a for a, lit in self.choice[aid].items() if solver.boolean_value(lit))
            plan[aid] = Entry(s, e, arm)
        return plan


def _solver(time_limit: float, workers: int, seed: int) -> cp_model.CpSolver:
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_workers = workers
    solver.parameters.random_seed = seed
    return solver


def solve(
    model: Model,
    *,
    time_limit: float = 30.0,
    workers: int = 8,
    downtime: Iterable[Downtime] = (),
    frozen: Plan | None = None,
    now: int = 0,
    hint: Plan | None = None,
    holding: Iterable[str] = (),
    margin: int = 0,
    seed: int = 0,
) -> Result:
    """The least late plan (see BREAK), and of those the one that finishes first.

    `frozen` actions have happened or are under way. Moves among them listed in `holding` are
    under way and may end later than `frozen` says, with the arm holding its batch."""
    t0 = time.perf_counter()
    downs = list(downtime)
    horizon = upper_bound(model, downs, now)
    if hint is not None and not any(_window_gaps(model, hint)):
        horizon = min(horizon, max(makespan(model, hint), now) + 60)
    if margin:
        horizon = upper_bound(model, downs, now)
    b = _Builder(model, horizon, downs, frozen or {}, now, frozenset(holding), margin)
    if hint is not None:
        b.hint(hint)
    b.m.minimize(b.objective())
    solver = _solver(time_limit, workers, seed)
    status = solver.solve(b.m)
    seconds = time.perf_counter() - t0
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return Result(None, STATUS.get(status, "unknown"), None, 0, 0, 0, seconds)
    plan = b.read(solver)
    gaps = _window_gaps(model, plan)
    broken, over = sum(g > 0 for g in gaps), sum(gaps)
    bound = round(solver.best_objective_bound)
    bound = (
        bound if bound < b.per_second and not margin else 0
    )  # a finish-time bound only when nothing breaks
    return Result(plan, STATUS[status], makespan(model, plan), broken, over, bound, seconds)


def _window_gaps(model: Model, plan: Plan) -> list[int]:
    return [
        max(0, plan[w.after].start - plan[w.before].end - w.limit)
        for w in model.windows
        if w.after in plan and w.before in plan
    ]


def steady(
    model: Model,
    previous: Plan,
    first: Result,
    *,
    time_limit: float = 15.0,
    workers: int = 8,
    downtime: Iterable[Downtime] = (),
    frozen: Plan | None = None,
    now: int = 0,
    seed: int = 0,
) -> Result:
    """Be no later (see BREAK) and finish no later than `first`, and stay as close as
    possible to `previous`, so the people watching the run see a plan they recognise."""
    assert first.plan is not None and first.makespan is not None
    t0 = time.perf_counter()
    downs = list(downtime)
    horizon = max(first.makespan, now) + 60
    b = _Builder(model, horizon, downs, frozen or {}, now)
    b.hint(first.plan)
    b.m.add(b.lateness() <= first.over + BREAK * first.broken)
    b.m.add(b.finish <= first.makespan)
    fixed = frozen or {}
    # Changing the order on an arm, or handing a move to the other arm, costs as much as
    # shifting an action by an hour, so the solver reorders only when it has to.
    cost: list[Expr] = []
    queues: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for aid, act in model.actions.items():
        if aid in fixed or aid not in previous:
            continue
        moved = b.m.new_int_var(0, horizon, f"shift{aid}")
        b.m.add_abs_equality(moved, b.start[aid] - previous[aid].start)
        cost.append(moved)
        if act.kind == "move" and previous[aid].arm in b.choice[aid]:
            cost.append(3600 * (1 - b.choice[aid][previous[aid].arm]))
            queues[previous[aid].arm].append((previous[aid].start, aid))
    for queue in queues.values():
        queue.sort()
        for (_, a), (_, c) in zip(queue, queue[1:], strict=False):
            swapped = b.m.new_bool_var(f"swap{a}{c}")
            b.m.add(b.start[c] >= b.start[a]).only_enforce_if(~swapped)
            cost.append(3600 * swapped)
    b.m.minimize(cp_model.LinearExpr.sum(cost))
    solver = _solver(time_limit, workers, seed)
    status = solver.solve(b.m)
    seconds = time.perf_counter() - t0
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return first
    plan = b.read(solver)
    gaps = _window_gaps(model, plan)
    return Result(
        plan,
        STATUS[status],
        makespan(model, plan),
        sum(g > 0 for g in gaps),
        sum(gaps),
        first.bound,
        seconds,
    )


def check(model: Model, plan: Plan, *, time_limit: float = 10.0) -> bool:
    """Ask CP-SAT whether `plan` keeps every rule, timing windows included. This shares the
    solver's model, not the validator's code, so the two can be checked against each other."""
    if set(plan) != set(model.actions):
        return False
    latest = max(e.end for e in plan.values())
    horizon = max(upper_bound(model), latest) + 1
    b = _Builder(model, horizon, [], {}, 0)
    m = b.m
    for aid, e in plan.items():
        if e.start < 0 or e.end < 0:
            return False
        m.add(b.start[aid] == e.start)
        m.add(b.end[aid] == e.end)
        if model.actions[aid].kind == "move":
            lit = b.choice[aid].get(e.arm)
            if lit is None:
                m.add_bool_or([])  # this arm cannot make this move
            else:
                m.add(lit == 1)
    m.add(cp_model.LinearExpr.sum(b.over) == 0)
    solver = _solver(time_limit, 1, 0)
    status = solver.solve(m)
    if status == cp_model.UNKNOWN:
        raise RuntimeError("CP-SAT could not decide in time")
    return status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
