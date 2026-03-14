import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

if TYPE_CHECKING:
    from graph import AgentState

CRASH_WAIT_SECS = int(os.getenv("CRASH_WAIT_SECS", "15"))
_gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

def _detect_test_command(repo: Path) -> list[str] | None:
    if (repo / "package.json").exists():
        return ["npm", "test", "--", "--passWithNoTests", "--watchAll=false"]
    if any(repo.rglob("test_*.py")):
        return ["python", "-m", "pytest", "--tb=short", "-q"]
    if (repo / "go.mod").exists():
        return ["go", "test", "./..."]
    if (repo / "Makefile").exists():
        return ["make", "test"]
    return None

def run_local_tests(state: "AgentState") -> dict:
    local_path = state.get("local_repo_path")
    error_history = list(state.get("error_history", []))

    if not local_path:
        msg = "Fatal: No local repo path to test."
        error_history.append(msg)
        return {
            "test_output": msg,
            "test_passed": False,
            "crash_reason": msg,
            "error_history": error_history,
        }

    repo = Path(local_path)

    try:
        if (repo / "package.json").exists():
            try:
                install = subprocess.run(
                    ["npm", "install"], cwd=str(repo),
                    capture_output=True, text=True, timeout=60
                )
            except (FileNotFoundError, subprocess.SubprocessError) as exc:
                logs = f"npm install failed to execute: {exc}"
                reason = _extract_reason(logs)
                error_history.append(reason)
                return {
                    "test_output": logs,
                    "test_passed": False,
                    "crash_reason": reason,
                    "error_history": error_history,
                }

            if install.returncode != 0:
                logs = (install.stdout + install.stderr).strip()
                reason = _extract_reason(logs)
                error_history.append(reason)
                return {
                    "test_output": logs,
                    "test_passed": False,
                    "crash_reason": reason,
                    "error_history": error_history,
                }

        test_cmd = _detect_test_command(repo)
        if test_cmd:
            print(f"[test] running test suite: {' '.join(test_cmd)}")
            result = subprocess.run(test_cmd, cwd=str(repo),
                                    capture_output=True, text=True, timeout=180)
            suite_output = (result.stdout + result.stderr).strip()
            no_real_tests = "no test specified" in suite_output.lower()
            if result.returncode != 0 and not no_real_tests:
                reason = _extract_reason(suite_output)
                error_history.append(reason)
                return {
                    "test_output": suite_output,
                    "test_passed": False,
                    "crash_reason": reason,
                    "error_history": error_history,
                }

        app_cmd = _detect_app_command(repo)
        if not app_cmd:
            msg = "No app start command detected; cannot verify runtime."
            error_history.append(msg)
            return {
                "test_output": msg,
                "test_passed": False,
                "crash_reason": msg,
                "error_history": error_history,
            }

        print(f"[test] running app, waiting {CRASH_WAIT_SECS}s...")
        try:
            proc = subprocess.Popen(
                app_cmd, cwd=str(repo),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            logs = f"App command failed to start ({' '.join(app_cmd)}): {exc}"
            reason = _extract_reason(logs)
            error_history.append(reason)
            return {
                "test_output": logs,
                "test_passed": False,
                "crash_reason": reason,
                "error_history": error_history,
            }

        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=CRASH_WAIT_SECS)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            stdout, stderr = proc.communicate()

        logs = (stdout + stderr).strip()
        crashed = (not timed_out) and proc.returncode not in (0, None)
        print(f"[test] exit={proc.returncode} crashed={crashed}")

        patch = {"test_output": logs, "test_passed": not crashed, "error_history": error_history}
        if crashed:
            reason = _extract_reason(logs)
            error_history.append(reason)
            patch["crash_reason"] = reason
            patch["pod_logs"] = logs
            patch["error_history"] = error_history
        return patch
    except Exception as exc:
        logs = f"run_local_tests internal error: {exc}"
        reason = _extract_reason(logs)
        error_history.append(reason)
        return {
            "test_output": logs,
            "test_passed": False,
            "crash_reason": reason,
            "error_history": error_history,
        }


def _detect_app_command(repo: Path) -> list[str] | None:
    # ── Node.js ──────────────────────────────────────────────────────────────
    if (repo / "package.json").exists():
        for candidate in ("index.js", "app.js", "server.js", "src/index.js", "main.js"):
            if (repo / candidate).exists():
                return ["node", candidate]
        return ["npm", "start"]

    # ── Python ───────────────────────────────────────────────────────────────
    if (repo / "requirements.txt").exists() or (repo / "main.py").exists() or (repo / "app.py").exists():
        for candidate in ("main.py", "app.py", "server.py", "run.py", "manage.py"):
            if (repo / candidate).exists():
                return ["python", candidate]
        
    # ── Go ───────────────────────────────────────────────────────────────────
    if (repo / "go.mod").exists():
        return ["go", "run", "."]

    # ── Docker/Makefile fallback ─────────────────────────────────────────────
    if (repo / "Makefile").exists():
        return ["make", "run"]

    return None


def _extract_reason(logs: str) -> str:
    try:
        response = _gemini.models.generate_content(
            model="gemini-2.0-flash",
            contents=logs[:8_000],
            config=types.GenerateContentConfig(
                system_instruction=(
                    "You are a crash log analyst. Reply with ONE sentence describing "
                    "the root cause. If no crash, reply exactly: NO_CRASH"
                ),
            ),
        )
        reason = (response.text or "").strip()
        return "" if reason == "NO_CRASH" else reason
    except Exception as exc:
        print(f"[test] Gemini failed: {exc}")
        return logs.strip()[-400:]