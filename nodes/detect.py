import json
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

if TYPE_CHECKING:
    from graph import AgentState

VICTIM_REPO_PATH = os.getenv("VICTIM_REPO_PATH", "")
VICTIM_REPO_URL  = os.getenv("VICTIM_REPO_URL", "")
CRASH_WAIT_SECS  = int(os.getenv("CRASH_WAIT_SECS", "15"))

if not VICTIM_REPO_PATH:
    print("[detect] Warning: VICTIM_REPO_PATH not set — will use kubectl mode.")

_gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])


def detect_crashloop(state: "AgentState") -> dict:
    if VICTIM_REPO_PATH:
        return _detect_local(state)
    return _detect_kubectl(state)


# ─────────────────────────────────────────────────────────────────────────────
# Local mode
# ─────────────────────────────────────────────────────────────────────────────

def _detect_local(state: "AgentState") -> dict:
    repo = Path(VICTIM_REPO_PATH)
    local_url = VICTIM_REPO_URL or VICTIM_REPO_PATH

    if not repo.exists():
        return {"error": f"VICTIM_REPO_PATH '{VICTIM_REPO_PATH}' not found.",
                "pod_logs": "", "crash_reason": "", "repo_url": local_url,
                "crash_detected": False}

    # npm install first — if it fails, missing package IS the crash
    if (repo / "package.json").exists():
        print(f"[detect] npm install in {repo}")
        try:
            install = subprocess.run(
                ["npm", "install"], cwd=str(repo),
                capture_output=True, text=True, timeout=60
            )
            if install.returncode != 0:
                logs = (install.stdout + install.stderr).strip()
                print(f"[detect] npm install failed:\n{logs[:300]}")
                return {"pod_logs": logs, "crash_reason": _extract_reason(logs),
                        "repo_url": local_url, "error": None, "crash_detected": True}
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            logs = f"npm install failed to execute: {exc}"
            return {"pod_logs": logs, "crash_reason": logs,
                    "repo_url": local_url, "error": None, "crash_detected": True}

    # detect start command from Dockerfile / package.json / conventions
    app_cmd = _detect_app_command(repo)
    if not app_cmd:
        return {"error": "No app start command detected.",
                "pod_logs": "", "crash_reason": "", "repo_url": local_url,
                "crash_detected": False}

    print(f"[detect] starting app ({' '.join(app_cmd)}), waiting {CRASH_WAIT_SECS}s...")
    try:
        proc = subprocess.Popen(
            app_cmd, cwd=str(repo),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        logs = f"App failed to start: {exc}"
        return {"pod_logs": logs, "crash_reason": logs,
                "repo_url": local_url, "error": None, "crash_detected": True}

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=CRASH_WAIT_SECS)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        stdout, stderr = proc.communicate()

    logs = (stdout + stderr).strip()
    crashed = (not timed_out) and proc.returncode not in (0, None)
    print(f"[detect] exit={proc.returncode} timed_out={timed_out} crashed={crashed}\n{logs[:300]}")

    if not crashed:
        # timed_out = app stayed alive = healthy, or exit 0
        # check logs for zombie pod signals even if process looked fine
        zombie_reason = _check_zombie_logs(logs)
        if zombie_reason:
            print(f"[detect] zombie pod detected: {zombie_reason}")
            return {"pod_logs": logs, "crash_reason": zombie_reason,
                    "repo_url": local_url, "error": None, "crash_detected": True}
        return {"pod_logs": logs, "crash_reason": "",
                "repo_url": local_url, "error": None, "crash_detected": False}

    return {"pod_logs": logs, "crash_reason": _extract_reason(logs),
            "repo_url": local_url, "error": None, "crash_detected": True}


# ─────────────────────────────────────────────────────────────────────────────
# App command detection — Dockerfile first, then conventions
# ─────────────────────────────────────────────────────────────────────────────

def _detect_app_command(repo: Path) -> list[str] | None:
    # 1. Read Dockerfile CMD / ENTRYPOINT — most reliable, covers all frameworks
    cmd = _cmd_from_dockerfile(repo)
    if cmd:
        print(f"[detect] start command from Dockerfile: {cmd}")
        return cmd

    # 2. Read package.json "main" or "start" script
    if (repo / "package.json").exists():
        cmd = _cmd_from_package_json(repo)
        if cmd:
            print(f"[detect] start command from package.json: {cmd}")
            return cmd

    # 3. Convention-based fallbacks
    if (repo / "package.json").exists():
        for f in ("index.js", "app.js", "server.js", "src/index.js", "main.js"):
            if (repo / f).exists():
                return ["node", f]
        return ["npm", "start"]

    for f in ("main.py", "app.py", "server.py", "run.py", "manage.py"):
        if (repo / f).exists():
            return ["python", f]

    if (repo / "go.mod").exists():
        return ["go", "run", "."]

    if (repo / "Makefile").exists():
        return ["make", "run"]

    return None


def _cmd_from_dockerfile(repo: Path) -> list[str] | None:
    """Parse Dockerfile for CMD or ENTRYPOINT and return as a command list."""
    dockerfile = repo / "Dockerfile"
    if not dockerfile.exists():
        return None

    content = dockerfile.read_text(errors="replace")
    cmd = None

    # find last CMD or ENTRYPOINT (last one wins in Docker)
    for line in content.splitlines():
        line = line.strip()
        if line.upper().startswith("CMD") or line.upper().startswith("ENTRYPOINT"):
            # JSON array form: CMD ["node", "index.js"]
            match = re.search(r'\[(.+)\]', line)
            if match:
                try:
                    parts = json.loads(f"[{match.group(1)}]")
                    cmd = [str(p) for p in parts]
                    continue
                except json.JSONDecodeError:
                    pass
            # Shell form: CMD node index.js
            parts = line.split(None, 1)
            if len(parts) > 1:
                cmd = parts[1].split()

    return cmd or None


def _cmd_from_package_json(repo: Path) -> list[str] | None:
    """Read package.json for a meaningful start command."""
    try:
        pkg = json.loads((repo / "package.json").read_text())
        # prefer "main" field over scripts.start
        main = pkg.get("main", "")
        if main and (repo / main).exists():
            return ["node", main]
        start = pkg.get("scripts", {}).get("start", "")
        if start and "echo" not in start and "exit" not in start:
            return start.split()
    except Exception:
        pass
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Zombie pod detection — app stayed alive but logs show silent failure
# ─────────────────────────────────────────────────────────────────────────────

def _check_zombie_logs(logs: str) -> str:
    """
    Detects zombie pods: process alive but silently failing.
    Looks for repeated errors, database failures, infinite loops etc.
    Returns a crash reason string if zombie signals found, else empty string.
    """
    if not logs:
        return ""

    zombie_signals = [
        "databaseconnectionerror", "connection refused", "econnrefused",
        "unhandledpromiserejection", "uncaughtexception",
        "critical", "fatal",
        "error: cannot", "failed to connect", "timeout exceeded",
    ]

    error_lines = [
        line for line in logs.splitlines()
        if any(sig in line.lower() for sig in zombie_signals)
    ]

    if len(error_lines) >= 2:
        # multiple error lines = repeated failure = zombie
        return _extract_reason("\n".join(error_lines))

    return ""


# ─────────────────────────────────────────────────────────────────────────────
# kubectl mode (production K8s cluster)
# ─────────────────────────────────────────────────────────────────────────────

def _detect_kubectl(state: "AgentState") -> dict:
    namespace  = state["namespace"]
    deployment = state["deployment_name"]

    pods = _run(["kubectl", "get", "pods", "-n", namespace,
                 "-l", f"app={deployment}",
                 "-o", "jsonpath={.items[*].metadata.name}"])
    if pods["error"]:
        return {"error": pods["error"], "pod_logs": "", "crash_reason": "",
                "repo_url": "", "crash_detected": False}

    pod_list = pods["stdout"].strip().split()
    if not pod_list:
        return {"error": f"No pods found for {deployment}",
                "pod_logs": "", "crash_reason": "", "repo_url": "", "crash_detected": False}

    pod_name = pod_list[0]

    # check readiness — zombie pod guard
    ready = _run(["kubectl", "get", "pod", pod_name, "-n", namespace,
                  "-o", "jsonpath={.status.conditions[?(@.type=='Ready')].status}"])
    is_ready = ready["stdout"].strip() == "True"

    logs = _run(["kubectl", "logs", pod_name, "-n", namespace, "--previous", "--tail=200"])
    annotation = _run(["kubectl", "get", "deployment", deployment, "-n", namespace,
                       "-o", "jsonpath={.metadata.annotations.repo-url}"])

    pod_logs = logs["stdout"] or logs["stderr"] or "(no logs)"
    crash_reason = _extract_reason(pod_logs)

    # zombie pod: running but not ready, or ready but logs show errors
    if not is_ready:
        zombie = _check_zombie_logs(pod_logs)
        if zombie:
            crash_reason = zombie

    return {"pod_logs": pod_logs, "crash_reason": crash_reason,
            "repo_url": annotation["stdout"].strip(),
            "error": None, "crash_detected": True}


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────────────

def _extract_reason(logs: str) -> str:
    try:
        response = _gemini.models.generate_content(
            model="gemini-2.0-flash",
            contents=logs[:8_000],
            config=types.GenerateContentConfig(
                system_instruction=(
                    "You are a crash log analyst. Given raw process output or logs, "
                    "reply with a SINGLE concise sentence describing the root cause. "
                    "No prose, no bullets, no explanation — just the cause. "
                    "If there is no crash, reply with exactly: NO_CRASH"
                ),
            ),
        )
        reason = (response.text or "").strip()
        print(f"[detect] crash_reason: {reason}")
        return "" if reason == "NO_CRASH" else reason
    except Exception as exc:
        print(f"[detect] Gemini failed, keyword fallback: {exc}")
        return _keyword_fallback(logs)


def _keyword_fallback(logs: str) -> str:
    keywords = ["error:", "cannot find module", "killed", "npm error",
                "referenceerror", "typeerror", "syntaxerror", "err_module_not_found"]
    for line in logs.splitlines():
        if any(kw in line.lower() for kw in keywords):
            return line.strip()[:400]
    return logs.strip()[-400:]


def _run(cmd: list[str]) -> dict:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return {"stdout": r.stdout, "stderr": r.stderr,
                "error": r.stderr.strip() if r.returncode != 0 else None}
    except subprocess.TimeoutExpired:
        return {"stdout": "", "stderr": "", "error": f"Timeout: {' '.join(cmd)}"}
    except FileNotFoundError:
        return {"stdout": "", "stderr": "", "error": f"Not found: {cmd[0]}"}