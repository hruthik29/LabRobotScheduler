"""A made-up but realistic robot cell and two cell therapy processes, and a scenario generator.

The cell has two arms. Arm A serves the thaw station and the liquid handler, arm B the incubator
and the fill station. Both can reach the centrifuge, the cell counter and a hand-off shelf, so
those are where they can collide, and a batch going from the liquid handler to the incubator has
to be handed over on the shelf.

The steps and times are shaped like the first day of an autologous CAR-T run and a simpler
expansion process. They are not any company's real process.
"""

from __future__ import annotations

import random
from typing import Any

LAYOUT: dict[str, Any] = {
    "speed": 0.25,
    "handling": 10,
    "arms": [
        {"name": "A", "x": 0.0, "y": 0.0, "reach": 1.0},
        {"name": "B", "x": 1.6, "y": 0.0, "reach": 1.0},
    ],
    "instruments": [
        {"name": "store", "x": -0.9, "y": 0.0, "capacity": 12, "kind": "storage"},
        {"name": "thaw", "x": -0.55, "y": 0.65, "capacity": 1},
        {"name": "liquid_handler", "x": -0.55, "y": -0.65, "capacity": 1},
        {"name": "centrifuge", "x": 0.8, "y": 0.55, "capacity": 2},
        {"name": "counter", "x": 0.8, "y": -0.55, "capacity": 1},
        {"name": "shelf", "x": 0.8, "y": 0.0, "capacity": 2, "kind": "handoff"},
        {"name": "incubator", "x": 2.4, "y": 0.5, "capacity": 4},
        {"name": "fill", "x": 2.4, "y": -0.5, "capacity": 1},
        {"name": "out", "x": 2.5, "y": 0.0, "capacity": 12, "kind": "storage"},
    ],
}

# minutes; "within" = must start this many minutes after the previous step ends
PROCESSES: dict[str, list[dict[str, Any]]] = {
    "car-t": [
        {"step": "thaw", "at": "thaw", "minutes": 8},
        {"step": "wash", "at": "centrifuge", "minutes": 10, "within": 10},
        {"step": "count", "at": "counter", "minutes": 3, "within": 15},
        {"step": "seed", "at": "liquid_handler", "minutes": 12, "within": 15},
        {"step": "incubate", "at": "incubator", "minutes": [60, 90], "within": 10},
        {"step": "sample", "at": "counter", "minutes": 3, "within": 20},
        {"step": "fill", "at": "fill", "minutes": 6, "within": 30},
    ],
    "expansion": [
        {"step": "thaw", "at": "thaw", "minutes": 8},
        {"step": "seed", "at": "liquid_handler", "minutes": 8, "within": 10},
        {"step": "incubate", "at": "incubator", "minutes": [45, 60], "within": 10},
        {"step": "wash", "at": "centrifuge", "minutes": 10, "within": 10},
        {"step": "count", "at": "counter", "minutes": 3, "within": 15},
        {"step": "fill", "at": "fill", "minutes": 6, "within": 20},
    ],
}


def scenario(batches: int, *, mixed: bool, stagger: float, seed: int) -> dict[str, Any]:
    """`batches` bags arriving `stagger` minutes apart (with some jitter), all CAR-T or a mix."""
    rng = random.Random(seed)
    kinds = ["car-t"] * batches
    if mixed:
        kinds = ["car-t", "expansion"] * batches
        kinds = kinds[:batches]
        rng.shuffle(kinds)
    rows = []
    for i, kind in enumerate(kinds):
        jitter = rng.uniform(-0.25, 0.25) * stagger if stagger and i else 0.0
        rows.append(
            {"name": f"B{i + 1:02d}", "process": kind, "release": round(i * stagger + jitter, 1)}
        )
    return {"layout": LAYOUT, "processes": PROCESSES, "batches": rows}


def suite() -> list[tuple[str, dict[str, Any]]]:
    """The 40 scenarios the benchmark plans: 4 to 12 batches, one process or two, arriving
    together or every 20 minutes, two random seeds each."""
    out = []
    for n in (4, 6, 8, 10, 12):
        for mixed in (False, True):
            for stagger in (0.0, 20.0):
                for seed in (1, 2):
                    kind = "mix" if mixed else "cart"
                    when = "stag" if stagger else "once"
                    name = f"n{n:02d}-{kind}-{when}-s{seed}"
                    out.append((name, scenario(n, mixed=mixed, stagger=stagger, seed=seed)))
    return out
