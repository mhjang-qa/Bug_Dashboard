#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
from contextlib import contextmanager
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from types import SimpleNamespace

import defect_trend
import qa_dashboard
import notion_api
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
OUT_FILE = "defect_dashboard_embed.html"
NOTION_VERSION = "2022-06-28"
DEFAULT_DEFECT_DB_ID = "21473fbd1951800d8321fc2e34c2548e"
REPORT_SOURCE_STATUS: dict[str, Any] = {}
REPORT_DB_IDS = {
    "한패스": "36073fbd19518054b59ae4de5c74baeb",
    "GoHanpass": "36073fbd19518003b5caebbdb84839fb",
}
DEFAULT_REPO_URL = "https://github.com/mhjang-qa/Bug_Dashboard.git"
DEFAULT_BRANCH = "main"

FIELD_MAP: dict[str, list[str]] = {
    "title": ["결함 제목", "결함 요약", "제목", "Name", "Title", "Summary", "Bug"],
    "status": ["상태", "Status", "처리상태"],
    "severity": ["심각도", "Severity", "등급"],
    "defect_type": ["결함 유형", "유형", "Type", "Category", "분류"],
    "priority": ["우선순위", "Priority"],
    "assignee": ["담당자", "Assignee", "Owner", "작업자"],
    "version": ["목표버전", "버전", "Version", "앱버전", "App Version", "Web Version"],
    "os": ["OS", "플랫폼", "Platform", "환경", "디바이스"],
    "created_at": ["등록일", "생성 일시", "Created", "Date", "작성일", "created_time"],
    "fixed_at": ["수정완료일", "수정 완료일", "Fixed Date", "Resolved Date"],
    "closed_at": ["종료일", "완료일", "Closed Date", "Done Date"],
    "id": ["ID", "결함 ID", "Bug ID"],
}

FUNNEL_STAGES = ["등록", "검토", "배정", "진행중", "수정완료", "QA확인", "종료"]
OVERVIEW_FUNNEL_STAGES = ("등록", "진행중", "QA확인", "종료")
SEVERITY_ORDER = ["Blocker", "Critical", "Major", "Minor", "Trivial", "미지정"]
PRIORITY_ORDER = ["P0", "P1", "P2", "P3", "High", "Medium", "Low", "미지정"]
OS_ORDER = ["AOS", "iOS", "Web", "공통", "미지정"]
GO_HANPASS_KEYWORDS = ("go hanpass", "gohanpass", "go.hanpass", "[g.h]", "g.h", "방한홈", "고한패스")


class StepError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[defect-dashboard] {message}", flush=True)


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_env() -> None:
    for path in (ROOT_DIR / ".env", SCRIPT_DIR / ".env", ROOT_DIR / "notion_hit" / ".env"):
        load_env_file(path)


def env_first(names: list[str], default: str = "") -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return default


def database_id() -> str:
    return env_first(
        [
            "NOTION_DEFECT_DB_ID",
            "DEFECT_NOTION_DB_ID",
            "NOTION_QA_DEFECT_DB_ID",
            "NOTION_DATABASE_ID",
        ],
        DEFAULT_DEFECT_DB_ID,
    )


def notion_request(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return notion_api.request(path, payload)


def defect_source_id() -> str:
    # Verified QA_ISSUES source; never select an arbitrary source from a multi-source DB.
    default = "21473fbd-1951-808b-ad5d-000b0217526f" if database_id().replace('-', '') == DEFAULT_DEFECT_DB_ID else ""
    return os.getenv("NOTION_DEFECT_DATA_SOURCE_ID", default)


def fetch_database_pages(db_id: str, label: str) -> list[dict[str, Any]]:
    explicit = defect_source_id() if db_id == database_id() else ""
    return notion_api.query(SimpleNamespace(**globals()), db_id, label, explicit)


def database_schema(db_id: str):
    sid = notion_api.source_id(SimpleNamespace(**globals()), db_id)
    return notion_request('/data_sources/' + sid)


def fetch_pages() -> list[dict[str, Any]]:
    return fetch_database_pages(database_id(), "defect")


def plain_text(prop: dict[str, Any] | None) -> str:
    if not isinstance(prop, dict) or not prop:
        return ""
    prop_type = prop.get("type")
    value = prop.get(prop_type) if prop_type else None
    if prop_type in {"title", "rich_text", "multi_select", "people"}:
        value = [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []
    elif prop_type in {"select", "status", "unique_id", "date", "formula", "rollup"}:
        value = value if isinstance(value, dict) else {}
    if prop_type in ("title", "rich_text"):
        return "".join(part.get("plain_text", "") for part in value or [])
    if prop_type in ("select", "status"):
        return (value or {}).get("name", "")
    if prop_type == "multi_select":
        return ", ".join(item.get("name", "") for item in value or [] if item.get("name"))
    if prop_type == "people":
        names = [item.get("name") or item.get("person", {}).get("email") for item in value or []]
        return ", ".join(name for name in names if name)
    if prop_type == "unique_id":
        prefix = value.get("prefix") or ""
        number = value.get("number")
        return f"{prefix}-{number}" if prefix and number is not None else str(number or "")
    if prop_type in ("created_time", "last_edited_time"):
        return value or ""
    if prop_type == "date":
        return (value or {}).get("start", "")
    if prop_type == "number":
        return "" if value is None else str(value)
    if prop_type == "formula":
        formula_type = (value or {}).get("type")
        formula_value = (value or {}).get(formula_type)
        if formula_type == "date":
            return (formula_value or {}).get("start", "")
        if formula_value is None:
            return ""
        return str(formula_value)
    if prop_type == "rollup":
        rollup = value or {}
        if rollup.get("type") == "array":
            return ", ".join(plain_text(item) for item in rollup.get("array", []) if plain_text(item))
        return str(rollup.get(rollup.get("type"), "") or "")
    if prop_type == "url":
        return value or ""
    return ""


def first_value(properties: dict[str, Any], key: str) -> str:
    for name in FIELD_MAP[key]:
        if name == "created_time":
            continue
        if name in properties:
            value = plain_text(properties.get(name))
            if value:
                return value
    # title 필드는 Notion DB마다 이름이 다를 수 있으므로,
    # type == "title"인 프로퍼티를 자동 탐색하여 fallback
    if key == "title":
        for prop in properties.values():
            if isinstance(prop, dict) and prop.get("type") == "title":
                value = plain_text(prop)
                if value:
                    return value
    return ""


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=KST)
        return parsed.astimezone(KST)
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=KST)
        except ValueError:
            return None


def date_key(value: str | None) -> str:
    parsed = parse_dt(value)
    return parsed.date().isoformat() if parsed else ""


def normalize_status(status: str) -> str:
    text = (status or "").strip()
    compact = re.sub(r"\s+", "", text).lower()
    if any(token in compact for token in ["qa확인", "qa검증", "qaverification", "회귀"]):
        return "QA확인"
    if any(token in compact for token in ["수정완료", "resolved", "fixed", "dev배포", "배포-완료"]):
        return "수정완료"
    if any(token in compact for token in ["종료", "완료", "done", "closed", "결함아님", "notanissue"]):
        return "종료"
    if any(token in compact for token in ["진행", "inprogress", "working"]):
        return "진행중"
    if any(token in compact for token in ["배정", "assigned"]):
        return "배정"
    if any(token in compact for token in ["검토", "review", "triage"]):
        return "검토"
    if any(token in compact for token in ["등록", "registered", "new", "open", "reopen"]):
        return "등록"
    return text or "미지정"


def normalize_severity(severity: str) -> str:
    text = (severity or "").strip()
    lowered = text.lower()
    if "blocker" in lowered:
        return "Blocker"
    if "critical" in lowered or "치명" in text:
        return "Critical"
    if "major" in lowered or "주요" in text:
        return "Major"
    if "minor" in lowered or "경미" in text:
        return "Minor"
    if "trivial" in lowered:
        return "Trivial"
    return text or "미지정"


def normalize_os(value: str) -> str:
    text = (value or "").strip()
    upper = text.upper()
    if "AOS" in upper or "ANDROID" in upper:
        return "AOS"
    if "IOS" in upper or "IPHONE" in upper:
        return "iOS"
    if "WEB" in upper or "웹" in text:
        return "Web"
    if "공통" in text or "COMMON" in upper:
        return "공통"
    return text or "미지정"


def normalize_priority(value: str) -> str:
    text = (value or "").strip()
    upper = text.upper()
    for priority in ("P0", "P1", "P2", "P3"):
        if priority in upper:
            return priority
    if "HIGH" in upper or "높" in text:
        return "High"
    if "MEDIUM" in upper or "보통" in text:
        return "Medium"
    if "LOW" in upper or "낮" in text:
        return "Low"
    return text or "미지정"


def has_go_hanpass_keyword(value: str) -> bool:
    text = (value or "").strip().lower()
    return any(keyword in text for keyword in GO_HANPASS_KEYWORDS)


def is_hanpass_feature_label(value: str) -> bool:
    text = (value or "").strip()
    if not text or text == "미지정":
        return False
    if has_go_hanpass_keyword(text) or extract_semver(text):
        return False
    return bool(re.match(r"^\[[^\]]+\]\s*\S+", text))


def extract_semver(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?(?!\d)", value or "")
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def extract_year_month_suffix(value: str) -> tuple[int, int] | None:
    match = re.search(r"(?<!\d)(\d{2})\.(\d{2})(?!\d)", value or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


COMPLETED_VERSION_PATTERN = re.compile(r"(?:\s*[-–—]\s*)?\(?완료\)?\s*$")


def has_completed_version_marker(value: str) -> bool:
    return bool(COMPLETED_VERSION_PATTERN.search((value or "").strip()))


def strip_completed_version_marker(value: str) -> str:
    return COMPLETED_VERSION_PATTERN.sub("", (value or "").strip()).strip()


def completed_version_label(label: str, completed: bool) -> str:
    text = (label or "").strip()
    if completed and text and not has_completed_version_marker(text):
        return f"{text} (완료)"
    return text


def normalize_version_label(value: str, domain: str = "") -> str:
    raw_text = (value or "").strip()
    completed = has_completed_version_marker(raw_text)
    text = strip_completed_version_marker(raw_text) if completed else raw_text
    if not text:
        return completed_version_label("미지정", completed)
    if domain == "GoHanpass" or has_go_hanpass_keyword(text):
        version = extract_semver(text)
        suffix = extract_year_month_suffix(text)
        if version:
            label = f"[G.H]v{version[0]}.{version[1]}.{version[2]}"
            if suffix:
                label += f"-{suffix[0]:02d}.{suffix[1]:02d}"
            return completed_version_label(label, completed)
        body = re.sub(
            r"^(?:\[?\s*g\.?\s*h\.?\s*\]?|go\.?\s*hanpass|gohanpass|방한홈|고한패스)\s*",
            "",
            text,
            flags=re.I,
        ).strip()
        body = body.lstrip(" :-_")
        return completed_version_label(f"[G.H]{body}" if body else "[G.H]", completed)
    version = extract_semver(text)
    if version:
        return completed_version_label(f"{version[0]}.{version[1]}.{version[2]}", completed)
    return completed_version_label(text, completed)


def version_sort_key(version: str) -> tuple[Any, ...]:
    text = (version or "").strip()
    if not text or text == "미지정":
        return (3, 0, 0, 0, 0, 0, text)
    if text.startswith("[G.H]") or has_go_hanpass_keyword(text):
        version_key = extract_semver(text)
        if version_key:
            suffix = extract_year_month_suffix(text) or (0, 0)
            return (0, version_key[0], version_key[1], version_key[2], suffix[0], suffix[1], text)
        return (0, 0, 0, 0, 0, 0, text)
    version_key = extract_semver(text)
    if version_key:
        suffix = extract_year_month_suffix(text) or (0, 0)
        return (1, version_key[0], version_key[1], version_key[2], suffix[0], suffix[1], text)
    return (2, 0, 0, 0, 0, 0, text)


def version_sort_key_desc(version: str) -> tuple[Any, ...]:
    version_key = extract_semver(version or "")
    suffix = extract_year_month_suffix(version or "") or (0, 0)
    if version_key:
        return (0, -version_key[0], -version_key[1], -version_key[2], -suffix[0], -suffix[1], version)
    key = version_sort_key(version)
    return (1, key[0], key[6])


def is_backlog_version(version: str) -> bool:
    return "backlog" in (version or "").lower()


def classify_domain(version: str, title: str = "", url: str = "") -> str:
    version_text = (version or "").strip()
    if has_go_hanpass_keyword(version_text):
        return "GoHanpass"
    if is_hanpass_feature_label(version):
        return "한패스"
    if "hanpass" in version_text.lower():
        return "한패스"
    source = " ".join(part for part in [title, url] if part).lower()
    if has_go_hanpass_keyword(source):
        return "GoHanpass"
    if extract_semver(version or ""):
        return "한패스"
    return "한패스"


def normalize_page(page: dict[str, Any]) -> dict[str, Any]:
    properties = page.get("properties", {})
    created = first_value(properties, "created_at") or page.get("created_time", "")
    title = first_value(properties, "title") or "제목 없음"
    status_raw = first_value(properties, "status")
    version_raw = first_value(properties, "version") or "미지정"
    domain = classify_domain(version_raw, title, page.get("url", ""))
    status_stage = normalize_status(status_raw)
    fixed_at = first_value(properties, "fixed_at")
    close_fields = [properties[k] for k in FIELD_MAP["closed_at"]
                    if k in properties and properties[k].get("type") == "date"]
    closed_at = plain_text(close_fields[0]) if len(close_fields) == 1 else ""
    if not fixed_at and status_stage in {"수정완료", "QA확인", "종료"}:
        fixed_at = page.get("last_edited_time", "")

    return {
        "id": first_value(properties, "id") or page.get("id", ""),
        "title": title,
        "status": status_raw or "미지정",
        "stage": status_stage if status_stage in FUNNEL_STAGES else "등록",
        "severity": normalize_severity(first_value(properties, "severity")),
        "defectType": first_value(properties, "defect_type") or "미지정",
        "priority": normalize_priority(first_value(properties, "priority")),
        "assignee": first_value(properties, "assignee") or "미지정",
        "version": normalize_version_label(version_raw, domain),
        "versionRaw": version_raw,
        "domain": domain,
        "os": normalize_os(first_value(properties, "os")),
        "createdAt": created,
        "createdDate": date_key(created),
        "fixedAt": fixed_at,
        "fixedDate": date_key(fixed_at),
        "hasClosureField": len(close_fields) == 1,
        "hasMissingClosure": is_done_row({"status": status_raw}) and not date_key(closed_at),
        "closedAt": closed_at,
        "closedDate": date_key(closed_at),
        "url": page.get("url", ""),
        "lastEditedAt": page.get("last_edited_time", ""),
    }


def ordered_counts(counter: Counter[str], preferred: list[str] | None = None) -> list[dict[str, Any]]:
    items: list[tuple[str, int]] = []
    seen: set[str] = set()
    for key in preferred or []:
        if key in counter:
            items.append((key, counter[key]))
            seen.add(key)
    for key, count in counter.most_common():
        if key not in seen:
            items.append((key, count))
    return [{"label": key, "count": int(count)} for key, count in items]


def is_recent_date(value: str, days: int) -> bool:
    parsed = parse_dt(value)
    if not parsed:
        return False
    return (datetime.now(KST).date() - timedelta(days=days - 1)) <= parsed.date() <= datetime.now(KST).date()


class NormalizedRows(list):
    skipped = 0


def normalize_rows(pages, parser):
    rows = NormalizedRows()
    reasons = Counter()
    for page in pages:
        try:
            rows.append(parser(page))
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError) as exc:
            rows.skipped += 1
            reasons[type(exc).__name__] += 1
    log(f'normalization input={len(pages)} success={len(rows)} excluded={rows.skipped} reasons={dict(reasons)}')
    return rows


def normalize_report_page(page: dict[str, Any], domain: str) -> dict[str, Any]:
    properties = page.get("properties", {})
    created = plain_text(properties.get("생성 일시")) or page.get("created_time", "")
    relation_prop = properties.get("⚠️ QA_ISSUES", {})
    relations = relation_prop.get("relation", []) if relation_prop.get("type") == "relation" else []
    return {
        "domain": domain,
        "title": plain_text(properties.get("제목")) or "제목 없음",
        "status": plain_text(properties.get("상태")) or "미지정",
        "processingStatus": plain_text(properties.get("처리 상태")) or "미지정",
        "bugType": plain_text(properties.get("결함 여부")) or "미지정",
        "platform": plain_text(properties.get("발생 플랫폼")) or "미지정",
        "reporter": plain_text(properties.get("제보자")) or "미지정",
        "createdAt": created,
        "createdDate": date_key(created),
        "qaLinked": len(relations),
        "url": page.get("url", ""),
    }


def fetch_report_rows() -> dict[str, list[dict[str, Any]]]:
    rows_by_domain: dict[str, list[dict[str, Any]]] = {}
    for domain, db_id in REPORT_DB_IDS.items():
        result = qa_dashboard.sync_source(
            SCRIPT_DIR / "data" / f"reports-{domain}.json",
            lambda: normalize_rows(fetch_database_pages(db_id, f"report-{domain}"), lambda page: normalize_report_page(page, domain)),
            identity=db_id,
        )
        REPORT_SOURCE_STATUS[domain] = {k: v for k, v in result.items() if k != "data"}
        rows_by_domain[domain] = result.get("data") or []
    return rows_by_domain


def build_report_board(rows: list[dict[str, Any]], days: int = 30) -> dict[str, Any]:
    recent_rows = [row for row in rows if is_recent_date(row["createdAt"], days)]
    recent_rows.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
    total = len(recent_rows)
    pending = sum(1 for row in recent_rows if row["status"] not in {"완료"})
    completed = sum(1 for row in recent_rows if row["status"] == "완료")
    qa_registered = sum(1 for row in recent_rows if row["processingStatus"] == "결함 등록 완료" or row["qaLinked"] > 0)
    not_bug = sum(1 for row in recent_rows if row["processingStatus"] == "결함 아님")
    return {
        "summary": [
            {"label": "최근 30일 제보", "count": total},
            {"label": "미완료", "count": pending},
            {"label": "완료", "count": completed},
            {"label": "결함 등록 완료", "count": qa_registered},
            {"label": "결함 아님", "count": not_bug},
        ],
        "recent": recent_rows[:3],
    }


def daily_range(days: int) -> list[date]:
    today = datetime.now(KST).date()
    return [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]


def build_daily(rows: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
    created = Counter(row["createdDate"] for row in rows if row["createdDate"])
    fixed = Counter(row["fixedDate"] for row in rows if row["fixedDate"])
    closed = defect_trend.closure_counts(rows)
    result: list[dict[str, Any]] = []
    previous_new = 0
    for day in daily_range(days):
        key = day.isoformat()
        new_count = int(created[key])
        result.append(
            {
                "date": key,
                "new": new_count,
                "fixed": int(fixed[key]),
                "closed": closed[key] if closed is not None else None,
                "deltaNew": new_count - previous_new,
            }
        )
        previous_new = new_count
    return result


def build_versions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["version"]].append(row)
    versions: list[dict[str, Any]] = []
    for version, items in grouped.items():
        total = len(items)
        critical_major = sum(1 for item in items if item["severity"] in {"Blocker", "Critical", "Major"})
        done = sum(1 for item in items if item["stage"] in {"수정완료", "QA확인", "종료"})
        versions.append(
            {
                "version": version,
                "total": total,
                "criticalMajor": critical_major,
                "doneRate": round(done / total * 100, 1) if total else 0,
                "status": ordered_counts(Counter(item["stage"] for item in items), FUNNEL_STAGES),
                "severity": ordered_counts(Counter(item["severity"] for item in items), SEVERITY_ORDER),
                "priority": ordered_counts(Counter(item["priority"] for item in items), PRIORITY_ORDER),
            }
        )
    return sorted(
        versions,
        key=lambda item: (
            1 if is_backlog_version(item["version"]) else 0,
            version_sort_key_desc(item["version"]),
            -item["total"],
        ),
    )


DEV_OPEN_STAGES = {"등록", "배정", "진행중"}
DEV_DONE_STAGES = {"수정완료", "QA확인", "종료"}


def compact_status(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def is_backlog_transfer_row(row: dict[str, Any]) -> bool:
    return "추후수정백로그" in compact_status(row.get("status"))


def is_qa_regression_row(row: dict[str, Any]) -> bool:
    compact = compact_status(row.get("status"))
    return any(token in compact for token in ["qa검증", "qaverification", "회귀"])


def is_done_row(row: dict[str, Any]) -> bool:
    compact = compact_status(row.get("status"))
    if any(token in compact for token in ["개발완료", "수정완료", "resolved", "fixed", "devdone"]):
        return False
    done_tokens = ["완료(done)", "done", "closed", "종료", "결함아님", "notanissue"]
    return not is_qa_regression_row(row) and any(token in compact for token in done_tokens)


def is_dev_done_row(row: dict[str, Any]) -> bool:
    compact = compact_status(row.get("status"))
    done_tokens = [
        "개발완료",
        "수정완료",
        "resolved",
        "fixed",
        "devdone",
    ]
    return not is_qa_regression_row(row) and not is_done_row(row) and (
        any(token in compact for token in done_tokens) or row.get("stage") == "수정완료"
    )


def is_dev_open_row(row: dict[str, Any]) -> bool:
    compact = compact_status(row.get("status"))
    open_tokens = ["등록", "배정", "처리중", "진행중", "registered", "assigned", "inprogress"]
    return not is_dev_done_row(row) and (
        any(token in compact for token in open_tokens) or row.get("stage") in DEV_OPEN_STAGES
    )


def completion_date(row: dict[str, Any]) -> str:
    if not (is_dev_done_row(row) or is_qa_regression_row(row) or is_done_row(row) or is_backlog_transfer_row(row)):
        return ""
    return row.get("fixedDate") or row.get("closedDate") or date_key(row.get("lastEditedAt"))


def build_project_daily(rows: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
    created = Counter(row.get("createdDate") for row in rows if row.get("createdDate"))
    fixed = Counter(completion_date(row) for row in rows if completion_date(row))
    created_dates = [datetime.fromisoformat(row["createdDate"]).date() for row in rows if row.get("createdDate")]
    today = datetime.now(KST).date()
    if created_dates:
        date_range = [
            min(created_dates) + timedelta(days=offset)
            for offset in range((today - min(created_dates)).days + 1)
        ]
    else:
        date_range = daily_range(days)
    result: list[dict[str, Any]] = []
    registered_total = 0
    fixed_total = 0
    for day in date_range:
        key = day.isoformat()
        registered_total += int(created[key])
        fixed_total += int(fixed[key])
        result.append(
            {
                "date": key,
                "registered": registered_total,
                "fixed": fixed_total,
            }
        )
    return result


def project_status_counts(rows: list[dict[str, Any]], cutoff: str | None = None) -> dict[str, int | float]:
    scoped = [
        row
        for row in rows
        if not cutoff or not row.get("createdDate") or row.get("createdDate", "") <= cutoff
    ]
    dev_done = 0
    qa_regression = 0
    backlog_transfer = 0
    done = 0
    open_count = 0
    for row in scoped:
        done_date = completion_date(row)
        is_completed_by_cutoff = cutoff is None or not done_date or done_date <= cutoff
        if is_backlog_transfer_row(row) and is_completed_by_cutoff:
            backlog_transfer += 1
            continue
        if is_dev_done_row(row) and is_completed_by_cutoff:
            dev_done += 1
            continue
        if is_qa_regression_row(row) and is_completed_by_cutoff:
            qa_regression += 1
            continue
        if is_done_row(row) and is_completed_by_cutoff:
            done += 1
            continue
        if is_dev_open_row(row) or (
            cutoff is not None
            and (is_dev_done_row(row) or is_qa_regression_row(row) or is_done_row(row) or is_backlog_transfer_row(row))
            and done_date
            and done_date > cutoff
        ):
            open_count += 1
    completed = dev_done + qa_regression + backlog_transfer + done
    total = open_count + completed
    return {
        "open": open_count,
        "devDone": dev_done,
        "qaRegression": qa_regression,
        "backlogTransfer": backlog_transfer,
        "done": done,
        "total": total,
        "rate": round(completed / total * 100, 1) if total else 0,
    }


def build_project_severity_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    yesterday = (datetime.now(KST).date() - timedelta(days=1)).isoformat()
    result: list[dict[str, Any]] = []
    for severity in ["Critical", "Major", "Minor"]:
        items = [row for row in rows if row.get("severity") == severity]
        current = project_status_counts(items)
        previous = project_status_counts(items, yesterday)
        result.append(
            {
                "severity": severity,
                "open": current["open"],
                "devDone": current["devDone"],
                "qaRegression": current["qaRegression"],
                "backlogTransfer": current["backlogTransfer"],
                "done": current["done"],
                "total": current["total"],
                "rate": current["rate"],
                "previousRate": previous["rate"],
            }
        )
    current_total = project_status_counts(rows)
    previous_total = project_status_counts(rows, yesterday)
    result.append(
        {
            "severity": "합계",
            "open": current_total["open"],
            "devDone": current_total["devDone"],
            "qaRegression": current_total["qaRegression"],
            "backlogTransfer": current_total["backlogTransfer"],
            "done": current_total["done"],
            "total": current_total["total"],
            "rate": current_total["rate"],
            "previousRate": previous_total["rate"],
        }
    )
    return result


def build_project_type_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row.get("defectType") or "미지정"].append(row)

    type_rows: list[dict[str, Any]] = []
    for defect_type, items in grouped.items():
        severity_counts = Counter(item.get("severity") or "미지정" for item in items)
        type_rows.append(
            {
                "type": defect_type,
                "total": len(items),
                "severity": ordered_counts(severity_counts, SEVERITY_ORDER),
            }
        )
    return sorted(type_rows, key=lambda item: (-item["total"], item["type"]))


def build_project_progress(rows: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["version"]].append(row)
    progress: list[dict[str, Any]] = []
    for version, items in grouped.items():
        counts = project_status_counts(items)
        latest_snapshot = max(
            [
                value
                for item in items
                for value in [item.get("createdDate"), completion_date(item), date_key(item.get("lastEditedAt"))]
                if value
            ],
            default="",
        )
        progress.append(
            {
                "version": version,
                "total": len(items),
                "open": counts["open"],
                "devDone": counts["devDone"],
                "qaRegression": counts["qaRegression"],
                "backlogTransfer": counts["backlogTransfer"],
                "done": counts["done"],
                "scopeTotal": counts["total"],
                "doneRate": counts["rate"],
                "latestSnapshot": latest_snapshot,
                "severityRows": build_project_severity_rows(items),
                "typeRows": build_project_type_rows(items),
                "daily": build_project_daily(items, max(days, 30)),
            }
        )
    return sorted(
        progress,
        key=lambda item: (
            1 if is_backlog_version(item["version"]) else 0,
            version_sort_key_desc(item["version"]),
            -item["total"],
        ),
    )


def latest_registered_version(rows: list[dict[str, Any]]) -> str:
    latest = max(rows, key=lambda row: row.get("createdAt") or "", default=None)
    return latest.get("version", "") if latest else ""


def build_version_groups(versions: list[dict[str, Any]]) -> dict[str, list[str]]:
    recent = [
        item["version"]
        for item in versions
        if extract_semver(item["version"]) and not is_backlog_version(item["version"])
    ][:5]
    backlog = [item["version"] for item in versions if is_backlog_version(item["version"])]
    return {
        "ALL": [item["version"] for item in versions],
        "RECENT": recent,
        "BACKLOG": backlog,
    }


def build_scope_payload(rows: list[dict[str, Any]], days: int, report_board: dict[str, Any]) -> dict[str, Any]:
    today = datetime.now(KST).date().isoformat()
    yesterday = (datetime.now(KST).date() - timedelta(days=1)).isoformat()
    total = len(rows)
    stage_counts = Counter(row["stage"] for row in rows)
    max_stage_count = max(stage_counts[stage] for stage in OVERVIEW_FUNNEL_STAGES)
    today_new = sum(1 for row in rows if row["createdDate"] == today)
    yesterday_new = sum(1 for row in rows if row["createdDate"] == yesterday)
    funnel = []
    for stage in OVERVIEW_FUNNEL_STAGES:
        count = int(stage_counts[stage])
        width = max(6, round((count / max_stage_count) * 100)) if count and total else 0
        funnel.append(
            {
                "stage": stage,
                "count": count,
                "rate": round(count / total * 100, 1) if total else 0,
                "width": width,
            }
        )

    recent = sorted(rows, key=lambda item: item.get("createdAt") or "", reverse=True)[:10]
    daily = build_daily(rows, max(days, 30))
    heatmap = daily[-90:]
    versions = build_versions(rows)
    return {
        "summary": {
            "total": total,
            "new": int(stage_counts["등록"]),
            "inProgress": int(stage_counts["진행중"]),
            "fixed": int(stage_counts["수정완료"]),
            "closed": int(stage_counts["종료"]),
            "todayNew": today_new,
            "newDelta": today_new - yesterday_new,
        },
        "funnel": funnel,
        "daily": daily,
        "versions": versions,
        "versionGroups": build_version_groups(versions),
        "projectProgress": build_project_progress(rows, max(days, 30)),
        "defaultProjectVersion": latest_registered_version(rows),
        "selectedVersion": "ALL",
        "distributions": {
            "ALL": {
                "status": ordered_counts(Counter(row["stage"] for row in rows), FUNNEL_STAGES),
                "severity": ordered_counts(Counter(row["severity"] for row in rows), SEVERITY_ORDER),
                "priority": ordered_counts(Counter(row["priority"] for row in rows), PRIORITY_ORDER),
            }
        },
        "heatmap": heatmap,
        "reportBoard": report_board,
        "recent": [{k: v for k, v in row.items() if k not in {"hasClosureField", "hasMissingClosure", "_changes"}}
                   for row in recent],
    }


def build_payload(rows: list[dict[str, Any]], days: int) -> dict[str, Any]:
    report_rows_by_domain = fetch_report_rows()
    grouped_rows: dict[str, list[dict[str, Any]]] = {
        "ALL": rows,
        "한패스": [row for row in rows if row["domain"] == "한패스"],
        "GoHanpass": [row for row in rows if row["domain"] == "GoHanpass"],
    }
    report_scopes = {
        "한패스": build_report_board(report_rows_by_domain.get("한패스", []), days=30),
        "GoHanpass": build_report_board(report_rows_by_domain.get("GoHanpass", []), days=30),
    }
    report_scopes["ALL"] = build_report_board(
        report_rows_by_domain.get("한패스", []) + report_rows_by_domain.get("GoHanpass", []),
        days=30,
    )
    domains = {
        name: build_scope_payload(items, days, report_scopes[name])
        for name, items in grouped_rows.items()
    }
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "days": days,
        "domainOrder": ["한패스", "GoHanpass"],
        "domains": domains,
    }


def build_legacy_html(payload: dict[str, Any]) -> str:
    data_json = json.dumps(payload, ensure_ascii=False, indent=2).replace("<", "\\u003c")
    return f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>QA Dashboard</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='12' fill='%231d86f2'/%3E%3Ctext x='32' y='42' text-anchor='middle' font-family='sans-serif' font-size='28' fill='white'%3EQA%3C/text%3E%3C/svg%3E">
  <style>
    :root {{
      color-scheme: light;
      --bg: #f4f7fb;
      --panel: #ffffff;
      --panel-soft: #f8fbff;
      --line: rgba(31, 41, 55, .10);
      --text: #172033;
      --muted: #5f6b7e;
      --blue: #1d86f2;
      --green: #1ea97c;
      --yellow: #d99a00;
      --red: #d14a61;
      --violet: #7b61ff;
      --shadow: 0 12px 30px rgba(17, 24, 39, .07);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      letter-spacing: 0;
    }}
    .wrap {{ width: 100%; min-height: 100vh; padding: 24px; }}
    header {{
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 16px;
      align-items: start;
      margin-bottom: 18px;
    }}
    .hero-head {{
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 8px;
    }}
    h1 {{ margin: 0 0 8px; font-size: 26px; font-weight: 760; }}
    .hero-head h1 {{ margin: 0; }}
    .lead {{ margin: 0; max-width: 980px; color: var(--muted); font-size: 14px; line-height: 1.55; }}
    .notice {{ margin-top: 8px; color: var(--muted); font-size: 12px; }}
    .stamp {{ text-align: right; color: var(--muted); font-size: 12px; white-space: nowrap; }}
    .sync-btn {{
      border: 1px solid rgba(29, 134, 242, .28);
      background: rgba(29, 134, 242, .10);
      color: var(--blue);
      border-radius: 999px;
      padding: 8px 14px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
    }}
    .sync-btn:disabled {{
      opacity: .55;
      cursor: wait;
    }}
    .sync-meta {{
      margin-top: 10px;
      color: var(--muted);
      font-size: 12px;
      min-height: 18px;
    }}
    .sync-meta.is-error {{ color: var(--red); }}
    .sync-meta.is-success {{ color: var(--green); }}
    .sync-link {{
      color: var(--blue);
      text-decoration: none;
    }}
    .tabs {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 18px; }}
    .domain-switch {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 12px; }}
    .tab, .range-btn {{
      border: 1px solid var(--line);
      background: var(--panel);
      color: var(--muted);
      padding: 9px 13px;
      border-radius: 8px;
      cursor: pointer;
      font-size: 13px;
    }}
    .domain-btn {{ border: 1px solid var(--line); background: var(--panel); color: var(--muted); padding: 9px 13px; border-radius: 999px; cursor: pointer; font-size: 13px; }}
    .domain-btn.active {{ color: var(--text); border-color: rgba(29, 134, 242, .45); background: rgba(29, 134, 242, .08); }}
    .tab.active, .range-btn.active {{ color: var(--text); border-color: rgba(29, 134, 242, .45); background: rgba(29, 134, 242, .08); }}
    .panel-head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }}
    .panel-head h2 {{ margin: 0; }}
    .panel-title {{ display: grid; gap: 3px; }}
    .range-controls {{ display: flex; gap: 6px; }}
    .version-controls {{ display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }}
    .range-btn {{ padding: 7px 10px; font-size: 12px; }}
    .version-mode-btn {{
      border: 1px solid var(--line);
      background: var(--panel-soft);
      color: var(--muted);
      border-radius: 8px;
      padding: 7px 10px;
      font-size: 12px;
      cursor: pointer;
    }}
    .version-mode-btn.active {{
      color: var(--text);
      border-color: rgba(29, 134, 242, .45);
      background: rgba(29, 134, 242, .08);
    }}
    .summary {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 18px; }}
    .card, .panel {{ background: var(--panel); border: 1px solid var(--line); border-radius: 8px; box-shadow: var(--shadow); }}
    .card {{ padding: 14px; min-height: 94px; }}
    .card span {{ display: block; color: var(--muted); font-size: 12px; margin-bottom: 9px; }}
    .card strong {{ display: block; font-size: 29px; line-height: 1; }}
    .card em {{ display: block; margin-top: 8px; color: var(--muted); font-size: 12px; font-style: normal; }}
    .up {{ color: var(--red) !important; }}
    .down {{ color: var(--green) !important; }}
    .grid {{ display: grid; grid-template-columns: minmax(320px, .95fr) minmax(420px, 1.45fr); gap: 14px; }}
    .grid.three {{ grid-template-columns: repeat(3, minmax(180px, 1fr)); gap: 10px; }}
    .panel {{ padding: 16px; min-width: 0; }}
    .panel h2 {{ margin: 0 0 12px; font-size: 16px; font-weight: 720; }}
    .subtle {{ color: var(--muted); font-size: 12px; }}
    .view {{ display: none; }}
    .view.active {{ display: block; }}
    .funnel {{ display: grid; gap: 8px; align-items: center; justify-items: center; padding: 4px 0; }}
    .funnel-row {{
      display: grid;
      grid-template-columns: 86px 1fr 76px;
      align-items: center;
      width: 100%;
      gap: 10px;
      color: var(--text);
      font-size: 13px;
    }}
    .funnel-bar {{
      height: 38px;
      border-radius: 6px;
      background: linear-gradient(90deg, rgba(29,134,242,.92), rgba(30,169,124,.88));
      display: flex;
      align-items: center;
      justify-content: center;
      color: #ffffff;
      font-weight: 800;
      min-width: 18px;
      padding: 0 8px;
      white-space: nowrap;
      overflow: hidden;
    }}
    .funnel-bar.is-zero {{
      width: 0 !important;
      min-width: 34px;
      padding: 0 6px;
      background: rgba(148,163,184,.26);
      color: var(--muted);
    }}
    .chart {{ height: 270px; display: flex; align-items: end; gap: 8px; padding-top: 8px; border-bottom: 1px solid var(--line); overflow-x: auto; overflow-y: hidden; }}
    .day {{ flex: 1; min-width: 8px; display: grid; grid-template-rows: 1fr auto; gap: 6px; height: 100%; }}
    .bars {{ display: flex; gap: 3px; align-items: end; height: 100%; }}
    .bar {{ flex: 1; min-height: 2px; border-radius: 3px 3px 0 0; }}
    .bar.new {{ background: var(--blue); }}
    .bar.fixed {{ background: var(--yellow); }}
    .bar.closed {{ background: var(--green); }}
    .label {{ color: var(--muted); font-size: 10px; text-align: center; }}
    .legend {{ display: flex; flex-wrap: wrap; gap: 12px; margin-top: 10px; color: var(--muted); font-size: 12px; }}
    .dot {{ width: 9px; height: 9px; display: inline-block; border-radius: 50%; margin-right: 5px; }}
    .version-list, .dist-list {{ display: grid; gap: 9px; }}
    .version-list {{ max-height: 480px; overflow: auto; padding-right: 4px; }}
    .version-item {{
      display: grid;
      grid-template-columns: minmax(110px, 170px) 1fr 68px;
      gap: 10px;
      align-items: center;
      width: 100%;
      border: 1px solid var(--line);
      background: var(--panel-soft);
      border-radius: 8px;
      padding: 10px;
      text-align: left;
      cursor: pointer;
    }}
    .version-item.active {{ border-color: rgba(29, 134, 242, .45); box-shadow: 0 0 0 2px rgba(29, 134, 242, .08) inset; }}
    .row {{ display: grid; grid-template-columns: minmax(120px, 160px) 1fr 62px; gap: 10px; align-items: center; font-size: 13px; }}
    .track {{ height: 10px; background: rgba(148,163,184,.16); border-radius: 999px; overflow: hidden; }}
    .fill {{ height: 100%; background: linear-gradient(90deg, var(--blue), var(--green)); }}
    .meta {{ color: var(--muted); font-size: 12px; }}
    .heatmap-wrap {{ display: grid; gap: 12px; }}
    .heatmap {{ display: grid; grid-template-columns: repeat(30, minmax(10px, 1fr)); gap: 4px; }}
    .tile {{ aspect-ratio: 1; border-radius: 4px; background: #e5edf7; border: 1px solid rgba(31,41,55,.06); }}
    .tile[data-level="1"] {{ background: rgba(29,134,242,.22); }}
    .tile[data-level="2"] {{ background: rgba(29,134,242,.40); }}
    .tile[data-level="3"] {{ background: rgba(29,134,242,.60); }}
    .tile[data-level="4"] {{ background: rgba(30,169,124,.80); }}
    .heatmap-scale {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; color: var(--muted); font-size: 12px; }}
    .scale-swatch {{ width: 14px; height: 14px; border-radius: 4px; border: 1px solid rgba(31,41,55,.06); display: inline-block; margin-right: 6px; vertical-align: middle; }}
    .report-board {{ border-top: 1px solid var(--line); padding-top: 12px; display: grid; gap: 10px; }}
    .report-summary {{ display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; }}
    .report-card {{ background: var(--panel-soft); border: 1px solid var(--line); border-radius: 8px; padding: 10px 10px 8px; min-height: 70px; }}
    .report-card span {{ display: block; color: var(--muted); font-size: 11px; margin-bottom: 6px; }}
    .report-card strong {{ display: block; font-size: 22px; line-height: 1; }}
    .report-list {{ display: grid; gap: 6px; }}
    .report-item {{ display: grid; grid-template-columns: 1fr auto; gap: 10px; align-items: center; padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel-soft); color: var(--text); text-decoration: none; }}
    .report-item small {{ display: block; color: var(--muted); font-size: 11px; margin-top: 3px; }}
    .report-badge {{ color: var(--muted); font-size: 11px; white-space: nowrap; }}
    .project-control {{ display: grid; grid-template-columns: 1fr minmax(260px, 420px); gap: 16px; align-items: end; }}
    .project-version-tools {{ display: grid; gap: 8px; }}
    .project-version-field {{ display: grid; gap: 7px; color: var(--muted); font-size: 12px; font-weight: 650; }}
    .project-version-row {{ display: grid; grid-template-columns: 40px 1fr; gap: 8px; align-items: end; }}
    .project-refresh-btn {{
      width: 40px;
      height: 40px;
      border: 1px solid var(--line);
      background: var(--panel-soft);
      color: var(--blue);
      border-radius: 8px;
      cursor: pointer;
      font-size: 18px;
      font-weight: 800;
      line-height: 1;
    }}
    .project-refresh-btn:disabled {{ opacity: .55; cursor: wait; }}
    .project-filter-check {{ display: inline-flex; align-items: center; gap: 7px; color: var(--muted); font-size: 12px; font-weight: 650; user-select: none; }}
    .project-filter-check input {{ width: 14px; height: 14px; margin: 0; accent-color: var(--blue); }}
    .project-select {{
      width: 100%;
      border: 1px solid var(--line);
      background: var(--panel-soft);
      color: var(--text);
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 13px;
      font-weight: 650;
    }}
    .project-summary {{ margin-top: 12px; margin-bottom: 14px; }}
    .project-grid {{ grid-template-columns: minmax(420px, 1fr) minmax(520px, 1.2fr); }}
    .project-table th:nth-child(n+2), .project-table td:nth-child(n+2) {{ text-align: right; }}
    .project-table.is-summary tbody tr:last-child td {{ font-weight: 800; }}
    .project-table .project-total-row td {{ font-weight: 800; background: rgba(29, 134, 242, .04); }}
    .project-rate {{ color: var(--green); font-weight: 800; white-space: nowrap; }}
    .project-detail-section {{ display: grid; gap: 10px; }}
    .project-detail-section + .project-detail-section {{ margin-top: 18px; padding-top: 16px; border-top: 1px solid var(--line); }}
    .project-section-title {{ display: flex; justify-content: space-between; gap: 10px; align-items: center; color: var(--text); font-size: 13px; font-weight: 800; }}
    .project-section-title span {{ color: var(--muted); font-size: 12px; font-weight: 650; }}
    .project-chart-grid {{ display: block; }}
    .project-chart-title {{ margin: 0 0 8px; color: var(--muted); font-size: 12px; font-weight: 700; }}
    .project-type-chart {{ margin-top: 22px; padding-top: 18px; border-top: 1px solid var(--line); }}
    .project-type-chart h3 {{ margin: 0 0 16px; font-size: 14px; }}
    .project-pie-layout {{ display: grid; grid-template-columns: minmax(160px, 220px) minmax(0, 1fr); gap: 20px; align-items: center; }}
    .project-pie {{ display: block; width: 100%; aspect-ratio: 1; }}
    .project-pie-slice {{ stroke: var(--panel); stroke-width: 2; }}
    .project-pie-slice:hover {{ opacity: .8; }}
    .project-pie-legend {{ margin: 0; padding: 0; list-style: none; display: grid; gap: 10px; }}
    .project-pie-legend li {{ display: grid; grid-template-columns: 9px minmax(0, 1fr) auto; gap: 8px; align-items: start; font-size: 12px; }}
    .project-pie-legend .dot {{ width: 9px; height: 9px; margin: 3px 0 0; }}
    .project-pie-label {{ overflow-wrap: anywhere; }}
    .project-pie-count {{ color: var(--muted); white-space: nowrap; font-variant-numeric: tabular-nums; }}
    @media (max-width: 600px) {{
      .project-pie-layout {{ grid-template-columns: minmax(0, 1fr); }}
      .project-pie {{ max-width: 220px; justify-self: center; }}
    }}
    .line-chart {{
      width: 100%;
      height: 270px;
      border-bottom: 1px solid var(--line);
      overflow: visible;
    }}
    .line-chart .axis {{ stroke: var(--line); stroke-width: 1; }}
    .line-chart .grid-line {{ stroke: var(--line); stroke-width: 1; opacity: .62; }}
    .line-chart .series-line {{ fill: none; stroke-width: 3; stroke-linecap: round; stroke-linejoin: round; }}
    .line-chart .trend-line {{ fill: none; stroke-width: 2; stroke-dasharray: 5 5; opacity: .8; }}
    .line-chart .point {{ stroke: var(--panel); stroke-width: 2; }}
    .line-chart text {{ fill: var(--muted); font-size: 10px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ padding: 11px 9px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }}
    th {{ color: var(--muted); font-size: 12px; font-weight: 650; }}
    td a {{ color: var(--text); text-decoration: none; }}
    .recent-row {{ cursor: pointer; }}
    .recent-row:hover {{ background: rgba(29, 134, 242, .05); }}
    .recent-row:focus {{ outline: 2px solid rgba(29, 134, 242, .35); outline-offset: -2px; }}
    .pill {{ display: inline-flex; max-width: 150px; padding: 4px 8px; border-radius: 999px; background: rgba(29,134,242,.10); color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
    .empty {{ color: var(--muted); padding: 20px; text-align: center; border: 1px dashed var(--line); border-radius: 8px; }}
    .table-wrap {{ overflow-x: auto; }}
    .sync-modal[hidden] {{ display: none; }}
    .sync-modal {{
      position: fixed;
      inset: 0;
      z-index: 50;
      display: grid;
      place-items: center;
      background: rgba(15, 23, 42, .38);
      padding: 20px;
    }}
    .sync-dialog {{
      width: min(460px, 100%);
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 14px;
      box-shadow: var(--shadow);
      padding: 18px;
      display: grid;
      gap: 14px;
    }}
    .sync-dialog h2 {{
      margin: 0;
      font-size: 18px;
      font-weight: 720;
    }}
    .sync-dialog p {{
      margin: 0;
      color: var(--muted);
      font-size: 13px;
      line-height: 1.5;
    }}
    .sync-field {{
      display: grid;
      gap: 8px;
    }}
    .sync-field label {{
      font-size: 12px;
      color: var(--muted);
      font-weight: 600;
    }}
    .sync-field input {{
      width: 100%;
      border: 1px solid var(--line);
      background: var(--panel-soft);
      color: var(--text);
      border-radius: 10px;
      padding: 11px 12px;
      font-size: 13px;
    }}
    .sync-actions {{
      display: flex;
      justify-content: flex-end;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .sync-feedback {{
      min-height: 18px;
      color: var(--muted);
      font-size: 12px;
    }}
    .sync-feedback.is-error {{ color: var(--red); }}
    .sync-feedback.is-success {{ color: var(--green); }}
    .sync-feedback.is-loading {{ color: var(--blue); }}
    .sync-action-btn {{
      border: 1px solid var(--line);
      background: var(--panel-soft);
      color: var(--text);
      border-radius: 10px;
      padding: 10px 14px;
      font-size: 13px;
      font-weight: 650;
      cursor: pointer;
    }}
    .sync-action-btn.primary {{
      border-color: rgba(29, 134, 242, .28);
      background: var(--blue);
      color: #ffffff;
    }}
    @media (max-width: 1100px) {{
      .grid, .grid.three {{ grid-template-columns: 1fr; }}
      .summary {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .version-list {{ max-height: none; }}
      .report-summary {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .project-control, .project-grid {{ grid-template-columns: 1fr; }}
      header {{ grid-template-columns: 1fr; }}
      .stamp {{ text-align: left; }}
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        color-scheme: dark;
        --bg: #0f172a;
        --panel: #111c33;
        --panel-soft: #16233d;
        --line: rgba(148, 163, 184, .18);
        --text: #e7eef9;
        --muted: #9db0c8;
        --blue: #61b7ff;
        --green: #47d19b;
        --yellow: #ffd166;
        --red: #ff7a8a;
        --violet: #a78bfa;
        --shadow: 0 14px 32px rgba(0, 0, 0, .22);
      }}
      .tile {{ background: #172036; border-color: rgba(148,163,184,.10); }}
      .tab, .range-btn, .version-mode-btn, .version-item, .domain-btn {{ background: #0b1220; }}
      .project-select {{ background: #0b1220; }}
      .project-refresh-btn {{ background: #0b1220; }}
      .version-item.active {{ border-color: rgba(97, 183, 255, .45); box-shadow: 0 0 0 2px rgba(97, 183, 255, .08) inset; }}
      .version-mode-btn.active {{ border-color: rgba(97, 183, 255, .45); background: rgba(97, 183, 255, .10); }}
      .domain-btn.active {{ border-color: rgba(97, 183, 255, .45); background: rgba(97, 183, 255, .10); }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <div class="hero-head">
          <h1>QA DASHBOARD</h1>
          <button class="sync-btn" id="syncButton" type="button">동기화</button>
        </div>
        <p class="lead">결함 현황, QA 업무와 일정을 한곳에서 확인하는 내부 품질 관리 대시보드입니다.</p>
        <div class="notice">승인된 담당자 외 접근·열람·수정·공유를 제한하며, 모든 결함 정보 및 이력 데이터는 내부 품질 관리 목적으로만 사용됩니다.</div>
        <div class="sync-meta" id="syncStatus"></div>
      </div>
      <div class="stamp" id="stamp"></div>
    </header>
    <nav class="tabs global-tabs" aria-label="QA Dashboard 메뉴">
      <button class="global-tab active" data-section="defects" aria-selected="true">결함 현황</button>
      <button class="global-tab" data-section="tasks" aria-selected="false">QA 업무 진행 현황</button>
      <button class="global-tab" data-section="quality" aria-selected="false">QA 품질 관리</button>
    </nav>
    <div id="sourceStatus" class="source-status" aria-live="polite"></div>
    <div id="defectControls" class="panel qa-controls">
      <div><span class="meta">서비스</span><div class="domain-switch" id="domainSwitch" aria-label="서비스"></div></div>
      <label for="analysisSelect">분석 화면
        <select id="analysisSelect" class="project-select">
          <option value="overview">흐름 요약</option><option value="trend">일별 추이</option>
          <option value="version">버전 / 분포</option><option value="recent">최근 결함</option>
          <option value="project">프로젝트별 결함 현황</option>
        </select>
      </label>
    </div>
    <section class="summary" id="summary"></section>
    <main>
      <section class="view active" id="overview">
        <div class="grid">
          <article class="panel"><h2>결함 처리 퍼널</h2><div class="funnel" id="funnel"></div></article>
          <article class="panel">
            <h2>최근 30일 등록 히트맵</h2>
            <div class="heatmap-wrap">
              <div class="heatmap" id="heatmap"></div>
              <div class="heatmap-scale" aria-label="히트맵 범례">
                <span><i class="scale-swatch" style="background:rgba(29,134,242,.12)"></i>낮음</span>
                <span><i class="scale-swatch" style="background:rgba(29,134,242,.32)"></i>보통</span>
                <span><i class="scale-swatch" style="background:rgba(29,134,242,.58)"></i>높음</span>
                <span><i class="scale-swatch" style="background:rgba(30,169,124,.80)"></i>최고</span>
              </div>
              <div class="report-board">
                <div class="panel-head" style="margin-bottom:0">
                  <h2 style="font-size:15px">결함 제보 현황</h2>
                  <div class="subtle" id="reportBoardScope">최근 30일</div>
                </div>
                <div class="report-summary" id="reportSummary"></div>
                <div class="report-list" id="reportList"></div>
              </div>
            </div>
          </article>
        </div>
        <article class="panel" id="workTrend"></article>
      </section>
      <section class="view" id="trend">
        <article class="panel"><div class="panel-head"><h2>일별 결함 변동 추이</h2><div class="range-controls"><button class="range-btn" data-days="7">7일</button><button class="range-btn" data-days="14">14일</button><button class="range-btn active" data-days="30">30일</button></div></div><div class="chart" id="dailyChart"></div><div class="legend"><span><i class="dot" style="background:var(--blue)"></i>신규</span><span><i class="dot" style="background:var(--yellow)"></i>수정완료</span><span><i class="dot" style="background:var(--green)"></i>종료</span></div><div class="meta" id="trendNote" style="margin-top:10px"></div></article>
      </section>
      <section class="view" id="version">
        <div class="grid">
          <article class="panel"><div class="panel-head"><div class="panel-title"><h2>버전별 결함 추이</h2><div class="subtle" id="selectedVersionLabel">전체</div></div><div class="version-controls" id="versionControls"></div></div><div class="version-list" id="versions"></div></article>
          <article class="panel"><div class="panel-head"><h2>상태/심각도/우선순위 분포</h2><div class="subtle" id="distributionScope">전체 기준</div></div><div class="grid three" id="distributions"></div></article>
        </div>
      </section>
      <section class="view" id="recent">
        <article class="panel"><h2>최근 등록 결함 10건</h2><div class="table-wrap" id="recentList"></div></article>
      </section>
      <section class="view" id="project">
        <article class="panel">
          <div class="project-control">
            <div class="panel-title">
              <h2>프로젝트별 결함 현황</h2>
              <div class="subtle" id="projectProgressNote">선택한 타겟버전의 개발 수정 진행 현황, 결함 유형별 심각도, 일자별 등록/수정 추이를 표시합니다.</div>
            </div>
            <div class="project-version-tools">
              <div class="project-version-row">
                <button class="project-refresh-btn" id="projectVersionRefreshButton" type="button" title="타겟버전 다시 확인" aria-label="타겟버전 다시 확인">↻</button>
                <label class="project-version-field" for="projectVersionSelect">타겟버전
                  <select class="project-select" id="projectVersionSelect"></select>
                </label>
              </div>
              <label class="project-filter-check" for="excludeCompletedProjectVersions">
                <input id="excludeCompletedProjectVersions" type="checkbox">
                완료버전 제외
              </label>
            </div>
          </div>
        </article>
        <section class="summary project-summary" id="projectSummary"></section>
        <div class="grid project-grid">
          <article class="panel">
            <div class="panel-head"><h2>개발 수정 진행 현황</h2><div class="subtle" id="projectSnapshotLabel"></div></div>
            <div class="table-wrap" id="projectProgressTable"></div>
          </article>
          <article class="panel">
            <div class="panel-head"><h2>일자별 누적 그래프</h2><div class="subtle">결함 등록 누적 / 결함 처리 누적</div></div>
            <div class="project-chart-grid" id="projectCharts"></div>
            <div class="legend"><span><i class="dot" style="background:var(--red)"></i>결함등록</span><span><i class="dot" style="background:var(--blue)"></i>결함 처리</span></div>
            <div id="projectTypeChart"></div>
          </article>
        </div>
      </section>
    </main>
  </div>
  <div class="sync-modal" id="syncModal" hidden>
    <div class="sync-dialog" role="dialog" aria-modal="true" aria-labelledby="syncDialogTitle">
      <div>
        <h2 id="syncDialogTitle">통합 실행기 동기화</h2>
        <p>GitHub 토큰으로 QA 대시보드와 HQI 갱신을 함께 요청합니다. 토큰은 이 요청에만 사용됩니다.</p>
      </div>
      <p>대상 저장소: <a class="sync-link" href="https://github.com/mhjang-qa/run_all_notion" target="_blank" rel="noreferrer">mhjang-qa/run_all_notion</a></p>
      <div class="sync-field">
        <label for="syncTokenInput">GitHub Personal Access Token</label>
        <input id="syncTokenInput" type="password" autocomplete="off" spellcheck="false" aria-describedby="syncTokenHelp">
        <p id="syncTokenHelp">run_all_notion 저장소의 Actions 읽기 및 쓰기 권한이 필요합니다.</p>
      </div>
      <div class="sync-feedback" id="syncDialogStatus" role="status" aria-live="polite"></div>
      <div class="sync-actions">
        <button class="sync-action-btn" id="syncCancelButton" type="button">취소</button>
        <button class="sync-action-btn primary" id="syncSubmitButton" type="button">대시보드 및 HQI 동기화</button>
      </div>
    </div>
  </div>
  <script id="dashboard-data" type="application/json">{data_json}</script>
  <script>
    const DATA = JSON.parse(document.getElementById("dashboard-data").textContent);
    const $ = (id) => document.getElementById(id);
    const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","'":"&#39;"}}[c]));
    const pct = (n) => `${{Number(n || 0).toFixed(1)}}%`;
    const KST_TIME_ZONE = "Asia/Seoul";
    const normalizeDateInput = (value) => {{
      const text = String(value ?? "").trim();
      if (!text) return "";
      if (/[zZ]$|[+-]\\d{{2}}:\\d{{2}}$/.test(text)) return text;
      if (/^\\d{{4}}-\\d{{2}}-\\d{{2}}[T ]\\d{{2}}:\\d{{2}}:\\d{{2}}(?:\\.\\d+)?$/.test(text)) {{
        return `${{text.replace(" ", "T")}}+09:00`;
      }}
      return text;
    }};
    const formatKstDateTime = (value) => {{
      if (!value) return "-";
      const parsed = new Date(normalizeDateInput(value));
      if (Number.isNaN(parsed.getTime())) return String(value).replace("T", " ");
      const parts = new Intl.DateTimeFormat("sv-SE", {{
        timeZone: KST_TIME_ZONE,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      }}).formatToParts(parsed);
      const lookup = Object.fromEntries(parts.filter((part) => part.type !== "literal").map((part) => [part.type, part.value]));
      return `${{lookup.year}}-${{lookup.month}}-${{lookup.day}} ${{lookup.hour}}:${{lookup.minute}}:${{lookup.second}}`;
    }};
    const formatDisplayDateTime = (value) => {{
      if (!value) return "-";
      const text = String(value);
      if (/^\\d{{4}}-\\d{{2}}-\\d{{2}}$/.test(text)) return text;
      return formatKstDateTime(value);
    }};
    const formatRelativeTime = (value) => {{
      if (!value) return "";
      const parsed = new Date(normalizeDateInput(value));
      if (Number.isNaN(parsed.getTime())) return "";
      const diffMs = parsed.getTime() - Date.now();
      const absMs = Math.abs(diffMs);
      const suffix = diffMs <= 0 ? "전" : "후";
      if (absMs < 60 * 1000) return "방금 전";
      if (absMs < 60 * 60 * 1000) return `${{Math.round(absMs / (60 * 1000))}}분 ${{suffix}}`;
      if (absMs < 24 * 60 * 60 * 1000) return `${{Math.round(absMs / (60 * 60 * 1000))}}시간 ${{suffix}}`;
      return `${{Math.round(absMs / (24 * 60 * 60 * 1000))}}일 ${{suffix}}`;
    }};
    const formatKstDateTimeWithRelative = (value) => {{
      const formatted = formatKstDateTime(value);
      const relative = formatRelativeTime(value);
      return relative ? `${{formatted}} (${{relative}})` : formatted;
    }};
    const SYNC_CONFIG = {{
      actionsUrl: "https://github.com/mhjang-qa/run_all_notion/actions/workflows/run_all_notion.yml",
      dispatchUrl: "https://api.github.com/repos/mhjang-qa/run_all_notion/actions/workflows/run_all_notion.yml/dispatches",
      workflowUrl: "https://api.github.com/repos/mhjang-qa/run_all_notion/actions/workflows/run_all_notion.yml",
    }};
    // Remove credentials left by the retired browser-based dispatcher.
    try {{ sessionStorage.removeItem("run_all_notion_dispatch_token"); }} catch (_) {{}}
    let syncPending = false;
    const domainNames = ["한패스", "GoHanpass"];
    const versionModeLabels = {{
      ALL: "전체",
      RECENT: "최근 5개",
      BACKLOG: "Backlog",
    }};
    let selectedDomain = "ALL";
    let selectedVersion = DATA.selectedVersion || "ALL";
    let selectedVersionMode = "RECENT";
    let selectedProjectVersion = currentScope().defaultProjectVersion || "";
    let excludeCompletedProjectVersions = false;
    $("stamp").textContent = `수집 성공: ${{DATA.sources?.defects?.syncedAt ? formatKstDateTime(DATA.sources.defects.syncedAt) : "없음"}} · 시도: ${{DATA.sources?.defects?.attemptedAt ? formatKstDateTime(DATA.sources.defects.attemptedAt) : "없음"}} · 생성: ${{formatKstDateTime(DATA.generatedAt)}}`;

    function setSyncStatus(message, tone = "") {{
      const node = $("syncStatus");
      node.className = `sync-meta${{tone ? ` is-${{tone}}` : ""}}`;
      node.innerHTML = message;
      const dialogNode = $("syncDialogStatus");
      dialogNode.className = `sync-feedback${{tone ? ` is-${{tone}}` : ""}}`;
      dialogNode.innerHTML = message;
    }}

    function openSyncModal() {{
      $("syncModal").hidden = false;
      $("syncTokenInput").value = "";
      if (!syncPending) setSyncStatus("");
      $("syncTokenInput").focus();
    }}

    function closeSyncModal() {{
      $("syncTokenInput").value = "";
      $("syncModal").hidden = true;
      $("syncButton").focus();
    }}

    function setSyncPending(pending) {{
      syncPending = pending;
      $("syncSubmitButton").disabled = pending;
      $("syncTokenInput").disabled = pending;
    }}

    async function dispatchSync() {{
      if (syncPending) return;
      const input = $("syncTokenInput");
      const token = input.value.trim();
      input.value = "";
      if (!token) {{
        setSyncStatus("GitHub 토큰을 입력하세요.", "error");
        input.focus();
        return;
      }}
      setSyncPending(true);
      setSyncStatus("GitHub Actions에 동기화를 요청하는 중입니다.", "loading");
      let waitingForPublish = false;
      try {{
        const dispatcher = createWorkflowDispatcher({{
          workflowUrl: SYNC_CONFIG.workflowUrl,
          onAccepted: closeSyncModal,
          onStatus: (status) => {{
            const link = status.runUrl ? ' <a class="sync-link" href="' + esc(status.runUrl) + '" target="_blank" rel="noreferrer">실행 결과</a>' : '';
            setSyncStatus(esc(status.message) + link, status.phase === "error" ? "error" : "loading");
          }},
        }});
        const result = await dispatcher.dispatch(token);
        if (result.state === "success") {{
          waitingForPublish = true;
          waitForDashboardRefresh();
        }}
      }} catch (error) {{
        setSyncStatus(esc(error.message), "error");
      }} finally {{
        if (!waitingForPublish) {{
          setSyncPending(false);
          if (!$("syncModal").hidden) input.focus();
        }}
      }}
    }}

    function unavailable(ids, source = DATA.sources?.defects) {{
      if (source?.status !== "error") return false;
      for (const id of ids) {{
        if ($(id)) $(id).innerHTML = '<div class="empty unavailable"><strong>—</strong> 조회 실패</div>';
      }}
      return true;
    }}

    function currentScope() {{
      return DATA.domains[selectedDomain] || DATA.domains.ALL;
    }}

    async function fetchPublishedGeneratedAt() {{
      const url = new URL(window.location.href);
      url.searchParams.set("check", String(Date.now()));
      const response = await fetch(url.toString(), {{ cache: "no-store" }});
      if (!response.ok) return "";
      const html = await response.text();
      const doc = new DOMParser().parseFromString(html, "text/html");
      const raw = doc.getElementById("dashboard-data")?.textContent || "";
      if (!raw.trim()) return "";
      try {{
        const snapshot = JSON.parse(raw);
        const sources = Object.values(snapshot.sources || {{}});
        return sources.length && sources.every(s => s.status === "ok") ? snapshot.generatedAt : "";
      }} catch (_) {{
        return "";
      }}
    }}

    function reloadWithCacheBuster() {{
      const url = new URL(window.location.href);
      url.searchParams.set("check", String(Date.now()));
      window.location.replace(url.toString());
    }}

    function waitForDashboardRefresh(maxAttempts = 30) {{
      let attempts = 0;
      const timer = window.setInterval(async () => {{
        attempts += 1;
        try {{
          const generatedAt = await fetchPublishedGeneratedAt();
          if (generatedAt && generatedAt !== DATA.generatedAt) {{
            window.clearInterval(timer);
            setSyncStatus("새 대시보드가 생성되어 화면을 새로고침합니다.", "success");
            reloadWithCacheBuster();
          }} else if (attempts >= maxAttempts) {{
            window.clearInterval(timer);
            setSyncPending(false);
            setSyncStatus(`데이터 수집은 성공했지만 Pages 배포 반영을 아직 확인하지 못했습니다. <a class="sync-link" href="${{SYNC_CONFIG.actionsUrl}}" target="_blank" rel="noreferrer">GitHub Actions</a> 완료 후 새로고침하면 최신 데이터가 표시됩니다.`, "loading");
          }}
        }} catch (_) {{
          if (attempts >= maxAttempts) {{
            window.clearInterval(timer);
            setSyncPending(false);
            setSyncStatus("Pages 배포된 보고서를 확인하지 못했습니다. GitHub Actions에서 배포 상태를 확인하세요.", "error");
          }}
        }}
      }}, 20000);
    }}

    function startScheduledRefreshWatcher() {{
      window.setInterval(async () => {{
        try {{
          const generatedAt = await fetchPublishedGeneratedAt();
          if (generatedAt && generatedAt !== DATA.generatedAt) {{
            reloadWithCacheBuster();
          }}
        }} catch (_) {{}}
      }}, 300000);
    }}

    function renderDomainSwitch() {{
      const scopeCounts = {{
        ALL: DATA.domains.ALL.summary.total,
        "한패스": DATA.domains["한패스"].summary.total,
        "GoHanpass": DATA.domains["GoHanpass"].summary.total,
      }};
      const buttons = [
        `<button class="domain-btn ${{selectedDomain === "ALL" ? "active" : ""}}" data-domain="ALL">전체 <span class="subtle">(${{DATA.sources?.defects?.status === "error" ? "—" : scopeCounts.ALL}})</span></button>`,
        ...domainNames.map((name) => `<button class="domain-btn ${{selectedDomain === name ? "active" : ""}}" data-domain="${{name}}">${{name === "한패스" ? "Hanpass" : "Gohanpass"}} <span class="subtle">(${{DATA.sources?.defects?.status === "error" ? "—" : scopeCounts[name]}})</span></button>`),
      ];
      $("domainSwitch").innerHTML = buttons.join("");
      document.querySelectorAll(".domain-btn").forEach((button) => {{
        button.addEventListener("click", () => {{
          selectedDomain = button.dataset.domain || "ALL";
          selectedVersion = "ALL";
          selectedProjectVersion = currentScope().defaultProjectVersion || "";
          renderDomainSwitch();
          renderSummary();
          renderFunnel();
          renderDaily();
          renderHeatmap();
          renderReportBoard();
          renderVersions();
          renderDistributions();
          renderRecent();
          renderProjectProgress();
        }});
      }});
    }}

    function renderSummary() {{
      if (unavailable(["summary"])) return;
      const s = currentScope().summary;
      const cards = [
        ["전체 결함", s.total, "Notion DB 전체 조회 기준"],
        ["신규 등록", s.new, "등록 단계"],
        ["진행중", s.inProgress, "개발/수정 진행"],
        ["수정완료", s.fixed, "QA 확인 전후"],
        ["종료/완료", s.closed, "종료 단계"],
        ["Critical", s.critical ?? 0, "전체 Critical 심각도"],
        ["금일 신규", s.todayNew, "오늘 등록 수"],
        ["금일 종료", s.todayClosed ?? "—", s.todayClosed == null ? "종료일 집계 불가" : "종료일 기준"],
        ["전일 대비", s.newDelta, s.newDelta > 0 ? "증가" : s.newDelta < 0 ? "감소" : "변동 없음"],
      ];
      $("summary").innerHTML = cards.map(([label, value, note]) => `
        <article class="card"><span>${{esc(label)}}</span><strong>${{esc(value)}}</strong><em class="${{label === "전일 대비" ? (value > 0 ? "up" : value < 0 ? "down" : "") : ""}}">${{esc(note)}}</em></article>
      `).join("");
    }}

    function renderFunnel() {{
      if (unavailable(["funnel"])) return;
      const funnel = currentScope().funnel;
      const max = Math.max(...funnel.map((d) => d.count), 1);
      $("funnel").innerHTML = funnel.map((d) => `
        <div class="funnel-row">
          <div>${{esc(d.stage)}}</div>
          <div class="funnel-bar ${{d.count ? "" : "is-zero"}}" style="width:${{d.width}}%; opacity:${{d.count ? 0.45 + d.count / max * 0.55 : 1}}">${{d.count}}건</div>
          <div class="meta">${{pct(d.rate)}}</div>
        </div>
      `).join("");
    }}

    function renderDaily(days = Number(document.querySelector(".range-btn.active")?.dataset.days || DATA.days)) {{
      if (unavailable(["dailyChart", "trendNote"])) return;
      const rows = currentScope().daily.slice(-days);
      const max = Math.max(...rows.flatMap((d) => [d.new, d.fixed, d.closed]), 1);
      $("dailyChart").innerHTML = rows.map((d) => `
        <div class="day" title="${{d.date}} 신규 ${{d.new}}, 수정완료 ${{d.fixed}}, 종료 ${{d.closed ?? "집계 불가"}}">
          <div class="bars">
            <div class="bar new" style="height:${{Math.max(2, d.new / max * 100)}}%"></div>
            <div class="bar fixed" style="height:${{Math.max(2, d.fixed / max * 100)}}%"></div>
            <div class="bar closed" style="height:${{d.closed ? Math.max(2, d.closed / max * 100) : 0}}%"></div>
          </div>
          <div class="label">${{d.date.slice(5)}}</div>
        </div>
      `).join("");
      const last = rows[rows.length - 1] || {{new:0, deltaNew:0}};
      const direction = last.deltaNew > 0 ? "증가" : last.deltaNew < 0 ? "감소" : "변동 없음";
      $("trendNote").textContent = `최근일 신규 등록 ${{last.new}}건, 전일 대비 ${{Math.abs(last.deltaNew)}}건 ${{direction}}${{last.closed == null ? " · 종료일 집계 불가" : ""}}`;
    }}

    function renderHeatmap() {{
      if (unavailable(["heatmap"])) return;
      const heatmap = currentScope().heatmap;
      const max = Math.max(...heatmap.map((d) => d.new), 1);
      $("heatmap").innerHTML = heatmap.map((d) => {{
        const level = d.new === 0 ? 0 : Math.min(4, Math.ceil(d.new / max * 4));
        return `<div class="tile" data-level="${{level}}" title="${{d.date}} 등록 ${{d.new}}건"></div>`;
      }}).join("");
    }}

    function renderReportBoard() {{
      const reportBoard = currentScope().reportBoard;
      const reportSources = (selectedDomain === "ALL" ? domainNames : [selectedDomain]).map(name => DATA.sources?.["report-" + name]);
      const failedReports = reportSources.some(s => s?.status === "error");
      const staleReports = reportSources.some(s => s && s.status !== "ok");
      $("reportBoardScope").textContent = `${{selectedDomain === "ALL" ? "전체" : selectedDomain}} · 최근 30일`;
      $("reportSummary").innerHTML = reportBoard.summary.map((item) => `
        <article class="report-card">
          <span>${{esc(item.label)}}</span>
          <strong>${{failedReports ? "—" : esc(item.count)}}</strong>
        </article>
      `).join("");
      $("reportList").innerHTML = reportBoard.recent.length ? reportBoard.recent.map((item) => `
        <a class="report-item" href="${{esc(item.url)}}" target="_blank" rel="noreferrer">
          <div>
            <div>${{esc(item.title)}}</div>
            <small>${{esc(item.status)}} · ${{esc(item.processingStatus)}} · ${{esc(item.platform)}}</small>
          </div>
          <div class="report-badge">${{esc(formatDisplayDateTime(item.createdDate || item.createdAt))}}</div>
        </a>
      `).join("") : `<div class="empty">최근 30일 제보 내역이 없습니다.</div>`;
      if (staleReports) $("reportList").insertAdjacentHTML("afterbegin", '<p class="qa-warning">제보 일부 조회 실패 · 조회된 데이터 또는 마지막 성공 데이터를 표시합니다.</p>');
      if (failedReports && !reportBoard.recent.length) $("reportList").innerHTML = '<div class="empty">— 제보 조회 실패</div>';

    }}

    function renderVersions() {{
      if (unavailable(["versions", "versionControls"])) return;
      const scope = currentScope();
      const versionByName = new Map(scope.versions.map((item) => [item.version, item]));
      const groupNames = (scope.versionGroups && scope.versionGroups[selectedVersionMode]) || scope.versions.map((item) => item.version);
      const visibleVersions = groupNames.map((name) => versionByName.get(name)).filter(Boolean);
      const max = Math.max(...visibleVersions.map((d) => d.total), 1);
      const allItem = {{
        version: "ALL",
        label: "전체",
        total: scope.summary.total,
        criticalMajor: scope.versions.reduce((sum, item) => sum + (item.criticalMajor || 0), 0),
        doneRate: scope.summary.total ? Math.round((scope.summary.closed / scope.summary.total) * 1000) / 10 : 0,
      }};
      if (selectedVersion !== "ALL" && !visibleVersions.some((item) => item.version === selectedVersion)) {{
        selectedVersion = "ALL";
      }}
      $("versionControls").innerHTML = Object.entries(versionModeLabels).map(([mode, label]) => `
        <button class="version-mode-btn ${{selectedVersionMode === mode ? "active" : ""}}" data-version-mode="${{mode}}">${{label}}</button>
      `).join("");
      document.querySelectorAll(".version-mode-btn").forEach((button) => {{
        button.addEventListener("click", () => {{
          selectedVersionMode = button.dataset.versionMode || "RECENT";
          selectedVersion = "ALL";
          renderVersions();
          renderDistributions();
        }});
      }});
      const items = [allItem, ...visibleVersions];
      $("versions").innerHTML = items.length ? items.map((d) => `
        <button class="version-item ${{selectedVersion === d.version ? "active" : ""}}" data-version="${{esc(d.version)}}">
          <div><strong>${{esc(d.version === "ALL" ? d.label : d.version)}}</strong><div class="meta">Major/Critical ${{d.criticalMajor}}건 · 완료율 ${{pct(d.doneRate)}}</div></div>
          <div class="track"><div class="fill" style="width:${{Math.max(8, d.total / max * 100)}}%"></div></div>
          <div>${{d.total}}건</div>
        </button>
      `).join("") : `<div class="empty">표시할 버전 데이터가 없습니다.</div>`;
      document.querySelectorAll(".version-item").forEach((button) => {{
        button.addEventListener("click", () => {{
          selectedVersion = button.dataset.version || "ALL";
          renderVersions();
          renderDistributions();
        }});
      }});
    }}

    function renderDistBox(title, rows) {{
      const max = Math.max(...rows.map((d) => d.count), 1);
      return `<div class="dist-list"><h2>${{esc(title)}}</h2>${{rows.map((d) => `
        <div class="row" style="grid-template-columns:90px 1fr 42px">
          <div class="meta">${{esc(d.label)}}</div><div class="track"><div class="fill" style="width:${{d.count / max * 100}}%"></div></div><div>${{d.count}}</div>
        </div>`).join("")}}</div>`;
    }}

    function renderDistributions() {{
      if (unavailable(["distributions"])) return;
      const scope = currentScope();
      const version = selectedVersion === "ALL" ? null : scope.versions.find((item) => item.version === selectedVersion);
      const d = version || scope.distributions.ALL;
      $("selectedVersionLabel").textContent = `${{selectedDomain === "ALL" ? "전체" : selectedDomain}} / ${{versionModeLabels[selectedVersionMode] || "전체"}} / ${{version ? version.version : "전체"}}`;
      $("distributionScope").textContent = version ? `${{selectedDomain === "ALL" ? "전체" : selectedDomain}} · ${{version.version}} 기준` : `${{selectedDomain === "ALL" ? "전체" : selectedDomain}} 기준`;
      $("distributions").innerHTML = [
        renderDistBox("상태", d.status),
        renderDistBox("심각도", d.severity),
        renderDistBox("우선순위", d.priority),
      ].join("");
    }}

    function renderRecent() {{
      if (unavailable(["recentList"])) return;
      const recent = currentScope().recent;
      if (!recent.length) {{
        $("recentList").innerHTML = `<div class="empty">최근 결함 데이터가 없습니다.</div>`;
        return;
      }}
      $("recentList").innerHTML = `<table><thead><tr><th>제목</th><th>상태</th><th>심각도</th><th>담당자</th><th>등록일</th><th>버전</th></tr></thead><tbody>${{recent.map((r) => `
        <tr class="recent-row" data-url="${{esc(r.url)}}" tabindex="0" role="link" aria-label="${{esc(r.title)}} Notion에서 열기">
          <td><a href="${{esc(r.url)}}" target="_blank" rel="noreferrer" tabindex="-1">${{esc(r.title)}}</a></td>
          <td><span class="pill">${{esc(r.status)}}</span></td>
          <td>${{esc(r.severity)}}</td>
          <td>${{esc(r.assignee)}}</td>
          <td>${{esc(formatDisplayDateTime(r.createdDate || r.createdAt))}}</td>
          <td>${{esc(r.version)}}</td>
        </tr>`).join("")}}</tbody></table>`;
      document.querySelectorAll(".recent-row").forEach((row) => {{
        const open = () => {{
          const url = row.dataset.url;
          if (url) window.open(url, "_blank", "noopener,noreferrer");
        }};
        row.addEventListener("click", open);
        row.addEventListener("keydown", (event) => {{
          if (event.key === "Enter" || event.key === " ") {{
            event.preventDefault();
            open();
          }}
        }});
      }});
    }}

    function trendPoints(values, plotLeft, plotTop, plotWidth, plotHeight, maxValue) {{
      const count = values.length;
      if (!count) return [];
      if (count === 1) {{
        return [[plotLeft + plotWidth / 2, plotTop + plotHeight - values[0] / maxValue * plotHeight]];
      }}
      const n = count;
      const sumX = values.reduce((sum, _, index) => sum + index, 0);
      const sumY = values.reduce((sum, value) => sum + value, 0);
      const sumXY = values.reduce((sum, value, index) => sum + index * value, 0);
      const sumXX = values.reduce((sum, _, index) => sum + index * index, 0);
      const denominator = n * sumXX - sumX * sumX;
      const slope = denominator ? (n * sumXY - sumX * sumY) / denominator : 0;
      const intercept = (sumY - slope * sumX) / n;
      return [0, count - 1].map((index) => {{
        const value = Math.max(0, Math.min(maxValue, slope * index + intercept));
        const x = plotLeft + index / (count - 1) * plotWidth;
        const y = plotTop + plotHeight - value / maxValue * plotHeight;
        return [x, y];
      }});
    }}

    function linePath(points) {{
      return points.map(([x, y], index) => `${{index ? "L" : "M"}} ${{x.toFixed(1)}} ${{y.toFixed(1)}}`).join(" ");
    }}

    function renderProjectLineChart(rows) {{
      const registeredValues = rows.map((d) => Number(d.registered || 0));
      const fixedValues = rows.map((d) => Number(d.fixed || 0));
      const max = Math.max(...registeredValues, ...fixedValues, 1);
      const plotLeft = 34;
      const plotTop = 16;
      const plotWidth = 466;
      const plotHeight = 202;
      const count = rows.length;
      const xFor = (index) => count <= 1 ? plotLeft + plotWidth / 2 : plotLeft + index / (count - 1) * plotWidth;
      const yFor = (value) => plotTop + plotHeight - value / max * plotHeight;
      const registeredPoints = registeredValues.map((value, index) => [xFor(index), yFor(value)]);
      const fixedPoints = fixedValues.map((value, index) => [xFor(index), yFor(value)]);
      const registeredTrend = trendPoints(registeredValues, plotLeft, plotTop, plotWidth, plotHeight, max);
      const fixedTrend = trendPoints(fixedValues, plotLeft, plotTop, plotWidth, plotHeight, max);
      const labels = rows.filter((_, index) => index === 0 || index === rows.length - 1 || index % 7 === 0);
      const tooltip = rows.map((d) => `${{d.date}}: 결함등록 누적 ${{d.registered || 0}}건 / 결함 처리 누적 ${{d.fixed || 0}}건`).join("\\n");
      return `<div><div class="project-chart-title">결함등록 누적 / 결함 처리 누적 · 추세선 포함</div>
        <svg class="line-chart" viewBox="0 0 520 270" role="img" aria-label="결함등록 누적과 결함 처리 누적 비교 선형 추세 그래프">
          <title>결함등록 누적 / 결함 처리 누적\\n${{esc(tooltip)}}</title>
          <line class="axis" x1="${{plotLeft}}" y1="${{plotTop}}" x2="${{plotLeft}}" y2="${{plotTop + plotHeight}}"></line>
          <line class="axis" x1="${{plotLeft}}" y1="${{plotTop + plotHeight}}" x2="${{plotLeft + plotWidth}}" y2="${{plotTop + plotHeight}}"></line>
          ${{[0, .25, .5, .75, 1].map((ratio) => {{
            const y = plotTop + plotHeight - ratio * plotHeight;
            const label = Math.round(max * ratio);
            return `<line class="grid-line" x1="${{plotLeft}}" y1="${{y.toFixed(1)}}" x2="${{plotLeft + plotWidth}}" y2="${{y.toFixed(1)}}"></line><text x="4" y="${{(y + 3).toFixed(1)}}">${{label}}</text>`;
          }}).join("")}}
          <path class="trend-line" d="${{linePath(registeredTrend)}}" stroke="var(--red)"></path>
          <path class="trend-line" d="${{linePath(fixedTrend)}}" stroke="var(--blue)"></path>
          <path class="series-line" d="${{linePath(registeredPoints)}}" stroke="var(--red)"></path>
          <path class="series-line" d="${{linePath(fixedPoints)}}" stroke="var(--blue)"></path>
          ${{registeredPoints.map(([x, y], index) => `<circle class="point" cx="${{x.toFixed(1)}}" cy="${{y.toFixed(1)}}" r="3.5" fill="var(--red)"><title>${{esc(rows[index].date)}} 결함등록 누적 ${{rows[index].registered || 0}}건</title></circle>`).join("")}}
          ${{fixedPoints.map(([x, y], index) => `<circle class="point" cx="${{x.toFixed(1)}}" cy="${{y.toFixed(1)}}" r="3.5" fill="var(--blue)"><title>${{esc(rows[index].date)}} 결함 처리 누적 ${{rows[index].fixed || 0}}건</title></circle>`).join("")}}
          ${{labels.map((d) => `<text x="${{xFor(rows.indexOf(d)).toFixed(1)}}" y="248" text-anchor="middle">${{d.date.slice(5)}}</text>`).join("")}}
        </svg>
      </div>`;
    }}

    function renderProjectTypePie(typeRows) {{
      const items = typeRows.filter((row) => Number(row.total) > 0);
      const total = items.reduce((sum, row) => sum + Number(row.total), 0);
      if (!total) return `<section class="project-type-chart"><h3>결함 유형별 분포</h3><div class="empty">표시할 결함 유형 데이터가 없습니다.</div></section>`;
      const colors = ["#2684ff", "#df4664", "#24a784", "#e7ac28", "#8c63ca", "#16a1b5", "#d47739", "#77808e"];
      let angle = -Math.PI / 2;
      const slices = items.map((row, index) => {{
        const count = Number(row.total);
        const start = angle;
        angle += count / total * Math.PI * 2;
        const color = colors[index % colors.length];
        const title = esc(`${{row.type}}: ${{count}}건 (${{pct(count / total * 100)}})`);
        if (items.length === 1) return `<circle class="project-pie-slice" cx="110" cy="110" r="104" fill="${{color}}"><title>${{title}}</title></circle>`;
        const x1 = 110 + Math.cos(start) * 104;
        const y1 = 110 + Math.sin(start) * 104;
        const x2 = 110 + Math.cos(angle) * 104;
        const y2 = 110 + Math.sin(angle) * 104;
        return `<path class="project-pie-slice" d="M 110 110 L ${{x1}} ${{y1}} A 104 104 0 ${{count / total > .5 ? 1 : 0}} 1 ${{x2}} ${{y2}} Z" fill="${{color}}"><title>${{title}}</title></path>`;
      }}).join("");
      return `<section class="project-type-chart">
        <h3>결함 유형별 분포 <span class="meta">전체 ${{total}}건</span></h3>
        <div class="project-pie-layout">
          <svg class="project-pie" viewBox="0 0 220 220" role="img" aria-label="결함 유형별 분포, 전체 ${{total}}건">${{slices}}</svg>
          <ul class="project-pie-legend">${{items.map((row, index) => `<li>
            <i class="dot" style="background:${{colors[index % colors.length]}}" aria-hidden="true"></i>
            <span class="project-pie-label">${{esc(row.type)}}</span>
            <span class="project-pie-count">${{row.total}}건 · ${{pct(Number(row.total) / total * 100)}}</span>
          </li>`).join("")}}</ul>
        </div>
      </section>`;
    }}

    function renderProjectProgress() {{
      if (unavailable(["projectSummary", "projectProgressTable", "projectCharts", "projectTypeChart", "projectSnapshotLabel"])) return;
      $("projectTypeChart").innerHTML = "";
      const items = currentScope().projectProgress || [];
      if (!items.length) {{
        $("projectVersionSelect").innerHTML = "";
        $("projectVersionSelect").disabled = true;
        $("projectSummary").innerHTML = "";
        $("projectSnapshotLabel").textContent = "";
        $("projectProgressTable").innerHTML = `<div class="empty">표시할 타겟버전 데이터가 없습니다.</div>`;
        $("projectCharts").innerHTML = "";
        return;
      }}
      $("excludeCompletedProjectVersions").checked = excludeCompletedProjectVersions;
      const isCompletedProjectVersion = (version) => /(?:\\s*[-–—]\\s*)?\\(?완료\\)?\\s*$/.test(String(version || "").trim());
      const visibleItems = excludeCompletedProjectVersions
        ? items.filter((item) => !isCompletedProjectVersion(item.version))
        : items;
      if (!visibleItems.length) {{
        $("projectVersionSelect").innerHTML = "";
        $("projectVersionSelect").disabled = true;
        $("projectSummary").innerHTML = "";
        $("projectProgressNote").textContent = `${{selectedDomain === "ALL" ? "전체" : selectedDomain}} · 완료버전 제외`;
        $("projectSnapshotLabel").textContent = "표시할 타겟버전 없음";
        $("projectProgressTable").innerHTML = `<div class="empty">완료버전 제외 적용으로 표시할 타겟버전이 없습니다.</div>`;
        $("projectCharts").innerHTML = "";
        return;
      }}
      $("projectVersionSelect").disabled = false;
      if (!selectedProjectVersion || !visibleItems.some((item) => item.version === selectedProjectVersion)) {{
        const defaultVersion = currentScope().defaultProjectVersion || "";
        selectedProjectVersion = visibleItems.some((item) => item.version === defaultVersion)
          ? defaultVersion
          : visibleItems[0].version;
      }}
      $("projectVersionSelect").innerHTML = visibleItems.map((item) => `
        <option value="${{esc(item.version)}}">${{esc(item.version)}} (${{item.total}}건)</option>
      `).join("");
      $("projectVersionSelect").value = selectedProjectVersion;
      const current = visibleItems.find((item) => item.version === selectedProjectVersion) || visibleItems[0];
      $("projectProgressNote").textContent = `${{selectedDomain === "ALL" ? "전체" : selectedDomain}} · ${{current.version}}`;
      $("projectSnapshotLabel").textContent = current.latestSnapshot ? `최신 Snapshot ${{formatDisplayDateTime(current.latestSnapshot)}}` : "Snapshot 정보 없음";
      const hasBacklogTransfer = Number(current.backlogTransfer || 0) > 0;
      const cards = [
        ["모수", current.scopeTotal, hasBacklogTransfer ? "미처리+개발 완료+QA회귀+백로그 이관+완료" : "미처리+개발 완료+QA회귀+완료"],
        ["미처리", current.open, "등록/배정/처리중"],
        ["개발 완료", current.devDone, "개발 완료/수정완료"],
        ["QA회귀", current.qaRegression, "QA 검증-회귀"],
        ...(hasBacklogTransfer ? [["백로그 이관", current.backlogTransfer, "추후 수정 백로그 이관"]] : []),
        ["완료(Done)", current.done, "완료/종료"],
        ["처리 완료 비율", pct(current.doneRate), `선택 타겟 기준`],
      ];
      $("projectSummary").innerHTML = cards.map(([label, value, note]) => `
        <article class="card"><span>${{esc(label)}}</span><strong>${{esc(value)}}</strong><em>${{esc(note)}}</em></article>
      `).join("");
      const typeRows = current.typeRows || [];
      const severityColumns = ["Blocker", "Critical", "Major", "Minor", "Trivial", "미지정"].filter((severity) =>
        typeRows.some((row) => (row.severity || []).some((item) => item.label === severity && item.count > 0))
      );
      const severityTotals = Object.fromEntries(severityColumns.map((severity) => [
        severity,
        typeRows.reduce((sum, row) => {{
          const severityItem = (row.severity || []).find((item) => item.label === severity);
          return sum + (severityItem ? Number(severityItem.count || 0) : 0);
        }}, 0)
      ]));
      const typeGrandTotal = typeRows.reduce((sum, row) => sum + Number(row.total || 0), 0);
      const defectTypeTable = typeRows.length ? `
        <div class="project-detail-section">
          <div class="project-section-title">결함 유형별 심각도 <span>유형별 총 결함 수 기준</span></div>
          <table class="project-table"><thead><tr><th>결함 유형</th>${{severityColumns.map((severity) => `<th>${{esc(severity)}}</th>`).join("")}}<th>합계</th></tr></thead><tbody>${{typeRows.map((row) => {{
            const severityMap = Object.fromEntries((row.severity || []).map((item) => [item.label, item.count]));
            return `<tr>
              <td>${{esc(row.type)}}</td>
              ${{severityColumns.map((severity) => `<td>${{severityMap[severity] || 0}}</td>`).join("")}}
              <td><strong>${{row.total}}</strong></td>
            </tr>`;
          }}).join("")}}<tr class="project-total-row">
              <td>합계</td>
              ${{severityColumns.map((severity) => `<td>${{severityTotals[severity] || 0}}</td>`).join("")}}
              <td><strong>${{typeGrandTotal}}</strong></td>
            </tr></tbody></table>
        </div>
      ` : `
        <div class="project-detail-section">
          <div class="project-section-title">결함 유형별 심각도 <span>결함 유형 데이터 없음</span></div>
          <div class="empty">표시할 결함 유형 데이터가 없습니다.</div>
        </div>
      `;
      $("projectProgressTable").innerHTML = `
        <div class="project-detail-section">
          <div class="project-section-title">심각도별 처리 현황 <span>전일 완료율 포함</span></div>
          <table class="project-table is-summary"><thead><tr><th>심각도</th><th>미처리</th><th>개발 완료</th><th>QA회귀</th>${{hasBacklogTransfer ? '<th title="추후 수정 백로그 이관">백로그 이관</th>' : ""}}<th>완료(Done)</th><th>모수</th><th>처리 완료 비율</th></tr></thead><tbody>${{current.severityRows.map((row) => `
        <tr>
          <td>${{esc(row.severity)}}</td>
          <td>${{row.open}}</td>
          <td>${{row.devDone}}</td>
          <td>${{row.qaRegression}}</td>
          ${{hasBacklogTransfer ? `<td>${{row.backlogTransfer || 0}}</td>` : ""}}
          <td>${{row.done}}</td>
          <td>${{row.total}}</td>
          <td><span class="project-rate">${{pct(row.rate)}}</span> <span class="meta">(전일 ${{pct(row.previousRate)}})</span></td>
        </tr>
      `).join("")}}</tbody></table>
        </div>
        ${{defectTypeTable}}
      `;
      const rows = current.daily || [];
      $("projectCharts").innerHTML = renderProjectLineChart(rows);
      $("projectTypeChart").innerHTML = renderProjectTypePie(typeRows);
    }}

    function refreshProjectVersions() {{
      const button = $("projectVersionRefreshButton");
      button.disabled = true;
      button.textContent = "...";
      const url = new URL(window.location.href);
      url.searchParams.set("targetVersionRefresh", Date.now().toString());
      window.location.replace(url.toString());
    }}

    document.querySelectorAll(".range-btn").forEach((button) => {{
      button.classList.toggle("active", Number(button.dataset.days) === DATA.days);
      button.addEventListener("click", () => {{
        document.querySelectorAll(".range-btn").forEach((item) => item.classList.toggle("active", item === button));
        renderDaily(Number(button.dataset.days));
      }});
    }});

    $("syncButton").addEventListener("click", openSyncModal);
    $("syncCancelButton").addEventListener("click", closeSyncModal);
    $("syncSubmitButton").addEventListener("click", dispatchSync);
    $("syncTokenInput").addEventListener("keydown", (event) => {{
      if (event.key === "Enter") {{
        event.preventDefault();
        dispatchSync();
      }}
    }});
    $("syncModal").addEventListener("keydown", (event) => {{
      if (event.key === "Escape") closeSyncModal();
    }});
    $("projectVersionSelect").addEventListener("change", (event) => {{
      selectedProjectVersion = event.target.value;
      renderProjectProgress();
    }});
    $("projectVersionRefreshButton").addEventListener("click", refreshProjectVersions);
    $("excludeCompletedProjectVersions").addEventListener("change", (event) => {{
      excludeCompletedProjectVersions = event.target.checked;
      renderProjectProgress();
    }});
    $("syncModal").addEventListener("click", (event) => {{
      if (event.target === $("syncModal")) closeSyncModal();
    }});

    renderDomainSwitch();
    renderSummary();
    renderFunnel();
    renderDaily();
    renderHeatmap();
    renderReportBoard();
    renderVersions();
    renderDistributions();
    renderRecent();
    renderProjectProgress();
    startScheduledRefreshWatcher();
  </script>
</body>
</html>
"""


def build_html(payload: dict[str, Any]) -> str:
    # Cache identities bind server-side snapshots to databases, never needed by the UI.
    public = payload.copy()
    for key in ("defectSource", "qaTasks", "qaQuality"):
        if key in payload:
            public[key] = {k: v for k, v in payload[key].items() if k != "identity"}
    if "sources" in payload:
        public["sources"] = {name: {k: v for k, v in source.items() if k != "identity"}
                             for name, source in payload["sources"].items()}
    return qa_dashboard.integrate_html(build_legacy_html(public), SimpleNamespace(**globals()))


def run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if check and result.returncode != 0:
        raise StepError(f"git operation={args[0]} exit={result.returncode}")
    return result


def ensure_publish_repo(repo_url: str, publish_dir: Path, branch: str) -> None:
    publish_dir.parent.mkdir(parents=True, exist_ok=True)
    if not (publish_dir / ".git").exists():
        if publish_dir.exists() and any(publish_dir.iterdir()):
            raise StepError(f"{publish_dir} exists but is not an empty git repository.")
        run_git(["clone", repo_url, str(publish_dir)], cwd=publish_dir.parent)
    run_git(["config", "user.name", "Defect Dashboard Bot"], cwd=publish_dir)
    run_git(["config", "user.email", "defect-dashboard@users.noreply.github.com"], cwd=publish_dir)
    branch_check = run_git(["rev-parse", "--verify", branch], cwd=publish_dir, check=False)
    if branch_check.returncode == 0:
        run_git(["checkout", branch], cwd=publish_dir)
        run_git(["pull", "--ff-only", "origin", branch], cwd=publish_dir)
    else:
        run_git(["checkout", "-B", branch], cwd=publish_dir)


def publish_html(output_path: Path) -> bool:
    raw = re.search(r'<script id="dashboard-data" type="application/json">(.*?)</script>', output_path.read_text(encoding='utf-8'), re.S)
    if not raw:
        raise StepError('missing dashboard payload')
    payload = json.loads(raw[1])
    validate_payload(payload)
    if not payload.get('sources') or any(v.get('status') != 'ok' for v in payload['sources'].values()):
        raise StepError('publish blocked: source collection incomplete')
    repo_url = os.getenv("DEFECT_DASHBOARD_REPO_URL", DEFAULT_REPO_URL).strip()
    if not repo_url:
        log("publish skipped: DEFECT_DASHBOARD_REPO_URL is not set")
        return False
    branch = os.getenv("DEFECT_DASHBOARD_BRANCH", DEFAULT_BRANCH).strip() or DEFAULT_BRANCH
    publish_dir = Path(os.getenv("DEFECT_DASHBOARD_PUBLISH_DIR", str(SCRIPT_DIR / ".publish" / "defect-dashboard")))
    ensure_publish_repo(repo_url, publish_dir, branch)
    qa_dashboard.atomic_text(publish_dir / output_path.name, output_path.read_text(encoding="utf-8"))
    run_git(["add", "--", output_path.name], cwd=publish_dir)
    diff = run_git(["diff", "--cached", "--quiet"], cwd=publish_dir, check=False)
    if diff.returncode == 0:
        log("no GitHub changes to publish")
        return False
    timestamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    run_git(["commit", "-m", f"Update defect dashboard {timestamp}"], cwd=publish_dir)
    run_git(["push", "-u", "origin", branch], cwd=publish_dir)
    log("publish completed")
    return True


def validate_payload(payload):
    domains = payload['domains']
    counts = [domains[k]['summary']['total'] for k in ('ALL', '한패스', 'GoHanpass')]
    if any(not isinstance(n, int) or n < 0 for n in counts) or counts[0] != counts[1] + counts[2]:
        raise StepError('aggregate validation failed')
    # JSON serialization is checked before any output is replaced.
    json.dumps(payload, allow_nan=False)


@contextmanager
def generation_lock():
    directory = SCRIPT_DIR / 'data'
    directory.mkdir(exist_ok=True)
    with (directory / '.sync.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StepError('sync already running') from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def main():
    with generation_lock():
        return generate()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate Notion defect dashboard embed HTML.")
    parser.add_argument("--output", default=OUT_FILE, help="Output HTML file name or path.")
    parser.add_argument("--days", type=int, default=30, choices=[7, 14, 30], help="Default trend window.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--publish", dest="publish", action="store_true", help="Commit/push to GitHub Pages repo if configured.")
    group.add_argument("--no-publish", dest="publish", action="store_false", help="Generate locally only.")
    parser.set_defaults(publish=False)
    return parser.parse_args()


def generate() -> int:
    log("collection started " + qa_dashboard.now())
    load_env()
    args = parse_args()
    output_path = Path(args.output)
    if not output_path.is_absolute():
        output_path = SCRIPT_DIR / output_path

    path = SCRIPT_DIR / "data" / "defects.json"
    identity = database_id() + ":" + defect_source_id()
    defect_source = qa_dashboard.sync_source(
        path, lambda: defect_trend.collect(normalize_rows(fetch_pages(), normalize_page),
                                          path, identity, qa_dashboard.now()),
        identity=identity,
    )
    rows = []
    for raw in defect_source.get("data") or []:
        row = {k: v for k, v in raw.items() if k != "_changes"}
        if not row.get("hasClosureField"):
            row.update(closedAt="", closedDate="")
        rows.append(row)
    payload = build_payload(rows, args.days)
    payload["defectSource"] = {k: v for k, v in defect_source.items() if k != "data"}
    payload = qa_dashboard.extend_payload(payload, rows, SimpleNamespace(**globals()))
    payload["sources"].update({"report-" + k: v for k, v in REPORT_SOURCE_STATUS.items()})
    payload["generatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    html = build_html(payload)
    validate_payload(payload)
    log("validation passed; domains=" + json.dumps(dict(Counter(r["domain"] for r in rows)), ensure_ascii=False) + " recent30=" + str(sum(is_recent_date(r["createdAt"], 30) for r in rows)))
    failed = [key for key, value in payload['sources'].items() if value['status'] != 'ok']
    qa_dashboard.atomic_json(SCRIPT_DIR / 'data' / 'last-attempt.json', {
        'attemptedAt': qa_dashboard.now(), 'generatedAt': payload['generatedAt'],
        'sources': payload['sources'], 'publishable': not failed})
    if failed:
        qa_dashboard.atomic_text(SCRIPT_DIR / 'data' / 'failed-dashboard.html', html)
        log('collection failed; output preserved; publish blocked; sources=' + ','.join(failed))
        return 1
    qa_dashboard.atomic_text(output_path, html)
    log(f"generated {output_path} with {len(rows)} rows")
    published = publish_html(output_path) if args.publish else False
    summary = {
        "skipped": False,
        "rows": len(rows),
        "output": str(output_path),
        "published": published,
        "generatedAt": payload["generatedAt"],
        "summary": payload["domains"]["ALL"]["summary"],
    }
    log("collection finished " + qa_dashboard.now())
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[defect-dashboard] failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
