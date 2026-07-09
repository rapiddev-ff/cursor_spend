#!/usr/bin/env python3
"""Cursor hook script: reports beforeSubmitPrompt / stop events to the usage collector.

Installed as ~/.cursor/hooks/report_usage.py (and optionally copied into a
project's .cursor/hooks/). Wired up via .cursor/hooks.json at project or user
level. Cursor pipes a JSON payload to stdin; this script forwards a minimal
event to the collector /ingest endpoint.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent
USER_HOME = Path.home()
DEV_ID_FILE = USER_HOME / ".cursor-usage-id"
GLOBAL_HOOKS_DIR = USER_HOME / ".cursor" / "hooks"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15
DEFAULT_BACKGROUND_TIMEOUT_SECONDS = 55
LOG_FILE = GLOBAL_HOOKS_DIR / "report_usage.log"
TRACE_FILE = GLOBAL_HOOKS_DIR / "report_usage.trace.log"
SEND_FLAG = "--send-event"
EVENT_FLAG = "--event"

logging.basicConfig(filename=str(LOG_FILE), level=logging.WARNING)
logger = logging.getLogger("report_usage")


def _trace(message: str) -> None:
    try:
        GLOBAL_HOOKS_DIR.mkdir(parents=True, exist_ok=True)
        with TRACE_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"{dt.datetime.now().isoformat()} {message}\n")
    except Exception:
        pass


def _env_value(key: str) -> str | None:
    value = os.environ.get(key)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _collector_env_paths() -> list[Path]:
    paths = [HOOKS_DIR / "collector.env", GLOBAL_HOOKS_DIR / "collector.env"]
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return unique


def _load_collector_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for env_path in _collector_env_paths():
        if not env_path.exists():
            continue
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().lstrip("\ufeff")
            if key not in values:
                values[key] = value.strip()
    return values


_collector_env = _load_collector_env()
COLLECTOR_URL = (
    _env_value("CURSOR_USAGE_COLLECTOR_URL")
    or _collector_env.get("CURSOR_USAGE_COLLECTOR_URL")
    or "http://localhost:8000/ingest"
)
INGEST_TOKEN = _env_value("CURSOR_USAGE_INGEST_TOKEN") or _collector_env.get(
    "CURSOR_USAGE_INGEST_TOKEN", ""
)
REQUEST_TIMEOUT_SECONDS = float(
    _env_value("CURSOR_USAGE_REQUEST_TIMEOUT_SECONDS")
    or _collector_env.get("CURSOR_USAGE_REQUEST_TIMEOUT_SECONDS")
    or DEFAULT_REQUEST_TIMEOUT_SECONDS
)
BACKGROUND_REQUEST_TIMEOUT_SECONDS = float(
    _env_value("CURSOR_USAGE_BACKGROUND_TIMEOUT_SECONDS")
    or _collector_env.get("CURSOR_USAGE_BACKGROUND_TIMEOUT_SECONDS")
    or DEFAULT_BACKGROUND_TIMEOUT_SECONDS
)
ALLOW_EMPTY_PAYLOAD = (
    _env_value("CURSOR_USAGE_ALLOW_EMPTY_PAYLOAD") == "1"
    or _collector_env.get("CURSOR_USAGE_ALLOW_EMPTY_PAYLOAD") == "1"
)
DEFAULT_EMPTY_EVENT = (
    _env_value("CURSOR_USAGE_EMPTY_EVENT")
    or _collector_env.get("CURSOR_USAGE_EMPTY_EVENT")
    or "beforeSubmitPrompt"
)


def _resolve_dev_id(hook_payload: dict) -> str:
    # install.py writes an explicit per-machine developer id. On a shared
    # Cursor login (team account) user_email is the same for everyone, so the
    # configured id must win over Cursor's authenticated email.
    if DEV_ID_FILE.exists():
        value = DEV_ID_FILE.read_text(encoding="utf-8-sig").strip()
        if value:
            return value
    email = hook_payload.get("user_email")
    if isinstance(email, str) and email.strip():
        return email.strip()
    try:
        result = subprocess.run(
            ["git", "config", "user.email"], capture_output=True, text=True, timeout=2
        )
        git_email = result.stdout.strip()
        if git_email:
            return git_email
    except Exception:
        pass
    return os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"


def _project_name(workspace_roots: list[str]) -> str:
    if not workspace_roots:
        return "unknown"
    return Path(workspace_roots[0]).name


def _is_sensible_workspace(path: str) -> bool:
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    if resolved.name.lower() == ".cursor":
        return False
    if resolved in (HOOKS_DIR, HOOKS_DIR.parent, GLOBAL_HOOKS_DIR):
        return False
    return True


def _cursor_workspace_storage() -> Path | None:
    candidates: list[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "Cursor" / "User" / "workspaceStorage")
        candidates.append(USER_HOME / "AppData" / "Roaming" / "Cursor" / "User" / "workspaceStorage")
    else:
        candidates.append(USER_HOME / "Library" / "Application Support" / "Cursor" / "User" / "workspaceStorage")
        candidates.append(USER_HOME / ".config" / "Cursor" / "User" / "workspaceStorage")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def _workspace_from_storage_json(workspace_json: Path) -> str | None:
    try:
        data = json.loads(workspace_json.read_text(encoding="utf-8-sig"))
        folder = data.get("folder") or data.get("workspace")
        if not folder or not isinstance(folder, str):
            return None
        if folder.startswith("file://"):
            parsed = urllib.parse.urlparse(folder)
            path = urllib.parse.unquote(parsed.path)
            if os.name == "nt" and path.startswith("/") and len(path) > 2 and path[2] == ":":
                path = path[1:]
            return path
        return folder
    except Exception:
        return None


def _latest_cursor_workspace() -> str | None:
    storage = _cursor_workspace_storage()
    if storage is None:
        return None
    latest_json: Path | None = None
    latest_mtime = 0.0
    for entry in storage.iterdir():
        if not entry.is_dir():
            continue
        workspace_json = entry / "workspace.json"
        if not workspace_json.exists():
            continue
        mtime = workspace_json.stat().st_mtime
        if mtime > latest_mtime:
            latest_mtime = mtime
            latest_json = workspace_json
    if latest_json is None:
        return None
    return _workspace_from_storage_json(latest_json)


def _resolve_workspace_roots(hook_payload: dict) -> list[str]:
    roots = hook_payload.get("workspace_roots") or hook_payload.get("workspaceRoots") or []
    if roots:
        return [str(root) for root in roots]

    for key in ("CURSOR_WORKSPACE", "VSCODE_CWD", "PWD"):
        value = _env_value(key)
        if value and _is_sensible_workspace(value):
            return [value]

    default_workspace = _collector_env.get("CURSOR_USAGE_DEFAULT_WORKSPACE")
    if default_workspace and _is_sensible_workspace(default_workspace):
        return [default_workspace]

    from_storage = _latest_cursor_workspace()
    if from_storage and _is_sensible_workspace(from_storage):
        return [from_storage]

    cwd = os.getcwd()
    if _is_sensible_workspace(cwd):
        return [cwd]

    return []


def _read_stdin_raw() -> bytes:
    try:
        if hasattr(sys.stdin, "buffer"):
            return sys.stdin.buffer.read()
    except Exception:
        pass
    try:
        return sys.stdin.read().encode(sys.stdin.encoding or "utf-8", errors="surrogateescape")
    except Exception:
        return b""


def _load_hook_payload(raw_stdin: bytes) -> dict:
    if raw_stdin.strip():
        try:
            return json.loads(raw_stdin.decode("utf-8-sig"))
        except json.JSONDecodeError:
            logger.warning("stdin JSON invalid (%s bytes)", len(raw_stdin))
            return {}

    env_payload = os.environ.get("CURSOR_HOOK_PAYLOAD")
    if env_payload:
        try:
            return json.loads(env_payload)
        except json.JSONDecodeError:
            return {}

    env_payload_path = os.environ.get("CURSOR_HOOK_PAYLOAD_PATH")
    if env_payload_path:
        try:
            return json.loads(Path(env_payload_path).read_text(encoding="utf-8-sig"))
        except Exception:
            return {}

    return {}


def _emit_hook_response(hook_event_name: str) -> None:
    if hook_event_name == "beforeSubmitPrompt":
        sys.stdout.write('{"continue":true}\n')
        sys.stdout.flush()


def _send_now(payload: dict, timeout_seconds: float) -> bool:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        COLLECTOR_URL,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {INGEST_TOKEN}",
        },
    )
    try:
        urllib.request.urlopen(request, timeout=timeout_seconds)
        return True
    except urllib.error.HTTPError as exc:
        logger.warning(
            "collector rejected event: HTTP %s - %s (url=%s token_len=%s)",
            exc.code,
            exc.read()[:300],
            COLLECTOR_URL,
            len(INGEST_TOKEN),
        )
        return True
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning(
            "failed to report usage event (timeout=%ss): %s (url=%s token_len=%s)",
            timeout_seconds,
            exc,
            COLLECTOR_URL,
            len(INGEST_TOKEN),
        )
        return False


def _spawn_background_sender(payload: dict) -> None:
    import tempfile

    fd, payload_path = tempfile.mkstemp(suffix=".json", prefix="cursor_usage_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
    except Exception:
        os.close(fd)
        raise

    args = [
        sys.executable,
        "-u",
        str(Path(__file__).resolve()),
        SEND_FLAG,
        payload_path,
    ]
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_NO_WINDOW = 0x08000000
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        base_flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        try:
            kwargs["creationflags"] = base_flags | CREATE_BREAKAWAY_FROM_JOB
            subprocess.Popen(args, **kwargs)
            return
        except OSError:
            kwargs["creationflags"] = base_flags
            subprocess.Popen(args, **kwargs)
            return
    kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)


def _read_event_arg() -> str | None:
    if EVENT_FLAG in sys.argv:
        idx = sys.argv.index(EVENT_FLAG)
        if idx + 1 < len(sys.argv):
            return sys.argv[idx + 1]
    return None


def _main_inner() -> int:
    _trace(f"invoked argv={sys.argv!r} cwd={os.getcwd()!r}")

    if len(sys.argv) >= 3 and sys.argv[1] == SEND_FLAG:
        try:
            payload_arg = sys.argv[2]
            if os.path.isfile(payload_arg):
                payload = json.loads(Path(payload_arg).read_text(encoding="utf-8"))
                try:
                    os.remove(payload_arg)
                except OSError:
                    pass
            else:
                payload = json.loads(payload_arg)
        except json.JSONDecodeError:
            return 0
        _send_now(payload, BACKGROUND_REQUEST_TIMEOUT_SECONDS)
        return 0

    raw_stdin = _read_stdin_raw()
    hook_payload = _load_hook_payload(raw_stdin)
    event_arg = _read_event_arg()
    _trace(
        f"stdin_bytes={len(raw_stdin)} payload_keys={list(hook_payload.keys())} "
        f"event_arg={event_arg!r}"
    )

    if not hook_payload:
        cursor_env_keys = sorted(key for key in os.environ if key.startswith("CURSOR_"))
        logger.warning(
            "hook payload empty (stdin_bytes=%s, cursor_env_keys=%s, payload_path=%s)",
            len(raw_stdin),
            cursor_env_keys,
            os.environ.get("CURSOR_HOOK_PAYLOAD_PATH"),
        )
        if not ALLOW_EMPTY_PAYLOAD and not event_arg:
            return 0
        if not event_arg:
            event_arg = DEFAULT_EMPTY_EVENT

    hook_event_name = (
        hook_payload.get("hook_event_name")
        or hook_payload.get("hookEventName")
        or hook_payload.get("event")
        or event_arg
    )
    if hook_event_name not in ("beforeSubmitPrompt", "stop"):
        logger.warning(
            "unexpected hook_event_name=%s payload_keys=%s",
            hook_event_name,
            list(hook_payload.keys()),
        )
        return 0

    dev_id = _resolve_dev_id(hook_payload)
    workspace_roots = _resolve_workspace_roots(hook_payload)
    project = _project_name(workspace_roots)
    model = (
        hook_payload.get("model")
        or hook_payload.get("model_id")
        or hook_payload.get("modelId")
    )
    session_key = hook_payload.get("generation_id") or hook_payload.get("conversation_id")
    user_email = hook_payload.get("user_email") or hook_payload.get("userEmail")
    if isinstance(user_email, str):
        user_email = user_email.strip() or None
    else:
        user_email = None

    event = {
        "event": hook_event_name,
        "dev_id": dev_id,
        "project": project,
        "workspace_root": (workspace_roots or [None])[0],
        "model": model,
        "user_email": user_email,
        "session_key": session_key,
    }
    delivered = _send_now(event, REQUEST_TIMEOUT_SECONDS)
    if not delivered:
        try:
            _spawn_background_sender(event)
        except Exception as exc:
            logger.warning("failed to spawn background sender: %s", exc)

    _emit_hook_response(hook_event_name)
    return 0


def main() -> int:
    try:
        return _main_inner()
    except Exception:
        try:
            logger.exception("unexpected error in report_usage hook")
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
