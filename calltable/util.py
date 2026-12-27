"""通用小工具：时间、ID、超时解析、子进程辅助。"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.parse
import uuid

# ---------------------------------------------------------------- 时间与 ID

def now() -> float:
    return time.time()


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def new_id(prefix: str = "job") -> str:
    return f"{prefix}-{time.strftime('%Y%m%d%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"


# ---------------------------------------------------------------- 超时解析

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value, default: int | None = None) -> int:
    """把 '3h' / '90m' / '45' / 3600 解析成秒。"""
    if value is None:
        if default is None:
            raise ValueError("duration is required")
        return default
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower()
    if not text:
        if default is None:
            raise ValueError("duration is empty")
        return default
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
    if not match:
        raise ValueError(f"invalid duration: {value!r}")
    number, unit = match.groups()
    return int(float(number) * _UNITS[unit or "s"])


_SIZE_UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3,
               "t": 1024 ** 4}


def parse_size(value) -> int | None:
    """把 '16G' / '512M' / 1024 解析成字节；无法解析返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower().replace("ib", "").replace("b", "")
    if not text:
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmgt]?)", text)
    if not match:
        return None
    number, unit = match.groups()
    return int(float(number) * _SIZE_UNITS[unit])


def version_tuple(text) -> tuple[int, ...]:
    """'0.2.0' / 'calltable/0.2.0' → (0, 2, 0)；无法解析返回 ()。"""
    if not text:
        return ()
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(text))
    if not match:
        return ()
    return tuple(int(part) for part in match.groups() if part is not None)


def human_bytes(n) -> str:
    value = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def human_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


# ---------------------------------------------------------------- 提交人

def default_submitter() -> str:
    """默认提交人：CALLTABLE_SUBMITTER，否则 hostname/username。"""
    explicit = os.environ.get("CALLTABLE_SUBMITTER", "").strip()
    if explicit:
        return explicit
    try:
        user = os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"
    except Exception:  # pragma: no cover - 极端环境
        user = "unknown"
    try:
        host = socket.gethostname()
    except Exception:  # pragma: no cover
        host = "host"
    return f"{host}/{user}"


#: 项目名统一格式（I4）：字母数字开头，可含 . _ -，最长 64。
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: 幂等 key 和 supersede key 的合法字符与长度（hub 与 CLI 共用）。
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,200}")


def valid_project_name(name: str) -> bool:
    return bool(name) and bool(PROJECT_RE.fullmatch(name))


#: 随提交送给 hub 的产物 glob（``artifact_patterns``）的上限。仓库声明由写被测
#: 代码的人提供，glob 转成的正则会回溯，所以限制条数、长度和通配段数；
#: hub（``Hub._job_artifact_patterns``）和客户端（``repoconf``）共用这一份。
MAX_ARTIFACT_PATTERNS = 100
MAX_ARTIFACT_PATTERN_LENGTH = 256
#: 连续的 ``*`` 算一段（``**`` 是一段，``*a*`` 是两段）。
MAX_ARTIFACT_PATTERN_WILDCARDS = 4


def artifact_pattern_problem(pattern: str) -> str | None:
    """检查一条（已去掉首尾空白的）产物 glob；合格返回 None，否则返回原因。"""
    # 与平台无关地判断：执行器可能在 Windows 上，hub 在 Linux 上。
    if (".." in re.split(r"[\\/]+", pattern)
            or pattern.startswith(("/", "\\"))
            or re.match(r"[A-Za-z]:", pattern)):
        return f"must be a worktree-relative glob: {pattern!r}"
    if len(pattern) > MAX_ARTIFACT_PATTERN_LENGTH:
        return (f"must be at most {MAX_ARTIFACT_PATTERN_LENGTH} characters, "
                f"got {len(pattern)}")
    runs = len(re.findall(r"\*+", pattern))
    if runs > MAX_ARTIFACT_PATTERN_WILDCARDS:
        return (f"must contain at most {MAX_ARTIFACT_PATTERN_WILDCARDS} "
                f"wildcard runs ('*' or '**'), got {runs}: {pattern!r}")
    return None


#: 按需主机（例如 Cloud Run）的状态值；hub（cloudrun / hosts_view）、CLI
#: （ct hosts / ct doctor）共用这一组定义。
ON_DEMAND_STATUS_READY = "ready"
ON_DEMAND_STATUS_OVER_BUDGET = "over_budget"
ON_DEMAND_STATUS_COOLING_DOWN = "cooling_down"
ON_DEMAND_STATUS_DISABLED = "disabled"
ON_DEMAND_STATUS_LABELS = {
    ON_DEMAND_STATUS_READY: "online",
    ON_DEMAND_STATUS_OVER_BUDGET: "over-budget",
    ON_DEMAND_STATUS_COOLING_DOWN: "cooling",
    ON_DEMAND_STATUS_DISABLED: "disabled",
}


def host_status_label(host: dict) -> str:
    """主机在 CLI 文本输出里的状态词（``ct hosts`` 与 ``ct doctor`` 共用）。"""
    fallback = "online" if host.get("online") else "offline"
    if host.get("on_demand"):
        return ON_DEMAND_STATUS_LABELS.get(str(host.get("status") or ""),
                                           fallback)
    return fallback


# ---------------------------------------------------------------- 任务上下文

MAX_REF_URL_LENGTH = 2048
MAX_JOB_DESCRIPTION_LENGTH = 500
MAX_JOB_NOTE_LENGTH = 1000

_PR_PATH_RE = re.compile(
    r"/(?:pull|pulls|merge_requests|pull-requests)/\d+(?:/|$)", re.IGNORECASE)
_ISSUE_PATH_RE = re.compile(
    r"/(?:-/)?issues/\d+(?:/|$)", re.IGNORECASE)
_REF_NUMERIC_PATH_RE = re.compile(
    r"/(?:issues|issue|pull|pulls|merge_requests|pull-requests|pr|mr)/(\d+)(?:/|$)",
    re.IGNORECASE)
_REF_KEY_PATH_RE = re.compile(
    r"/(?:issue|issues|browse|ticket|tickets)/([A-Za-z][A-Za-z0-9]*-\d+)(?:/|$)",
    re.IGNORECASE)
_REF_STANDALONE_KEY_RE = re.compile(r"/([A-Z][A-Z0-9]{1,15}-\d+)(?:/|$)")
_REF_KEY_VALUE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*-\d+$")


def validate_ref_url(url, *, kind: str) -> str:
    """校验 issue_url / pr_url：只允许 http/https，无空白/控制字符，防止填反。"""
    if url is None:
        return ""
    if not isinstance(url, str):
        raise ValueError(f"{kind} must be a string")
    text = url.strip()
    if not text:
        return ""
    if len(text) > MAX_REF_URL_LENGTH:
        raise ValueError(
            f"{kind} must be at most {MAX_REF_URL_LENGTH} characters")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError(
            f"{kind} must be a valid http/https URL without spaces: {text!r}")
    parsed = urllib.parse.urlparse(text)
    if (parsed.scheme.lower() not in ("http", "https")
            or not parsed.netloc
            or not parsed.hostname):
        raise ValueError(f"{kind} must be a valid http/https URL: {text!r}")
    path = parsed.path or ""
    if kind == "issue_url" and _PR_PATH_RE.search(path):
        raise ValueError(
            f"issue_url looks like a PR/MR URL ({text!r}); "
            "pass it as pr_url (--pr) instead")
    if kind == "pr_url" and _ISSUE_PATH_RE.search(path):
        raise ValueError(
            f"pr_url looks like an issue URL ({text!r}); "
            "pass it as issue_url (--issue) instead")
    return text


def validate_job_text(value, *, field: str, max_length: int) -> str:
    """校验任务自然语言说明或备注。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if "\x00" in value:
        raise ValueError(f"{field} must not contain NUL bytes")
    text = value.strip()
    if len(text) > max_length:
        raise ValueError(
            f"{field} must be at most {max_length} characters, got {len(text)}")
    return text


def validate_job_metadata(*, issue_url="", pr_url="", description="",
                          note="", label="",
                          require_context: bool = True) -> dict[str, str]:
    """校验排队任务的上下文：issue/PR URL 或自然语言说明，以及可选备注。

    旧的 ``label`` 已被替代；任何非空 ``label`` 都会被明确拒绝并给出新参数提示。
    """
    if label is not None and not isinstance(label, str):
        raise ValueError(
            "label has been replaced; pass issue_url (--issue) and/or "
            "pr_url (--pr), or a natural-language description (--description) "
            "when neither applies (optional: note / --note)")
    if str(label or "").strip():
        raise ValueError(
            "label has been replaced; pass issue_url (--issue) and/or "
            "pr_url (--pr), or a natural-language description (--description) "
            "when neither applies (optional: note / --note)")
    clean_issue = validate_ref_url(issue_url, kind="issue_url")
    clean_pr = validate_ref_url(pr_url, kind="pr_url")
    clean_desc = validate_job_text(
        description, field="description",
        max_length=MAX_JOB_DESCRIPTION_LENGTH)
    clean_note = validate_job_text(
        note, field="note", max_length=MAX_JOB_NOTE_LENGTH)
    if clean_desc and not any(ch.isalnum() for ch in clean_desc):
        raise ValueError(
            "description must describe the task in natural language "
            "(not just punctuation)")
    if require_context and not (clean_issue or clean_pr or clean_desc):
        raise ValueError(
            "each queued job must include issue_url (--issue) and/or "
            "pr_url (--pr), or a natural-language description (--description) "
            "when neither applies")
    return {
        "issue_url": clean_issue,
        "pr_url": clean_pr,
        "description": clean_desc,
        "note": clean_note,
    }


def extract_ref_number(url: str) -> str:
    """从 issue / PR URL 提取简洁编号（如 ``#31``、``ENG-123``）；提取不到返回空串。"""
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    path = (parsed.path or "").rstrip("/")
    match = _REF_NUMERIC_PATH_RE.search(path)
    if match:
        return f"#{match.group(1)}"
    match = _REF_KEY_PATH_RE.search(path)
    if match:
        return match.group(1).upper()
    match = _REF_STANDALONE_KEY_RE.search(path)
    if match:
        return match.group(1)
    match = re.search(r"/(\d+)$", path)
    if match:
        return f"#{match.group(1)}"
    query = urllib.parse.parse_qs(parsed.query)
    for key in ("id", "issue", "pr", "ticket"):
        values = query.get(key) or []
        if not values:
            continue
        val = values[0].strip()
        if val.isdigit():
            return f"#{val}"
        if _REF_KEY_VALUE_RE.fullmatch(val):
            return val.upper()
    return ""


def format_job_context(job: dict) -> str:
    """单行 CLI 摘要：优先展示 issue / PR 编号与任务说明，兼容旧库的 label。"""
    parts: list[str] = []
    issue_url = str(job.get("issue_url") or "").strip()
    pr_url = str(job.get("pr_url") or "").strip()
    desc = " ".join(str(job.get("description") or "").split())
    note = " ".join(str(job.get("note") or "").split())
    legacy = " ".join(str(job.get("label") or "").split())
    if issue_url:
        parts.append(f"issue:{extract_ref_number(issue_url) or issue_url}")
    if pr_url:
        parts.append(f"pr:{extract_ref_number(pr_url) or pr_url}")
    if desc:
        parts.append(desc)
    elif not parts and not note and legacy:
        parts.append(legacy)
    if note and not desc:
        parts.append(f"({note})")
    return " ".join(parts)


# ---------------------------------------------------------------- 小工具

def json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_loads(value, default=None):
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def is_windows() -> bool:
    return sys.platform.startswith("win")


def tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]
