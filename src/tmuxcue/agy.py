from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
from urllib.parse import unquote, urlparse

from .core import clean_text, is_generic_input
from .processes import ProcessInfo, read_process_environment_value

UUID_RE = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
FULL_UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
AGY_MODEL_SETTING_RE = re.compile(
    r"<USER_SETTINGS_CHANGE>\s*The user changed setting `Model Selection` from .*? to ([^\r\n.]+)\.",
    re.S,
)

ACTIVE_STEP_STATUSES = {1, 2, 8, 11}  # PENDING, RUNNING, GENERATING, QUEUED
WAITING_STEP_STATUS = 9  # WAITING (for user approval)
ACTIVE_RUN_STATUSES = {
    "CASCADE_RUN_STATUS_RUNNING",
    "CASCADE_RUN_STATUS_BUSY",
    "CASCADE_RUN_STATUS_CANCELING",
}
IDLE_RUN_STATUSES = {
    "CASCADE_RUN_STATUS_IDLE",
}


@dataclass(frozen=True)
class AgyConversation:
    conversation_id: str
    title: str
    preview: str
    workspace_paths: tuple[str, ...]
    status: str
    not_fully_idle: bool
    killed: bool
    last_modified: float
    last_user_input: float


def parse_timestamp(value: object) -> float:
    if isinstance(value, (int, float)):
        number = float(value)
        return number / 1000 if number > 10_000_000_000 else number
    if not isinstance(value, str) or not value:
        return 0.0
    text = value.strip()
    try:
        number = float(text)
        return number / 1000 if number > 10_000_000_000 else number
    except ValueError:
        pass
    normalized = text.replace(" ", "T", 1)
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    # Python datetime.fromisoformat supports up to 6 fractional digits; agy writes 9.
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
    try:
        return datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return 0.0


def _normalize_workspace_uri(uri: str) -> str:
    if not uri:
        return ""
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        path = unquote(parsed.path)
    else:
        path = uri
    return path.rstrip("/") or "/"


def _parse_workspace_uris(raw: str) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(items, list):
        return ()
    paths: list[str] = []
    for item in items:
        if isinstance(item, str) and item:
            paths.append(_normalize_workspace_uri(item))
    return tuple(paths)


def agy_state_dir(
    home: Path,
    pid: int = 0,
    *,
    proc_root: Path = Path("/proc"),
    uid: int | None = None,
) -> Path:
    uid = os.getuid() if uid is None else uid
    if pid > 0:
        custom_dir = read_process_environment_value(
            pid,
            "ANTIGRAVITY_APP_DATA_DIR",
            proc_root=proc_root,
            uid=uid,
        )
        if custom_dir:
            candidate = Path(custom_dir)
            try:
                if candidate.is_absolute() and candidate.stat().st_uid == uid:
                    return candidate
            except OSError:
                pass
        rel_dir = read_process_environment_value(
            pid,
            "ANTIGRAVITY_CONFIG_REL_DIR",
            proc_root=proc_root,
            uid=uid,
        )
        if rel_dir and not Path(rel_dir).is_absolute() and ".." not in Path(rel_dir).parts:
            candidate = Path(home) / rel_dir
            try:
                if candidate.exists() and candidate.stat().st_uid == uid:
                    return candidate
            except OSError:
                pass
    env_override = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "")
    if env_override:
        candidate = Path(env_override)
        if candidate.is_absolute():
            return candidate
    return Path(home) / ".gemini" / "antigravity-cli"


def agy_open_conversation_ids(
    state_dir: Path,
    pid: int,
    *,
    proc_root: Path = Path("/proc"),
    uid: int | None = None,
) -> set[str]:
    """Return conversation IDs actively owned by this Agy process via presence locks.

    Agy holds an exclusive lock under ``presence/<conversation_id>.lock`` only
    for the conversation active in that process. Files under ``conversations/``
    may also be opened transiently for other conversations during startup list
    or background reconciliation, so they must not bind an unrelated pane.
    """
    if pid <= 0:
        return set()
    uid = os.getuid() if uid is None else uid
    process = Path(proc_root) / str(pid)
    try:
        if process.stat().st_uid != uid:
            return set()
        entries = list((process / "fd").iterdir())
    except OSError:
        return set()
    try:
        resolved_root = Path(state_dir).resolve()
    except OSError:
        resolved_root = Path(state_dir)

    conversation_ids: set[str] = set()
    for entry in entries:
        try:
            target = Path(os.readlink(entry).removesuffix(" (deleted)")).resolve()
            relative = target.relative_to(resolved_root)
        except (OSError, RuntimeError, ValueError):
            continue
        if len(relative.parts) >= 2 and relative.parts[0] == "presence" and target.suffix == ".lock":
            match = FULL_UUID_RE.fullmatch(target.stem)
            if match:
                conversation_ids.add(match.group(0))
    return conversation_ids


def agy_conversation_from_command(command: str) -> str:
    try:
        arguments = shlex.split(command)
    except ValueError:
        arguments = (command or "").split()
    for index, value in enumerate(arguments):
        if value in {"--conversation", "--resume", "-r"} and index + 1 < len(arguments):
            candidate = arguments[index + 1]
            if FULL_UUID_RE.fullmatch(candidate):
                return candidate
        for prefix in ("--conversation=", "--resume="):
            if value.startswith(prefix):
                candidate = value.split("=", 1)[1]
                if FULL_UUID_RE.fullmatch(candidate):
                    return candidate
    return ""


def normalize_agy_model(value: str, effort: str = "") -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if not re.search(r"[\s()\u00b7\u2022]", text):
        slug = text
    else:
        slug = re.sub(r"[\s()\u00b7\u2022]+", "-", text.lower()).strip("-")
        slug = re.sub(r"-{2,}", "-", slug)
    clean_effort = re.sub(r"[^a-z0-9]+", "-", (effort or "").strip().lower()).strip("-")
    if clean_effort and slug and not slug.lower().endswith(f"-{clean_effort}"):
        slug = f"{slug}-{clean_effort}"
    return slug


def agy_model_from_command(command: str) -> str:
    try:
        arguments = shlex.split(command)
    except ValueError:
        return ""
    model = ""
    effort = ""
    for index, value in enumerate(arguments):
        if value == "--model" and index + 1 < len(arguments):
            model = arguments[index + 1].strip()
        elif value.startswith("--model="):
            model = value.split("=", 1)[1].strip()
        elif value == "--effort" and index + 1 < len(arguments):
            effort = arguments[index + 1].strip()
        elif value.startswith("--effort="):
            effort = value.split("=", 1)[1].strip()
    return normalize_agy_model(model, effort) if model else ""


def agy_configured_model(state_dir: Path) -> str:
    path = Path(state_dir) / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return ""
    if not isinstance(data, dict):
        return ""
    for key in ("model", "defaultModel"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return normalize_agy_model(value)
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            candidate = value["name"].strip()
            if candidate:
                return normalize_agy_model(candidate)
    return ""


def agy_transcript_model(
    state_dir: Path,
    conversation_id: str,
) -> tuple[str, float]:
    if not conversation_id or not FULL_UUID_RE.fullmatch(conversation_id):
        return "", 0.0
    transcript = (
        Path(state_dir)
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    if not transcript.is_file():
        return "", 0.0
    chunk_size = 524_288
    try:
        file_mtime = transcript.stat().st_mtime
        with transcript.open("rb") as stream:
            offset = stream.seek(0, os.SEEK_END)
            while offset > 0:
                read_start = max(0, offset - chunk_size)
                stream.seek(read_start)
                raw = stream.read(offset - read_start)
                first_newline = raw.find(b"\n") if read_start > 0 else -1
                if read_start > 0 and 0 <= first_newline < len(raw) - 1:
                    body = raw[first_newline + 1 :]
                    next_offset = read_start + first_newline + 1
                else:
                    body = raw
                    next_offset = read_start
                model = ""
                timestamp = 0.0
                for raw_line in body.splitlines():
                    if not raw_line.strip():
                        continue
                    try:
                        item = json.loads(raw_line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(item, dict):
                        continue
                    candidate = ""
                    step_type = item.get("type")
                    if step_type == "PLANNER_RESPONSE" and isinstance(item.get("model"), str):
                        candidate = normalize_agy_model(item["model"])
                    elif step_type == "USER_INPUT" and isinstance(item.get("content"), str):
                        content = item["content"]
                        metadata_tail = (
                            content.rsplit("</USER_REQUEST>", 1)[1]
                            if "</USER_REQUEST>" in content
                            else ""
                        )
                        match = AGY_MODEL_SETTING_RE.search(metadata_tail)
                        if match:
                            selected = match.group(1).strip()
                            if selected.lower() != "none":
                                candidate = normalize_agy_model(selected)
                    if candidate:
                        model = candidate
                        timestamp = (
                            parse_timestamp(item.get("created_at"))
                            or parse_timestamp(item.get("timestamp"))
                            or file_mtime
                        )
                if model:
                    return model, timestamp
                if next_offset >= offset:
                    next_offset = read_start
                offset = next_offset
    except OSError:
        return "", 0.0
    return "", 0.0


def agy_bound_conversation_id(
    events: dict[tuple[str, str], dict],
    process: ProcessInfo,
    tty: str,
) -> str:
    pid, started_at, _command = process
    selected_id = ""
    selected_timestamp = 0.0
    for (agent, session_id), event in events.items():
        if agent != "agy":
            continue
        try:
            event_pid = int(event.get("pid", 0))
            event_started_at = int(event.get("started_at", 0))
            event_timestamp = float(event.get("timestamp", 0))
        except (TypeError, ValueError):
            continue
        if (
            event_pid != pid
            or event_started_at != started_at
            or str(event.get("tty") or "") != tty
            or event_timestamp < started_at
        ):
            continue
        if event_timestamp >= selected_timestamp:
            selected_id = session_id
            selected_timestamp = event_timestamp
    return selected_id


def load_agy_conversation(
    state_dir: Path,
    conversation_id: str,
) -> AgyConversation | None:
    if not conversation_id or not FULL_UUID_RE.fullmatch(conversation_id):
        return None
    database = Path(state_dir) / "conversation_summaries.db"
    if not database.is_file():
        return None
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"file:{database}?mode=ro",
            uri=True,
            timeout=0.05,
        )
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            select conversation_id, title, preview, workspace_uris, status,
                   not_fully_idle, killed, last_modified_time, last_user_input_time
              from conversation_summaries
             where conversation_id=?
            """,
            (conversation_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
    if row is None:
        return None
    return AgyConversation(
        conversation_id=str(row["conversation_id"] or ""),
        title=clean_text(str(row["title"] or "")),
        preview=clean_text(str(row["preview"] or "")),
        workspace_paths=_parse_workspace_uris(str(row["workspace_uris"] or "")),
        status=str(row["status"] or ""),
        not_fully_idle=bool(row["not_fully_idle"]),
        killed=bool(row["killed"]),
        last_modified=parse_timestamp(row["last_modified_time"]),
        last_user_input=parse_timestamp(row["last_user_input_time"]),
    )


def agy_annotation_title(state_dir: Path, conversation_id: str) -> str:
    if not conversation_id or not FULL_UUID_RE.fullmatch(conversation_id):
        return ""
    path = Path(state_dir) / "annotations" / f"{conversation_id}.pbtxt"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    match = re.search(r'^\s*title\s*:\s*"((?:[^"\\]|\\.)*)"', text, flags=re.M)
    if not match:
        return ""
    raw = match.group(1)
    try:
        decoded = json.loads(f'"{raw}"')
    except json.JSONDecodeError:
        decoded = raw
    return clean_text(decoded)


def latest_agy_input(state_dir: Path, cwd: str) -> str:
    history = Path(state_dir) / "history.jsonl"
    if not history.is_file():
        return ""
    normalized_cwd = _normalize_workspace_uri(cwd) if cwd else ""
    topic = ""
    try:
        with history.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "slash_command":
                    continue
                workspace = item.get("workspace")
                if normalized_cwd and isinstance(workspace, str) and workspace:
                    if _normalize_workspace_uri(workspace) != normalized_cwd:
                        continue
                display = item.get("display")
                if not isinstance(display, str):
                    continue
                candidate = clean_text(display)
                if candidate and not is_generic_input(candidate):
                    topic = candidate
    except OSError:
        return ""
    return topic


def _conversation_step_statuses(
    state_dir: Path,
    conversation_id: str,
) -> tuple[set[int], float]:
    conv_db = Path(state_dir) / "conversations" / f"{conversation_id}.db"
    if not conv_db.is_file():
        return set(), 0.0
    step_mtime = 0.0
    for suffix in ("", "-wal"):
        candidate = conv_db if not suffix else conv_db.with_name(conv_db.name + suffix)
        try:
            step_mtime = max(step_mtime, candidate.stat().st_mtime)
        except OSError:
            pass
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"file:{conv_db}?mode=ro",
            uri=True,
            timeout=0.05,
        )
        statuses = {
            int(row[0])
            for row in connection.execute("select distinct status from steps")
            if row and row[0] is not None
        }
        return statuses, step_mtime
    except (sqlite3.Error, ValueError, TypeError):
        return set(), step_mtime
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass


def _agy_descendant_runtime_snapshot(
    state_dir: Path,
    conversation_id: str,
) -> tuple[str | None, float]:
    """Inspect active non-killed subagents and swarm workers under a conversation."""
    database = Path(state_dir) / "conversation_summaries.db"
    if not database.is_file():
        return None, 0.0
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"file:{database}?mode=ro",
            uri=True,
            timeout=0.05,
        )
        connection.row_factory = sqlite3.Row
        rows = list(
            connection.execute(
                """
                with recursive descendants(conversation_id, depth) as (
                    select conversation_id, 1
                      from conversation_summaries
                     where parent_conversation_id = ?
                       and killed = 0
                    union all
                    select c.conversation_id, d.depth + 1
                      from conversation_summaries c
                      join descendants d on c.parent_conversation_id = d.conversation_id
                     where c.killed = 0
                       and d.depth < 8
                )
                select distinct c.conversation_id, c.status, c.not_fully_idle, c.last_modified_time
                  from conversation_summaries c
                  join descendants d on c.conversation_id = d.conversation_id
                """,
                (conversation_id,),
            )
        )
    except sqlite3.Error:
        return None, 0.0
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    active_ids: list[str] = []
    inspect_waiting_ids: list[str] = []
    event_time = 0.0
    for row in rows:
        child_id = str(row["conversation_id"] or "")
        if not child_id or not FULL_UUID_RE.fullmatch(child_id):
            continue
        status = str(row["status"] or "")
        not_fully_idle = bool(row["not_fully_idle"])
        if status in ACTIVE_RUN_STATUSES:
            active_ids.append(child_id)
            inspect_waiting_ids.append(child_id)
            event_time = max(event_time, parse_timestamp(row["last_modified_time"]))
        elif not_fully_idle:
            inspect_waiting_ids.append(child_id)
            event_time = max(event_time, parse_timestamp(row["last_modified_time"]))

    for child_id in inspect_waiting_ids:
        child_statuses, child_mtime = _conversation_step_statuses(state_dir, child_id)
        event_time = max(event_time, child_mtime)
        if WAITING_STEP_STATUS in child_statuses:
            return "blocked", event_time

    if active_ids:
        return "subagent_active", event_time
    return None, 0.0


def agy_runtime_snapshot(
    state_dir: Path,
    conversation_id: str,
) -> tuple[str | None, float]:
    if not conversation_id or not FULL_UUID_RE.fullmatch(conversation_id):
        return None, 0.0

    # Check per-conversation steps DB first for live WAITING/RUNNING step states
    # because conversation_summaries.db may lag behind in-flight step updates.
    statuses, step_mtime = _conversation_step_statuses(state_dir, conversation_id)
    step_state: str | None = None
    if WAITING_STEP_STATUS in statuses:
        step_state = "blocked"
    elif statuses & ACTIVE_STEP_STATUSES:
        step_state = "working"

    summary = load_agy_conversation(state_dir, conversation_id)
    summary_time = summary.last_modified if summary is not None else 0.0
    child_state, child_time = _agy_descendant_runtime_snapshot(
        state_dir, conversation_id
    )
    event_time = max(step_mtime, summary_time, child_time)

    if step_state == "blocked" or child_state == "blocked":
        return "blocked", event_time
    if child_state == "subagent_active":
        return "subagent_active", event_time
    if (
        step_state == "working"
        and summary is not None
        and summary.status in IDLE_RUN_STATUSES
        and summary.not_fully_idle
    ):
        return "task_active", event_time
    if step_state == "working":
        return "working", event_time
    if summary is None:
        return None, 0.0
    if summary.status in ACTIVE_RUN_STATUSES or summary.not_fully_idle:
        return "working", event_time
    if summary.status in IDLE_RUN_STATUSES:
        return "idle", event_time
    return None, 0.0
