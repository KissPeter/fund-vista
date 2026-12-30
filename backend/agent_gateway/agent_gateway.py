"""Private GitHub Issue Gateway router mounted under an unguessable UUID base path.

Callers do not authenticate (the UUID base path gates access); GitHub calls authenticate
with the GITHUB_TOKEN personal access token from the environment.
"""
from __future__ import annotations

import base64
import binascii
import os
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(tags=["internal-agent-gateway"])
GITHUB_API = "https://api.github.com"
API_VERSION = "2022-11-28"
GITHUB_OWNER = "KissPeter"
GITHUB_REPO = "premium-hosting"
GITHUB_DEFAULT_BRANCH = "main"
MAX_FILE_BYTES = 262144

STATUS_LABELS = {f"status:{x}" for x in ("backlog", "ready", "in-progress", "blocked", "review", "done")}
TYPE_LABELS = {f"type:{x}" for x in ("architecture", "feature", "bug", "chore", "docs", "research")}
PRIORITY_LABELS = {f"priority:{x}" for x in ("p0", "p1", "p2", "p3")}
AGENT_LABELS = {f"agent:{x}" for x in ("codex", "human", "chatgpt")}
LABEL_TO_STATUS = {x.split(":", 1)[1]: x for x in STATUS_LABELS}


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _repo() -> tuple[str, str]:
    return GITHUB_OWNER, GITHUB_REPO


def _github_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_required_env('GITHUB_TOKEN')}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "fastapi-agent-issue-gateway/0.1",
    }


async def _gh(method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> Any:
    owner, repo = _repo()
    url = f"{GITHUB_API}/repos/{owner}/{repo}/{path.lstrip('/')}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
            response = await client.request(method, url, headers=_github_headers(), params=params, json=json)
    except httpx.HTTPError as exc:
        raise HTTPException(502, detail={"code": "github_unreachable", "message": str(exc)}) from exc
    if response.status_code == 404:
        raise HTTPException(404, detail={"code": "not_found", "message": "GitHub resource not found"})
    if response.status_code == 401 or response.status_code == 403:
        # Do not expose GitHub response bodies: they may contain repository metadata.
        raise HTTPException(502, detail={"code": "github_access_denied", "message": "GitHub rejected the configured token or permission"})
    if response.status_code == 422:
        raise HTTPException(400, detail={"code": "github_validation_error", "message": "GitHub rejected the requested issue data"})
    if response.status_code == 204:
        return None
    if response.is_error:
        raise HTTPException(502, detail={"code": "github_error", "message": f"GitHub API returned HTTP {response.status_code}"})
    try:
        return response.json()
    except ValueError:
        return None


def _labels(issue: dict) -> list[str]:
    return [x["name"] if isinstance(x, dict) else str(x) for x in issue.get("labels", [])]


def _task(issue: dict) -> dict:
    labels = _labels(issue)
    status = next((x.split(":", 1)[1] for x in labels if x in STATUS_LABELS), "backlog")
    priority = next((x.split(":", 1)[1] for x in labels if x in PRIORITY_LABELS), None)
    task_type = next((x.split(":", 1)[1] for x in labels if x in TYPE_LABELS), None)
    agent = next((x.split(":", 1)[1] for x in labels if x in AGENT_LABELS), None)
    return {
        "number": issue["number"], "title": issue.get("title", ""), "body": issue.get("body") or "",
        "state": issue.get("state", "open"), "status": status, "labels": labels,
        "priority": priority, "type": task_type,
        "agent": agent, "assignees": [x.get("login", "") for x in issue.get("assignees", [])],
        "milestone": (issue.get("milestone") or {}).get("title"),
        "created_at": issue["created_at"], "updated_at": issue["updated_at"],
        "closed_at": issue.get("closed_at"), "html_url": issue["html_url"],
        "pull_request_url": (issue.get("pull_request") or {}).get("html_url"),
    }


def _comment(comment: dict, kind: str | None = None) -> dict:
    return {"id": comment["id"], "body": comment.get("body") or "", "kind": kind,
            "author": (comment.get("user") or {}).get("login", "unknown"),
            "created_at": comment["created_at"], "updated_at": comment.get("updated_at", comment["created_at"]),
            "html_url": comment.get("html_url", "")}


class CreateTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=256)
    body: str = Field(min_length=1, max_length=65536)
    type: Literal["architecture", "feature", "bug", "chore", "docs", "research"]
    priority: Literal["p0", "p1", "p2", "p3"]
    status: Literal["backlog", "ready"]
    agent: Literal["codex", "human", "chatgpt"] | None = None
    extra_labels: list[str] = Field(default_factory=list)


class UpdateTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=256)
    body: str | None = Field(default=None, max_length=65536)
    status: Literal["backlog", "ready", "in-progress", "blocked", "review", "done"] | None = None
    priority: Literal["p0", "p1", "p2", "p3"] | None = None
    type: Literal["architecture", "feature", "bug", "chore", "docs", "research"] | None = None
    agent: Literal["codex", "human", "chatgpt"] | None = None
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)


class CommentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=65536)
    kind: Literal["progress", "handoff", "question", "review", "blocker"] = "progress"


def _page_cursor(cursor: str | None) -> int:
    if not cursor:
        return 1
    try:
        page = int(base64.urlsafe_b64decode(cursor.encode() + b"==").decode())
        if page < 1 or page > 10000:
            raise ValueError
        return page
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(400, detail={"code": "invalid_cursor", "message": "Invalid pagination cursor"})


def _cursor(page: int, has_more: bool) -> str | None:
    return base64.urlsafe_b64encode(str(page + 1).encode()).decode().rstrip("=") if has_more else None


@router.get("/v1/health", include_in_schema=False)
async def health():
    try:
        owner, repo = _repo()
        # A valid, cheap GitHub call: `GET /repos/{owner}/{repo}` with a
        # trailing slash (from path="") answers 404, which read as degraded.
        await _gh("GET", "issues", params={"per_page": 1, "page": 1})
        return {"status": "ok", "github": "ok", "checked_at": datetime.now(timezone.utc).isoformat()}
    except Exception:
        return {"status": "degraded", "github": "unavailable", "checked_at": datetime.now(timezone.utc).isoformat()}


@router.get("/v1/tasks", include_in_schema=False)
async def list_tasks(status: str | None = None, label: list[str] = Query(default=[]), state: Literal["open", "closed", "all"] = "open",
                     updated_since: datetime | None = None, limit: int = Query(30, ge=1, le=100), cursor: str | None = None):
    page = _page_cursor(cursor)
    params: dict[str, Any] = {"state": state, "per_page": limit, "page": page, "sort": "updated", "direction": "desc"}
    if updated_since:
        params["since"] = updated_since.astimezone(timezone.utc).isoformat()
    issues = await _gh("GET", "issues", params=params)
    tasks = []
    for issue in issues:
        if "pull_request" in issue:
            continue
        task = _task(issue)
        if status and task["status"] != status:
            continue
        if not set(label).issubset(set(task["labels"])):
            continue
        tasks.append(task)
    return {"items": tasks, "next_cursor": _cursor(page, len(issues) == limit)}


@router.post("/v1/tasks", status_code=201, include_in_schema=False)
async def create_task(payload: CreateTask):
    labels = [f"status:{payload.status}", f"type:{payload.type}", f"priority:{payload.priority}"]
    if payload.agent:
        labels.append(f"agent:{payload.agent}")
    reserved_prefixes = ("status:", "type:", "priority:", "agent:")
    if any(x.startswith(reserved_prefixes) for x in payload.extra_labels):
        raise HTTPException(400, detail={"code": "reserved_label_namespace", "message": "Use typed fields for status/type/priority/agent labels"})
    labels.extend(payload.extra_labels)
    if len(set(labels)) != len(labels):
        raise HTTPException(400, detail={"code": "duplicate_labels", "message": "Duplicate labels supplied"})
    issue = await _gh("POST", "issues", json={"title": payload.title, "body": payload.body, "labels": labels})
    return _task(issue)


@router.get("/v1/tasks/next", include_in_schema=False)
async def next_task():
    issues = await _gh("GET", "issues", params={"state": "open", "labels": "status:ready,agent:codex", "per_page": 100, "sort": "created", "direction": "asc"})
    candidates = [_task(x) for x in issues if "pull_request" not in x]
    rank = {"p0": 0, "p1": 1, "p2": 2, "p3": 3, None: 4}
    candidates.sort(key=lambda x: (rank.get(x["priority"], 4), x["created_at"], x["number"]))
    return {"task": candidates[0] if candidates else None}


@router.get("/v1/tasks/{number}", include_in_schema=False)
async def get_task(number: int):
    issue = await _gh("GET", f"issues/{number}")
    if "pull_request" in issue:
        raise HTTPException(404, detail={"code": "not_found", "message": "Issue not found"})
    return _task(issue)


@router.patch("/v1/tasks/{number}", include_in_schema=False)
async def update_task(number: int, payload: UpdateTask):
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, detail={"code": "empty_update", "message": "At least one field is required"})
    issue = await _gh("GET", f"issues/{number}")
    if "pull_request" in issue:
        raise HTTPException(404, detail={"code": "not_found", "message": "Issue not found"})
    labels = _labels(issue)
    for field, namespace in (("status", "status:"), ("priority", "priority:"), ("type", "type:"), ("agent", "agent:")):
        if field in changes:
            labels = [x for x in labels if not x.startswith(namespace)]
            value = changes[field]
            if value is not None:
                labels.append(f"{namespace}{value}")
    reserved_prefixes = ("status:", "type:", "priority:", "agent:")
    if any(x.startswith(reserved_prefixes) for x in changes.get("remove_labels", []) + changes.get("add_labels", [])):
        raise HTTPException(400, detail={"code": "reserved_label_namespace", "message": "Use typed fields for status/type/priority/agent labels"})
    labels = [x for x in labels if x not in changes.get("remove_labels", [])]
    labels.extend(x for x in changes.get("add_labels", []) if x not in labels)
    for namespace in reserved_prefixes:
        if sum(1 for x in labels if x.startswith(namespace)) > 1:
            raise HTTPException(409, detail={"code": "label_invariant_violation", "message": f"Issue has multiple labels in {namespace} namespace"})
    if "status:done" in labels and "status" not in changes:
        # Existing inconsistent issues are not silently auto-closed by unrelated edits.
        pass
    new_status = next((x.split(":", 1)[1] for x in labels if x in STATUS_LABELS), None)
    if new_status == "done":
        state = "closed"
    elif "status" in changes:
        state = "open"
    else:
        state = issue["state"]
    body = {"labels": labels, "state": state}
    if "title" in changes and changes["title"] is not None:
        body["title"] = changes["title"]
    if "body" in changes and changes["body"] is not None:
        body["body"] = changes["body"]
    updated = await _gh("PATCH", f"issues/{number}", json=body)
    return _task(updated)


@router.get("/v1/tasks/{number}/comments", include_in_schema=False)
async def list_comments(number: int, since: datetime | None = None, limit: int = Query(50, ge=1, le=100)):
    await _gh("GET", f"issues/{number}")
    params: dict[str, Any] = {"per_page": limit, "page": 1}
    if since:
        params["since"] = since.astimezone(timezone.utc).isoformat()
    comments = await _gh("GET", f"issues/{number}/comments", params=params)
    return {"items": [_comment(x) for x in comments]}


@router.post("/v1/tasks/{number}/comments", status_code=201, include_in_schema=False)
async def add_comment(number: int, payload: CommentInput):
    await _gh("GET", f"issues/{number}")
    body = f"<!-- agent-gateway-kind:{payload.kind} -->\n\n{payload.body}"
    created = await _gh("POST", f"issues/{number}/comments", json={"body": body})
    result = _comment(created, payload.kind)
    result["body"] = payload.body
    return result


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


@router.get("/v1/reports/daily", include_in_schema=False)
async def daily_report(date_value: date | None = Query(default=None, alias="date"), timezone_name: str = Query("Europe/Budapest", alias="timezone"),
                       include_unchanged_open_tasks: bool = True):
    try:
        tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        raise HTTPException(400, detail={"code": "invalid_timezone", "message": "Unknown IANA timezone"})
    local_date = date_value or (datetime.now(tz).date() - timedelta(days=1))
    start = datetime.combine(local_date, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(local_date + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)
    # Search updated issues over a padded interval; filter actual events by the exact half-open UTC window.
    issues = await _gh("GET", "issues", params={"state": "all", "since": (start - timedelta(days=1)).isoformat(), "per_page": 100, "page": 1, "sort": "updated", "direction": "desc"})
    events: list[dict] = []
    touched: dict[int, dict] = {}
    notes = ["Issue search is limited to the first 100 candidate issues; paginate/extend for larger repositories.",
             "GitHub issue updated_at is not a complete audit log; title/body edits may not be represented in the timeline."]
    for issue in issues:
        if "pull_request" in issue:
            continue
        num = issue["number"]
        comments = await _gh("GET", f"issues/{num}/comments", params={"since": start.isoformat(), "per_page": 100, "page": 1})
        issue_has_event = False
        for c in comments:
            created = _parse_dt(c["created_at"])
            if start <= created < end:
                raw = c.get("body") or ""
                kind = None
                if raw.startswith("<!-- agent-gateway-kind:"):
                    kind = raw.split("-->", 1)[0].split(":", 1)[-1].strip()
                    raw = raw.split("-->", 1)[-1].lstrip()
                events.append({"occurred_at": c["created_at"], "issue_number": num, "event": "commented", "actor": (c.get("user") or {}).get("login", "unknown"),
                               "detail": {"kind": kind}, "comment": {**_comment(c, kind), "body": raw}})
                issue_has_event = True
        timeline = await _gh("GET", f"issues/{num}/timeline", params={"per_page": 100, "page": 1})
        for ev in timeline:
            stamp = ev.get("created_at") or ev.get("submitted_at")
            if not stamp:
                continue
            occurred = _parse_dt(stamp)
            if start <= occurred < end:
                actor = (ev.get("actor") or ev.get("user") or {}).get("login", "unknown")
                events.append({"occurred_at": stamp, "issue_number": num, "event": ev.get("event", ev.get("state", "updated")), "actor": actor,
                               "detail": {k: v for k, v in ev.items() if k not in {"actor", "user", "url", "html_url"}}})
                issue_has_event = True
        if issue_has_event:
            touched[num] = _task(issue)
    events.sort(key=lambda x: (x["occurred_at"], x["issue_number"]))
    completed = sum(1 for x in touched.values() if x["status"] == "done")
    blocked = sum(1 for x in touched.values() if x["status"] == "blocked")
    unchanged = []
    if include_unchanged_open_tasks:
        open_issues = await _gh("GET", "issues", params={"state": "open", "per_page": 100, "page": 1, "sort": "updated", "direction": "desc"})
        unchanged = [_task(x) for x in open_issues if "pull_request" not in x and x["number"] not in touched]
    return {"date": local_date.isoformat(), "timezone": timezone_name, "from": start.isoformat(), "to": end.isoformat(),
            "summary": {"comments": sum(1 for x in events if x["event"] == "commented"), "events": len(events), "completed": completed, "blocked": blocked},
            "events": events, "touched_tasks": list(touched.values()), "unchanged_open_tasks": unchanged,
            "coverage": {"complete": False, "notes": notes}}


@router.get("/v1/repository/files/{path:path}", include_in_schema=False)
async def get_repository_file(path: str, ref: str | None = None):
    from urllib.parse import quote
    normalized = path.strip("/")
    if not normalized or ".." in normalized.split("/") or normalized.startswith("."):
        raise HTTPException(400, detail={"code": "invalid_path", "message": "Invalid repository path"})
    owner, repo = _repo()
    branch = ref or GITHUB_DEFAULT_BRANCH
    encoded_path = quote(normalized, safe="/")
    result = await _gh("GET", f"contents/{encoded_path}", params={"ref": branch})
    if result.get("type") != "file":
        raise HTTPException(400, detail={"code": "not_a_file", "message": "Path does not refer to a file"})
    size = int(result.get("size", 0))
    max_size = MAX_FILE_BYTES
    if size > max_size:
        raise HTTPException(413, detail={"code": "file_too_large", "message": f"File exceeds {max_size} byte limit"})
    import base64 as b64
    content = b64.b64decode(result.get("content", "")).decode("utf-8", errors="strict")
    return {"path": normalized, "ref": branch, "sha": result["sha"], "encoding": "utf-8", "content": content,
            "size": size, "html_url": result.get("html_url")}
