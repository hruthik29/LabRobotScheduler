"""The measurements in the README. `labsched benchmark` runs them and writes results/.

1. Planning: 40 scenarios, 4 to 12 batches. Sequential, greedy and CP-SAT plans, all checked.
2. Breakdowns: each arm and instrument down for 20 minutes, a quarter and half way through the
   8-batch runs. Push later, replan and steady replan.
3. Late steps: 8-batch plans carried out with realistic timing noise. The tight plan and one
   that keeps two minutes of slack in its timing windows, each followed as planned and replanned
   whenever an action finishes a minute late.
4. Cross-check: thousands of deliberately broken plans, judged by the validator and by CP-SAT.
"""

from __future__ import annotations

import json
import random
import statistics
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from . import cpsat
from .dispatch import greedy
from .model import Entry, Model, Plan, compile_problem, makespan, plan_from_json, plan_to_json
from .model import problem_from_dict as parse
from .replan import Breakdown, execute, noise, recover, reordered, windows_over
from .scenarios import scenario, suite
from .validate import validate

RESOURCES = ("A", "B", "centrifuge", "counter", "liquid_handler", "incubator")
CAPS = (1, 2, 3, 4, 6, 8)


def _model(data: dict[str, Any]) -> Model:
    return compile_problem(parse(data))


# ---------------------------------------------------------------- 1. planning


def plan_one(job: tuple[str, dict[str, Any], float, int]) -> dict[str, Any]:
    name, data, limit, workers = job
    model = _model(data)
    seq = greedy(model, caps=(1,))
    gr = greedy(model, caps=CAPS)
    res = cpsat.solve(model, time_limit=limit, workers=workers, hint=gr.plan)
    assert seq.plan is not None and gr.plan is not None and res.plan is not None
    return {
        "scenario": name,
        "batches": len(model.chains),
        "actions": len(model.actions),
        "sequential": makespan(model, seq.plan),
        "greedy": makespan(model, gr.plan),
        "greedy_cap": gr.wip,
        "greedy_tried": {str(k): v for k, v in gr.tried.items()},
        "cpsat": res.makespan,
        "cpsat_status": res.status,
        "cpsat_bound": res.bound,
        "cpsat_seconds": round(res.seconds, 2),
        "cpsat_broken": res.broken,
        "valid": {
            "sequential": not validate(model, seq.plan),
            "greedy": not validate(model, gr.plan),
            "cpsat": not validate(model, res.plan),
        },
        "plan": plan_to_json(model, res.plan)["actions"],
    }


# ---------------------------------------------------------------- 2. breakdowns


def break_one(job: tuple[str, dict[str, Any], list[dict[str, Any]], str, float]) -> dict[str, Any]:
    name, data, rows, resource, fraction = job
    model = _model(data)
    plan = plan_from_json({"actions": rows})
    finish = makespan(model, plan)
    bd = Breakdown(resource, round(finish * fraction), 20 * 60)
    rc = recover(model, plan, bd, time_limit=20, steady_limit=10, workers=4)
    out: dict[str, Any] = {
        "scenario": name,
        "resource": resource,
        "at": bd.at,
        "fraction": fraction,
    }
    pushed = rc.pushed
    if pushed.deadlock:
        out["pushed"] = {"deadlock": True}
    else:
        problems = validate(model, pushed.plan, downtime=rc.downtime, frozen=rc.done, exact=False)
        holds = sum(
            1
            for aid, e in pushed.plan.items()
            if model.actions[aid].kind == "move"
            and aid not in rc.done
            and e.end - e.start
            > (model.actions[aid].option(e.arm) or model.actions[aid].options[0]).duration
        )
        b, s = windows_over(model, pushed.plan)
        out["pushed"] = {
            "deadlock": False,
            "broken": b,
            "over": s,
            "finish": makespan(model, pushed.plan),
            "arm_waits": holds,
            "other_rules": sorted({p.kind for p in problems} - {"window"}),
        }
    for key, res in (("replan", rc.replanned), ("steady", rc.steady)):
        if res.plan is None:
            out[key] = {"status": res.status}
            continue
        problems = validate(model, res.plan, downtime=rc.downtime, frozen=rc.done)
        out[key] = {
            "status": res.status,
            "broken": res.broken,
            "over": res.over,
            "finish": res.makespan,
            "seconds": round(res.seconds, 2),
            "reordered": reordered(model, plan, res.plan, rc.done),
            "other_rules": sorted({p.kind for p in problems} - {"window"}),
        }
    return out


# ---------------------------------------------------------------- 3. late steps


MARGIN = 120  # seconds of slack to keep before each timing window closes, where it is free


def margin_one(job: tuple[str, dict[str, Any], list[dict[str, Any]], float]) -> dict[str, Any]:
    """The same scenario planned again, keeping MARGIN seconds clear of every window's end
    where it can, and only then finishing as early as it can."""
    name, data, rows, limit = job
    model = _model(data)
    tight = plan_from_json({"actions": rows})
    res = cpsat.solve(model, time_limit=limit, workers=4, margin=MARGIN, hint=tight)
    assert res.plan is not None and not validate(model, res.plan)
    return {
        "scenario": name,
        "finish_tight": makespan(model, tight),
        "finish": res.makespan,
        "plan": plan_to_json(model, res.plan)["actions"],
    }


def noise_one(
    job: tuple[str, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], int],
) -> dict[str, Any]:
    name, data, rows, safe_rows, seed = job
    model = _model(data)
    tight = plan_from_json({"actions": rows})
    safe = plan_from_json({"actions": safe_rows})
    actual = noise(model, seed)
    out: dict[str, Any] = {"scenario": name, "seed": seed, "planned": makespan(model, tight)}
    arms = (
        ("follow", tight, False, 0),
        ("replan", tight, True, 0),
        ("follow_margin", safe, False, MARGIN),
        ("replan_margin", safe, True, MARGIN),
    )
    for key, plan, again, margin in arms:
        run = execute(model, plan, actual, replan=again, time_limit=3, workers=2, margin=margin)
        if run.deadlock:
            out[key] = {"deadlock": True, "replans": run.replans}
            continue
        b, s = windows_over(model, run.trace)
        other = {p.kind for p in validate(model, run.trace, exact=False)} - {"window"}
        out[key] = {
            "deadlock": False,
            "broken": b,
            "over": s,
            "finish": makespan(model, run.trace),
            "replans": run.replans,
            "solve_seconds": round(max(run.solve_seconds, default=0), 2),
            "other_rules": sorted(other),
        }
    return out


# ---------------------------------------------------------------- 4. cross-check


def mutate(model: Model, plan: Plan, rng: random.Random) -> tuple[str, Plan]:
    """Break a good plan in one of several ways. Some breaks happen to keep every rule."""
    p = dict(plan)
    ids = list(p)
    moves = [a for a in ids if model.actions[a].kind == "move"]
    how = rng.choice(["shift", "stretch", "arm", "pile", "same", "release"])
    if how == "shift":
        a = rng.choice(ids)
        d = rng.randint(-900, 900)
        p[a] = Entry(p[a].start + d, p[a].end + d, p[a].arm)
    elif how == "stretch":
        a = rng.choice(ids)
        p[a] = Entry(p[a].start, p[a].end + rng.choice([-1, 1]) * rng.randint(1, 600), p[a].arm)
    elif how == "arm":
        a = rng.choice(moves)
        arms = [x for x in model.arms if x != p[a].arm]
        p[a] = Entry(p[a].start, p[a].end, rng.choice(arms))
    elif how == "pile":
        # Start a move when another move does, as if two arms went for the same thing.
        a, b = rng.sample(moves, 2)
        d = p[b].start - p[a].start
        p[a] = Entry(p[a].start + d, p[a].end + d, p[a].arm)
    elif how == "same":
        # Run one batch's step at the same time as another batch's step at that instrument.
        a = rng.choice(ids)
        twins = [
            x
            for x in ids
            if x != a
            and model.actions[x].kind == model.actions[a].kind
            and model.actions[x].at == model.actions[a].at
        ]
        if twins:
            b = rng.choice(twins)
            d = p[b].start - p[a].start + rng.randint(-60, 60)
            p[a] = Entry(p[a].start + d, p[a].end + d, p[a].arm)
    else:
        batch = rng.choice(list(model.chains))
        shift = -rng.randint(1, 1200)
        for a in model.chains[batch]:
            p[a] = Entry(p[a].start + shift, p[a].end + shift, p[a].arm)
    return how, p


def cross_one(job: tuple[str, dict[str, Any], list[dict[str, Any]], int, int]) -> dict[str, Any]:
    name, data, rows, count, seed = job
    model = _model(data)
    plan = plan_from_json({"actions": rows})
    rng = random.Random(seed)
    agree = 0
    broken = 0
    kinds: Counter[str] = Counter()
    disagreements = []
    for _ in range(count):
        how, p = mutate(model, plan, rng)
        found = validate(model, p)
        ok_validator = not found
        ok_cpsat = cpsat.check(model, p)
        broken += not ok_validator
        kinds.update({v.kind for v in found})
        if ok_validator == ok_cpsat:
            agree += 1
        else:
            disagreements.append({"how": how, "validator": [v.text for v in found][:3]})
    return {
        "scenario": name,
        "checked": count,
        "agree": agree,
        "broke_a_rule": broken,
        "rules": dict(kinds),
        "disagreements": disagreements[:5],
    }


# ---------------------------------------------------------------- running and summing up


def _pool(fn: Callable[[Any], dict[str, Any]], jobs: Iterable[Any], processes: int) -> list[Any]:
    with ProcessPoolExecutor(processes) as pool:
        return list(pool.map(fn, jobs))


def run(out: Path, *, quick: bool = False, processes: int = 4) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    scenarios = suite()
    if quick:
        scenarios = [
            s for s in scenarios if s[0].startswith(("n04", "n08")) and s[0].endswith("s1")
        ]
    limit = 10.0 if quick else 30.0
    print(f"planning {len(scenarios)} scenarios")
    planned = _pool(plan_one, [(n, d, limit, 4) for n, d in scenarios], processes)
    (out / "planning.json").write_text(json.dumps(planned, indent=1))
    data = dict(scenarios)
    eight = [r for r in planned if r["batches"] == 8]

    fractions = (0.25,) if quick else (0.25, 0.5)
    jobs2 = [
        (r["scenario"], data[r["scenario"]], r["plan"], res, f)
        for r in eight
        for res in RESOURCES
        for f in fractions
    ]
    print(f"breaking down {len(jobs2)} runs")
    broken = _pool(break_one, jobs2, processes)
    (out / "breakdowns.json").write_text(json.dumps(broken, indent=1))

    print(f"planning {len(eight)} scenarios again with {MARGIN} s of slack")
    safe = _pool(
        margin_one,
        [(r["scenario"], data[r["scenario"]], r["plan"], limit) for r in eight],
        processes,
    )
    (out / "margin.json").write_text(json.dumps(safe, indent=1))
    safe_plan = {r["scenario"]: r["plan"] for r in safe}

    seeds = range(3 if quick else 10)
    jobs3 = [
        (r["scenario"], data[r["scenario"]], r["plan"], safe_plan[r["scenario"]], s)
        for r in eight
        for s in seeds
    ]
    print(f"running {len(jobs3)} plans with timing noise")
    noisy = _pool(noise_one, jobs3, processes)
    (out / "noise.json").write_text(json.dumps(noisy, indent=1))

    cross_from = [r for r in planned if r["batches"] in (4, 6, 8)][: 4 if quick else 12]
    per = 50 if quick else 250
    jobs4 = [
        (r["scenario"], data[r["scenario"]], r["plan"], per, i) for i, r in enumerate(cross_from)
    ]
    print(f"cross-checking {per * len(jobs4)} broken plans")
    crossed = _pool(cross_one, jobs4, processes)
    (out / "crosscheck.json").write_text(json.dumps(crossed, indent=1))

    summary = summarise(planned, broken, noisy, crossed, safe)
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    return summary


def _pct(a: float, b: float) -> float:
    return round(100 * a / b, 1) if b else 0.0


def summarise(
    planned: list[dict[str, Any]],
    broken: list[dict[str, Any]],
    noisy: list[dict[str, Any]],
    crossed: list[dict[str, Any]],
    margins: list[dict[str, Any]],
) -> dict[str, Any]:
    by_n: dict[int, list[dict[str, Any]]] = {}
    for r in planned:
        by_n.setdefault(r["batches"], []).append(r)
    planning = []
    for n, rows in sorted(by_n.items()):
        planning.append(
            {
                "batches": n,
                "scenarios": len(rows),
                "sequential_min": round(statistics.mean(r["sequential"] for r in rows) / 60),
                "greedy_min": round(statistics.mean(r["greedy"] for r in rows) / 60),
                "cpsat_min": round(statistics.mean(r["cpsat"] for r in rows) / 60),
                "cpsat_vs_greedy_pct": round(
                    statistics.mean(100 * (1 - r["cpsat"] / r["greedy"]) for r in rows), 1
                ),
                "proven_optimal": sum(r["cpsat_status"] == "optimal" for r in rows),
                "gap_pct": round(
                    statistics.mean(
                        100 * (r["cpsat"] - r["cpsat_bound"]) / r["cpsat"] for r in rows
                    ),
                    1,
                ),
                "all_valid": all(all(r["valid"].values()) for r in rows),
            }
        )

    def side(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
        ok = [r[key] for r in rows if not r[key].get("deadlock") and "broken" in r[key]]
        return {
            "runs": len(rows),
            "deadlocks": sum(1 for r in rows if r[key].get("deadlock")),
            "windows_broken": sum(o["broken"] for o in ok),
            "minutes_over": round(sum(o["over"] for o in ok) / 60),
            "runs_with_a_broken_window": sum(1 for o in ok if o["broken"]),
            "other_rules_broken": sum(1 for o in ok if o.get("other_rules")),
        }

    both = [r for r in broken if not r["pushed"].get("deadlock")]
    recovery = {
        "push_later": side(broken, "pushed"),
        "replan": side(broken, "replan"),
        "steady": side(broken, "steady"),
        "replan_proven_best": sum(r["replan"].get("status") == "optimal" for r in broken),
        "replan_max_seconds": max(r["replan"].get("seconds", 0) for r in broken),
        "replan_median_seconds": statistics.median(r["replan"].get("seconds", 0) for r in broken),
        "reordered_replan": sum(r["replan"].get("reordered", 0) for r in broken),
        "reordered_steady": sum(r["steady"].get("reordered", 0) for r in broken),
        "finish_vs_push_min": round(
            statistics.mean((r["replan"]["finish"] - r["pushed"]["finish"]) / 60 for r in both), 1
        )
        if both
        else None,
        "arm_waits_push_later": sum(r["pushed"].get("arm_waits", 0) for r in both),
    }
    keys = ("follow", "replan", "follow_margin", "replan_margin")
    late: dict[str, Any] = {k: side(noisy, k) for k in keys}
    for k in keys:
        late[k]["finish_mean_min"] = round(
            statistics.mean(r[k]["finish"] for r in noisy if "finish" in r[k]) / 60, 1
        )
    late["margin"] = MARGIN
    late["replans_mean"] = round(
        statistics.mean(r["replan_margin"].get("replans", 0) for r in noisy), 1
    )
    late["replan_max_solve_seconds"] = max(
        max(r["replan"].get("solve_seconds", 0), r["replan_margin"].get("solve_seconds", 0))
        for r in noisy
    )
    late["margin_finish_cost_min"] = round(
        statistics.mean(r["finish"] - r["finish_tight"] for r in margins) / 60, 1
    )
    cross = {
        "checked": sum(r["checked"] for r in crossed),
        "agree": sum(r["agree"] for r in crossed),
        "broke_a_rule": sum(r["broke_a_rule"] for r in crossed),
        "rules": dict(sum((Counter(r["rules"]) for r in crossed), Counter())),
    }
    return {"planning": planning, "breakdowns": recovery, "late_steps": late, "crosscheck": cross}


def example(path: Path) -> None:
    path.write_text(json.dumps(scenario(6, mixed=True, stagger=0, seed=1), indent=1))
