import asyncio
import html
import json
import os
import re
import sys
import logging
import secrets
import subprocess
import time
from urllib.parse import parse_qs

# 处理路径包围
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 全局日志配置，确保后台任务输出不被吞掉
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from sse_starlette.sse import EventSourceResponse

from utils.event_bus import vib_bus
from core.gsd_orchestrator import GsdOrchestrator
from utils.ast_graph_generator import GraphifyASTGenerator
from utils.metrics_collector import get_prometheus_metrics, get_prometheus_content_type  # [C-2]
from core.lifecycle import EngineLifecycle
from audit.trace import new_trace_id

app = FastAPI(
    title="GSD Vibe Coding Console",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

ENGINE_LIFECYCLE = EngineLifecycle()
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MAX_DOC_CHARS = 60000


def _load_local_console_env() -> None:
    env_path = os.path.join(PROJECT_ROOT, ".env.local")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if not key.startswith("GSD_CONSOLE_"):
                continue
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


_load_local_console_env()

CONSOLE_HOST = os.environ.get("GSD_CONSOLE_HOST", "127.0.0.1")
CONSOLE_PORT = int(os.environ.get("GSD_CONSOLE_PORT", "8999"))
CONSOLE_COOKIE_NAME = "gsd_console_token"
CONSOLE_AUTH_ENABLED = os.environ.get("GSD_CONSOLE_AUTH", "1").lower() not in {"0", "false", "no", "off"}


def _validate_console_token(raw_token: str) -> str:
    token = raw_token.strip()
    placeholders = {
        "replace_with_local_console_token",
        "replace-with-the-random-token-generated-above",
        "changeme",
    }
    if not token or token.lower() in placeholders or len(token) < 32:
        raise ValueError(
            "GSD_CONSOLE_TOKEN must be a non-placeholder value of at least 32 characters; "
            "generate one with: python -c 'import secrets; print(secrets.token_urlsafe(32))'"
        )
    return token


if CONSOLE_AUTH_ENABLED:
    try:
        CONSOLE_AUTH_TOKEN = _validate_console_token(os.environ.get("GSD_CONSOLE_TOKEN", ""))
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
else:
    CONSOLE_AUTH_TOKEN = os.environ.get("GSD_CONSOLE_TOKEN", "")


def _normalize_board_stage(stage: str | None) -> str:
    value = str(stage or "BOOT").upper()
    aliases = {
        "INITIALIZING": "BOOT",
        "TEST_WRITING": "EVALUATING",
        "TESTING": "EVALUATING",
        "FAILED": "INVESTIGATING",
        "FAILURE": "INVESTIGATING",
        "SWARM_FAILED": "INVESTIGATING",
        "SHIPPED": "DONE",
        "SWARM_END": "DONE",
    }
    value = aliases.get(value, value)
    return value if value in {"BOOT", "GRAPHIFY", "PLANNING", "NEGOTIATING", "BUILDING", "EVALUATING", "INVESTIGATING", "DONE"} else "BOOT"


def _agent_from_message(message: str) -> str:
    match = re.search(r"\[Role-([^\]]+)\]", message or "")
    if match:
        return match.group(1)
    markers = [
        ("[SwarmSupervisor]", "Swarm_Supervisor"),
        ("[GSD-Orchestrator]", "Global_Orchestrator"),
        ("[VibeClient]", "VibeDrive_LLM_Connector"),
        ("[VibeDrive]", "VibeDrive_LLM_Connector"),
        ("[VibeExecutor]", "VibeExecutor_CodePatcher"),
        ("[Evaluator]", "Quality_Guard_Evaluator"),
    ]
    for marker, agent in markers:
        if marker in (message or ""):
            return agent
    return ""


class TaskBoardState:
    """服务端权威任务看板快照，避免浏览器 localStorage 成为真相源。"""

    def __init__(self):
        self.projects: dict[str, dict] = {}

    def _project_id(self, name: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip() or "未分组").strip("-").lower()
        return f"P-{safe or 'default'}"

    def _ensure_project(self, name: str) -> tuple[str, dict]:
        project_name = str(name or "未分组")
        project_id = self._project_id(project_name)
        project = self.projects.setdefault(
            project_id,
            {"name": project_name, "status": "active", "tasks": {}, "logs": [], "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"), "completedAt": None},
        )
        project["name"] = project_name
        project["status"] = "active"
        return project_id, project

    def register_task(self, project_name: str, task_id: str, prompt: str = "") -> None:
        _, project = self._ensure_project(project_name)
        task = project["tasks"].setdefault(str(task_id), {"stage": "BOOT", "score": None, "status": "running", "logs": [], "prompt": ""})
        task["stage"] = _normalize_board_stage(task.get("stage"))
        if task.get("status") not in {"done", "error"}:
            task["status"] = "running"
        if prompt:
            task["prompt"] = prompt[:4000]

    def apply_event(self, payload: dict) -> None:
        if (payload.get("data") or {}).get("type") == "telemetry":
            return
        task_id = str(payload.get("task_id") or "SYS")
        project_name = str(payload.get("project") or "未分组")
        message = str(payload.get("message") or "")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        event_type = str(payload.get("type") or "event")
        ts = str(payload.get("timestamp") or "--")

        _, project = self._ensure_project(project_name)
        task = project["tasks"].setdefault(task_id, {"stage": "BOOT", "score": None, "status": "running", "logs": [], "prompt": ""})
        task.setdefault("logs", [])

        if data.get("stage"):
            task["stage"] = _normalize_board_stage(data.get("stage"))
        stage = _normalize_board_stage(task.get("stage"))
        if data.get("phase_focus"):
            task["phase"] = str(data.get("phase_focus"))
        agent = _agent_from_message(message)
        if agent:
            task["current_agent"] = agent

        numeric_score = None
        if data.get("score") is not None:
            try:
                numeric_score = float(data.get("score"))
                task["score"] = int(numeric_score) if numeric_score.is_integer() else numeric_score
            except (TypeError, ValueError):
                task["score"] = None

        state = str(data.get("state") or "").lower()
        if stage == "DONE":
            task["status"] = "done"
        elif stage == "INVESTIGATING" or state in {"error", "rollback"}:
            task["status"] = "error"
        elif numeric_score is not None and numeric_score > 0 and task.get("status") != "error":
            task["status"] = "done"
            task["stage"] = "DONE"
        elif task.get("status") not in {"done", "error"}:
            task["status"] = "running"

        log_type = "system" if event_type == "status" else "normal"
        if task.get("status") == "done":
            log_type = "success"
        elif task.get("status") == "error" or state in {"error", "rollback"}:
            log_type = "error"
        if message and not any(l.get("ts") == ts and l.get("msg") == message for l in task["logs"][-20:]):
            task["logs"].append({"ts": ts, "msg": message, "type": log_type})
            task["logs"] = task["logs"][-50:]
        project["logs"].append({"ts": ts, "msg": f"[{task_id}] {message}", "type": log_type})
        project["logs"] = project["logs"][-50:]

    def mark_open_tasks_stale(self, reason: str = "engine_idle") -> None:
        ts = time.strftime("%H:%M:%S")
        for project in self.projects.values():
            for task_id, task in (project.get("tasks") or {}).items():
                if task.get("status") == "running":
                    task["status"] = "stale"
                    task["score"] = None
                    msg = f"后端执行器已待机，但任务未收到 DONE/ERROR 终态；已标记为未收敛。reason={reason}"
                    task.setdefault("logs", []).append({"ts": ts, "msg": msg, "type": "warning"})
                    task["logs"] = task["logs"][-50:]
                    project.setdefault("logs", []).append({"ts": ts, "msg": f"[{task_id}] {msg}", "type": "warning"})
                    project["logs"] = project["logs"][-50:]

    def clear(self) -> None:
        self.projects.clear()

    def snapshot(self) -> dict:
        total = done = running = fail = stale = 0
        for project in self.projects.values():
            for task in (project.get("tasks") or {}).values():
                total += 1
                if task.get("status") == "done":
                    done += 1
                elif task.get("status") == "error":
                    fail += 1
                elif task.get("status") == "stale":
                    stale += 1
                elif task.get("status") == "running":
                    running += 1
        return {"projects": self.projects, "bound": "__auto__", "stats": {"total": total, "done": done, "running": running, "fail": fail, "stale": stale}}


TASK_BOARD = TaskBoardState()
vib_bus.add_listener(TASK_BOARD.apply_event)

try:
    import psutil
except ImportError:  # pragma: no cover - optional local telemetry dependency
    psutil = None


def _parse_cors_origins() -> list[str]:
    raw = os.environ.get("GSD_CONSOLE_CORS_ORIGINS", "")
    if raw.strip():
        return [origin.strip() for origin in raw.split(",") if origin.strip()]
    return [f"http://127.0.0.1:{CONSOLE_PORT}", f"http://localhost:{CONSOLE_PORT}"]


def _extract_bearer_token(value: str | None) -> str:
    if not value:
        return ""
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _request_console_token(request: Request) -> str:
    return (
        _extract_bearer_token(request.headers.get("authorization"))
        or request.headers.get("x-gsd-console-token", "").strip()
        or request.cookies.get(CONSOLE_COOKIE_NAME, "").strip()
    )


def _set_console_cookie(response: Response) -> Response:
    if CONSOLE_AUTH_ENABLED:
        response.set_cookie(
            CONSOLE_COOKIE_NAME,
            CONSOLE_AUTH_TOKEN,
            httponly=True,
            samesite="strict",
            secure=False,
        )
    return response


def _console_login_page(error: str = "") -> str:
    error_html = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>GSD Console Login</title>
  <style>
    body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; background: #0b1020; color: #e7ecff; font-family: system-ui, sans-serif; }}
    main {{ width: min(92vw, 28rem); padding: 2rem; border: 1px solid #33416a; border-radius: 1rem; background: #121a30; }}
    label, input, button {{ display: block; width: 100%; box-sizing: border-box; }}
    input {{ margin: .6rem 0 1rem; padding: .8rem; border: 1px solid #52628f; border-radius: .5rem; background: #090f20; color: inherit; }}
    button {{ padding: .8rem; border: 0; border-radius: .5rem; background: #6c8cff; color: #081027; font-weight: 700; cursor: pointer; }}
    .error {{ color: #ff9b9b; }}
    .hint {{ color: #aab5d4; font-size: .9rem; }}
  </style>
</head>
<body>
  <main>
    <h1>GSD Console</h1>
    <p class="hint">输入本机 <code>GSD_CONSOLE_TOKEN</code> 建立 HttpOnly 会话。</p>
    {error_html}
    <form method="post" action="/auth" autocomplete="off">
      <label for="token">Console token</label>
      <input id="token" name="token" type="password" required autofocus autocomplete="current-password">
      <button type="submit">进入控制台</button>
    </form>
  </main>
</body>
</html>"""


async def require_console_auth(request: Request) -> None:
    if not CONSOLE_AUTH_ENABLED:
        return
    candidate = _request_console_token(request)
    if not candidate or not secrets.compare_digest(candidate, CONSOLE_AUTH_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid GSD console token",
        )


def _set_engine_state(
    status: str,
    active_tasks: int = 0,
    last_error: str = "",
    reason: str = "",
    recovery_reason: str = "",
    trace_id: str = "",
    task_id: str = "",
):
    ENGINE_LIFECYCLE.transition(
        status,
        active_tasks=active_tasks,
        last_error=last_error,
        reason=reason,
        recovery_reason=recovery_reason,
        trace_id=trace_id,
        task_id=task_id,
    )
    if status != "RUNNING" and active_tasks == 0:
        TASK_BOARD.mark_open_tasks_stale(reason=reason or status.lower())


def _system_cpu_percent() -> float | None:
    if psutil:
        return round(float(psutil.cpu_percent(interval=0.0)), 1)
    try:
        load_1m = os.getloadavg()[0]
        cpu_count = os.cpu_count() or 1
        return round(min(100.0, (load_1m / cpu_count) * 100), 1)
    except (AttributeError, OSError):
        return None


def _system_memory_gb() -> tuple[float | None, float | None]:
    if psutil:
        memory = psutil.virtual_memory()
        gb = 1024 ** 3
        return round(memory.used / gb, 1), round(memory.total / gb, 1)
    return None, None


def _runtime_snapshot() -> dict:
    memory_used_gb, memory_total_gb = _system_memory_gb()
    engine = ENGINE_LIFECYCLE.snapshot()
    return {
        "cpu_percent": _system_cpu_percent(),
        "memory_used_gb": memory_used_gb,
        "memory_total_gb": memory_total_gb,
        "vram_status": "N/A",
        "event_bus": "SYNC",
        "engine": engine,
        "timestamp": time.time(),
    }


def _read_json_file(path: str, fallback: dict) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        return payload if isinstance(payload, dict) else fallback
    except (OSError, json.JSONDecodeError):
        return fallback


def _project_registry_records() -> list[dict]:
    registry_path = os.path.join(PROJECT_ROOT, "project_registry.json")
    payload = _read_json_file(registry_path, {"projects": []})
    projects = payload.get("projects", [])
    return [p for p in projects if isinstance(p, dict)]


def _resolve_registered_project(project_name: str) -> dict | None:
    normalized = project_name.strip().lower()
    for project in _project_registry_records():
        name = str(project.get("name", "")).strip()
        if name.lower() == normalized:
            path = os.path.abspath(os.path.expanduser(str(project.get("path", ""))))
            if os.path.isdir(path):
                return {**project, "name": name, "path": path}
    return None


def _is_git_worktree(path: str) -> bool:
    """Accept normal repositories and linked worktrees, whose .git is a file."""
    return os.path.exists(os.path.join(path, ".git"))


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read(MAX_DOC_CHARS)
    except (OSError, UnicodeDecodeError):
        return ""


def _first_existing_doc(project_path: str, candidates: list[str]) -> tuple[str, str]:
    project_realpath = os.path.realpath(project_path)
    for rel_path in candidates:
        path = os.path.join(project_path, rel_path)
        doc_realpath = os.path.realpath(path)
        try:
            if os.path.commonpath([project_realpath, doc_realpath]) != project_realpath:
                continue
        except ValueError:
            continue
        if os.path.isfile(path):
            text = _read_text(path)
            if text.strip():
                return rel_path, text
    return "", ""


def _clean_markdown_label(text: str) -> str:
    text = re.sub(r"^\s*(?:[-*]|\d+[.)])\s+", "", text.strip())
    text = re.sub(r"^\[(?:x|X|\s|-)\]\s+", "", text)
    text = text.replace("**", "").replace("__", "").strip()
    return text.strip(" -—:：")


def _summarize_markdown(text: str, max_len: int = 360) -> str:
    parts: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("|") or line in {"---", "***"}:
            continue
        if line.startswith("```"):
            break
        parts.append(_clean_markdown_label(line))
        if len(" ".join(parts)) >= max_len:
            break
    summary = " ".join(p for p in parts if p)
    return summary[:max_len]


def _status_from_checkbox(mark: str) -> str:
    return "done" if mark.lower() == "x" else "planned"


def _priority_from_heading(heading: str, fallback: str = "P2") -> str:
    match = re.search(r"\b(P[0-3])\b", heading, re.IGNORECASE)
    return match.group(1).upper() if match else fallback


def _extract_features(*texts: str) -> list[dict]:
    features: list[dict] = []
    priority = "P2"
    seen: set[str] = set()
    for text in texts:
        for raw_line in text.splitlines():
            line = raw_line.strip()
            heading = re.match(r"^#{2,5}\s+(.+)$", line)
            if heading:
                priority = _priority_from_heading(_clean_markdown_label(heading.group(1)), priority)
                continue
            item = re.match(r"^(?:[-*]|\d+[.)])\s+\[([xX\s-])\]\s+(.+)$", line)
            if not item:
                continue
            name = _clean_markdown_label(item.group(2))
            if not name or name in seen or name.startswith("IAM "):
                continue
            seen.add(name)
            features.append(
                {
                    "id": f"F{len(features) + 1}",
                    "name": name,
                    "priority": priority,
                    "status": _status_from_checkbox(item.group(1)),
                }
            )
            if len(features) >= 18:
                return features
    return features


def _extract_sprints(roadmap_text: str, features: list[dict]) -> list[dict]:
    sections: list[dict] = []
    current: dict | None = None
    for raw_line in roadmap_text.splitlines():
        line = raw_line.strip()
        heading = re.match(r"^#{2,4}\s+(.+)$", line)
        if heading:
            title = _clean_markdown_label(heading.group(1))
            current = {"title": title, "tasks": []}
            sections.append(current)
            continue
        item = re.match(r"^(?:[-*]|\d+[.)])\s+\[([xX\s-])\]\s+(.+)$", line)
        if item and current is not None:
            current["tasks"].append(
                {
                    "name": _clean_markdown_label(item.group(2)),
                    "status": _status_from_checkbox(item.group(1)),
                    "notes": _priority_from_heading(current["title"]),
                }
            )

    sprints: list[dict] = []
    for section in sections:
        tasks = [t for t in section.get("tasks", []) if t.get("name")]
        if not tasks:
            continue
        done_count = len([t for t in tasks if t["status"] == "done"])
        total_count = len(tasks)
        status_value = "done" if done_count == total_count else "in_progress" if done_count else "planned"
        sprints.append(
            {
                "number": len(sprints) + 1,
                "title": section["title"],
                "status": status_value,
                "done_count": done_count,
                "total_count": total_count,
                "tasks": tasks,
            }
        )

    if not sprints and features:
        done_count = len([f for f in features if f["status"] == "done"])
        sprints.append(
            {
                "number": 1,
                "title": "Roadmap Backlog",
                "status": "done" if done_count == len(features) else "in_progress" if done_count else "planned",
                "done_count": done_count,
                "total_count": len(features),
                "tasks": [{"name": f["name"], "status": f["status"], "notes": f["priority"]} for f in features],
            }
        )
    return sprints[:10]


def _extract_current_phase_numbers(plan_text: str) -> set[int]:
    focus = re.search(r"当前\s*Phase\s*焦点(.+?)(?:\n#{2,}|\Z)", plan_text, re.IGNORECASE | re.DOTALL)
    if not focus:
        return set()
    return {int(num) for num in re.findall(r"Phase\s*(\d+)", focus.group(1), re.IGNORECASE)}


def _extract_phases(plan_text: str) -> tuple[list[dict], int]:
    phases: list[dict] = []
    current_phase: dict | None = None
    focus_numbers = _extract_current_phase_numbers(plan_text)
    for raw_line in plan_text.splitlines():
        line = raw_line.strip()
        cleaned = _clean_markdown_label(line.lstrip("#").strip())
        phase_match = re.match(r"Phase\s*(\d+)\s*[:：-]\s*(.+)$", cleaned, re.IGNORECASE)
        if phase_match:
            number = int(phase_match.group(1))
            current_phase = {"number": number, "title": phase_match.group(2).strip(), "acceptance": ""}
            phases.append(current_phase)
            continue
        if current_phase and "验收条件" in line:
            _, _, acceptance = line.partition("：")
            current_phase["acceptance"] = _clean_markdown_label(acceptance or line)

    if not phases:
        return [], 0

    first_focus = min(focus_numbers) if focus_numbers else phases[0]["number"]
    for phase in phases:
        if phase["number"] in focus_numbers or (not focus_numbers and phase["number"] == first_focus):
            phase["status"] = "in_progress"
        elif phase["number"] < first_focus:
            phase["status"] = "done"
        else:
            phase["status"] = "planned"
    return phases, first_focus


def _git_recent_commits(project_path: str) -> list[str]:
    try:
        result = subprocess.run(
            ["git", "-C", project_path, "log", "--oneline", "-8"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _build_project_docs_payload(project: dict) -> dict:
    project_path = project["path"]
    roadmap_rel, roadmap_raw = _first_existing_doc(
        project_path,
        ["ROADMAP.md", "roadmap.md", "Roadmap.md", "docs/ROADMAP.md", "docs/roadmap.md"],
    )
    plan_rel, plan_raw = _first_existing_doc(project_path, ["plan.md", "PLAN.md", "docs/plan.md", "docs/PLAN.md"])
    prd_rel, prd_raw = _first_existing_doc(
        project_path,
        ["prd.md", "PRD.md", "docs/prd.md", "docs/PRD.md", "spec.md", "SPEC.md", "docs/SPEC.md", "README.md"],
    )

    features = _extract_features(roadmap_raw, prd_raw)
    sprints = _extract_sprints(roadmap_raw, features)
    phases, current_phase = _extract_phases(plan_raw or prd_raw)
    docs = [
        {"kind": kind, "path": rel_path}
        for kind, rel_path in (("roadmap", roadmap_rel), ("plan", plan_rel), ("prd", prd_rel))
        if rel_path
    ]

    return {
        "project": project["name"],
        "description": project.get("description", ""),
        "project_path": project_path,
        "docs": docs,
        "roadmap_raw": roadmap_raw,
        "plan_raw": plan_raw,
        "prd_raw": prd_raw,
        "prd_summary": _summarize_markdown(prd_raw or roadmap_raw),
        "features": features,
        "sprints": sprints,
        "phases": phases,
        "git_progress": {
            "current_phase": current_phase,
            "recent_commits": _git_recent_commits(project_path),
        },
    }

# 默认只允许本机控制台来源；其他 IDE/项目需要显式配置 GSD_CONSOLE_CORS_ORIGINS。
app.add_middleware(
    CORSMiddleware,
    allow_origins=_parse_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-GSD-Console-Token"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'",
    )
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    if request.url.path in {"/", "/auth"}:
        response.headers.setdefault("Cache-Control", "no-store")
    return response

# 挂载 WebUI 界面 (我们要建立在 src/static 下)
STATIC_DIR = os.path.join(os.path.dirname(__file__), "../static")
os.makedirs(STATIC_DIR, exist_ok=True)
# 正式挂载静态文件服务，确保 CSS/JS 能被浏览器加载
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/")
async def get_dashboard(request: Request):
    if CONSOLE_AUTH_ENABLED:
        candidate = _request_console_token(request)
        if not candidate or not secrets.compare_digest(candidate, CONSOLE_AUTH_TOKEN):
            return HTMLResponse(content=_console_login_page(), status_code=status.HTTP_401_UNAUTHORIZED)
    dashboard_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(dashboard_path):
        with open(dashboard_path, "r", encoding="utf-8") as f:
            return _set_console_cookie(HTMLResponse(content=f.read()))
    return _set_console_cookie(HTMLResponse(content="<h1>大屏文件未部署</h1>"))


@app.post("/auth")
async def create_console_session(request: Request):
    if not CONSOLE_AUTH_ENABLED:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    body = await request.body()
    if len(body) > 8192:
        return HTMLResponse(
            content=_console_login_page("Token 请求过大。"),
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )
    form = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    candidate = (form.get("token") or [""])[0]
    if not candidate or not secrets.compare_digest(candidate, CONSOLE_AUTH_TOKEN):
        return HTMLResponse(
            content=_console_login_page("Token 无效。"),
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    return _set_console_cookie(RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER))


@app.get("/health")
async def health():
    """Public liveness probe; does not expose engine state or project data."""
    return {"status": "ok"}

@app.post("/api/external_event")
async def external_event_hook(request: Request, _auth: None = Depends(require_console_auth)):
    """Receive status events from an explicitly registered external project."""
    try:
        payload = await request.json()
        task_id = payload.get("task_id", "EXT-000")
        msg = payload.get("message", "外挂讯息")
        data = payload.get("data", {})
        # [V20 HUD升级] 外挂长测试项目统一赋予特别行动名
        project_name = payload.get("project", "external-project")

        # 利用内存总线帮它发到所有的浏览器 SSE 里去，带上工程线归属
        await vib_bus.emit("external_hook", data, msg, task_id=task_id, project=project_name)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@app.get("/metrics")
async def prometheus_metrics(_auth: None = Depends(require_console_auth)):
    """[C-2] Prometheus 指标端点，供 Prometheus Server scrape。"""
    return Response(content=get_prometheus_metrics(), media_type=get_prometheus_content_type())


@app.get("/api/engine/status")
async def engine_status(_auth: None = Depends(require_console_auth)):
    """Lightweight health endpoint used by autopilot and local API probes."""
    return ENGINE_LIFECYCLE.snapshot()


@app.get("/api/runtime")
async def runtime_status(_auth: None = Depends(require_console_auth)):
    """Runtime telemetry for the local HUD side panel."""
    return _runtime_snapshot()


@app.get("/api/board/state")
async def board_state(_auth: None = Depends(require_console_auth)):
    """服务端权威任务看板快照，页面刷新时以此覆盖浏览器缓存。"""
    payload = TASK_BOARD.snapshot()
    payload["engine"] = ENGINE_LIFECYCLE.snapshot()
    payload["source"] = "server"
    payload["timestamp"] = time.time()
    return payload


@app.get("/api/models/openrouter")
async def openrouter_models(_auth: None = Depends(require_console_auth)):
    """Expose the local OpenRouter free-model pool for the HUD without secrets."""
    pool_path = os.path.join(PROJECT_ROOT, "free_model_pool.json")
    if not os.path.exists(pool_path):
        return {"status": "empty", "models": []}
    try:
        with open(pool_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"status": "error", "models": []}
    models = payload.get("models", [])
    safe_models = [
        {
            "id": str(model.get("id", "")),
            "name": str(model.get("name") or model.get("id") or "unknown"),
            "context": model.get("context", 0),
            "score": model.get("score", 0),
        }
        for model in models[:8]
        if isinstance(model, dict)
    ]
    return {"status": "ready" if safe_models else "empty", "models": safe_models}


@app.get("/api/events")
async def events_stream(request: Request, _auth: None = Depends(require_console_auth)):
    """向前端分发的 SSE 数据流，提供实时引擎内部讯息"""
    async def event_generator():
        queue = vib_bus.subscribe(replay=False)
        try:
            while True:
                # 侦听客户端断开连接
                if await request.is_disconnected():
                    break
                # 会被挂起直到拿到新消息
                msg = await queue.get()
                yield {"data": msg}
        except asyncio.CancelledError:
            pass
        finally:
            vib_bus.unsubscribe(queue)

    return EventSourceResponse(event_generator())


@app.post("/api/events/clear")
async def clear_events_history(_auth: None = Depends(require_console_auth)):
    """清空 SSE 历史，避免刷新后把旧看板任务重新灌回前端。"""
    cleared = vib_bus.clear_history()
    TASK_BOARD.clear()
    return {"status": "ok", "cleared": cleared}


from utils.task_splitter import EpicSplitter

@app.post("/api/run")
async def run_mission(
    payload: dict,
    background_tasks: BackgroundTasks,
    _auth: None = Depends(require_console_auth),
):
    """前端点火按钮：向引擎下需求指令，在此打入 US 并发散流机制"""
    prompt = payload.get("prompt", "")
    if not prompt:
        return {"status": "error", "msg": "空的战斗号角？"}
    project_name = str(payload.get("project_name") or "").strip()
    sandbox_reuse = str(payload.get("sandbox_reuse") or "").strip()
    if not project_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="project_name is required and must match project_registry.json",
        )
    registered_project = _resolve_registered_project(project_name)
    if not registered_project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="project is not registered or its path is unavailable",
        )
    if not _is_git_worktree(registered_project["path"]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="registered project must be a Git working tree",
        )

    if sandbox_reuse:
        stories = [{"id": sandbox_reuse, "project": project_name or "未分组", "full_prompt": prompt}]
    else:
        # [V5 注入]：把主帅的一个整块长需求，拆碎为无数个精确的 User Story 工单。
        stories = EpicSplitter.split_epic_to_stories(prompt)
        if project_name:
            for story in stories:
                story["project"] = project_name

    for story in stories:
        TASK_BOARD.register_task(story["project"], story["id"], story.get("full_prompt", ""))

    async def bg_run_swarm():
        # 并发派发：同时为每一个 User Story 发起独立的指挥管道 (Swarm)
        # 网页拿到事件之后就会以这个 task_id 盖出一个专属的 US 任务舱来观测进度。
        trace_id = new_trace_id("api-run")
        _set_engine_state("RUNNING", active_tasks=len(stories), reason="api_run_started", trace_id=trace_id)
        try:
            tasks = []
            for story in stories:
                task_id = story["id"]
                mini_prompt = story["full_prompt"]
                proj_name = story["project"]

                async def single_agent_pipeline(t_id, p_desc, p_name):
                    # 发出带 project 标识的启动开屏信号
                    await vib_bus.emit(
                        "status",
                        {"stage": "BOOT"},
                        f"🔥 # {t_id} 分列核心启动！截取拆分目标：{p_desc[:20]}...",
                        task_id=t_id,
                        project=p_name
                    )

                    workspace = registered_project["path"]

                    loop_engine = GsdOrchestrator(workspace_path=workspace, task_id=t_id, project_name=p_name)
                    # 注：原本此处还有对 orchestrator 内部事件修改以透传 project 的要求，为了简便，
                    # 我们可以让前端对这一个 task_id 记住它的 project 归属！只要 BOOT 的时候发一次即可！
                    try:
                        result = await loop_engine.execute_task(p_desc)
                        if isinstance(result, dict) and result.get("status") == "success":
                            await vib_bus.emit(
                                "status",
                                {"stage": "DONE", "score": result.get("score", 100)},
                                f"✅ {t_id} 已完成，score={result.get('score', 100)}",
                                task_id=t_id,
                                project=p_name,
                            )
                            return {"task_id": t_id, "status": "success"}
                        feedback = result.get("feedback", "任务未收敛") if isinstance(result, dict) else "任务未收敛"
                        await vib_bus.emit(
                            "status",
                            {"stage": "INVESTIGATING", "state": "error", "score": result.get("score", 0) if isinstance(result, dict) else 0},
                            f"🚨 {t_id} 自愈耗尽后仍未通过验收：{feedback[:400]}",
                            task_id=t_id,
                            project=p_name,
                        )
                        return {"task_id": t_id, "status": "failed", "error": feedback[:400]}
                    except Exception as e:
                        await vib_bus.emit("event", {"state": "error"}, f"🚨 {t_id} 管线全盘崩毁：{str(e)}", task_id=t_id, project=p_name)
                        return {"task_id": t_id, "status": "error", "error": str(e)[:400]}

                tasks.append(single_agent_pipeline(task_id, mini_prompt, proj_name))

            # 并行全速跑起来 (Swarm Mode!)
            results = await asyncio.gather(*tasks, return_exceptions=True)
            failures = [r for r in results if isinstance(r, Exception) or (isinstance(r, dict) and r.get("status") != "success")]
            if failures:
                last_error = str(failures[0]) if isinstance(failures[0], Exception) else failures[0].get("error", "task failed")
                _set_engine_state("ERROR", active_tasks=0, last_error=last_error[:400], reason="api_run_completed_with_failures", trace_id=trace_id)
            else:
                _set_engine_state("STANDBY", active_tasks=0, reason="api_run_completed", trace_id=trace_id)
        except Exception as e:
            _set_engine_state("ERROR", active_tasks=0, last_error=str(e), reason="api_run_failed", trace_id=trace_id)
            raise

    background_tasks.add_task(bg_run_swarm)

    return {
        "status": "ok",
        "msg": f"引擎炸裂：已将战役撕裂为 {len(stories)} 路蜂股并发潜行...",
        "pods": [{"id": s["id"], "project": s["project"], "prompt": s.get("full_prompt", "")[:4000]} for s in stories]
    }

@app.get("/graph", response_class=HTMLResponse)
async def serve_ast_graph(_auth: None = Depends(require_console_auth)):
    """V18 物理防线：生成真实验证架构的脑图，用于替代第三方 Graphify 工具。查缺补漏！"""
    root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    generator = GraphifyASTGenerator(root_dir)
    mermaid_payload = generator.generate_mermaid_graph()
    escaped_graph = html.escape(mermaid_payload)

    html_content = f"""
    <!DOCTYPE html>
    <html lang="zh-CN">
    <head>
        <meta charset="UTF-8">
        <title>GSD Vibe Coding — System Graph</title>
        <style>
            body {{ background-color: #121212; color: #00ff00; font-family: 'Inter', monospace; margin: 0; padding: 20px; }}
            h1 {{ border-bottom: 1px solid #333; padding-bottom: 10px; }}
            pre {{ overflow: auto; padding: 16px; border: 1px solid #333; background: #0b0b0b; white-space: pre-wrap; }}
        </style>
    </head>
    <body>
        <h1>🧠 Cloud Team Harness: 知识图谱物理扫描网 (查缺补漏专用)</h1>
        <p>此图表基于当前文件的 AST （抽象语法树）动态扫描提取，请以此校验 Agent 之间的联系与断层盲点。</p>
        <pre>{escaped_graph}</pre>
    </body>
    </html>
    """
    return html_content

@app.post("/api/engine/stop")
async def engine_stop(_auth: None = Depends(require_console_auth)):
    _set_engine_state("STANDBY", active_tasks=0, reason="manual_stop")
    return {"status": "ok", "msg": "Engine stop requested"}


@app.get("/api/free-models")
async def free_models(_auth: None = Depends(require_console_auth)):
    pool_path = os.path.join(PROJECT_ROOT, "free_model_pool.json")
    if not os.path.exists(pool_path):
        return {"models": [], "last_fetched": 0}
    try:
        with open(pool_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"models": [], "last_fetched": 0}


@app.post("/api/free-models/refresh")
async def free_models_refresh(_auth: None = Depends(require_console_auth)):
    return {"status": "accepted", "msg": "Refresh delegated to autopilot daemon"}


@app.get("/api/project-docs/{project_name:path}")
async def project_docs(project_name: str, _auth: None = Depends(require_console_auth)):
    project = _resolve_registered_project(project_name)
    if not project:
        return {"docs": [], "project": project_name, "error": f"Project not registered: {project_name}"}
    return _build_project_docs_payload(project)


@app.get("/api/artifact/{artifact_path:path}")
async def artifact_get(artifact_path: str, _auth: None = Depends(require_console_auth)):
    return {"artifact": artifact_path, "status": "not_found"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=CONSOLE_HOST, port=CONSOLE_PORT)
