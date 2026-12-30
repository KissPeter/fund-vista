"""Live-HTTP tests for the restored tiny backend and the agent gateway.

Real HTTP against an in-process uvicorn thread (module scope, one server).
The GitHub boundary (``agent_gateway._gh``) is stubbed per test with an
in-memory fake; the funds-proxy upstream client (``backend.main.http_client``)
is swapped for an ``httpx.MockTransport``. Everything runs offline.

Manual / @live follow-ups (not runnable hermetically):
- live proxy round-trips against kh.hu / erstemarket.hu / frankfurter.app;
- live ``POST /v1/tasks`` against the real KissPeter/premium-hosting label
  set (the labels were pre-created by hand via the gh CLI).
"""

from __future__ import annotations

import ast
import asyncio
import base64
import inspect
import re
import socket
import threading
import time
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
import uvicorn
from fastapi import HTTPException

from backend.agent_gateway import BASE_PATH
from backend.agent_gateway import agent_gateway as gw

TEST_PAT = "ghp_test_pat"
NOW = "2026-03-29T12:00:00Z"
# Pristine base class: patching gw.httpx.AsyncClient mutates the shared httpx
# module, so a second patch inside one test would otherwise chain classes.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _issue(
    number: int,
    *,
    title: str = "Task",
    body: str | None = "Body",
    state: str = "open",
    labels: tuple[str, ...] = (),
    created: str = NOW,
    pull_request: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": label} for label in labels],
        "assignees": [],
        "milestone": None,
        "created_at": created,
        "updated_at": created,
        "closed_at": NOW if state == "closed" else None,
        "html_url": f"https://github.com/KissPeter/premium-hosting/issues/{number}",
    }
    if pull_request:
        data["pull_request"] = {"html_url": f"https://github.com/KissPeter/premium-hosting/pull/{number}"}
    return data


def _comment(cid: int, body: str, *, author: str = "tester") -> dict[str, Any]:
    return {
        "id": cid,
        "body": body,
        "user": {"login": author},
        "created_at": NOW,
        "updated_at": NOW,
        "html_url": f"https://github.com/KissPeter/premium-hosting/issues/1#issuecomment-{cid}",
    }


class FakeGitHub:
    """In-memory GitHub Issues/Contents API, shaped like the real responses."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.timelines: dict[int, list[dict[str, Any]]] = {}
        self.files: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[tuple[str, str, dict[str, Any], Any]] = []

    def add_issue(self, data: dict[str, Any]) -> dict[str, Any]:
        self.issues[data["number"]] = data
        self.comments[data["number"]] = []
        return data

    @staticmethod
    def _label_names(data: dict[str, Any]) -> set[str]:
        return {
            label["name"] if isinstance(label, dict) else str(label)
            for label in data.get("labels", [])
        }

    async def gh(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> Any:
        self.calls.append((method, path, dict(params or {}), json))
        clean = path.lstrip("/")
        if method == "GET" and clean == "":
            return {"full_name": "KissPeter/premium-hosting"}
        if method == "GET" and clean == "issues":
            state = params.get("state", "open")
            wanted = [x for x in params.get("labels", "").split(",") if x]
            items = [d for d in self.issues.values() if state == "all" or d["state"] == state]
            if wanted:
                items = [d for d in items if set(wanted).issubset(self._label_names(d))]
            items.sort(key=lambda d: (_parse(d["created_at"]), d["number"]))
            page = int(params.get("page", 1))
            per_page = int(params.get("per_page", 30))
            return items[(page - 1) * per_page:page * per_page]
        if method == "POST" and clean == "issues":
            number = max(self.issues, default=0) + 1
            data = _issue(number, title=json["title"], body=json.get("body") or "", labels=tuple(json.get("labels") or []))
            return self.add_issue(data)
        match = re.fullmatch(r"issues/(\d+)", clean)
        if match:
            number = int(match.group(1))
            data = self.issues.get(number)
            if data is None:
                raise HTTPException(404, detail={"code": "not_found", "message": "GitHub resource not found"})
            if method == "PATCH":
                if "labels" in json:
                    data["labels"] = [{"name": x} for x in json["labels"]]
                if "state" in json:
                    data["state"] = json["state"]
                    data["closed_at"] = NOW if json["state"] == "closed" else None
                if "title" in json:
                    data["title"] = json["title"]
                if "body" in json:
                    data["body"] = json["body"]
            return data
        match = re.fullmatch(r"issues/(\d+)/comments", clean)
        if match:
            number = int(match.group(1))
            if number not in self.issues:
                raise HTTPException(404, detail={"code": "not_found", "message": "GitHub resource not found"})
            if method == "POST":
                created = _comment(1000 + sum(len(v) for v in self.comments.values()), json["body"])
                self.comments[number].append(created)
                return created
            return self.comments[number]
        match = re.fullmatch(r"issues/(\d+)/timeline", clean)
        if match:
            return self.timelines.get(int(match.group(1)), [])
        if clean.startswith("contents/"):
            got = self.files.get((params.get("ref") or "main", unquote(clean[len("contents/"):])))
            if got is None:
                raise HTTPException(404, detail={"code": "not_found", "message": "GitHub resource not found"})
            return got
        raise AssertionError(f"unexpected GitHub call: {method} {path}")


def _parse(value: str):
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _b64(page: int) -> str:
    return base64.urlsafe_b64encode(str(page).encode()).decode().rstrip("=")


@pytest.fixture(scope="module")
def live():
    """Real HTTP: in-process uvicorn on a socket (module scope, one server)."""
    # Dead-port Redis BEFORE importing backend.main: a developer's local
    # redis-server on 6379 would otherwise cache proxy responses across runs.
    import os

    os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"
    from backend.main import app as full_app

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(full_app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30.0
    with httpx.Client(timeout=2.0) as probe:
        while time.time() < deadline:
            try:
                if probe.get(f"{base}/healthz").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        else:
            server.should_exit = True
            thread.join(timeout=5)
            raise RuntimeError("live server never became healthy")
    yield base
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """Only GITHUB_TOKEN is a real setting; decoy repo/token envs are absent."""
    monkeypatch.setenv("GITHUB_TOKEN", TEST_PAT)
    for name in (
        "GITHUB_OWNER", "GITHUB_REPO", "GITHUB_DEFAULT_BRANCH",
        "AGENT_GATEWAY_READ_TOKENS", "AGENT_GATEWAY_AGENT_TOKENS",
        "AGENT_GATEWAY_ADMIN_TOKENS", "AGENT_GATEWAY_MAX_FILE_BYTES",
    ):
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture
def fake(monkeypatch) -> FakeGitHub:
    f = FakeGitHub()
    monkeypatch.setattr(gw, "_gh", f.gh)
    return f


@pytest.fixture
def client(live):
    with httpx.Client(base_url=live, timeout=10.0) as c:
        yield c


# ---------------------------------------------------------------------------
# Restored funds proxy
# ---------------------------------------------------------------------------


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_proxy_unknown_prefix_is_404(client):
    resp = client.get("/nope/v1/whatever")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Unknown upstream prefix"


def test_proxy_forwards_to_upstream_with_cors(client, monkeypatch):
    captured: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, content=b'{"rates": {"EUR": 1}}', headers={"content-type": "application/json"})

    import backend.main as bm

    monkeypatch.setattr(
        bm, "http_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=httpx.Timeout(5.0)),
    )
    # CORS response headers are only stamped when the request carries Origin
    # (as a real browser does).
    resp = client.get("/fxapi/latest?base=HUF", headers={"Origin": "http://localhost:8080"})
    assert resp.status_code == 200
    assert resp.json() == {"rates": {"EUR": 1}}
    assert str(captured["request"].url) == "https://api.frankfurter.app/latest?base=HUF"
    assert resp.headers["x-cache"] == "MISS"
    assert "access-control-allow-origin" in resp.headers


def test_proxy_upstream_failure_is_502(client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    import backend.main as bm

    monkeypatch.setattr(
        bm, "http_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=httpx.Timeout(5.0)),
    )
    resp = client.get("/fxapi/latest")
    assert resp.status_code == 502


# ---------------------------------------------------------------------------
# Gateway mounting: hidden from OpenAPI/Swagger/ReDoc, wins over the proxy
# ---------------------------------------------------------------------------


def test_mount_serves_gateway_before_catch_all_proxy(client, fake):
    resp = client.get(f"{BASE_PATH}/v1/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    # The proxy would answer its own 404 for an unknown prefix - the gateway
    # mount had to be registered before it.
    resp = client.get("/definitely-unknown-prefix/v1/health")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Unknown upstream prefix"


@pytest.mark.parametrize(
    "path",
    ["/openapi.json", "/docs", "/redoc", f"{BASE_PATH}/openapi.json", f"{BASE_PATH}/docs", f"{BASE_PATH}/redoc"],
)
def test_gateway_hidden_from_parent_and_sub_documentation(client, path):
    resp = client.get(path)
    assert resp.status_code in (200, 404)
    if resp.status_code == 200:
        assert "ddaac7b8-a965-4bdd-8b65-907bd08f4dbb" not in resp.text


def test_parent_openapi_excludes_gateway_paths(client):
    schema = client.get("/openapi.json").json()
    assert not any("ddaac7b8-a965-4bdd-8b65-907bd08f4dbb" in p or "tasks" in p for p in schema["paths"])


def test_caller_tokens_are_not_required_and_decoy_env_is_ignored(client, fake, monkeypatch):
    monkeypatch.setenv("AGENT_GATEWAY_ADMIN_TOKENS", "admin-secret")
    fake.add_issue(_issue(1, labels=("status:ready", "type:bug", "priority:p1")))
    bare = client.get(f"{BASE_PATH}/v1/tasks")
    bogus = client.get(
        f"{BASE_PATH}/v1/tasks",
        headers={"Authorization": "Bearer not-a-configured-token"},
    )
    assert bare.status_code == bogus.status_code == 200
    assert [t["number"] for t in bogus.json()["items"]] == [1]


# ---------------------------------------------------------------------------
# Gateway task endpoints (equivalence classes + boundaries, one per test)
# ---------------------------------------------------------------------------


def _seed_list_data(fake: FakeGitHub) -> None:
    fake.add_issue(_issue(1, labels=("status:ready", "type:bug", "priority:p1")))
    fake.add_issue(_issue(2, pull_request=True, labels=("status:ready",)))
    fake.add_issue(_issue(3, state="closed", labels=("status:done",)))
    fake.add_issue(_issue(4, labels=("status:backlog",)))


def test_list_tasks_default_open_excludes_closed_and_pull_requests(client, fake):
    _seed_list_data(fake)
    data = client.get(f"{BASE_PATH}/v1/tasks").json()
    assert [t["number"] for t in data["items"]] == [1, 4]
    task = data["items"][0]
    assert (task["status"], task["type"], task["priority"]) == ("ready", "bug", "p1")


def test_list_tasks_state_and_filters(client, fake):
    _seed_list_data(fake)
    assert [t["number"] for t in client.get(f"{BASE_PATH}/v1/tasks", params={"state": "closed"}).json()["items"]] == [3]
    assert [t["number"] for t in client.get(f"{BASE_PATH}/v1/tasks", params={"status": "ready"}).json()["items"]] == [1]
    assert [t["number"] for t in client.get(f"{BASE_PATH}/v1/tasks", params={"label": "type:bug"}).json()["items"]] == [1]
    assert client.get(f"{BASE_PATH}/v1/tasks", params={"state": "invalid"}).status_code == 422


@pytest.mark.parametrize("limit,expected", [(0, 422), (1, 200), (100, 200), (101, 422)])
def test_list_tasks_limit_boundaries(client, fake, limit, expected):
    _seed_list_data(fake)
    assert client.get(f"{BASE_PATH}/v1/tasks", params={"limit": limit}).status_code == expected


@pytest.mark.parametrize("cursor", ["!!!", _b64(0), _b64(10001), "abcd"])
def test_list_tasks_invalid_cursors(client, fake, cursor):
    _seed_list_data(fake)
    resp = client.get(f"{BASE_PATH}/v1/tasks", params={"cursor": cursor})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "invalid_cursor"


def _create_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": "New task", "body": "Do it", "type": "feature",
        "priority": "p2", "status": "ready", "agent": "codex",
        "extra_labels": ["area:citymap"],
    }
    payload.update(overrides)
    return payload


def test_create_task_builds_labels(client, fake):
    resp = client.post(f"{BASE_PATH}/v1/tasks", json=_create_payload())
    assert resp.status_code == 201
    assert set(resp.json()["labels"]) == {
        "status:ready", "type:feature", "priority:p2", "agent:codex", "area:citymap",
    }


@pytest.mark.parametrize("title,expected", [("", 422), ("x", 201), ("x" * 256, 201), ("x" * 257, 422)])
def test_create_task_title_boundaries(client, fake, title, expected):
    assert client.post(f"{BASE_PATH}/v1/tasks", json=_create_payload(title=title)).status_code == expected


@pytest.mark.parametrize(
    "field,value",
    [("type", "unknown"), ("priority", "p4"), ("status", "in-progress"), ("agent", "robot"), ("bogus", 1)],
)
def test_create_task_invalid_fields(client, fake, field, value):
    assert client.post(f"{BASE_PATH}/v1/tasks", json=_create_payload(**{field: value})).status_code == 422


@pytest.mark.parametrize("label", ["status:ready", "type:bug", "priority:p0", "agent:codex"])
def test_create_task_reserved_label_namespaces(client, fake, label):
    resp = client.post(f"{BASE_PATH}/v1/tasks", json=_create_payload(extra_labels=[label]))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "reserved_label_namespace"


def test_create_task_duplicate_labels(client, fake):
    resp = client.post(f"{BASE_PATH}/v1/tasks", json=_create_payload(extra_labels=["x", "x"]))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "duplicate_labels"


def test_next_task_orders_by_priority_then_creation(client, fake):
    fake.add_issue(_issue(1, labels=("status:ready", "agent:codex", "priority:p1"), created="2026-03-29T10:00:00Z"))
    fake.add_issue(_issue(2, labels=("status:ready", "agent:codex", "priority:p0"), created="2026-03-30T10:00:00Z"))
    fake.add_issue(_issue(3, labels=("status:ready", "agent:codex", "priority:p0"), created="2026-03-29T10:00:00Z"))
    fake.add_issue(_issue(4, labels=("status:ready",)))
    resp = client.get(f"{BASE_PATH}/v1/tasks/next")
    assert resp.status_code == 200
    assert resp.json()["task"]["number"] == 3


def test_next_task_empty_returns_null(client, fake):
    assert client.get(f"{BASE_PATH}/v1/tasks/next").json() == {"task": None}


def test_get_task_and_missing(client, fake):
    fake.add_issue(_issue(5))
    assert client.get(f"{BASE_PATH}/v1/tasks/5").json()["number"] == 5
    assert client.get(f"{BASE_PATH}/v1/tasks/999").status_code == 404
    fake.add_issue(_issue(6, pull_request=True))
    assert client.get(f"{BASE_PATH}/v1/tasks/6").status_code == 404


def test_update_task_status_done_closes_and_reopens(client, fake):
    fake.add_issue(_issue(5, labels=("status:ready", "type:bug")))
    resp = client.patch(f"{BASE_PATH}/v1/tasks/5", json={"status": "done"})
    assert resp.json()["state"] == "closed"
    assert set(resp.json()["labels"]) == {"status:done", "type:bug"}
    resp = client.patch(f"{BASE_PATH}/v1/tasks/5", json={"status": "ready"})
    assert resp.json()["state"] == "open"


def test_update_task_empty_update(client, fake):
    fake.add_issue(_issue(5, labels=("status:ready",)))
    resp = client.patch(f"{BASE_PATH}/v1/tasks/5", json={})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "empty_update"


def test_update_task_reserved_namespace_and_missing(client, fake):
    fake.add_issue(_issue(5, labels=("status:ready", "type:bug")))
    resp = client.patch(f"{BASE_PATH}/v1/tasks/5", json={"add_labels": ["status:review"]})
    assert resp.status_code == 400
    assert client.patch(f"{BASE_PATH}/v1/tasks/999", json={"title": "x"}).status_code == 404


def test_comments_roundtrip(client, fake):
    fake.add_issue(_issue(5))
    resp = client.post(f"{BASE_PATH}/v1/tasks/5/comments", json={"body": "Progress!", "kind": "handoff"})
    assert resp.status_code == 201
    assert resp.json()["kind"] == "handoff"
    assert fake.calls[-1][3]["body"].startswith("<!-- agent-gateway-kind:handoff -->")
    items = client.get(f"{BASE_PATH}/v1/tasks/5/comments").json()["items"]
    assert len(items) == 1


def test_add_comment_validation(client, fake):
    fake.add_issue(_issue(5))
    assert client.post(f"{BASE_PATH}/v1/tasks/5/comments", json={"body": ""}).status_code == 422
    assert client.post(f"{BASE_PATH}/v1/tasks/5/comments", json={"body": "Hi", "kind": "bogus"}).status_code == 422
    assert client.post(f"{BASE_PATH}/v1/tasks/999/comments", json={"body": "Hi"}).status_code == 404


# ---------------------------------------------------------------------------
# Repository file endpoint
# ---------------------------------------------------------------------------


def _seed_files(fake: FakeGitHub) -> None:
    fake.files[("main", "docs/readme.txt")] = {
        "type": "file", "size": 2, "sha": "abc123", "content": "aGk=",
        "html_url": "https://github.com/KissPeter/premium-hosting/blob/main/docs/readme.txt",
    }
    fake.files[("main", "docs/big.txt")] = {
        "type": "file", "size": gw.MAX_FILE_BYTES, "sha": "abc", "content": "aGk=", "html_url": "u",
    }
    fake.files[("main", "docs/huge.txt")] = {
        "type": "file", "size": gw.MAX_FILE_BYTES + 1, "sha": "abc", "content": "aGk=", "html_url": "u",
    }


def test_get_repository_file_default_branch_is_main(client, fake, monkeypatch):
    _seed_files(fake)
    monkeypatch.setenv("GITHUB_DEFAULT_BRANCH", "evil-branch")
    data = client.get(f"{BASE_PATH}/v1/repository/files/docs/readme.txt").json()
    assert data == {
        "path": "docs/readme.txt", "ref": "main", "sha": "abc123",
        "encoding": "utf-8", "content": "hi", "size": 2,
        "html_url": "https://github.com/KissPeter/premium-hosting/blob/main/docs/readme.txt",
    }
    assert fake.calls[-1][2] == {"ref": "main"}


def test_get_repository_file_size_boundary(client, fake):
    _seed_files(fake)
    assert client.get(f"{BASE_PATH}/v1/repository/files/docs/big.txt").status_code == 200
    resp = client.get(f"{BASE_PATH}/v1/repository/files/docs/huge.txt")
    assert resp.status_code == 413
    assert resp.json()["detail"]["code"] == "file_too_large"


@pytest.mark.parametrize("path", ["%2E%2E/secret", "a/%2E%2E/b", ".github/workflows/ci.yml"])
def test_get_repository_file_rejects_traversal_and_hidden_paths(client, fake, path):
    resp = client.get(f"{BASE_PATH}/v1/repository/files/{path}")
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "invalid_path"


def test_get_repository_file_missing(client, fake):
    _seed_files(fake)
    assert client.get(f"{BASE_PATH}/v1/repository/files/docs/nope.txt").status_code == 404


# ---------------------------------------------------------------------------
# _gh unit tests: GitHub transport, PAT auth, status mapping (MockTransport)
# ---------------------------------------------------------------------------


def _run_real_gh(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int = 200,
    body: bytes = b'{"ok": true}',
    content_type: str = "application/json",
    transport_exc: Exception | None = None,
    token: str | None = TEST_PAT,
):
    captured: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        if transport_exc is not None:
            raise transport_exc
        return httpx.Response(status, content=body, headers={"content-type": content_type})

    class _Client(_REAL_ASYNC_CLIENT):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx.MockTransport(handler), timeout=httpx.Timeout(5.0))

    monkeypatch.setattr(gw.httpx, "AsyncClient", _Client)
    if token is None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    result, exc = None, None
    try:
        result = asyncio.run(gw._gh("GET", "/issues/5", params={"page": "2"}))
    except HTTPException as e:
        exc = e
    return result, exc, captured.get("request")


def test_gh_builds_repo_url_and_sends_pat_headers(monkeypatch):
    monkeypatch.setenv("GITHUB_OWNER", "evil")
    monkeypatch.setenv("GITHUB_REPO", "evil")
    result, exc, request = _run_real_gh(monkeypatch)
    assert exc is None
    assert result == {"ok": True}
    assert str(request.url) == "https://api.github.com/repos/KissPeter/premium-hosting/issues/5?page=2"
    assert request.headers["authorization"] == f"Bearer {TEST_PAT}"
    assert request.headers["x-github-api-version"] == "2022-11-28"


def test_gh_204_and_non_json(monkeypatch):
    result, exc, _ = _run_real_gh(monkeypatch, status=204, body=b"")
    assert (result, exc) == (None, None)
    result, exc, _ = _run_real_gh(monkeypatch, body=b"<html>", content_type="text/html")
    assert (result, exc) == (None, None)


def test_gh_404_maps_to_not_found(monkeypatch):
    _, exc, _ = _run_real_gh(monkeypatch, status=404, body=b'{"secret": "repo metadata"}')
    assert (exc.status_code, exc.detail) == (404, {"code": "not_found", "message": "GitHub resource not found"})


@pytest.mark.parametrize("status", [401, 403])
def test_gh_auth_rejection_maps_to_502(monkeypatch, status):
    _, exc, _ = _run_real_gh(monkeypatch, status=status)
    assert (exc.status_code, exc.detail["code"]) == (502, "github_access_denied")


def test_gh_422_maps_to_400(monkeypatch):
    _, exc, _ = _run_real_gh(monkeypatch, status=422)
    assert (exc.status_code, exc.detail["code"]) == (400, "github_validation_error")


def test_gh_500_maps_to_502(monkeypatch):
    _, exc, _ = _run_real_gh(monkeypatch, status=500)
    assert (exc.status_code, exc.detail["code"]) == (502, "github_error")


def test_gh_transport_error_maps_to_502(monkeypatch):
    _, exc, _ = _run_real_gh(
        monkeypatch,
        transport_exc=httpx.ConnectError("boom", request=httpx.Request("GET", "https://api.github.com/")),
    )
    assert (exc.status_code, exc.detail["code"]) == (502, "github_unreachable")


def test_gh_missing_token_raises_without_any_request(monkeypatch):
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        _run_real_gh(monkeypatch, token=None)


# ---------------------------------------------------------------------------
# Environment contract: only GITHUB_TOKEN may be read
# ---------------------------------------------------------------------------


def test_only_github_token_is_read_from_environment():
    source = inspect.getsource(gw)
    assert "AGENT_GATEWAY_" not in source
    tree = ast.parse(source)
    getenv_sites = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "getenv" and isinstance(n.func.value, ast.Name) and n.func.value.id == "os"
    ]
    # The single os.getenv site is _required_env's dynamic lookup; its callers
    # must name GITHUB_TOKEN and nothing else. No os.environ access at all.
    assert len(getenv_sites) == 1
    named = [
        n.args[0].value for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_required_env"
        and n.args and isinstance(n.args[0], ast.Constant)
    ]
    assert set(named) == {"GITHUB_TOKEN"}
    assert not any(isinstance(n, ast.Attribute) and n.attr == "environ" for n in ast.walk(tree))
