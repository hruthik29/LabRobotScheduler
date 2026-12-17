"""Builds site/data.json for the browser demo: `python -m labsched.site`.

One 6-batch run planned three ways, then every arm and instrument breaking down at three moments,
recovered by pushing the old plan later and by replanning. The page only draws what is here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import cpsat
from .dispatch import greedy
from .model import Downtime, Model, Plan, compile_problem, makespan, problem_from_dict
from .replan import Breakdown, recover, reordered, windows_over
from .scenarios import scenario
from .validate import validate

BREAKS = ("A", "B", "centrifuge", "counter", "liquid_handler", "incubator")
TIMES = (30 * 60, 60 * 60, 90 * 60)


def _rows(model: Model, plan: Plan) -> list[list[int] | None]:
    """One row per action, in model order: start, end, arm (-1 for a process step). None for an
    action the plan never reached."""
    arm = {a: i for i, a in enumerate(model.arms)}
    return [
        [plan[a].start, plan[a].end, arm.get(plan[a].arm, -1)] if a in plan else None
        for a in model.actions
    ]


def _broken(model: Model, plan: Plan) -> list[dict[str, Any]]:
    ids = list(model.actions)
    out = []
    for w in model.windows:
        if w.after not in plan or w.before not in plan:
            continue
        gap = plan[w.after].start - plan[w.before].end
        if gap > w.limit:
            out.append(
                {
                    "batch": w.batch,
                    "what": w.label,
                    "limit": w.limit,
                    "took": gap,
                    "after": ids.index(w.after),
                }
            )
    return out


def _summary(model: Model, plan: Plan, **extra: Any) -> dict[str, Any]:
    b, s = windows_over(model, plan)
    return {
        "rows": _rows(model, plan),
        "finish": makespan(model, plan),
        "broken": b,
        "over": s,
        "windows": _broken(model, plan),
        **extra,
    }


def build(out: Path, results: Path | None = None) -> None:
    data = scenario(6, mixed=True, stagger=0, seed=1)
    model = compile_problem(problem_from_dict(data))
    seq = greedy(model, caps=(1,))
    gr = greedy(model, caps=(1, 2, 3, 4, 6, 8))
    assert seq.plan is not None and gr.plan is not None
    best = cpsat.solve(model, time_limit=60, hint=gr.plan)
    assert best.plan is not None and best.status == "optimal"
    plans = {
        "sequential": _summary(model, seq.plan, note="One batch at a time."),
        "greedy": _summary(
            model,
            gr.plan,
            note=f"Starts whatever is ready, the most urgent batch first, at most {gr.wip} "
            "batches in progress (the best cap it tried).",
        ),
        "cpsat": _summary(
            model,
            best.plan,
            note="Proven: no plan that keeps every rule finishes sooner.",
            bound=best.bound,
        ),
    }
    for p in (seq.plan, gr.plan, best.plan):
        assert not validate(model, p)

    cases = []
    for resource in BREAKS:
        for at in TIMES:
            rc = recover(
                model, best.plan, Breakdown(resource, at, 20 * 60), time_limit=20, steady_limit=10
            )
            down: list[Downtime] = rc.downtime
            case: dict[str, Any] = {
                "resource": resource,
                "at": at,
                "down": [[d.start, d.end] for d in down],
                "done": [i for i, a in enumerate(model.actions) if a in rc.done],
            }
            if rc.pushed.deadlock:
                case["push"] = {
                    "deadlock": True,
                    "stuck": rc.pushed.stuck,
                    "rows": _rows(model, rc.pushed.plan),
                    "jam": max(e.end for e in rc.pushed.plan.values()),
                }
            else:
                case["push"] = _summary(model, rc.pushed.plan, deadlock=False)
            plan = rc.steady.plan
            assert plan is not None
            assert {v.kind for v in validate(model, plan, downtime=down, frozen=rc.done)} <= {
                "window"
            }
            case["replan"] = _summary(
                model,
                plan,
                status=rc.replanned.status,
                seconds=round(rc.replanned.seconds, 1),
                reordered=reordered(model, best.plan, plan, rc.done),
            )
            cases.append(case)
            print(
                resource,
                at // 60,
                "push",
                case["push"].get("broken", "deadlock"),
                "replan",
                case["replan"]["broken"],
            )

    actions = []
    batches = list(model.chains)
    ids = list(model.actions)
    for act in model.actions.values():
        actions.append(
            {
                "batch": batches.index(act.batch),
                "kind": act.kind,
                "what": act.label,
                "at": act.at,
                "from": act.src,
            }
        )
    payload: dict[str, Any] = {
        "batches": [{"name": b.name, "process": b.process} for b in model.problem.batches],
        "arms": list(model.arms),
        "places": [n for n, i in model.problem.instruments.items() if i.kind != "storage"],
        "capacity": model.capacity,
        "actions": actions,
        "stays": [
            {
                "batch": batches.index(st.batch),
                "at": st.at,
                "enter": ids.index(st.enter) if st.enter else -1,
                "leave": ids.index(st.leave) if st.leave else -1,
            }
            for st in model.stays
            if model.problem.instruments[st.at].kind != "storage"
        ],
        "windows": len(model.windows),
        "handling": model.handling,
        "plans": plans,
        "cases": cases,
    }
    if results and (results / "summary.json").exists():
        payload["summary"] = json.loads((results / "summary.json").read_text())
    out.write_text(json.dumps(payload, separators=(",", ":")))
    print(f"wrote {out} ({out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    build(Path("site/data.json"), Path("results"))
