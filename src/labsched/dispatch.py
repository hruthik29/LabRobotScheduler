"""Runs batches through the cell event by event, the way a simple controller would.

The same engine does three jobs:

- `greedy`: start whatever is ready, the most urgent batch first, with a cap on how many batches
  are in progress. With a cap of one it is the sequential solver: one batch at a time.
- `follow`: carry out an existing plan in its order, on its arms, never earlier than planned,
  pushing actions later when something runs late or breaks down.
- with `actual` durations it records what really happened when steps and moves run long.

A move starts by picking the batch up. If the destination is full when the arm gets there, the
arm waits holding the batch, as a real one would. If nothing can ever move again (every waiting
batch needs a place another waiting batch holds), the run is deadlocked and stops.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .model import NEVER, Action, Downtime, Entry, Model, Plan, makespan
from .validate import validate

Actual = Callable[[str, int], int]  # (action id, planned seconds) -> seconds it really took


def as_planned(_: str, planned: int) -> int:
    return planned


@dataclass
class _Moving:
    batch: str
    aid: str
    arm: str
    start: int
    place_at: int  # earliest moment it can be put down
    booked: bool  # room and a gripper slot at the destination were reserved when it started
    rec: list[int] | None  # its [in, out] record at the destination, once it has one


@dataclass
class Run:
    plan: Plan
    deadlock: bool = False
    stuck: list[str] = field(default_factory=list)


class Policy:
    allow_waiting = True

    def order(self, sim: Sim, batches: list[str]) -> list[str]:
        raise NotImplementedError

    def arms(self, sim: Sim, act: Action) -> list[str]:
        raise NotImplementedError

    def not_before(self, aid: str) -> int:
        return 0

    def length(self, act: Action) -> int:
        return act.min_s

    def may_begin(self, sim: Sim, batch: str) -> bool:
        return True

    def may_place(self, sim: Sim, act: Action, when: int) -> bool:
        return True


class Sim:
    def __init__(
        self,
        model: Model,
        policy: Policy,
        *,
        prefix: Plan | None = None,
        now: int = 0,
        downtime: Iterable[Downtime] = (),
        actual: Actual = as_planned,
    ) -> None:
        self.model, self.policy, self.actual = model, policy, actual
        self.t = now
        self.down: dict[str, list[tuple[int, int]]] = {}
        for d in downtime:
            self.down.setdefault(d.resource, []).append((d.start, d.end))
        self.plan: Plan = {}
        self.pos = dict.fromkeys(model.chains, 0)
        self.ready = dict(model.release)
        self.arm_free = dict.fromkeys(model.arms, 0)
        self.at: dict[str, list[list[int]]] = {p: [] for p in model.capacity}  # [in, out]
        self.stay_of: dict[str, list[int]] = {}  # batch -> its current [in, out] record
        self.visits: dict[str, list[tuple[int, int]]] = {p: [] for p in model.capacity}
        self.moving: list[_Moving] = []
        self.started: set[str] = set()
        for batch in model.chains:
            rec = [0, NEVER]
            self.at[self._origin(batch)].append(rec)
            self.stay_of[batch] = rec
        for aid, e in sorted((prefix or {}).items(), key=lambda kv: (kv[1].start, kv[0])):
            self._replay(aid, e)

    def _origin(self, batch: str) -> str:
        return self.model.actions[self.model.chains[batch][0]].src

    # -- bookkeeping shared by forced and chosen actions

    def _replay(self, aid: str, e: Entry) -> None:
        act = self.model.actions[aid]
        b = act.batch
        h = self.model.handling
        self.plan[aid] = e
        self.pos[b] += 1
        self.ready[b] = e.end
        self.started.add(b)
        if act.kind == "move":
            self.arm_free[e.arm] = max(self.arm_free[e.arm], e.end)
            self.stay_of[b][1] = e.start + h
            rec = [e.end - h, NEVER]
            self.at[act.at].append(rec)
            self.stay_of[b] = rec
            self.visits[act.src].append((e.start, e.start + h))
            self.visits[act.at].append((e.end - h, e.end))

    def _is_down(self, resource: str, a: int, b: int) -> int:
        """0 if `resource` is up for all of [a, b), else when the blocking downtime ends."""
        for s, e in self.down.get(resource, []):
            if a < e and s < b:
                return e
        return 0

    def _gripper_free(self, place: str, a: int) -> bool:
        b = a + self.model.handling
        return all(not (a < e and s < b) for s, e in self.visits[place])

    def _room(self, place: str, when: int) -> bool:
        inside = sum(1 for rec in self.at[place] if rec[1] > when)
        return inside < self.model.capacity[place]

    def _active(self) -> int:
        done = sum(1 for b in self.started if self.pos[b] >= len(self.model.chains[b]))
        return len(self.started) - done

    # -- one step of the run

    def _start_process(self, b: str, act: Action) -> bool:
        length = self.policy.length(act)
        start = max(self.t, self.ready[b], self.policy.not_before(act.id))
        if start > self.t:
            return False
        if self._is_down(act.at, start, start + length):
            return False
        took = self.actual(act.id, length)
        self.plan[act.id] = Entry(start, start + took)
        self.pos[b] += 1
        self.ready[b] = start + took
        return True

    def _start_move(self, b: str, act: Action) -> bool:
        if self.t < self.policy.not_before(act.id):
            return False
        if b not in self.started and not self.policy.may_begin(self, b):
            return False
        h = self.model.handling
        for arm in self.policy.arms(self, act):
            if self.arm_free[arm] > self.t:
                continue
            opt = act.option(arm)
            assert opt is not None
            took = self.actual(act.id, opt.duration)
            if self._is_down(arm, self.t, self.t + took):
                continue
            if self._is_down(act.src, self.t, self.t + h) or not self._gripper_free(
                act.src, self.t
            ):
                continue
            place_at = self.t + took - h
            booked = (
                self._room(act.at, place_at)
                and self._gripper_free(act.at, place_at)
                and not self._is_down(act.at, place_at, place_at + h)
                and self.policy.may_place(self, act, place_at)
            )
            if not booked and not self.policy.allow_waiting:
                continue
            self.started.add(b)
            self.arm_free[arm] = NEVER
            self.stay_of[b][1] = self.t + h
            self.visits[act.src].append((self.t, self.t + h))
            rec: list[int] | None = None
            if booked:
                rec = [place_at, NEVER]
                self.at[act.at].append(rec)
                self.visits[act.at].append((place_at, place_at + h))
            self.moving.append(_Moving(b, act.id, arm, self.t, place_at, booked, rec))
            return True
        return False

    def _land(self) -> bool:
        h = self.model.handling
        landed = False
        for mv in sorted(self.moving, key=lambda m: m.place_at):
            if mv.place_at > self.t:
                continue
            act = self.model.actions[mv.aid]
            if not mv.booked:
                if not (
                    self._room(act.at, self.t)
                    and self._gripper_free(act.at, self.t)
                    and not self._is_down(act.at, self.t, self.t + h)
                    and self.policy.may_place(self, act, self.t)
                ):
                    continue
                mv.rec = [self.t, NEVER]
                self.at[act.at].append(mv.rec)
                self.visits[act.at].append((self.t, self.t + h))
            assert mv.rec is not None
            end = self.t + h
            self.stay_of[mv.batch] = mv.rec
            self.plan[mv.aid] = Entry(mv.start, end, mv.arm)
            self.arm_free[mv.arm] = end
            self.pos[mv.batch] += 1
            self.ready[mv.batch] = end
            self.moving.remove(mv)
            landed = True
        return landed

    def _next_time(self) -> int:
        times = [t for t in self.ready.values() if t > self.t]
        times += [t for t in self.arm_free.values() if self.t < t < NEVER]
        times += [mv.place_at for mv in self.moving if mv.place_at > self.t]
        for recs in self.at.values():
            times += [r[1] for r in recs if self.t < r[1] < NEVER]
        for vs in self.visits.values():
            times += [e for _, e in vs if e > self.t]
        for spans in self.down.values():
            times += [e for _, e in spans if e > self.t]
        for b, i in self.pos.items():
            chain = self.model.chains[b]
            if i < len(chain):
                nb = self.policy.not_before(chain[i])
                if nb > self.t:
                    times.append(nb)
        return min(times, default=NEVER)

    def run(self) -> Run:
        chains = self.model.chains
        while True:
            busy = {mv.batch for mv in self.moving}
            while True:
                progressed = self._land()
                waiting = [
                    b
                    for b, i in self.pos.items()
                    if i < len(chains[b]) and b not in busy and self.ready[b] <= self.t
                ]
                for b in self.policy.order(self, waiting):
                    act = self.model.actions[chains[b][self.pos[b]]]
                    ok = (
                        self._start_process(b, act)
                        if act.kind == "process"
                        else self._start_move(b, act)
                    )
                    if ok:
                        progressed = True
                        busy = {mv.batch for mv in self.moving}
                if not progressed:
                    break
            if all(i >= len(chains[b]) for b, i in self.pos.items()):
                return Run(self.plan)
            nxt = self._next_time()
            if nxt >= NEVER:
                stuck = [b for b, i in self.pos.items() if i < len(chains[b])]
                return Run(self.plan, deadlock=True, stuck=stuck)
            self.t = nxt


def _urgency(sim: Sim, b: str) -> tuple[int, int, str]:
    """Batches closest to breaking a timing window go first."""
    deadline = NEVER
    chain = sim.model.chains[b]
    nxt = chain[sim.pos[b] :]
    for w in sim.model.windows:
        if w.batch == b and w.before in sim.plan and w.after in nxt:
            deadline = min(deadline, sim.plan[w.before].end + w.limit)
    return (deadline, sim.model.release[b], b)


class Greedy(Policy):
    allow_waiting = False

    def __init__(self, wip: int) -> None:
        self.wip = wip

    def order(self, sim: Sim, batches: list[str]) -> list[str]:
        return sorted(batches, key=lambda b: _urgency(sim, b))

    def arms(self, sim: Sim, act: Action) -> list[str]:
        return [o.arm for o in act.options]

    def may_begin(self, sim: Sim, batch: str) -> bool:
        if sim._active() >= self.wip:
            return False
        earlier = [b for b in sim.model.chains if sim.model.release[b] < sim.model.release[batch]]
        return all(b in sim.started for b in earlier)


class Follow(Policy):
    """Carry out `plan`: same arms, the same order on each arm, moves into each instrument that
    can fill up started in the same order, and nothing earlier than planned.

    Keeping the order at instruments matters once things run late. Without it a late arm can
    find that another arm has filled the instrument it is heading for, and wait there holding
    its batch while the batch inside waits for an arm that is waiting too. Batches are also put
    down in the planned order: a plan may have an arm hold a batch so that another passes
    through first."""

    def __init__(self, plan: Plan, model: Model, *, hold: bool = True) -> None:
        """With `hold`, an arm may pick a batch up and wait holding it until its destination has
        room, as a simple controller would. Without, it waits empty-handed, so every move takes
        exactly as long as planned and the result is a plan the CP-SAT model can take as a hint."""
        self.p = plan
        self.allow_waiting = hold
        self.queue: dict[str, list[str]] = {arm: [] for arm in model.arms}
        visits: dict[str, int] = {}
        for st in model.stays:
            visits[st.at] = visits.get(st.at, 0) + 1
        tight = {p for p, n in visits.items() if n > model.capacity[p]}
        self.entries: dict[str, list[str]] = {p: [] for p in tight}
        for aid, e in sorted(plan.items(), key=lambda kv: (kv[1].start, kv[0])):
            act = model.actions[aid]
            if act.kind == "move":
                self.queue[e.arm].append(aid)
        # Started in the order the moves start, put down in the order they land.
        self.landing: dict[str, list[str]] = {p: [] for p in tight}
        for aid, _ in sorted(plan.items(), key=lambda kv: (kv[1].start, kv[0])):
            act = model.actions[aid]
            if act.kind == "move" and act.at in self.entries:
                self.entries[act.at].append(aid)
        for aid, _ in sorted(plan.items(), key=lambda kv: (kv[1].end, kv[0])):
            act = model.actions[aid]
            if act.kind == "move" and act.at in self.landing:
                self.landing[act.at].append(aid)

    def order(self, sim: Sim, batches: list[str]) -> list[str]:
        return sorted(batches, key=lambda b: self.p[sim.model.chains[b][sim.pos[b]]].start)

    def arms(self, sim: Sim, act: Action) -> list[str]:
        arm = self.p[act.id].arm
        mine = [a for a in self.queue[arm] if a not in sim.plan]
        if not mine or mine[0] != act.id:
            return []
        if act.at in self.entries:
            going = {mv.aid for mv in sim.moving}
            for earlier in self.entries[act.at]:
                if earlier == act.id:
                    break
                if earlier not in sim.plan and earlier not in going:
                    return []
        return [arm]

    def may_place(self, sim: Sim, act: Action, when: int) -> bool:
        if act.at not in self.landing:
            return True
        booked = {mv.aid: mv.place_at for mv in sim.moving if mv.booked}
        for earlier in self.landing[act.at]:
            if earlier == act.id:
                return True
            if earlier not in sim.plan and booked.get(earlier, NEVER) > when:
                return False
        return True

    def not_before(self, aid: str) -> int:
        return self.p[aid].start

    def length(self, act: Action) -> int:
        e = self.p[act.id]
        return e.end - e.start


def simulate(
    model: Model,
    policy: Policy,
    *,
    prefix: Plan | None = None,
    now: int = 0,
    downtime: Iterable[Downtime] = (),
    actual: Actual = as_planned,
) -> Run:
    return Sim(model, policy, prefix=prefix, now=now, downtime=downtime, actual=actual).run()


@dataclass(frozen=True)
class GreedyResult:
    plan: Plan | None
    wip: int
    tried: dict[int, str]  # cap -> "ok", "deadlock" or the first rule broken


def greedy(
    model: Model,
    *,
    caps: Iterable[int] = (1, 2, 3, 4),
    prefix: Plan | None = None,
    now: int = 0,
    downtime: Iterable[Downtime] = (),
) -> GreedyResult:
    """Dispatch with each cap on batches in progress, check each plan, keep the quickest that
    breaks no rule. With caps=(1,) this is the sequential solver."""
    downs = list(downtime)
    best: Plan | None = None
    best_wip = 0
    tried: dict[int, str] = {}
    for cap in caps:
        run = simulate(model, Greedy(cap), prefix=prefix, now=now, downtime=downs)
        if run.deadlock:
            tried[cap] = "deadlock"
            continue
        problems = validate(model, run.plan, downtime=downs, frozen=prefix)
        if problems:
            tried[cap] = problems[0].kind
            continue
        tried[cap] = "ok"
        if best is None or makespan(model, run.plan) < makespan(model, best):
            best, best_wip = run.plan, cap
    return GreedyResult(best, best_wip, tried)


def sequential(model: Model) -> Plan | None:
    return greedy(model, caps=(1,)).plan
