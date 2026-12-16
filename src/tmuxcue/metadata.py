from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from typing import Callable

from .agy import (
    agy_annotation_title,
    agy_bound_conversation_id,
    agy_configured_model,
    agy_conversation_from_command,
    agy_model_from_command,
    agy_open_conversation_ids,
    agy_runtime_snapshot,
    agy_state_dir,
    agy_transcript_model,
    latest_agy_input,
    load_agy_conversation,
    normalize_agy_model,
)
from .core import Metadata, PaneRow, clean_text, is_generic_input, shorten
from .processes import (
    ProcessInfo,
    ProcessSnapshot,
    discover_agent_processes,
    discover_codex_background_threads,
)

UUID_RE = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
RuntimeSnapshot = tuple[str | None, float]


def event_timestamp(value: object) -> float:
    if isinstance(value, (int, float)):
        timestamp = float(value)
        return timestamp / 1000 if timestamp > 10_000_000_000 else timestamp
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        timestamp = float(value)
        return timestamp / 1000 if timestamp > 10_000_000_000 else timestamp
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def default_command(args: tuple[str, ...], timeout: float = 5) -> str:
    try:
        return subprocess.check_output(
            args,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        ).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return ""


class MetadataResolver:
    def __init__(
        self,
        *,
        home: Path | None = None,
        topic_width: int = 38,
        command: Callable[[tuple[str, ...], float], str] = default_command,
        proc_root: Path = Path("/proc"),
        uid: int | None = None,
    ):
        self.home = Path(home or Path.home())
        self.codex_home = Path(os.environ.get("CODEX_HOME", self.home / ".codex"))
        self.claude_home = Path(os.environ.get("CLAUDE_HOME", self.home / ".claude"))
        self.topic_width = topic_width
        self.command = command
        self.proc_root = Path(proc_root)
        self.uid = os.getuid() if uid is None else uid
        self._process_snapshot: ProcessSnapshot = {}
        self._process_snapshot_at = 0.0
        self._codex_background_threads: set[str] = set()
        self._codex_background_at = 0.0
        self._agy_state_dirs: dict[str, Path] = {}
        self._agy_ui_models: dict[tuple[int, int, str], tuple[str, float]] = {}

    def run(self, *args: str, timeout: float = 5) -> str:
        return self.command(tuple(args), timeout)

    def process_snapshot(self, max_age: float = 1.0) -> ProcessSnapshot:
        now = time.monotonic()
        if now - self._process_snapshot_at >= max_age:
            self._process_snapshot = discover_agent_processes(
                self.proc_root, self.uid
            )
            self._process_snapshot_at = now
        return self._process_snapshot

    def codex_background_threads(self, max_age: float = 1.0) -> set[str]:
        now = time.monotonic()
        if now - self._codex_background_at >= max_age:
            self._codex_background_threads = discover_codex_background_threads(
                self.proc_root, self.uid
            )
            self._codex_background_at = now
        return self._codex_background_threads

    def has_codex_background_process(self, session_id: str) -> bool:
        return bool(session_id) and session_id in self.codex_background_threads()

    def foreground_process(self, pane: str, agent: str, tty: str = "") -> ProcessInfo | None:
        tty = tty or self.run("tmux", "display-message", "-p", "-t", pane, "#{pane_tty}")
        if not tty:
            return None
        return self.process_snapshot().get((tty, agent))

    def resolve(
        self,
        row: PaneRow,
        processes: ProcessSnapshot | None = None,
        hook_events: dict[tuple[str, str], dict] | None = None,
    ) -> Metadata:
        cwd = row.cwd_hint or self.run(
            "tmux", "display-message", "-p", "-t", row.pane, "#{pane_current_path}"
        )
        if row.pid:
            process = (row.pid, row.started_at, row.cmdline)
        elif processes is not None and row.tty:
            process = processes.get((row.tty, row.agent))
        else:
            process = self.foreground_process(row.pane, row.agent, row.tty)

        if row.agent == "codex":
            model, topic, session_id = self.codex_metadata(
                cwd,
                process,
                row.subject,
                allow_cwd_fallback=False,
            )
        elif row.agent == "claude":
            model, topic, session_id = self.claude_metadata(
                cwd, process[0] if process else None
            )
        elif row.agent == "agy":
            model, topic, session_id = self.agy_metadata(
                cwd,
                row.tty,
                process,
                hook_events or {},
                ui_model=row.ui_model,
            )
            fallback_subject = Path(cwd).name if cwd else row.subject
            topic = shorten(topic or fallback_subject, self.topic_width)
            return Metadata(row.agent, model, topic, session_id)
        else:
            model, topic, session_id = "", row.subject, ""

        topic = shorten(topic or row.subject or Path(cwd).name, self.topic_width)
        return Metadata(row.agent, model, topic, session_id)

    def codex_database(self) -> Path | None:
        databases = sorted(
            self.codex_home.glob("state_*.sqlite"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        return databases[0] if databases else None

    def codex_goals_database(self) -> Path | None:
        try:
            databases = sorted(
                self.codex_home.glob("goals_*.sqlite"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return None
        return databases[0] if databases else None

    def codex_goal_snapshot(self, session_id: str) -> RuntimeSnapshot:
        database = self.codex_goals_database()
        if database is None or not session_id:
            return None, 0.0
        try:
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            row = connection.execute(
                """
                select status, updated_at_ms
                  from thread_goals
                 where thread_id=?
                """,
                (session_id,),
            ).fetchone()
        except sqlite3.Error:
            return None, 0.0
        finally:
            try:
                connection.close()
            except (UnboundLocalError, sqlite3.Error):
                pass
        if not row:
            return None, 0.0
        states = {
            "active": "goal_active",
            "blocked": "goal_blocked",
            "paused": "idle",
            "complete": "idle",
            "usage_limited": "idle",
            "budget_limited": "idle",
        }
        state = states.get(str(row[0] or ""))
        try:
            timestamp = float(row[1]) / 1000
        except (TypeError, ValueError):
            timestamp = 0.0
        if state is None or timestamp <= 0:
            return None, 0.0
        return state, timestamp

    def codex_open_session_ids(self, pid: int) -> set[str]:
        if pid <= 0:
            return set()
        process = self.proc_root / str(pid)
        try:
            if process.stat().st_uid != self.uid:
                return set()
            entries = list((process / "fd").iterdir())
        except OSError:
            return set()
        try:
            codex_home = self.codex_home.resolve()
        except OSError:
            codex_home = self.codex_home

        session_ids: set[str] = set()
        for entry in entries:
            try:
                target = Path(
                    os.readlink(entry).removesuffix(" (deleted)")
                ).resolve()
                relative = target.relative_to(codex_home)
            except (OSError, RuntimeError, ValueError):
                continue
            if not relative.parts:
                continue
            if relative.parts[0] == "sessions" and target.suffix == ".jsonl":
                match = UUID_RE.search(target.name)
            elif (
                relative.parts[0] == "thread-writer-locks"
                and target.suffix == ".lock"
            ):
                match = UUID_RE.fullmatch(target.stem)
            else:
                match = None
            if match:
                session_ids.add(match.group(0))
        return session_ids

    def codex_logged_session_id(self, pid: int, started_at: int) -> str:
        if pid <= 0:
            return ""
        process = self.proc_root / str(pid)
        try:
            if process.stat().st_uid != self.uid:
                return ""
        except OSError:
            return ""

        database = self.codex_home / "logs_2.sqlite"
        if not database.is_file():
            return ""

        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                f"file:{database}?mode=ro",
                uri=True,
                timeout=0.05,
            )
            process_row = connection.execute(
                """
                select process_uuid
                  from logs
                 where process_uuid glob ?
                   and ts >= ?
                 order by ts desc, ts_nanos desc, id desc
                 limit 1
                """,
                (f"pid:{pid}:*", max(0, started_at)),
            ).fetchone()
            if not process_row or not process_row[0]:
                return ""
            thread_row = connection.execute(
                """
                select thread_id
                  from logs
                 where process_uuid=?
                   and thread_id is not null
                   and thread_id != ''
                 order by ts desc, ts_nanos desc, id desc
                 limit 1
                """,
                (process_row[0],),
            ).fetchone()
        except sqlite3.Error:
            return ""
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass

        session_id = str(thread_row[0] or "") if thread_row else ""
        return session_id if UUID_RE.fullmatch(session_id) else ""

    def codex_metadata(
        self,
        cwd: str,
        process: ProcessInfo | None,
        subject: str = "",
        *,
        allow_cwd_fallback: bool = True,
    ) -> tuple[str, str, str]:
        database = self.codex_database()
        if database is None:
            return "", "", ""

        started_ms = process[1] * 1000 if process else int(time.time() * 1000)
        match = UUID_RE.search(process[2]) if process else None
        resumed_id = match.group(0) if match else ""
        open_session_ids = self.codex_open_session_ids(process[0] if process else 0)
        logged_id = (
            self.codex_logged_session_id(process[0], process[1])
            if process
            else ""
        )

        try:
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            rows = list(
                connection.execute(
                    """
                    select id, created_at_ms, updated_at_ms, model, title, name
                      from threads
                     where cwd=? and archived=0 and thread_source='user'
                    """,
                    (cwd,),
                )
            )
        except sqlite3.Error:
            return "", "", ""
        finally:
            try:
                connection.close()
            except (UnboundLocalError, sqlite3.Error):
                pass

        if not rows:
            return "", "", ""
        exact = next((row for row in rows if row["id"] == resumed_id), None)
        open_threads = [row for row in rows if row["id"] in open_session_ids]
        logged = next((row for row in rows if row["id"] == logged_id), None)
        named = [
            row
            for row in rows
            if subject and (row["name"] or "").strip() == subject.strip()
        ]
        if exact is not None:
            thread = exact
        elif open_threads:
            thread = max(
                open_threads,
                key=lambda row: row["updated_at_ms"] or 0,
            )
        elif logged is not None:
            thread = logged
        elif len(named) == 1:
            thread = named[0]
        else:
            nearby = [
                row for row in rows
                if abs((row["created_at_ms"] or 0) - started_ms) <= 180_000
            ]
            if nearby:
                thread = min(
                    nearby,
                    key=lambda row: abs((row["created_at_ms"] or 0) - started_ms),
                )
            elif not allow_cwd_fallback:
                return "", "", ""
            else:
                eligible = [
                    row for row in rows
                    if (row["created_at_ms"] or 0) <= started_ms + 120_000
                ]
                thread = max(eligible or rows, key=lambda row: row["updated_at_ms"] or 0)

        topic = (thread["name"] or "").strip()
        if not topic:
            topic = self.latest_codex_input(thread["id"])
        if not topic:
            topic = thread["title"] or ""
        return thread["model"] or "", topic, thread["id"]

    def agy_metadata(
        self,
        cwd: str,
        tty: str,
        process: ProcessInfo | None,
        hook_events: dict[tuple[str, str], dict],
        *,
        ui_model: str = "",
    ) -> tuple[str, str, str]:
        pid = process[0] if process else 0
        started_at = process[1] if process else 0
        command = process[2] if process else ""
        state_dir = agy_state_dir(
            self.home,
            pid,
            proc_root=self.proc_root,
            uid=self.uid,
        )

        session_id = ""
        open_ids = agy_open_conversation_ids(
            state_dir,
            pid,
            proc_root=self.proc_root,
            uid=self.uid,
        )
        if len(open_ids) == 1:
            session_id = next(iter(open_ids))
        elif len(open_ids) > 1:
            candidates = [
                conv
                for cid in open_ids
                if (conv := load_agy_conversation(state_dir, cid)) is not None
            ]
            if candidates:
                session_id = max(candidates, key=lambda c: c.last_modified).conversation_id
            else:
                session_id = sorted(open_ids)[0]

        if not session_id and process:
            session_id = agy_bound_conversation_id(hook_events, process, tty)
        if not session_id and command:
            session_id = agy_conversation_from_command(command)

        command_model = agy_model_from_command(command)
        cache_key = (pid, started_at, session_id or tty)
        clean_ui_model = normalize_agy_model(ui_model)
        if clean_ui_model:
            previous_ui = self._agy_ui_models.get(cache_key)
            if previous_ui is None or previous_ui[0] != clean_ui_model:
                self._agy_ui_models[cache_key] = (clean_ui_model, time.time())
                if len(self._agy_ui_models) > 256:
                    newest = sorted(
                        self._agy_ui_models.items(),
                        key=lambda entry: entry[1][1],
                        reverse=True,
                    )[:128]
                    self._agy_ui_models = dict(newest)

        transcript_model, transcript_time = (
            agy_transcript_model(state_dir, session_id) if session_id else ("", 0.0)
        )
        transcript_is_current = bool(transcript_model) and (
            not command_model
            or started_at <= 0
            or transcript_time <= 0
            or transcript_time >= started_at
        )
        cached_ui_model, cached_ui_time = self._agy_ui_models.get(
            cache_key, ("", 0.0)
        )
        if clean_ui_model:
            model = clean_ui_model
        elif transcript_is_current and transcript_time >= cached_ui_time:
            model = transcript_model
        elif cached_ui_model:
            model = cached_ui_model
        elif command_model:
            model = command_model
        elif transcript_model:
            model = transcript_model
        else:
            model = agy_configured_model(state_dir)

        topic = ""
        if session_id:
            self._agy_state_dirs[session_id] = state_dir
            conversation = load_agy_conversation(state_dir, session_id)
            if conversation is not None:
                topic = conversation.title or conversation.preview
            if not topic:
                topic = agy_annotation_title(state_dir, session_id)
        if not topic and cwd:
            topic = latest_agy_input(state_dir, cwd)
        return model, topic, session_id

    def runtime_snapshot(self, metadata: Metadata) -> RuntimeSnapshot:
        if not metadata.session_id:
            return None, 0.0
        if metadata.agent == "codex":
            goal_state, goal_time = self.codex_goal_snapshot(metadata.session_id)
            if goal_state is not None:
                return goal_state, goal_time
            return self.codex_runtime_snapshot(metadata.session_id)
        if metadata.agent == "claude":
            return self.claude_runtime_snapshot(metadata.session_id)
        if metadata.agent == "agy":
            state_dir = self._agy_state_dirs.get(metadata.session_id) or agy_state_dir(
                self.home
            )
            return agy_runtime_snapshot(state_dir, metadata.session_id)
        return None, 0.0

    def runtime_state(self, metadata: Metadata) -> str | None:
        return self.runtime_snapshot(metadata)[0]

    def codex_runtime_snapshot(self, session_id: str) -> RuntimeSnapshot:
        database = self.codex_database()
        if database is None:
            return None, 0.0
        try:
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            row = connection.execute(
                "select rollout_path from threads where id=?", (session_id,)
            ).fetchone()
        except sqlite3.Error:
            return None, 0.0
        finally:
            try:
                connection.close()
            except (UnboundLocalError, sqlite3.Error):
                pass
        if not row or not row[0]:
            return None, 0.0

        path = Path(row[0])
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - 524_288))
                data = stream.read().decode("utf-8", "replace")
        except OSError:
            return None, 0.0

        state = None
        state_timestamp = 0.0
        for line in data.splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item.get("type") != "event_msg":
                continue
            event = (item.get("payload") or {}).get("type")
            if event == "task_started":
                state = "working"
            elif event == "task_complete":
                state = "idle"
            elif event == "turn_aborted":
                state = "aborted"
            else:
                continue
            state_timestamp = event_timestamp(item.get("timestamp"))
        return state, state_timestamp

    def codex_runtime_state(self, session_id: str) -> str | None:
        return self.codex_runtime_snapshot(session_id)[0]

    def claude_runtime_snapshot(self, session_id: str) -> RuntimeSnapshot:
        sessions_dir = self.claude_home / "sessions"
        if not sessions_dir.exists():
            return None, 0.0
        for path in sessions_dir.glob("*.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if item.get("sessionId") != session_id:
                continue
            status = item.get("status")
            timestamp = event_timestamp(item.get("updatedAt"))
            if status == "busy":
                return "working", timestamp
            if status:
                return "idle", timestamp
        return None, 0.0

    def claude_runtime_state(self, session_id: str) -> str | None:
        return self.claude_runtime_snapshot(session_id)[0]

    def latest_codex_input(self, session_id: str) -> str:
        history = self.codex_home / "history.jsonl"
        if not history.exists():
            return ""
        topic = ""
        try:
            with history.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if item.get("session_id") != session_id or not item.get("text"):
                        continue
                    candidate = clean_text(item["text"])
                    if candidate and not is_generic_input(candidate):
                        topic = item["text"]
        except OSError:
            return ""
        return topic

    def claude_metadata(self, cwd: str, pid: int | None) -> tuple[str, str, str]:
        session = None
        sessions_dir = self.claude_home / "sessions"
        if sessions_dir.exists():
            for path in sessions_dir.glob("*.json"):
                try:
                    item = json.loads(path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                if pid and item.get("pid") == pid:
                    session = item
                    break
                if item.get("cwd") == cwd and (
                    session is None or item.get("updatedAt", 0) > session.get("updatedAt", 0)
                ):
                    session = item
        if not session:
            return "", "", ""

        session_id = session.get("sessionId", "")
        topic = ""
        if session.get("name") and session.get("nameSource") not in (None, "derived"):
            topic = session["name"]
        if not topic:
            topic = self.latest_claude_input(session_id)
        return self.claude_model(session_id), topic, session_id

    def latest_claude_input(self, session_id: str) -> str:
        history = self.claude_home / "history.jsonl"
        if not history.exists():
            return ""
        topic = ""
        try:
            with history.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if item.get("sessionId") != session_id:
                        continue
                    pasted = item.get("pastedContents") or {}
                    pieces = [
                        value["content"]
                        for value in pasted.values()
                        if isinstance(value, dict) and value.get("content")
                    ]
                    candidate = " ".join(pieces) if pieces else item.get("display", "")
                    if (
                        candidate
                        and not candidate.startswith("[Pasted text #")
                        and not is_generic_input(candidate)
                    ):
                        topic = candidate
        except OSError:
            return ""
        return topic

    def claude_model(self, session_id: str) -> str:
        projects = self.claude_home / "projects"
        if not projects.exists() or not session_id:
            return ""
        candidates = list(projects.glob(f"*/{session_id}.jsonl"))
        if not candidates:
            return ""
        model = ""
        try:
            with candidates[0].open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    message = item.get("message") or {}
                    if isinstance(message, dict) and message.get("model"):
                        model = message["model"]
        except OSError:
            return ""
        return model
