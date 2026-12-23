"""KST business calendar and aggregate-only dashboard series."""
import json
import os
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
CALENDAR = json.loads(Path(__file__).with_name("kr_holidays.json").read_text(encoding="utf-8"))


def business_days(today):
    extra = {date.fromisoformat(s.strip()) for s in os.getenv("QA_COMPANY_HOLIDAYS", "").split(",") if s.strip()}
    days = []
    while len(days) < 5:
        holidays = CALENDAR.get(str(today.year))
        if holidays is None:
            return []
        if today.weekday() < 5 and today not in extra and today.isoformat()[5:] not in holidays:
            days.append(today.isoformat())
        today -= timedelta(days=1)
    return days[::-1]


def collect(rows, path, identity, observed_at):
    """Retain observation intervals only in the existing private source cache."""
    if rows.skipped:
        return rows
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    previous = {}
    if isinstance(cache, dict) and cache.get("identity") == identity and cache.get("status") == "ok":
        previous = {r["id"]: r for r in cache.get("data") or []}
    unique = {}
    for row in rows:
        key = row["id"]
        if not key or not row["createdDate"]:
            raise ValueError("missing defect ID or creation date")
        if key in unique:
            if unique[key] != row:
                raise ValueError("conflicting defect ID")
            continue
        unique[key] = row
    for key, row in unique.items():
        old = previous.get(key)
        if old:
            changes = old.get("_changes", [])
            if old["status"] != row["status"]:
                changes.append([cache.get("attemptedAt") or cache["syncedAt"], observed_at, old["status"], row["status"]])
            if changes:
                row["_changes"] = changes[-64:]
    return list(unique.values())


def closure_counts(rows):
    # Legacy caches can contain edit-time fallbacks. Require explicit provenance.
    if not rows or any(not r.get("hasClosureField") or
                       r.get("hasMissingClosure", True) for r in rows):
        return None
    return Counter(r["closedDate"] for r in rows if r["closedDate"])


# Only the five-day overview uses the current status and last edit date.
TREND_CLOSED_STATUSES = {
    "qa검증-회귀(qaverification)", "qa검증-회귀", "완료(done)", "done",
}


def trend_closed_by_edit(rows):
    counts = Counter()
    for row in rows:
        status = "".join(row["status"].casefold().split())
        if status not in TREND_CLOSED_STATUSES:
            continue
        try:
            edited = datetime.fromisoformat(row["lastEditedAt"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, ValueError):
            return None
        if edited.tzinfo is None:
            return None
        counts[edited.astimezone(KST).date().isoformat()] += 1
    return counts


def verified_boundaries(path, identity):
    """Optional authoritative KST end-of-day export, never polling observations."""
    if not path.exists() or not identity:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("identity") != identity:
        return {}
    result = {}
    for day, counts in data["days"].items():
        if date.fromisoformat(day).isoformat() != day or set(counts) != {"한패스", "GoHanpass"}:
            raise ValueError("invalid end-of-day snapshot")
        if any(type(value) is not int or value < 0 for value in counts.values()):
            raise ValueError("invalid unresolved count")
        for domain, count in dict(counts, ALL=sum(counts.values())).items():
            result.setdefault(domain, {})[day] = count
    return result


def aggregate(rows, synced_at, boundaries=None):
    """Optional verified open counts keyed by ISO day (prior EOD or current cutoff)."""
    today = datetime.fromisoformat(synced_at).astimezone(KST).date()
    days = business_days(today)
    if not days:
        return {"error": "공휴일 달력 범위 초과"}
    boundaries = boundaries or {}
    created = Counter(r["createdDate"] for r in rows)
    critical = Counter(r["createdDate"] for r in rows if r["severity"] == "Critical")
    closed = trend_closed_by_edit(rows)
    before = (date.fromisoformat(days[0]) - timedelta(days=1)).isoformat()
    start, end = boundaries.get(before), boundaries.get(days[-1])
    series = [dict(date=d, new=created[d], critical=critical[d],
                   closed=closed[d] if closed is not None else None,
                   unresolved=boundaries.get(d)) for d in days]
    total = sum(created[d] for d in days)
    return dict(days=series, new=total, critical=sum(critical[d] for d in days),
                closed=sum(closed[d] for d in days) if closed is not None else None,
                delta=end-start if None not in (start, end) else None,
                average=total/5, syncedAt=synced_at)
