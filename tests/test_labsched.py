import copy
import random

import pytest

from labsched import cpsat
from labsched.bench import mutate
from labsched.cpsat import BREAK
from labsched.dispatch import Follow, greedy, sequential, simulate
from labsched.model import (
    Downtime,
    Entry,
    ProblemError,
    compile_problem,
    makespan,
    plan_from_json,
    plan_to_json,
    problem_from_dict,
)
from labsched.replan import Breakdown, breakdown, execute, noise, recover, windows_over
from labsched.scenarios import LAYOUT, PROCESSES, scenario
from labsched.validate import validate


def build(n=3, mixed=True, stagger=0.0, seed=1):
    return compile_problem(problem_from_dict(scenario(n, mixed=mixed, stagger=stagger, seed=seed)))


@pytest.fixture(scope="module")
def small():
    model = build(3)
    plan = cpsat.solve(model, time_limit=10, hint=greedy(model).plan).plan
    return model, plan


def kinds(problems):
    return {p.kind for p in problems}


def lateness(broken, over):
    return BREAK * broken + over


# ---------------------------------------------------------------- the planning model


def test_a_batch_is_handed_over_on_the_shelf():
    model = build(1, mixed=False)
    labels = [model.actions[a].label for a in model.chains["B01"]]
    i = labels.index("liquid_handler -> shelf")
    assert labels[i + 1] == "shelf -> incubator"
    assert model.actions[model.chains["B01"][i]].options[0].arm == "A"
    assert model.actions[model.chains["B01"][i + 1]].options[0].arm == "B"


def test_both_arms_can_reach_the_shared_instruments():
    model = build(1)
    assert model.shared == {"centrifuge", "counter", "shelf"}
    move = next(a for a in model.actions.values() if a.label == "centrifuge -> counter")
    assert {o.arm for o in move.options} == {"A", "B"}


def test_a_window_too_short_for_the_layout_is_refused():
    data = scenario(1, mixed=False, stagger=0, seed=1)
    data["processes"] = copy.deepcopy(PROCESSES)
    data["processes"]["car-t"][4]["within"] = 0.5  # 30 s to go via the shelf
    with pytest.raises(ProblemError, match="quickest route"):
        compile_problem(problem_from_dict(data))


def test_a_place_no_arm_reaches_is_refused():
    data = scenario(1, mixed=False, stagger=0, seed=1)
    data["layout"] = copy.deepcopy(LAYOUT)
    data["layout"]["instruments"][1]["x"] = 9.0  # the thaw station, out of reach
    with pytest.raises(ProblemError, match="no arm can carry"):
        compile_problem(problem_from_dict(data))


# ---------------------------------------------------------------- solvers


def test_sequential_and_greedy_plans_keep_every_rule():
    model = build(4, stagger=20)
    for plan in (sequential(model), greedy(model).plan):
        assert plan is not None
        assert validate(model, plan) == []


def test_cpsat_is_valid_and_no_worse_than_greedy(small):
    model, plan = small
    assert validate(model, plan) == []
    assert makespan(model, plan) <= makespan(model, greedy(model).plan)


def test_cpsat_proves_a_single_batch_optimal():
    model = build(1, mixed=False)
    res = cpsat.solve(model, time_limit=10)
    assert res.status == "optimal"
    assert res.makespan == res.bound
    assert res.makespan == makespan(model, sequential(model))


def test_carrying_out_a_plan_on_time_reproduces_it(small):
    model, plan = small
    run = simulate(model, Follow(plan, model))
    assert not run.deadlock
    assert run.plan == plan


def test_plans_survive_a_round_trip_through_json(small):
    model, plan = small
    assert plan_from_json(plan_to_json(model, plan)) == plan


# ---------------------------------------------------------------- validator


def first_move(model, plan, arm, label=None):
    return next(
        a
        for a, e in sorted(plan.items(), key=lambda kv: kv[1].start)
        if model.actions[a].kind == "move"
        and e.arm == arm
        and (label is None or model.actions[a].label == label)
    )


def test_validator_catches_each_kind_of_mistake(small):
    model, plan = small
    b1 = model.chains["B01"]

    p = dict(plan)
    p[b1[2]] = Entry(
        plan[b1[1]].start,
        plan[b1[1]].start + (plan[b1[2]].end - plan[b1[2]].start),
        plan[b1[2]].arm,
    )
    assert "order" in kinds(validate(model, p))

    p = dict(plan)
    p[b1[0]] = Entry(plan[b1[0]].start, plan[b1[0]].end, "B")
    assert "reach" in kinds(validate(model, p))

    p = dict(plan)
    p[b1[1]] = Entry(plan[b1[1]].start, plan[b1[1]].end + 1, "")
    assert "duration" in kinds(validate(model, p))

    w = model.windows[0]
    p = dict(plan)
    late = plan[w.before].end + w.limit + 30 - plan[w.after].start
    for aid in model.chains[w.batch][model.chains[w.batch].index(w.after) - 1 :]:
        p[aid] = Entry(p[aid].start + late, p[aid].end + late, p[aid].arm)
    assert kinds(validate(model, p)) >= {"window"}

    p = dict(plan)
    a = first_move(model, plan, "A")
    other = next(
        x for x in plan if x != a and model.actions[x].kind == "move" and plan[x].arm == "A"
    )
    d = plan[a].start - plan[other].start
    p[other] = Entry(plan[other].start + d, plan[other].end + d, "A")
    assert "arm" in kinds(validate(model, p))

    p = dict(plan)
    for aid in model.chains["B02"]:
        p[aid] = Entry(p[aid].start - 10**5, p[aid].end - 10**5, p[aid].arm)
    assert "release" in kinds(validate(model, p))

    assert "downtime" in kinds(validate(model, plan, downtime=[Downtime("A", 0, 10**6)]))
    assert "frozen" in kinds(validate(model, plan, frozen={b1[0]: Entry(1, 2, "A")}))


def test_validator_catches_two_batches_in_a_one_slot_counter(small):
    model, plan = small
    counts = [
        a for a, act in model.actions.items() if act.kind == "process" and act.at == "counter"
    ]
    a, b = (
        counts[0],
        next(c for c in counts if model.actions[c].batch != model.actions[counts[0]].batch),
    )
    # Bring b's whole batch forward so it sits in the counter while a does.
    shift = plan[a].start - plan[b].start
    chain = model.chains[model.actions[b].batch]
    p = dict(plan)
    for aid in chain:
        p[aid] = Entry(p[aid].start + shift, p[aid].end + shift, p[aid].arm)
    assert "capacity" in kinds(validate(model, p)) or "collision" in kinds(validate(model, p))


def test_validator_catches_two_arms_at_the_counter_at_once(small):
    model, plan = small
    picks = [a for a, act in model.actions.items() if act.kind == "move" and act.src == "counter"]
    places = [
        a
        for a, act in model.actions.items()
        if act.kind == "move" and act.at == "counter" and len(act.options) > 1
    ]
    a = picks[0]
    b = next(x for x in places if model.actions[x].batch != model.actions[a].batch)
    other = "A" if plan[a].arm == "B" else "B"
    p = dict(plan)
    dur = model.actions[b].option(other).duration
    put_down = plan[a].start + 2  # the other arm puts down while the first is picking up
    p[b] = Entry(put_down - dur + model.handling, put_down + model.handling, other)
    assert "collision" in kinds(validate(model, p))


def test_validator_and_cpsat_agree_on_broken_plans(small):
    model, plan = small
    rng = random.Random(7)
    seen_bad = 0
    for _ in range(60):
        _, p = mutate(model, plan, rng)
        ok = not validate(model, p)
        seen_bad += not ok
        assert ok == cpsat.check(model, p)
    assert seen_bad > 20


# ---------------------------------------------------------------- replanning


def test_an_interrupted_spin_is_run_again_after_repair(small):
    model, plan = small
    spin = next(
        a for a, act in model.actions.items() if act.kind == "process" and act.at == "centrifuge"
    )
    mid = (plan[spin].start + plan[spin].end) // 2
    done, downs = breakdown(model, plan, Breakdown("centrifuge", mid, 600))
    assert spin not in done
    assert downs == [Downtime("centrifuge", mid, mid + 600)]


def test_recovery_keeps_every_rule_but_timing_windows(small):
    model, plan = small
    finish = makespan(model, plan)
    for resource in ("A", "counter", "incubator"):
        rc = recover(
            model, plan, Breakdown(resource, finish // 3, 1200), time_limit=10, steady_limit=5
        )
        for res in (rc.replanned, rc.steady):
            assert res.plan is not None
            problems = validate(model, res.plan, downtime=rc.downtime, frozen=rc.done)
            assert kinds(problems) <= {"window"}
            assert windows_over(model, res.plan)[0] == res.broken
        if not rc.pushed.deadlock:
            pushed = windows_over(model, rc.pushed.plan)
            assert lateness(rc.replanned.broken, rc.replanned.over) <= lateness(*pushed)


def test_late_steps_with_replanning_still_keep_hard_rules(small):
    model, plan = small
    for seed, margin in ((0, 0), (1, 0), (2, 120)):
        run = execute(
            model, plan, noise(model, seed), replan=True, time_limit=2, workers=2, margin=margin
        )
        assert not run.deadlock
        assert kinds(validate(model, run.trace, exact=False)) <= {"window"}


def test_one_window_far_over_costs_more_than_a_few_just_over():
    assert lateness(1, 3350) > lateness(4, 54)


def test_a_margin_keeps_slack_without_breaking_rules(small):
    model, plan = small
    res = cpsat.solve(model, time_limit=10, margin=120, hint=plan)
    assert res.plan is not None and validate(model, res.plan) == []
    slack = [w.limit - (res.plan[w.after].start - res.plan[w.before].end) for w in model.windows]
    tight = [w.limit - (plan[w.after].start - plan[w.before].end) for w in model.windows]
    assert sum(min(s, 120) for s in slack) >= sum(min(s, 120) for s in tight)


def test_an_arm_carrying_a_batch_may_hold_it_until_there_is_room(small):
    model, plan = small
    # Pretend a move into the counter is under way and lands far too early: fixed, the counter
    # would be over full; held, the solver lets the arm wait.
    into = next(a for a, act in model.actions.items() if act.kind == "move" and act.at == "counter")
    e = plan[into]
    frozen = {a: x for a, x in plan.items() if x.end <= e.start}
    frozen[into] = e
    res = cpsat.solve(model, time_limit=5, frozen=frozen, now=e.start, holding=[into])
    assert res.plan is not None
    assert res.plan[into].start == e.start and res.plan[into].end >= e.end


def test_following_a_plan_with_late_steps_never_jams():
    model = build(6, stagger=0, seed=2)
    plan = cpsat.solve(model, time_limit=10, hint=greedy(model).plan).plan
    for seed in range(10):
        run = simulate(model, Follow(plan, model), actual=noise(model, seed))
        assert not run.deadlock
        assert kinds(validate(model, run.plan, exact=False)) <= {"window"}
