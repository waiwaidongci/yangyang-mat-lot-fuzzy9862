"""Sample observations for the documented workflow."""
import numpy as np


def observation(i, rng):
    standards = ((0.39, 0.21, 0.36, 73.0), (0.67, 0.46, 0.87, 84.0), (0.95, 0.67, 1.39, 90.0))
    group = int(rng.integers(3))
    pattern = np.array(standards[group])
    if i % 27 in (4, 5):
        pattern = (pattern + np.array(standards[(group + 1) % 3])) / 2
    dry, wet, relief, recovery = pattern + rng.normal(0, [0.034, 0.031, 0.047, 1.4])
    return {"dry_grip": dry, "wet_grip": wet, "relief_mm": relief, "recovery_pct": recovery}


def sample_rows():
    rng = np.random.default_rng(765)
    rows = []
    for i in range(180):
        fields = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value for key, value in fields.items()}
        rows.append({"id": f"mat-lot-fu-{i + 1:03d}", **values})
    return rows
