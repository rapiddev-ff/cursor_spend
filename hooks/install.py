#!/usr/bin/env python3
"""One-time setup for a developer's machine: installs the Cursor hook + dev_id.

Usage:
    python install.py --dev-id ivan.petrov@company.com \\
        --collector-url https://your-service.onrender.com/ingest \\
        --ingest-token <token>

Run from inside the `hooks/` directory of this repo (or point --source-dir elsewhere).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

HOOK_TIMEOUT_SECONDS = 15


def _write_collector_env(path: Path, collector_url: str, ingest_token: str, workspace: str) -> None:
    content = (
        f"CURSOR_USAGE_COLLECTOR_URL={collector_url}\n"
        f"CURSOR_USAGE_INGEST_TOKEN={ingest_token}\n"
        f"CURSOR_USAGE_DEFAULT_WORKSPACE={workspace}\n"
    )
    path.write_bytes(content.encode("utf-8"))


def _build_hook_command(python_exe: str, script_path: Path, hooks_dir: Path) -> str:
    if sys.platform == "win32":
        cmd_path = hooks_dir / "report_usage.cmd"
        cmd_path.write_bytes(
            (
                "@echo off\r\n"
                "chcp 65001 >nul\r\n"
                "set PYTHONIOENCODING=utf-8\r\n"
                "set PYTHONUTF8=1\r\n"
                f'"{python_exe}" -X utf8 -u "{script_path}"\r\n'
            ).encode("utf-8")
        )
        return str(cmd_path)
    return f'"{python_exe}" -u "{script_path}"'


def _hook_entries(hook_command: str) -> dict[str, list[dict[str, object]]]:
    entry = {"command": hook_command, "timeout": HOOK_TIMEOUT_SECONDS}
    return {
        "beforeSubmitPrompt": [entry],
        "stop": [entry],
    }


def _write_hooks_json(path: Path, hook_command: str) -> None:
    config = {"version": 1, "hooks": _hook_entries(hook_command)}
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _prune_user_hooks(user_hooks_path: Path) -> None:
    if not user_hooks_path.exists():
        return
    try:
        config = json.loads(user_hooks_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event_name in ("beforeSubmitPrompt", "stop"):
        hooks.pop(event_name, None)
    config["hooks"] = hooks
    user_hooks_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev-id", required=True, help="Stable identifier, e.g. work email")
    parser.add_argument("--collector-url", required=True, help="e.g. https://host/ingest")
    parser.add_argument("--ingest-token", required=True)
    parser.add_argument("--source-dir", default=str(Path(__file__).parent))
    parser.add_argument(
        "--project-dir",
        default=None,
        help="Project root for .cursor/hooks.json (defaults to parent of hooks/ when run from a repo)",
    )
    parser.add_argument(
        "--global-only",
        action="store_true",
        help="Install only ~/.cursor/hooks.json (all projects), skip per-repo hooks",
    )
    args = parser.parse_args()

    source_dir = Path(args.source_dir)
    cursor_dir = Path.home() / ".cursor"
    global_hooks_dir = cursor_dir / "hooks"
    global_hooks_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(source_dir / "report_usage.py", global_hooks_dir / "report_usage.py")
    script_path = global_hooks_dir / "report_usage.py"
    python_exe = sys.executable
    hook_command = _build_hook_command(python_exe, script_path, global_hooks_dir)

    if args.global_only:
        project_dir = None
    elif args.project_dir:
        project_dir = Path(args.project_dir).resolve()
    elif (source_dir.parent / ".git").exists():
        project_dir = source_dir.parent.resolve()
    else:
        project_dir = None

    project_hooks_json: Path | None = None
    if project_dir is not None:
        project_hooks_dir = project_dir / ".cursor" / "hooks"
        project_hooks_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_dir / "report_usage.py", project_hooks_dir / "report_usage.py")
        project_script = project_hooks_dir / "report_usage.py"
        project_hook_command = _build_hook_command(python_exe, project_script, project_hooks_dir)
        project_hooks_json = project_dir / ".cursor" / "hooks.json"
        if project_hooks_json.exists():
            print(f"WARNING: {project_hooks_json} already exists, backing up to hooks.json.bak")
            shutil.copy2(project_hooks_json, project_hooks_json.with_suffix(".json.bak"))
        _write_hooks_json(project_hooks_json, project_hook_command)
        _prune_user_hooks(cursor_dir / "hooks.json")

    dev_id_path = Path.home() / ".cursor-usage-id"
    dev_id_path.write_text(args.dev_id.strip(), encoding="utf-8")

    default_workspace = str((project_dir or Path.cwd()).resolve())
    _write_collector_env(
        global_hooks_dir / "collector.env",
        args.collector_url,
        args.ingest_token,
        default_workspace,
    )

    print("Installed:")
    print(f"  - {global_hooks_dir / 'report_usage.py'}")
    if sys.platform == "win32":
        print(f"  - {global_hooks_dir / 'report_usage.cmd'}")
    if project_hooks_json is not None:
        print(f"  - {project_hooks_json}")
        print(f"  - {project_hooks_json.parent / 'hooks' / 'report_usage.py'}")
        print("  - removed beforeSubmitPrompt/stop from ~/.cursor/hooks.json (project hooks take over)")
    else:
        user_hooks_json = cursor_dir / "hooks.json"
        if user_hooks_json.exists():
            print(f"WARNING: {user_hooks_json} already exists, backing up to hooks.json.bak")
            shutil.copy2(user_hooks_json, user_hooks_json.with_suffix(".json.bak"))
        _write_hooks_json(user_hooks_json, hook_command)
        print(f"  - {user_hooks_json}")
    print(f"  - {dev_id_path} (dev_id = {args.dev_id})")
    print(f"  - {global_hooks_dir / 'collector.env'}")
    print()
    _check_connectivity(args.collector_url, args.ingest_token)
    print()
    print("Done. Restart Cursor so it picks up the new hooks.json.")


def _check_connectivity(collector_url: str, ingest_token: str) -> None:
    payload = json.dumps(
        {
            "event": "beforeSubmitPrompt",
            "dev_id": "install-script-connectivity-check",
            "project": "install-check",
            "model": None,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        collector_url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ingest_token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.status == 200:
                print("Connectivity check: OK - collector accepted a test event.")
            else:
                print(f"Connectivity check: unexpected status {response.status}")
    except urllib.error.HTTPError as exc:
        print(f"Connectivity check FAILED: HTTP {exc.code} - {exc.read()[:200]}")
        print("Check --collector-url and --ingest-token.")
    except urllib.error.URLError as exc:
        print(f"Connectivity check FAILED: {exc.reason}")
        print("Check --collector-url is reachable from this machine.")


if __name__ == "__main__":
    main()
