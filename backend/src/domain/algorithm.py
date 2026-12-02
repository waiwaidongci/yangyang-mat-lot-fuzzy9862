"""Grade mat textures using fuzzy memberships and out-of-fit validation."""
import numpy as np
from scipy.spatial.distance import cdist
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

from src.domain.numeric import matrix, number


CHANNELS = ("dry_grip", "wet_grip", "relief_mm", "recovery_pct")
GRADES = 3


def distances_and_memberships(points, centers, exponent):
    distances = cdist(points, centers, metric="sqeuclidean")
    # Flooring the distance avoids division by zero for samples at a center.
    closeness = np.maximum(distances, 1e-14) ** (-1 / (exponent - 1))
    return distances, closeness / closeness.sum(axis=1, keepdims=True)


def fit(points, exponent):
    if len(np.unique(points, axis=0)) < GRADES:
        raise ValueError("Fuzzy grading requires at least three distinct reference coupons.")
    centers = KMeans(n_clusters=GRADES, n_init=5, random_state=31).fit(points).cluster_centers_
    for iteration in range(1, 151):
        _, memberships = distances_and_memberships(points, centers, exponent)
        weights = memberships ** exponent
        updated = weights.T @ points / weights.sum(axis=0)[:, None]
        if np.max(np.abs(updated - centers)) < 1e-6:
            return updated[np.argsort(updated[:, 0])], iteration
        centers = updated
    raise ValueError("Fuzzy texture grades did not stabilize. Inspect reference coverage.")


def evaluate(rows, params):
    measures = matrix(rows, CHANNELS)
    order = sorted(range(len(rows)), key=lambda i: rows[i]["id"])
    holdout, training = order[::5], [i for position, i in enumerate(order) if position % 5]
    scaler = StandardScaler().fit(measures[training])
    normalized = scaler.transform(measures)
    centers, iterations = fit(normalized[training], params.fuzziness)
    distances, memberships = distances_and_memberships(normalized, centers, params.fuzziness)
    ranked = np.argsort(-memberships, axis=1)
    best_distance = np.sqrt(distances.min(axis=1))
    ambiguity_at = 0.76
    reference_at = 1.6 * np.quantile(best_distance[training], 0.95)
    raw_centers = scaler.inverse_transform(centers)
    return {
        "metrics": {
            "holdout_mean_distance": number(best_distance[holdout].mean()),
            "holdout_ambiguous_share": number(np.mean(memberships[holdout].max(axis=1) < ambiguity_at)),
            "eval_rows": len(holdout),
        },
        "diagnostics": {
            "grades": [dict(zip(CHANNELS, map(number, center))) for center in raw_centers],
            "fuzziness": params.fuzziness,
            "iterations": iterations,
            "membership_floor": ambiguity_at,
            "reference_distance_limit": number(reference_at),
            "reference_rows": len(training),
        },
        "records": [
            {"id": row["id"], "texture_grade": int(first + 1), "alternate_grade": int(second + 1),
             "grade_membership": number(membership[first]), "alternate_membership": number(membership[second]),
             "reference_distance": number(distance),
             "review": bool(membership[first] < ambiguity_at or distance > reference_at)}
            for row, (first, second, *_), membership, distance in zip(rows, ranked, memberships, best_distance)
        ],
    }
