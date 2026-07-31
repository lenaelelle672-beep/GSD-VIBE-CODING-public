import json
import os
import re
import sys

import pytest
from fastapi.testclient import TestClient


os.environ.setdefault("GSD_CONSOLE_TOKEN", "test-only-console-token-0123456789abcdef")


ROOT = os.path.join(os.path.dirname(__file__), "..")
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)


@pytest.fixture(scope="module")
def console_module():
    from api import console_app

    return console_app


@pytest.fixture()
def console_client(console_module):
    console_module.vib_bus.history.clear()
    console_module.TASK_BOARD.clear()
    client = TestClient(console_module.app)
    yield client
    console_module.vib_bus.history.clear()
    console_module.TASK_BOARD.clear()


@pytest.fixture()
def auth_headers(console_module):
    return {"Authorization": f"Bearer {console_module.CONSOLE_AUTH_TOKEN}"}


@pytest.fixture()
def auth_cookie(console_module):
    return {console_module.CONSOLE_COOKIE_NAME: console_module.CONSOLE_AUTH_TOKEN}


def test_health_endpoint_is_public(console_client):
    response = console_client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_console_token_validation_rejects_placeholder(console_module):
    with pytest.raises(ValueError):
        console_module._validate_console_token("replace_with_local_console_token")
    with pytest.raises(ValueError):
        console_module._validate_console_token("too-short")


@pytest.mark.browser
def test_dashboard_rejects_missing_token(console_client):
    response = console_client.get("/")

    assert response.status_code == 401
    assert "GSD Console Login" in response.text
    assert "gsd_console_token" not in response.cookies


@pytest.mark.browser
def test_dashboard_login_sets_http_only_cookie(console_module, console_client):
    response = console_client.post(
        "/auth",
        data={"token": console_module.CONSOLE_AUTH_TOKEN},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "gsd_console_token" in response.cookies
    assert "HttpOnly" in response.headers["set-cookie"]

    dashboard = console_client.get("/")
    assert dashboard.status_code == 200
    assert "mission-prompt" in dashboard.text


@pytest.mark.browser
def test_dashboard_serves_hud_shell(console_client, auth_headers):
    response = console_client.get("/", headers=auth_headers)

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "GSD Project Intelligence" in response.text or "GSD Intelligence" in response.text
    assert "mission-prompt" in response.text
    assert "/static/app.js" in response.text
    assert "gsd_console_token" in response.cookies
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert "cdn.jsdelivr.net" not in response.text
    assert re.search(r"\son[a-z]+\s*=", response.text, re.IGNORECASE) is None


@pytest.mark.browser
def test_static_assets_are_served(console_client):
    script_response = console_client.get("/static/app.js")
    style_response = console_client.get("/static/style.css")

    assert script_response.status_code == 200
    assert "GSD Enterprise Agent Companion HUD" in script_response.text or "connectSSE" in script_response.text
    assert style_response.status_code == 200
    assert "text/css" in style_response.headers["content-type"]
    assert re.search(r"\son[a-z]+\s*=\s*['\"`]", script_response.text, re.IGNORECASE) is None


@pytest.mark.integration
def test_external_event_endpoint_rejects_missing_token(console_client):
    response = console_client.post("/api/external_event", json={"task_id": "SMOKE-001"})

    assert response.status_code == 401


@pytest.mark.integration
def test_external_event_endpoint_accepts_valid_payload(console_client, auth_headers):
    response = console_client.post(
        "/api/external_event",
        headers=auth_headers,
        json={
            "task_id": "SMOKE-001",
            "message": "smoke event",
            "project": "GAI smoke",
            "data": {"score": 1},
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.integration
def test_run_endpoint_respects_project_and_sandbox_reuse(console_module, console_client, auth_headers, tmp_path, monkeypatch):
    captured = {}
    project_dir = tmp_path / "demo-project"
    project_dir.mkdir()
    (project_dir / ".git").mkdir()
    (tmp_path / "project_registry.json").write_text(
        json.dumps({"projects": [{"name": "demo-project", "path": str(project_dir)}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(console_module, "PROJECT_ROOT", str(tmp_path))

    class DummyLifecycle:
        def transition(self, status, **kwargs):
            captured["engine_status"] = status

        def snapshot(self):
            return {"status": captured.get("engine_status", "STANDBY"), "active_tasks": 0, "events": []}

    monkeypatch.setattr(console_module, "ENGINE_LIFECYCLE", DummyLifecycle())

    async def fake_execute_task(self, prompt):
        captured["task_id"] = self.task_id
        captured["prompt"] = prompt
        captured["workspace_path"] = self.workspace_path
        captured["project_name"] = self.project_name
        return {"status": "success", "score": 91, "feedback": "ok", "ac_results": []}

    monkeypatch.setattr(console_module.GsdOrchestrator, "execute_task", fake_execute_task)

    response = console_client.post(
        "/api/run",
        headers=auth_headers,
        json={"prompt": "重试示例项目任务", "project_name": "demo-project", "sandbox_reuse": "US-777"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["pods"] == [{"id": "US-777", "project": "demo-project", "prompt": "重试示例项目任务"}]
    assert captured["task_id"] == "US-777"
    assert captured["prompt"] == "重试示例项目任务"
    assert captured["workspace_path"] == str(project_dir)
    assert captured["project_name"] == "demo-project"


@pytest.mark.integration
def test_run_endpoint_rejects_unregistered_project(console_module, console_client, auth_headers, tmp_path, monkeypatch):
    (tmp_path / "project_registry.json").write_text('{"projects": []}', encoding="utf-8")
    monkeypatch.setattr(console_module, "PROJECT_ROOT", str(tmp_path))

    response = console_client.post(
        "/api/run",
        headers=auth_headers,
        json={"prompt": "safe task", "project_name": "unknown-project"},
    )

    assert response.status_code == 404
    assert not list(tmp_path.glob("**/sandbox_swarm_*"))


@pytest.mark.integration
def test_run_endpoint_rejects_non_git_project(console_module, console_client, auth_headers, tmp_path, monkeypatch):
    project_dir = tmp_path / "plain-directory"
    project_dir.mkdir()
    (tmp_path / "project_registry.json").write_text(
        json.dumps({"projects": [{"name": "plain", "path": str(project_dir)}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(console_module, "PROJECT_ROOT", str(tmp_path))

    response = console_client.post(
        "/api/run",
        headers=auth_headers,
        json={"prompt": "safe task", "project_name": "plain"},
    )

    assert response.status_code == 400


@pytest.mark.integration
def test_engine_status_endpoint_rejects_missing_token(console_client):
    response = console_client.get("/api/engine/status")

    assert response.status_code == 401


@pytest.mark.integration
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/events"),
        ("get", "/api/runtime"),
        ("get", "/api/board/state"),
        ("get", "/api/models/openrouter"),
        ("get", "/api/project-docs/demo-project"),
        ("get", "/metrics"),
        ("get", "/graph"),
        ("post", "/api/run"),
        ("post", "/api/events/clear"),
    ],
)
def test_protected_console_endpoints_reject_missing_token(console_client, method, path):
    request = getattr(console_client, method)
    kwargs = {"json": {"prompt": "smoke"}} if method == "post" else {}

    response = request(path, **kwargs)

    assert response.status_code == 401


@pytest.mark.integration
def test_events_clear_endpoint_clears_sse_history(console_module, console_client, auth_headers):
    console_module.vib_bus.history.clear()
    console_module.TASK_BOARD.clear()

    response = console_client.post(
        "/api/external_event",
        headers=auth_headers,
        json={"task_id": "SMOKE-CLEAR", "message": "clear me", "project": "smoke", "data": {}},
    )
    assert response.status_code == 200
    assert len(console_module.vib_bus.history) == 1
    assert console_module.TASK_BOARD.snapshot()["stats"]["total"] == 1

    clear_response = console_client.post("/api/events/clear", headers=auth_headers)

    assert clear_response.status_code == 200
    assert clear_response.json() == {"status": "ok", "cleared": 1}
    assert console_module.vib_bus.history == []
    assert console_module.TASK_BOARD.snapshot()["stats"]["total"] == 0


@pytest.mark.integration
def test_board_state_tracks_task_terminal_status(console_client, auth_headers):
    response = console_client.post(
        "/api/external_event",
        headers=auth_headers,
        json={
            "task_id": "BOARD-001",
            "message": "[Role-ManualVerifier] done",
            "project": "demo-project",
            "data": {"stage": "DONE", "score": 88, "phase_focus": "P3"},
        },
    )
    assert response.status_code == 200

    board = console_client.get("/api/board/state", headers=auth_headers).json()

    assert board["source"] == "server"
    project = next(iter(board["projects"].values()))
    task = project["tasks"]["BOARD-001"]
    assert task["status"] == "done"
    assert task["stage"] == "DONE"
    assert task["score"] == 88
    assert task["phase"] == "P3"


@pytest.mark.integration
def test_board_state_marks_running_tasks_stale_when_engine_idles(console_module, console_client, auth_headers):
    console_module.TASK_BOARD.register_task("demo-project", "BOARD-STALE", "validate")

    console_module._set_engine_state("STANDBY", active_tasks=0, reason="test_idle")

    board = console_client.get("/api/board/state", headers=auth_headers).json()
    project = next(iter(board["projects"].values()))
    task = project["tasks"]["BOARD-STALE"]
    assert task["status"] == "stale"
    assert board["stats"]["stale"] == 1


@pytest.mark.integration
def test_engine_status_endpoint_reports_standby(console_client, auth_headers):
    response = console_client.get("/api/engine/status", headers=auth_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "STANDBY"
    assert payload["active_tasks"] == 0
    assert "updated_at" in payload
    assert "recovery_reason" in payload
    assert "trace_id" in payload
    assert "events" in payload


@pytest.mark.integration
def test_engine_status_accepts_console_cookie(console_client, auth_cookie):
    for name, value in auth_cookie.items():
        console_client.cookies.set(name, value)
    response = console_client.get("/api/engine/status")

    assert response.status_code == 200
    assert response.json()["status"] == "STANDBY"


@pytest.mark.integration
def test_runtime_endpoint_accepts_bearer_token(console_client, auth_headers):
    response = console_client.get("/api/runtime", headers=auth_headers)

    assert response.status_code == 200
    payload = response.json()
    assert "cpu_percent" in payload
    assert "memory_used_gb" in payload
    assert payload["vram_status"] == "N/A"
    assert payload["event_bus"] == "SYNC"
    assert payload["engine"]["status"] == "STANDBY"


@pytest.mark.integration
def test_metrics_endpoint_accepts_bearer_token(console_client, auth_headers):
    response = console_client.get("/metrics", headers=auth_headers)

    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]


@pytest.mark.integration
def test_openrouter_models_endpoint_accepts_bearer_token(console_client, auth_headers):
    response = console_client.get("/api/models/openrouter", headers=auth_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] in {"ready", "empty", "error"}
    assert isinstance(payload["models"], list)


@pytest.mark.integration
def test_project_docs_endpoint_reads_registered_docs(console_module, console_client, auth_headers, tmp_path, monkeypatch):
    project_dir = tmp_path / "demo"
    project_dir.mkdir()
    (project_dir / "ROADMAP.md").write_text(
        "# Demo Roadmap\n\n"
        "## Sprint 1\n"
        "- [x] Customer search\n"
        "- [ ] Notification flow\n",
        encoding="utf-8",
    )
    (project_dir / "plan.md").write_text(
        "# Plan\n\n"
        "## Phase Breakdown\n"
        "### **Phase 1: Context setup**\n"
        "- **验收条件**：Context is available\n"
        "### **Phase 2: Guard rails**\n"
        "- **验收条件**：Unauthorized access is blocked\n"
        "## 当前 Phase 焦点\n"
        "> Phase 1\n",
        encoding="utf-8",
    )
    (project_dir / "spec.md").write_text("# PRD\n\nDemo project requirements.", encoding="utf-8")
    (tmp_path / "project_registry.json").write_text(
        json.dumps({"projects": [{"name": "demo", "path": str(project_dir)}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(console_module, "PROJECT_ROOT", str(tmp_path))

    response = console_client.get("/api/project-docs/demo", headers=auth_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["project"] == "demo"
    assert payload["roadmap_raw"].startswith("# Demo Roadmap")
    assert payload["features"][0]["name"] == "Customer search"
    assert payload["sprints"][0]["done_count"] == 1
    assert payload["phases"][0]["status"] == "in_progress"
    assert payload["git_progress"]["current_phase"] == 1


@pytest.mark.integration
def test_project_docs_endpoint_rejects_symlinked_docs_outside_project(
    console_module, console_client, auth_headers, tmp_path, monkeypatch
):
    project_dir = tmp_path / "demo"
    project_dir.mkdir()
    outside_doc = tmp_path / "outside-roadmap.md"
    outside_doc.write_text("# Outside\n\n- [x] should not be read\n", encoding="utf-8")
    try:
        os.symlink(outside_doc, project_dir / "ROADMAP.md")
    except (AttributeError, OSError):
        pytest.skip("symlink creation is not supported in this environment")
    (tmp_path / "project_registry.json").write_text(
        json.dumps({"projects": [{"name": "demo", "path": str(project_dir)}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(console_module, "PROJECT_ROOT", str(tmp_path))

    response = console_client.get("/api/project-docs/demo", headers=auth_headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["roadmap_raw"] == ""
    assert payload["docs"] == []


@pytest.mark.integration
def test_cors_allows_configured_local_origin(console_client, auth_headers):
    response = console_client.get(
        "/api/engine/status",
        headers={**auth_headers, "Origin": "http://localhost:8999"},
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:8999"


@pytest.mark.integration
def test_cors_does_not_allow_unconfigured_origin(console_client, auth_headers):
    response = console_client.get(
        "/api/engine/status",
        headers={**auth_headers, "Origin": "http://evil.example"},
    )

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
