"""
Claude Code 원격 호출 브리지 (FastAPI, 단일 파일).

외부(아웃바운드 HTTPS만 가능한 호출자)에서 POST /task 로 개발 지시를 보내면,
이 서버가 자기 PC에서 `claude -p`(헤드리스)를 실행하고 결과(JSON + git diff)를 돌려준다.

실행:
    uvicorn main:app --host 127.0.0.1 --port 8787

설계 원칙
- 인증: Authorization: Bearer <BRIDGE_TOKEN> (환경변수). 토큰 없으면 401.
- 저장소 화이트리스트: ALLOWED_REPOS 밖의 경로는 400.
- 저장소별 동시 실행 1개(저장소별 락). 폴더가 다르면 병렬, 같은 폴더는 대기. 바쁘면 409.
- 위험 명령 차단: --permission-mode dontAsk + --allowedTools 화이트리스트.
  --dangerously-skip-permissions(bypassPermissions)는 쓰지 않는다.
- 실행 시간/턴/예산 상한, 표준출력·표준에러 파일 로그, 비밀값 마스킹.

문서 확인 기준: 2026-12-05, https://code.claude.com/docs/en/headless, /cli-reference,
/authentication, /permission-modes. 플래그명은 위 문서에 있는 것만 사용한다.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# 설정 (환경변수)
# ---------------------------------------------------------------------------


def _load_dotenv(path: Path) -> None:
    """의존성 없이 .env 를 읽어 환경변수에 넣는다(이미 있는 값은 우선)."""
    if not path.is_file():
        return
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)
    except OSError as exc:
        print(f"[bridge] .env 읽기 실패: {exc}", file=sys.stderr)


_load_dotenv(Path(os.environ.get("ENV_FILE", ".env")).expanduser())


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name, "1" if default else "0").lower()
    return raw in {"1", "true", "yes", "on"}


def _split_paths(raw: str) -> list[Path]:
    """ALLOWED_REPOS: OS 구분자(os.pathsep) + 줄바꿈 + ';' 로 분리."""
    parts: list[str] = []
    for chunk in raw.replace("\r", "\n").split("\n"):
        for piece in chunk.split(";"):
            for item in piece.split(os.pathsep):
                if item.strip():
                    parts.append(item.strip())
    return [Path(p).expanduser() for p in parts]


BRIDGE_TOKEN = _env("BRIDGE_TOKEN")
ALLOWED_REPOS = [p.resolve() for p in _split_paths(_env("ALLOWED_REPOS"))]
CLAUDE_BIN = _env("CLAUDE_BIN", "claude")
CLAUDE_MODEL = _env("CLAUDE_MODEL")
PERMISSION_MODE = _env("PERMISSION_MODE", "dontAsk")

# 허용 툴: 기본은 읽기/편집/쓰기 + 안전한 git·테스트 명령만.
DEFAULT_ALLOWED_TOOLS = ",".join(
    [
        "Read",
        "Edit",
        "Write",
        "Glob",
        "Grep",
        "Bash(git status *)",
        "Bash(git diff *)",
        "Bash(git log *)",
        "Bash(git show *)",
        "Bash(git add *)",
        "Bash(git commit *)",
        "Bash(git switch *)",
        "Bash(git branch *)",
        "Bash(python -m pytest *)",
        "Bash(pytest *)",
        "Bash(python -m py_compile *)",
        "Bash(npm test *)",
        "Bash(npm run test *)",
        "Bash(npm run lint *)",
    ]
)
ALLOWED_TOOLS = _env("ALLOWED_TOOLS", DEFAULT_ALLOWED_TOOLS)
# 네트워크로 바깥 내용을 끌어오는 툴은 기본 차단(프롬프트 인젝션 표면 축소).
DISALLOWED_TOOLS = _env("DISALLOWED_TOOLS", "WebFetch,WebSearch")

MAX_TURNS = _env_int("MAX_TURNS", 30)
MAX_TURNS_LIMIT = _env_int("MAX_TURNS_LIMIT", 100)
MAX_BUDGET_USD = _env_float("MAX_BUDGET_USD", 3.0)
MAX_BUDGET_LIMIT = _env_float("MAX_BUDGET_LIMIT", 50.0)
TASK_TIMEOUT_S = _env_int("TASK_TIMEOUT_S", 1800)
WAIT_LOCK_S = _env_float("WAIT_LOCK_S", 5.0)
MAX_PROMPT_CHARS = _env_int("MAX_PROMPT_CHARS", 100_000)
MAX_DIFF_CHARS = _env_int("MAX_DIFF_CHARS", 200_000)
GIT_AUTO_BRANCH = _env_bool("GIT_AUTO_BRANCH", True)
# 커밋 안 된 변경(특히 새 폴더 untracked)이 있어도 작업을 진행할지. 기본은 진행.
BLOCK_ON_DIRTY = _env_bool("BLOCK_ON_DIRTY", False)
ALLOW_PUSH = _env_bool("ALLOW_PUSH", False)
BRANCH_PREFIX = _env("BRANCH_PREFIX", "agent/")
LOG_DIR = Path(_env("LOG_DIR", "./logs")).expanduser()
JOB_KEEP = _env_int("JOB_KEEP", 100)

# 리포 안의 비밀 파일은 Read 툴에서 거부(차선책: Bash cat 까지 막지는 못한다).
DENY_READ_GLOBS = _env(
    "DENY_READ_GLOBS", "./.env,./**/.env,./**/*.pem,./**/*.key,./**/id_rsa,./**/id_ed25519"
)

SYSTEM_APPEND = _env(
    "SYSTEM_APPEND",
    "You are running unattended through a remote bridge. "
    "Work only inside the given repository. Do not read secrets (.env, keys). "
    "Make focused changes, keep commits small, and end with a summary: "
    "what changed, files touched, tests run and their result, remaining risks.",
)

VERSION = "1.1.1"

# ---------------------------------------------------------------------------
# 로그/유틸
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"sk-ant-oat0[12]-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)(x-api-key:\s*)[^\s\"']+"),
]


def redact(text: str) -> str:
    """비밀값 마스킹. BRIDGE_TOKEN 값 자체도 지운다."""
    if not text:
        return ""
    out = text
    if BRIDGE_TOKEN:
        out = out.replace(BRIDGE_TOKEN, "***BRIDGE_TOKEN***")
    for token in (os.environ.get("ANTHROPIC_API_KEY"), os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")):
        if token:
            out = out.replace(token, "***SECRET***")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(lambda m: (m.group(1) if m.groups() else "") + "***", out)
    return out


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def log_event(record: dict[str, Any]) -> None:
    """jobs/<id>.json 전체 기록 + days/<date>.jsonl 요약."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        (LOG_DIR / "jobs").mkdir(parents=True, exist_ok=True)
        (LOG_DIR / "days").mkdir(parents=True, exist_ok=True)
        _write_private(LOG_DIR / "jobs" / f"{record['job_id']}.json",
                       json.dumps(record, ensure_ascii=False, indent=2))
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        summary = {
            "ts": record.get("finished_at") or utcnow(),
            "job_id": record["job_id"],
            "status": record.get("status"),
            "repo_path": record.get("repo_path"),
            "prompt_sha256": record.get("prompt_sha256"),
            "prompt_preview": record.get("prompt_preview"),
            "exit_code": record.get("exit_code"),
            "num_turns": record.get("num_turns"),
            "total_cost_usd": record.get("total_cost_usd"),
            "diff_stat": record.get("git", {}).get("diff_stat", "")[:2000],
        }
        with open(LOG_DIR / "days" / f"{day}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
    except Exception as exc:  # 로그 실패가 작업을 죽이지 않게
        print(f"[bridge] log write failed: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# 작업 상태
# ---------------------------------------------------------------------------


@dataclass
class Job:
    job_id: str
    repo_path: str
    prompt: str
    status: str = "queued"          # queued|running|ok|error|timeout|rejected
    error: str | None = None
    exit_code: int | None = None
    result_text: str = ""
    session_id: str | None = None
    num_turns: int | None = None
    total_cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    git: dict[str, Any] = field(default_factory=dict)
    started_at: str | None = None
    finished_at: str | None = None
    log_path: str | None = None
    cmd: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("prompt", None)
        return data


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
# 저장소별 동시 실행 1개: 폴더가 다르면 병렬로 돌고, 같은 폴더면 순서대로 돈다.
RUN_LOCKS: dict[str, threading.Lock] = {}
RUN_LOCKS_GUARD = threading.Lock()


def _run_lock(repo_path: str) -> threading.Lock:
    key = str(Path(repo_path)).replace("\\", "/").lower()
    with RUN_LOCKS_GUARD:
        lock = RUN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            RUN_LOCKS[key] = lock
        return lock


def _any_busy() -> bool:
    with RUN_LOCKS_GUARD:
        return any(lock.locked() for lock in RUN_LOCKS.values())


def _remember(job: Job) -> None:
    with JOBS_LOCK:
        JOBS[job.job_id] = job
        if len(JOBS) > JOB_KEEP:
            for old in sorted(JOBS.values(), key=lambda j: j.started_at or "")[: len(JOBS) - JOB_KEEP]:
                JOBS.pop(old.job_id, None)


# ---------------------------------------------------------------------------
# 경로 검증
# ---------------------------------------------------------------------------


def resolve_repo(raw: str) -> Path:
    """요청 경로를 실제 경로로 바꾸고 화이트리스트 안인지 확인."""
    if not raw or "\x00" in raw:
        raise HTTPException(status_code=400, detail="repo_path가 비었거나 잘못되었습니다.")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        raise HTTPException(status_code=400, detail="repo_path는 절대 경로여야 합니다.")
    try:
        real = p.resolve(strict=True)
    except (OSError, RuntimeError):
        raise HTTPException(status_code=400, detail="repo_path가 존재하지 않습니다.")
    if not real.is_dir():
        raise HTTPException(status_code=400, detail="repo_path가 디렉터리가 아닙니다.")
    if not ALLOWED_REPOS:
        raise HTTPException(status_code=500, detail="서버에 ALLOWED_REPOS가 설정되지 않았습니다.")
    for allowed in ALLOWED_REPOS:
        try:
            if real == allowed or real.is_relative_to(allowed):
                return real
        except ValueError:
            continue
    raise HTTPException(status_code=400, detail="허용되지 않은 저장소 경로입니다(ALLOWED_REPOS 밖).")


def _git(repo: Path, *args: str, timeout: int = 30) -> tuple[int, str]:
    if not shutil.which("git"):
        return 127, ""
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(repo), capture_output=True, text=True,
            timeout=timeout, check=False,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "git timeout"


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------


def resolve_claude_command() -> list[str]:
    """claude 실행 경로 확인. Windows의 .cmd/.bat은 cmd.exe로 감싼다."""
    found = shutil.which(CLAUDE_BIN)
    if not found and Path(CLAUDE_BIN).is_file():
        found = str(Path(CLAUDE_BIN).resolve())
    if not found:
        raise HTTPException(
            status_code=500,
            detail=f"'{CLAUDE_BIN}' 실행 파일을 찾지 못했습니다. CLAUDE_BIN을 절대 경로로 지정하세요.",
        )
    if sys.platform == "win32" and found.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", found]
    return [found]


def build_command(job: Job, max_turns: int, max_budget: float | None,
                  resume: str | None, add_dirs: list[Path]) -> list[str]:
    allowed = ALLOWED_TOOLS
    if ALLOW_PUSH:
        allowed = f"{allowed},Bash(git push *)" if allowed else "Bash(git push *)"

    settings = {
        "permissions": {
            "defaultMode": PERMISSION_MODE,
            "deny": [f"Read({g})" for g in DENY_READ_GLOBS.split(",") if g.strip()],
        }
    }

    allowed_list = [t.strip() for t in allowed.split(",") if t.strip()]
    denied_list = [t.strip() for t in DISALLOWED_TOOLS.split(",") if t.strip()]

    cmd = resolve_claude_command() + [
        "-p", job.prompt,
        "--output-format", "json",
        "--permission-mode", PERMISSION_MODE,
        "--max-turns", str(max_turns),
        "--settings", json.dumps(settings, ensure_ascii=False),
        "--append-system-prompt", SYSTEM_APPEND,
    ]
    # --bare 는 쓰지 않는다: 구독 OAuth 토큰(CLAUDE_CODE_OAUTH_TOKEN)을 읽지 않는다.
    if allowed_list:
        cmd += ["--allowedTools", *allowed_list]
    if denied_list:
        cmd += ["--disallowedTools", *denied_list]
    if max_budget and max_budget > 0:
        cmd += ["--max-budget-usd", f"{max_budget:.2f}"]
    if CLAUDE_MODEL:
        cmd += ["--model", CLAUDE_MODEL]
    if resume:
        cmd += ["--resume", resume]
    for d in add_dirs:
        cmd += ["--add-dir", str(d)]
    return cmd


def _run_process(cmd: list[str], cwd: Path, timeout_s: int) -> tuple[int, str, str, bool]:
    """하위 프로세스 실행. 타임아웃 시 프로세스 트리째 종료."""
    env = os.environ.copy()
    popen_kwargs: dict[str, Any] = dict(
        cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=env,
    )
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)  # noqa: S603
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            out, err = "", "timeout: process did not exit"
    return proc.returncode if proc.returncode is not None else -1, out or "", err or "", timed_out


def _kill_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, check=False)
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    time.sleep(2)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        pass


def _parse_claude_json(stdout: str) -> dict[str, Any]:
    """claude -p --output-format json 의 결과 파싱(마지막 JSON 오브젝트)."""
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                continue
    return {}


def _untracked_preview(repo: Path, rel: str) -> dict[str, Any] | None:
    try:
        p = (repo / rel).resolve()
        if not p.is_relative_to(repo) or not p.is_file():
            return None
        size = p.stat().st_size
        if size > 200_000:
            return {"path": rel, "size": size, "preview": None}
        raw = p.read_bytes()[:4000]
        if b"\x00" in raw:
            return {"path": rel, "size": size, "preview": None, "binary": True}
        return {"path": rel, "size": size, "preview": raw.decode("utf-8", "replace")[:4000]}
    except OSError:
        return None


def collect_git(repo: Path, base_commit: str, branch: str) -> dict[str, Any]:
    info: dict[str, Any] = {"branch": branch, "base_commit": base_commit}
    code, status = _git(repo, "status", "--porcelain")
    porcelain = status.strip() if code == 0 else ""
    info["status_porcelain"] = porcelain[:20_000] if code == 0 else None
    info["changed_files"] = [line[3:].strip() for line in porcelain.splitlines() if line.strip()][:200]
    code, stat = _git(repo, "diff", "--stat", "HEAD")
    info["diff_stat"] = stat.strip() if code == 0 else ""
    code, diff = _git(repo, "diff", "HEAD")
    if code == 0:
        info["diff_truncated"] = len(diff) > MAX_DIFF_CHARS
        info["diff"] = diff[:MAX_DIFF_CHARS]
    # 새로 만든 파일은 git diff에 안 나오므로 따로 모은다.
    untracked = [line[3:].strip() for line in porcelain.splitlines() if line.startswith("?? ")]
    info["untracked_files"] = [u for u in (_untracked_preview(repo, rel) for rel in untracked[:20]) if u]
    code, log = _git(repo, "log", "--oneline", "-5")
    info["recent_log"] = log.strip() if code == 0 else ""
    return info


def _acquire(lock: threading.Lock, wait_s: float) -> bool:
    if lock.acquire(blocking=False):
        return True
    if wait_s <= 0:
        return False
    return lock.acquire(timeout=wait_s)


def execute_job(job: Job, *, max_turns: int, max_budget: float | None,
                resume: str | None, add_dirs: list[Path], branch: str | None,
                wait_lock_s: float, run_lock: threading.Lock | None = None) -> Job:
    """동기 실행 본체. 호출자가 스레드에서 돌린다."""
    if run_lock is None:
        run_lock = _run_lock(job.repo_path)
    if not _acquire(run_lock, wait_lock_s):
        job.status = "rejected"
        job.error = "busy: 같은 저장소에서 다른 작업이 실행 중입니다(저장소별 동시 실행 1개)."
        job.finished_at = utcnow()
        log_event({"job_id": job.job_id, "repo_path": job.repo_path, "status": job.status,
                   "error": job.error, "prompt_sha256": _sha(job.prompt),
                   "prompt_preview": job.prompt[:300], "finished_at": job.finished_at})
        return job

    repo = Path(job.repo_path)
    job.status = "running"
    job.started_at = utcnow()
    stderr_tail = ""
    try:
        git_available = bool(shutil.which("git"))
        base_commit = ""
        if git_available:
            _, head = _git(repo, "rev-parse", "HEAD")
            base_commit = head.strip().splitlines()[0] if head.strip() else ""
            code, dirty = _git(repo, "status", "--porcelain")
            if BLOCK_ON_DIRTY and code == 0 and dirty.strip():
                job.status = "error"
                job.error = "저장소에 커밋되지 않은 변경이 있습니다. 정리 후 다시 보내세요."
                return job

        used_branch = ""
        if git_available and GIT_AUTO_BRANCH:
            used_branch = branch or f"{BRANCH_PREFIX}{job.job_id[:8]}"
            code, out = _git(repo, "switch", "-c", used_branch)
            if code != 0:
                job.status = "error"
                job.error = f"브랜치 생성 실패: {out.strip()[:500]}"
                return job

        cmd = build_command(job, max_turns, max_budget, resume, add_dirs)
        job.cmd = [redact(c) for c in cmd]
        exit_code, stdout, stderr, timed_out = _run_process(cmd, repo, TASK_TIMEOUT_S)
        job.exit_code = exit_code
        stderr_tail = redact(stderr[-4000:])

        payload = _parse_claude_json(stdout)
        job.result_text = redact(str(payload.get("result", "")))[:200_000]
        job.session_id = payload.get("session_id")
        job.num_turns = payload.get("num_turns")
        cost = payload.get("total_cost_usd")
        job.total_cost_usd = float(cost) if isinstance(cost, (int, float)) else None
        job.usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None

        if timed_out:
            job.status = "timeout"
            job.error = f"{TASK_TIMEOUT_S}초 제한을 넘겨 중단했습니다."
        elif exit_code != 0:
            job.status = "error"
            job.error = stderr_tail or f"claude 종료 코드 {exit_code}"
        elif payload.get("is_error"):
            job.status = "error"
            job.error = str(payload.get("subtype") or "claude reported an error")
        elif not payload:
            job.status = "error"
            job.error = "claude 출력을 JSON으로 해석하지 못했습니다. stderr를 확인하세요."
        else:
            job.status = "ok"

        if git_available:
            job.git = collect_git(repo, base_commit, used_branch)
        else:
            job.git = {"branch": used_branch, "note": "git 없음: diff를 수집하지 못했습니다."}
        return job
    except HTTPException as exc:
        job.status = "error"
        job.error = f"설정 오류: {exc.detail}"
        return job
    except Exception as exc:  # noqa: BLE001 - 어떤 실패든 작업 상태로 남긴다
        job.status = "error"
        job.error = f"내부 오류: {type(exc).__name__}: {exc}"
        return job
    finally:
        job.finished_at = utcnow()
        record = {
            "job_id": job.job_id,
            "status": job.status,
            "error": job.error,
            "repo_path": job.repo_path,
            "prompt_sha256": _sha(job.prompt),
            "prompt": redact(job.prompt),
            "prompt_preview": job.prompt[:300],
            "cmd": job.cmd,
            "exit_code": job.exit_code,
            "num_turns": job.num_turns,
            "total_cost_usd": job.total_cost_usd,
            "result_text": job.result_text,
            "stderr_tail": stderr_tail,
            "git": job.git,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
        }
        if LOG_DIR:
            job.log_path = str(LOG_DIR / "jobs" / f"{job.job_id}.json")
        log_event(record)
        run_lock.release()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# FastAPI 앱
# ---------------------------------------------------------------------------

app = FastAPI(title="Claude Code Bridge", version=VERSION, docs_url=None, redoc_url=None)


class TaskRequest(BaseModel):
    repo_path: str = Field(..., description="ALLOWED_REPOS 안의 절대 경로")
    prompt: str = Field(..., min_length=1, max_length=MAX_PROMPT_CHARS)
    max_turns: int | None = Field(None, ge=1, le=MAX_TURNS_LIMIT)
    max_budget_usd: float | None = Field(None, gt=0, le=MAX_BUDGET_LIMIT)
    mode: Literal["sync", "async"] = "sync"
    resume_session_id: str | None = None
    add_dirs: list[str] = Field(default_factory=list, max_length=10)
    branch: str | None = None


def require_token(authorization: str | None = Header(default=None)) -> None:
    if not BRIDGE_TOKEN:
        raise HTTPException(status_code=500, detail="서버에 BRIDGE_TOKEN이 설정되지 않았습니다.")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Bearer 토큰이 필요합니다.")
    supplied = authorization.split(" ", 1)[1].strip()
    if not hmac.compare_digest(supplied, BRIDGE_TOKEN):
        raise HTTPException(status_code=401, detail="토큰이 올바르지 않습니다.")


@app.get("/health")
async def health() -> dict[str, Any]:
    """인증 없이 최소 정보만. (모니터링/터널 확인용)"""
    return {"ok": True, "version": VERSION, "busy": _any_busy()}


@app.get("/health/full")
async def health_full(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    require_token(authorization)
    return {
        "ok": True,
        "version": VERSION,
        "busy": _any_busy(),
        "claude_bin": CLAUDE_BIN,
        "claude_resolved": shutil.which(CLAUDE_BIN) or None,
        "permission_mode": PERMISSION_MODE,
        "allowed_repos": [str(p) for p in ALLOWED_REPOS],
        "allowed_tools": ALLOWED_TOOLS,
        "disallowed_tools": DISALLOWED_TOOLS,
        "max_turns": MAX_TURNS,
        "max_budget_usd": MAX_BUDGET_USD,
        "task_timeout_s": TASK_TIMEOUT_S,
        "git_auto_branch": GIT_AUTO_BRANCH,
        "allow_push": ALLOW_PUSH,
        "auth_method_hint": _auth_hint(),
    }


@app.get("/file")
async def get_file(path: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """리포 화이트리스트 안의 파일을 그대로 읽어 온다(클로드 실행 없이)."""
    require_token(authorization)
    target = Path(path).expanduser().resolve()
    allowed = False
    for root in ALLOWED_REPOS:
        try:
            if target == root or target.is_relative_to(root):
                allowed = True
                break
        except ValueError:
            continue
    if not allowed:
        raise HTTPException(status_code=400, detail="화이트리스트 밖의 경로입니다.")
    if target.name.lower() in {"id_rsa", "id_ed25519"} or target.suffix.lower() in {".pem", ".key"}:
        raise HTTPException(status_code=403, detail="비밀 파일은 읽을 수 없습니다.")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="파일이 없습니다.")
    if target.stat().st_size > MAX_DIFF_CHARS:
        raise HTTPException(status_code=413, detail="파일이 너무 큼니다.")
    return {"ok": True, "path": str(target), "content": target.read_text(encoding="utf-8", errors="replace")}


def _auth_hint() -> str:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "ANTHROPIC_API_KEY (API 과금)"
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return "CLAUDE_CODE_OAUTH_TOKEN (구독)"
    return "설정 파일의 로그인(~/.claude/.credentials.json) 사용"


@app.post("/task")
async def post_task(req: TaskRequest, authorization: str | None = Header(default=None)):
    require_token(authorization)
    repo = resolve_repo(req.repo_path)

    add_dirs: list[Path] = []
    for raw in req.add_dirs:
        add_dirs.append(resolve_repo(raw))  # 추가 디렉터리도 같은 화이트리스트 적용

    job = Job(job_id=uuid.uuid4().hex, repo_path=str(repo), prompt=req.prompt)
    _remember(job)
    run_lock = _run_lock(job.repo_path)

    if run_lock.locked() and req.mode == "sync" and WAIT_LOCK_S <= 0:
        job.status = "rejected"
        job.error = "busy"
        raise HTTPException(status_code=409, detail="같은 저장소에서 다른 작업이 실행 중입니다(저장소별 동시 실행 1개).")

    kwargs = dict(
        max_turns=req.max_turns or MAX_TURNS,
        max_budget=req.max_budget_usd if req.max_budget_usd is not None else MAX_BUDGET_USD,
        resume=req.resume_session_id,
        add_dirs=add_dirs,
        branch=req.branch,
        wait_lock_s=WAIT_LOCK_S,
        run_lock=run_lock,
    )

    if req.mode == "async":
        threading.Thread(target=execute_job, args=(job,), kwargs=kwargs, daemon=True).start()
        return JSONResponse(status_code=202, content={"job_id": job.job_id, "status": job.status})

    await asyncio.to_thread(execute_job, job, **kwargs)
    if job.status == "rejected":
        raise HTTPException(status_code=409, detail=job.error or "busy")
    status_code = 200 if job.status == "ok" else 504 if job.status == "timeout" else 422
    return JSONResponse(status_code=status_code, content=job.public())


@app.get("/task/{job_id}")
async def get_task(job_id: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    require_token(authorization)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="그런 작업이 없습니다.")
    return job.public()


@app.get("/tasks")
async def list_tasks(authorization: str | None = Header(default=None)) -> list[dict[str, Any]]:
    require_token(authorization)
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j.started_at or "", reverse=True)[:20]
    return [
        {"job_id": j.job_id, "status": j.status, "repo_path": j.repo_path,
         "started_at": j.started_at, "finished_at": j.finished_at,
         "total_cost_usd": j.total_cost_usd}
        for j in jobs
    ]


if __name__ == "__main__":  # 로컬 실행: python main.py
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=_env_int("PORT", 8787),
        log_level=os.environ.get("LOG_LEVEL", "info"),
    )
