"""Read-only program and residential comparisons for the on-screen preview."""
from __future__ import annotations

from collections import defaultdict


def _program_rows(goals):
    totals = defaultdict(lambda: [0, 0])
    for row in goals:
        target = row["period_target"]
        if row["as_needed"] or not target or target < 0:
            continue
        bucket = totals[row["program"]]
        bucket[0] += int(row["cumulative"] >= target)
        bucket[1] += 1
    return [
        {"name": name, "met": met, "total": total, "percent": round(100 * met / total, 1)}
        for name, (met, total) in totals.items()
    ]


def chart_data(db, user, selection, goals):
    """Use the official No Duplicado scope independently at each selected site."""
    from app.api.routes.reports import _calculate_no_duplicado_metric

    sites = []
    with db.no_autoflush:
        for site in selection["sites"]:
            metric = _calculate_no_duplicado_metric(
                db=db, current_user=user, proposal_id=selection["selected_proposal_ids"],
                month=None, year=None, employee_id=-site.residential_id, period_type="custom",
                start_date=selection["start"], end_date=selection["end"],
            )
            sites.append({"name": site.name, "unique": metric["total_all"]})
    return {"programs": _program_rows(goals), "sites": sites}
