"""Handoff criterion for 运动地垫底纹分级."""


RULE = {"metric": 'holdout_mean_distance', "operator": '<=', "threshold": 0.52,
        "success_action": 'release_texture_grade_guide', "fallback_action": 'repeat_mixed_texture_coupons'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
