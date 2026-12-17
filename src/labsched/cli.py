"""labsched: plan, check and replan robot work in a cell therapy lab."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import cpsat
from .dispatch import greedy
from .model import (
    Model,
    Plan,
    ProblemError,
    clock,
    compile_problem,
    load_problem,
    makespan,
    plan_from_json,
    plan_to_json,
)
from .replan import Breakdown, recover, reordered, windows_over
from .validate import validate


def _seconds(text: str) -> int:
    """'1:30' is an hour and a half, '90' is ninety minutes."""
    parts = [float(p) for p in text.split(":")]
    if len(parts) == 1:
        return round(parts[0] * 60)
    return round(parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0))


def _load(path: str) -> Model:
    try:
        return compile_problem(load_problem(path))
    except ProblemError as e:
        sys.exit(f"cannot plan this: {e}")


def _save(model: Model, plan: Plan, out: str | None, **extra: object) -> None:
    if out:
        Path(out).write_text(json.dumps(plan_to_json(model, plan, **extra), indent=1))
        print(f"saved to {out}")


def _report(model: Model, plan: Plan, *, late_ok: bool = False, **kw: object) -> int:
    """Print what the validator finds. With `late_ok`, broken timing windows are listed but do
    not count as failure: after a breakdown some may be unavoidable."""
    problems = validate(model, plan, **kw)  # type: ignore[arg-type]
    if not problems:
        print("check: every rule kept")
        return 0
    late = [p for p in problems if p.kind == "window"] if late_ok else []
    other = [p for p in problems if p not in late]
    if other:
        print(f"check: {len(other)} problem(s)")
    else:
        print(f"check: every rule kept except {len(late)} timing window(s):")
    for p in (other + late)[:20]:
        print(f"  {p.kind:9} {p.text}")
    return 1 if other else 0


def cmd_plan(a: argparse.Namespace) -> int:
    model = _load(a.scenario)
    print(
        f"{len(model.chains)} batches, {len(model.actions)} actions, "
        f"{len(model.windows)} timing windows"
    )
    g = greedy(model, caps=(1,) if a.solver == "sequential" else (1, 2, 3, 4, 6, 8))
    if g.plan is None:
        sys.exit("the dispatcher found no plan that keeps every rule")
    plan = g.plan
    if a.solver == "cpsat":
        res = cpsat.solve(model, time_limit=a.seconds, hint=g.plan, margin=a.margin)
        if res.plan is None:
            sys.exit(f"CP-SAT found no plan ({res.status})")
        plan = res.plan
        if a.margin:
            print(
                f"cpsat: finishes at {clock(res.makespan or 0)}, keeping {a.margin} s clear of "
                f"timing windows where it can ({res.status}), solved in {res.seconds:.1f} s"
            )
        else:
            print(
                f"cpsat: finishes at {clock(res.makespan or 0)} ({res.status}; no plan can "
                f"finish before {clock(res.bound)}), solved in {res.seconds:.1f} s"
            )
    else:
        print(f"{a.solver}: finishes at {clock(makespan(model, plan))}")
    code = _report(model, plan)
    _save(model, plan, a.out, solver=a.solver)
    return code


def cmd_check(a: argparse.Namespace) -> int:
    model = _load(a.scenario)
    plan = plan_from_json(json.loads(Path(a.plan).read_text()))
    return _report(model, plan)


def cmd_replan(a: argparse.Namespace) -> int:
    model = _load(a.scenario)
    plan = plan_from_json(json.loads(Path(a.plan).read_text()))
    if a.broken not in model.capacity and a.broken not in model.arms:
        sys.exit(f"{a.broken} is not an arm or an instrument in this cell")
    bd = Breakdown(a.broken, _seconds(a.at), _seconds(a.lasts))
    rc = recover(model, plan, bd, time_limit=a.seconds)
    print(
        f"{a.broken} down from {clock(bd.at)} for {bd.lasts // 60} min; "
        f"{len(rc.done)} actions already done"
    )
    if rc.pushed.deadlock:
        print(f"push later:   deadlock, {', '.join(rc.pushed.stuck)} can never finish")
    else:
        b, s = windows_over(model, rc.pushed.plan)
        print(
            f"push later:   finishes {clock(makespan(model, rc.pushed.plan))}, "
            f"{b} timing windows broken ({s // 60} min over)"
        )
    best = rc.steady
    if best.plan is None:
        sys.exit(f"CP-SAT found no new plan ({best.status})")
    print(
        f"replan:       finishes {clock(best.makespan or 0)}, {best.broken} timing windows broken "
        f"({best.over // 60} min over), "
        f"{reordered(model, plan, best.plan, rc.done)} moves reordered"
    )
    code = _report(model, best.plan, late_ok=True, downtime=rc.downtime, frozen=rc.done)
    _save(model, best.plan, a.out, solver="replan", breakdown=vars(bd))
    return code


def cmd_benchmark(a: argparse.Namespace) -> int:
    from .bench import run

    summary = run(Path(a.out), quick=a.quick, processes=a.processes)
    print(json.dumps(summary, indent=1))
    return 0


def cmd_example(a: argparse.Namespace) -> int:
    from .bench import example

    example(Path(a.out))
    print(f"wrote {a.out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="labsched", description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("plan", help="plan a run")
    p.add_argument("scenario")
    p.add_argument("--solver", choices=["cpsat", "greedy", "sequential"], default="cpsat")
    p.add_argument("--seconds", type=float, default=30, help="CP-SAT time limit")
    p.add_argument(
        "--margin",
        type=int,
        default=0,
        help="seconds of slack to keep before each timing window closes, before finishing early",
    )
    p.add_argument("-o", "--out")
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("check", help="check a plan against every rule")
    p.add_argument("scenario")
    p.add_argument("plan")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("replan", help="recover from an arm or instrument breaking down")
    p.add_argument("scenario")
    p.add_argument("plan")
    p.add_argument("--broken", required=True, help="arm or instrument name")
    p.add_argument("--at", required=True, help="when it breaks, h:mm")
    p.add_argument("--lasts", default="20", help="minutes until it is repaired")
    p.add_argument("--seconds", type=float, default=20, help="CP-SAT time limit")
    p.add_argument("-o", "--out")
    p.set_defaults(fn=cmd_replan)

    p = sub.add_parser("benchmark", help="run the measurements in the README")
    p.add_argument("--quick", action="store_true")
    p.add_argument("--processes", type=int, default=4)
    p.add_argument("-o", "--out", default="results")
    p.set_defaults(fn=cmd_benchmark)

    p = sub.add_parser("example", help="write an example scenario")
    p.add_argument("-o", "--out", default="scenario.json")
    p.set_defaults(fn=cmd_example)

    args = ap.parse_args(argv)
    code: int = args.fn(args)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
