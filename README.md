# Lab Robot Scheduler

[![ci](https://github.com/hruthik29/LabRobotScheduler/actions/workflows/ci.yml/badge.svg)](https://github.com/hruthik29/LabRobotScheduler/actions/workflows/ci.yml)

Plans, checks and replans the work of robot arms in a cell therapy lab, with OR-Tools CP-SAT.

Two robot arms carry bags of living cells between a thaw station, a liquid handler, a centrifuge,
a cell counter, an incubator and a fill station. Some steps must start within minutes of the one
before, or the cells suffer. This turns a process and a layout into a model a solver can read,
plans it three ways, checks every plan with a separate validator, and replans when an arm or an
instrument breaks down or steps run late.

**[Break something in the live demo](https://hruthik29.github.io/LabRobotScheduler/)**

![A plan for six batches on two arms, with one batch per colour](docs/screenshot.png)

## At a glance

| | |
|---|---|
| **Problem** | Two arms share instruments, and cells must move between steps inside strict timing windows |
| **Approach** | A constraint programming model in OR-Tools CP-SAT, a validator written separately from it, and replanning from where the run is |
| **Built with** | Python and OR-Tools |
| **Tested on** | 40 made-up runs of 4 to 12 batches, 96 breakdowns, 80 runs where steps run late, and 3,000 plans broken on purpose |

## Results

All from `labsched benchmark`; every run's numbers are in [`results/`](results/). Two arms, the
layout and process in [`scenarios.py`](src/labsched/scenarios.py), and a mix of CAR-T runs and a
simpler expansion process.

### Planning

40 runs: 4 to 12 batches, arriving together or every 20 minutes, one process or both. CP-SAT gets
30 seconds and 4 workers per run and starts from the greedy plan. Average finish time:

| Batches | One at a time | Greedy | CP-SAT | CP-SAT sooner by | Proven best | Gap to lower bound |
|---|---|---|---|---|---|---|
| 4 | 6:43 | 2:32 | 2:31 | 0.9% | 8 of 8 | 0% |
| 6 | 10:04 | 3:18 | 3:06 | 5.7% | 6 of 8 | 1.3% |
| 8 | 13:25 | 4:03 | 3:41 | 9.0% | 4 of 8 | 4.9% |
| 10 | 16:46 | 5:07 | 4:18 | 14.1% | 4 of 8 | 6.8% |
| 12 | 20:07 | 5:32 | 4:49 | 12.1% | 4 of 8 | 6.3% |

All 120 plans passed the validator. The greedy dispatcher is close on small runs; CP-SAT pulls
ahead as runs fill up and the order matters more.

### Breakdowns

An arm or instrument goes down for 20 minutes, a quarter or halfway through each 8-batch run: 96
breakdowns.

| | Push the old plan later | Replan |
|---|---|---|
| Timing windows broken | 373 | **176** |
| Minutes over timing windows | 5,800 | **3,215** |
| Runs that jammed | 0 | 0 |
| Any other rule broken | 0 | 0 |

Replanning was less late in 83 runs, the same in 12 and later in 1. In that one, the pushed-later
run let an arm wait holding a batch, which the planning model only allows for a move already under
way. Replans finished 8.8 minutes sooner on average, took 0.3 seconds at the median (the longest
hit the 20-second limit), and were proven best in 92 of 96. The second pass that stays close to the
old plan cut moves that changed arm or order from 1,982 to 1,079, with the same lateness and finish
time.

![The incubator breaks at 1:00. Pushed later, 9 timing windows break; replanned, 5](docs/breakdown.png)

### Steps that run late

Each 8-batch run carried out 10 times with noisy durations: moves vary by about 10%, fixed steps by
5%, and 3% of them take 1.3 to 2 times as long. That makes 80 runs, each done four ways:

| | Windows broken | Runs with a broken window | Minutes over |
|---|---|---|---|
| Tight plan, followed | 103 | 40 | 206 |
| Tight plan, replanned | 96 | 42 | 198 |
| Plan with 2 minutes of slack, followed | 48 | 26 | 121 |
| **Plan with slack, replanned with slack** | **15** | **12** | **34** |

Replanning a tight plan barely helps: each new plan puts batches right at their limits again, and
the next small delay breaks one. Slack alone breaks half as many windows. Together they cut minutes
over by 83%. The slack was free here: the plans that keep it finish no later than the tight ones. It
replans about 4 times a run, within 3 seconds each.

### Is the validator right?

3,000 plans were broken on purpose: a step moved or stretched, a move given to an arm that cannot
reach, two batches put into one slot, a batch started before it arrives. The validator and a
second check, which fixes every value in the CP-SAT model and asks if it is feasible, agreed on all
3,000. 2,929 broke at least one rule, across eight kinds of rule.

## Use it

```sh
uv tool install git+https://github.com/hruthik29/LabRobotScheduler
labsched example -o lab.json
labsched plan lab.json -o plan.json
```

```
6 batches, 90 actions, 33 timing windows
cpsat: finishes at 2:33:10 (optimal; no plan can finish before 2:33:10), solved in 6.8 s
check: every rule kept
```

Break the centrifuge 40 minutes in:

```sh
labsched replan lab.json plan.json --broken centrifuge --at 0:40 --lasts 20
```

```
centrifuge down from 0:40:00 for 20 min; 27 actions already done
push later:   finishes 2:57:25, 5 timing windows broken (57 min over)
replan:       finishes 2:54:35, 2 timing windows broken (19 min over), 22 moves reordered
check: every rule kept except 2 timing window(s):
  window    B04: thaw to wash took 14 min 59 s, over the 10 min limit by 299 s
  window    B05: thaw to wash took 24 min 45 s, over the 10 min limit by 885 s
```

Check a plan, plan with two minutes of slack, or try another solver:

```sh
labsched check lab.json plan.json
labsched plan lab.json --margin 120
labsched plan lab.json --solver greedy
```

A scenario is JSON: where the arms and instruments are and how far each arm reaches, the steps of
each process with their length in minutes (or a range, like `[60, 90]` for incubation) and how
soon each must start after the one before, and the batches with their arrival times.
`labsched example` writes one to start from.

## How it works

1. **The model.** Each batch's process becomes a chain of actions: steps at instruments, and moves
   between them. A move can go to any arm that reaches both ends, and takes two handling times
   plus the travel from the arm's base. Where no arm reaches both ends, the batch goes through the
   hand-off shelf. A batch takes up room in an instrument from the moment it is put in until it
   is picked up, so a batch waiting for an arm still blocks the next one.
2. **Three solvers.** One at a time; a greedy dispatcher that starts whatever is ready, most
   urgent batch first, with a cap on batches in progress (it tries several caps and keeps the
   best plan that keeps every rule); and CP-SAT. In CP-SAT every action is an interval; each move
   has an optional interval per arm that could do it, and exactly one is chosen. Each arm's
   intervals may not overlap, instruments hold only their capacity, and at an instrument both arms
   reach only one gripper may be inside at a time. Timing windows are soft, so a plan always
   exists.
3. **The objective.** Least late first: each broken window costs 10 minutes plus the time it runs
   over. Counting breaks alone let the solver ruin one batch by an hour to save four others a few
   seconds each. Then the earliest finish. With `--margin`, time cut into the last two minutes of
   a window costs too, ahead of the finish time.
4. **The validator.** It checks a plan against every rule: order, arrival times, reach, step
   lengths, timing windows, one move at a time per arm, room in each instrument, one gripper at a
   time at shared instruments, downtime, and that nothing which already happened was changed. It
   uses none of the solver's code, and is tested against a second check built on CP-SAT.
5. **Replanning.** When something breaks, what has happened stays fixed. What is under way
   finishes, except a step inside the instrument that broke, which runs again after the repair.
   CP-SAT plans the rest, starting from the old plan pushed later. A second pass keeps that result
   and moves as little as it can from the old plan, so the people watching see a plan they
   recognise. When steps run late, it replans whenever one ends more than a minute after the plan
   said, and an arm already carrying a batch may hold it until there is room.
6. **Following a plan.** A discrete-event simulator carries plans out, with real durations when
   steps run late. Arms keep the plan's order: on each arm, and at each instrument that can fill
   up, both when moves start and when batches are put down. Without that, a late arm can fill the
   instrument another arm is heading for, and the two wait for each other for ever. This is also
   how the old plan is pushed later after a breakdown.

## Limits

- **A made-up lab.** The steps and times are shaped like a CAR-T process, not taken from one, and
  the layout is invented.
- **Where an arm waits between moves is not tracked.** Each move includes the trip from the arm's
  base, a fixed allowance in place of the real path.
- **Collisions are by instrument.** Two grippers may not be at the same instrument at once, but
  arms passing each other in mid-air are not modelled.
- **Not on real robots.** Timing noise is simulated: lognormal, with occasional steps that take
  up to twice as long.
- **The two-minute margin was the first value tried**, not tuned.
- CP-SAT runs several workers in parallel, so its plans and times vary a little between runs.

## Where things are

| Path | What it does |
|---|---|
| [`src/labsched/model.py`](src/labsched/model.py) | Scenarios, routing and the compiled planning model |
| [`src/labsched/cpsat.py`](src/labsched/cpsat.py) | The CP-SAT model, steady replanning and the second check |
| [`src/labsched/dispatch.py`](src/labsched/dispatch.py) | The event simulator, the greedy and one-at-a-time solvers, and following a plan |
| [`src/labsched/validate.py`](src/labsched/validate.py) | The validator |
| [`src/labsched/replan.py`](src/labsched/replan.py) | Breakdowns, timing noise and replanning |
| [`src/labsched/bench.py`](src/labsched/bench.py) | The measurements above |
| [`results/`](results/) | Every run's numbers |
| [`site/`](site/) | The browser demo, built by `python -m labsched.site` |

## Development

```sh
uv sync
uv run ruff check . && uv run mypy && uv run pytest
uv run labsched benchmark            # about an hour on 4 cores; --quick takes 2 minutes
```
