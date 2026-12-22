import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from tmuxcue.core import Metadata, PaneRow
from tmuxcue.service import IndicatorDaemon, TmuxClient


class DaemonTests(unittest.TestCase):
    def test_codex_history_event_marks_matching_window_running(self):
        with tempfile.TemporaryDirectory() as directory:
            codex_home = Path(directory)
            history = codex_home / "history.jsonl"
            history.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
                daemon = IndicatorDaemon()
                daemon.metadata["codex:0"] = Metadata(
                    "codex", "gpt-test", "topic", "session-1"
                )
                with history.open("a", encoding="utf-8") as stream:
                    stream.write(
                        json.dumps(
                            {"session_id": "session-1", "ts": int(time.time()), "text": "run"}
                        )
                        + "\n"
                    )
                with redirect_stdout(io.StringIO()):
                    affected = daemon.poll_prompt_events(time.time())
                self.assertEqual(affected, {"codex:0"})
                self.assertIn("codex:0", daemon.prompts)

    def test_fresh_hook_events_override_a_cached_working_scan(self):
        daemon = IndicatorDaemon()
        row = PaneRow("%1", "s:0", "codex", "working", "/tmp", "", "/dev/pts/1")
        now = time.time()
        daemon.last_scan = now - 1
        self.assertEqual(
            daemon.resolve_state(
                row, "working", None, {"state": "approval", "timestamp": now}, now
            ),
            "approval",
        )
        self.assertEqual(
            daemon.resolve_state(
                row, "working", None, {"state": "done", "timestamp": now}, now
            ),
            "done",
        )

        daemon.last_scan = now + 1
        self.assertEqual(
            daemon.resolve_state(
                row, "working", None, {"state": "approval", "timestamp": now}, now
            ),
            "running",
        )

    def test_fresh_working_scan_supersedes_older_approval_hook(self):
        daemon = IndicatorDaemon()
        now = time.time()
        row = PaneRow(
            "%1", "s:0", "codex", "working", "/tmp", "", "/dev/pts/1"
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.last_scan = now
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("working", now - 20)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "working")
        self.assertEqual(daemon.observation_time(row), now)
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                None,
                {
                    "state": "approval",
                    "event": "PermissionRequest",
                    "timestamp": now - 5,
                },
                now,
            ),
            "running",
        )

    def test_agy_live_pane_beats_stale_db_summary_and_blocks_on_waiting_step(self):
        daemon = IndicatorDaemon()
        now = time.time()
        working_row = PaneRow(
            "%2",
            "a:0",
            "agy",
            "working",
            "/repo",
            "",
            "/dev/pts/4",
            321,
            int(now - 100),
            "/opt/agy/bin/agy --model neon-xhigh",
        )
        idle_row = PaneRow(
            "%2",
            "a:0",
            "agy",
            "idle",
            "/repo",
            "",
            "/dev/pts/4",
            321,
            int(now - 100),
            "/opt/agy/bin/agy --model neon-xhigh",
        )
        metadata = Metadata("agy", "neon-xhigh", "topic", "conv-1")
        daemon.last_scan = now

        # Live working pane stays running even when conversation_summaries.db
        # reports stale CASCADE_RUN_STATUS_IDLE with a fresh WAL mtime.
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", now + 1)
        )
        raw_state = daemon.raw_state("a:0", working_row, metadata, now)
        self.assertEqual(raw_state, "working")
        self.assertEqual(
            daemon.resolve_state(
                working_row,
                raw_state,
                None,
                {"state": "done", "event": "Stop", "timestamp": now - 5},
                now,
            ),
            "running",
        )

        # Live idle pane becomes done even when conversation_summaries.db lags
        # behind as CASCADE_RUN_STATUS_RUNNING.
        daemon.runtime_times["a:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("working", now)
        )
        raw_state = daemon.raw_state("a:0", idle_row, metadata, now + 2)
        self.assertEqual(raw_state, "idle")
        self.assertEqual(
            daemon.resolve_state(idle_row, raw_state, None, None, now + 2),
            "done",
        )

        # Waiting-for-approval step in sqlite promotes an idle pane to blocked.
        daemon.runtime_times["a:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("blocked", now + 4)
        )
        raw_state = daemon.raw_state("a:0", idle_row, metadata, now + 4)
        self.assertEqual(raw_state, "blocked")
        self.assertEqual(
            daemon.resolve_state(idle_row, raw_state, None, None, now + 4),
            "approval",
        )

        # Active swarm workers / background subagents put an idle pane
        # (including swarm board overlay) into background state and beat a Stop hook.
        daemon.runtime_times["a:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("subagent_active", now + 3)
        )
        raw_state = daemon.raw_state("a:0", idle_row, metadata, now + 6)
        self.assertEqual(raw_state, "background")
        self.assertEqual(
            daemon.resolve_state(
                idle_row,
                raw_state,
                None,
                {"state": "done", "event": "Stop", "timestamp": now + 5},
                now + 6,
            ),
            "background",
        )

        # When the foreground turn is also actively working alongside swarm workers,
        # foreground running takes precedence over background.
        daemon.last_scan = now + 7
        raw_state = daemon.raw_state("a:0", working_row, metadata, now + 7)
        self.assertEqual(raw_state, "working")
        self.assertEqual(
            daemon.resolve_state(working_row, raw_state, None, None, now + 7),
            "running",
        )

        # Active background command/timer tasks also keep an idle/overlay pane in
        # background state even after the turn's Stop hook fired.
        daemon.runtime_times["a:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("task_active", now + 7)
        )
        raw_state = daemon.raw_state("a:0", idle_row, metadata, now + 9)
        self.assertEqual(raw_state, "background")
        self.assertEqual(
            daemon.resolve_state(
                idle_row,
                raw_state,
                None,
                {"state": "done", "event": "Stop", "timestamp": now + 8},
                now + 9,
            ),
            "background",
        )
        self.assertEqual(
            IndicatorDaemon.format_title(idle_row, "background", metadata, 0),
            ("⏳", "⏳ [tmux] agy/neon-xhigh: topic"),
        )
        self.assertEqual(
            IndicatorDaemon.format_title(idle_row, "background", metadata, 1),
            ("⌛", "⌛ [tmux] agy/neon-xhigh: topic"),
        )

    def test_claude_busy_runtime_promotes_an_idle_native_pane(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%8",
            "g:0",
            "claude",
            "idle",
            "/repo",
            "",
            "/dev/pts/8",
            401,
            int(now - 100),
            "claude",
        )
        metadata = Metadata("claude", "gemini-test", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("working", now - 30)
        )

        raw_state = daemon.raw_state("g:0", row, metadata, now)

        self.assertEqual(raw_state, "working")
        self.assertEqual(daemon.observation_time(row), now)
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                None,
                {
                    "state": "done",
                    "event": "Stop",
                    "timestamp": now - 5,
                },
                now,
            ),
            "running",
        )

    def test_claude_blocked_pane_beats_busy_runtime(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%8",
            "g:0",
            "claude",
            "blocked",
            "/repo",
            "",
            "/dev/pts/8",
        )
        metadata = Metadata("claude", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("working", now)
        )

        raw_state = daemon.raw_state("g:0", row, metadata, now)

        self.assertEqual(raw_state, "blocked")
        daemon.metadata_resolver.runtime_snapshot.assert_not_called()
        self.assertEqual(
            daemon.resolve_state(row, raw_state, None, None, now),
            "approval",
        )

    def test_claude_idle_runtime_and_missing_runtime_remain_idle(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%8",
            "g:0",
            "claude",
            "idle",
            "/repo",
            "",
            "/dev/pts/8",
        )
        metadata = Metadata("claude", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", now)
        )

        self.assertEqual(daemon.raw_state("g:0", row, metadata, now), "idle")
        daemon.metadata_resolver.runtime_snapshot.assert_called_once()

        daemon.runtime_times["g:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=(None, 0.0)
        )
        self.assertEqual(
            daemon.raw_state("g:0", row, metadata, now + 2),
            "idle",
        )
        daemon.metadata_resolver.runtime_snapshot.assert_called_once()

    def test_codex_active_goal_promotes_idle_pane_and_supersedes_done(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_active", now - 30)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "working")
        self.assertEqual(daemon.observation_time(row), now)
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                None,
                {
                    "state": "done",
                    "event": "Stop",
                    "timestamp": now - 5,
                },
                now,
            ),
            "running",
        )

    def test_codex_working_pane_supersedes_stale_blocked_goal(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "working",
            "/repo",
            "",
            "/dev/pts/1",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_blocked", now - 3600)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "working")
        self.assertEqual(daemon.observation_time(row), now)
        self.assertEqual(
            daemon.resolve_state(row, raw_state, None, None, now),
            "running",
        )

    def test_active_side_idle_ignores_parent_goal(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        daemon.tmux_detector.process_provider = lambda _root, _uid: {}
        daemon.tmux_detector.command = Mock(
            side_effect=[
                "%1\ts:0.0\tcodex\t/repo\tTask | repo\t/dev/pts/1",
                "  Worked for 1m 12s\n"
                "────────\n"
                "› Ask a follow-up question\n"
                "────────\n"
                "  gpt-test · ~/repo · Task · Agent\n"
                "  ← for agents · ? for shortcuts · Side 1/1 from main · ^/ to cycle · ^c to stop & leave\n",
            ]
        )
        row = daemon.tmux_detector.scan()["s:0"]
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_active", now - 30)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "idle")
        self.assertEqual(
            daemon.resolve_state(row, raw_state, None, None, now),
            "done",
        )
        daemon.metadata_resolver.runtime_snapshot.assert_not_called()

    def test_active_side_working_ignores_parent_done_hook(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "working",
            "/repo",
            "",
            "/dev/pts/1",
            side_active=True,
        )
        daemon.rows = {"s:0": row}
        daemon.metadata = {
            "s:0": Metadata("codex", "model", "topic", "session")
        }
        daemon.tmux.set_many = Mock(return_value=True)
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", now)
        )

        changed = daemon.apply_targets(
            {"s:0"},
            {
                ("codex", "session"): {
                    "state": "done",
                    "timestamp": now + 1,
                }
            },
            now,
        )

        self.assertTrue(changed)
        self.assertEqual(daemon.applied["s:0"][0], "running")
        daemon.metadata_resolver.runtime_snapshot.assert_not_called()

    def test_active_side_blocked_ignores_parent_goal(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "blocked",
            "/repo",
            "",
            "/dev/pts/1",
            side_active=True,
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_active", now - 30)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "blocked")
        self.assertEqual(
            daemon.resolve_state(row, raw_state, None, None, now),
            "approval",
        )
        daemon.metadata_resolver.runtime_snapshot.assert_not_called()

    def test_active_side_ignores_parent_prompt_grace(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
            side_active=True,
        )
        daemon.rows = {"s:0": row}
        daemon.metadata = {
            "s:0": Metadata("codex", "model", "topic", "session")
        }
        daemon.prompts = {
            "s:0": {"at": now, "saw_working": False}
        }
        daemon.tmux.set_many = Mock(return_value=True)

        changed = daemon.apply_targets({"s:0"}, {}, now)

        self.assertTrue(changed)
        self.assertEqual(daemon.applied["s:0"][0], "done")

    def test_side_context_changes_tmux_identity_and_metadata_source(self):
        daemon = IndicatorDaemon()
        parent = PaneRow(
            "%1", "s:0", "codex", "idle", "/repo", "", "/dev/pts/1"
        )
        side = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
            side_active=True,
        )

        self.assertNotEqual(
            daemon.row_identity(parent),
            daemon.row_identity(side),
        )
        self.assertNotEqual(
            daemon.metadata_source_key(parent),
            daemon.metadata_source_key(side),
        )

    def test_codex_blocked_goal_promotes_idle_pane_to_approval(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_blocked", now - 30)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "blocked")
        self.assertEqual(daemon.observation_time(row), now)
        self.assertEqual(
            daemon.resolve_state(row, raw_state, None, None, now),
            "approval",
        )

    def test_codex_idle_pane_ignores_ordinary_runtime_working(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("working", now)
        )

        self.assertEqual(daemon.raw_state("s:0", row, metadata, now), "idle")
        daemon.metadata_resolver.runtime_snapshot.assert_called_once()

    def test_codex_terminal_goal_status_remains_done_when_idle(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", now)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "idle")
        self.assertEqual(
            daemon.resolve_state(row, raw_state, None, None, now),
            "done",
        )

    def test_codex_background_terminal_resolves_to_background_and_yields_to_goal_or_prompt(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        bg_row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "background",
            "/repo",
            "",
            "/dev/pts/1",
        )
        metadata = Metadata("codex", "gpt-5.6-sol", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", now + 1)
        )

        raw_state = daemon.raw_state("s:0", bg_row, metadata, now)

        self.assertEqual(raw_state, "background")
        # Turn-level idle rollout and Stop hooks must not overwrite live background work.
        self.assertEqual(
            daemon.resolve_state(
                bg_row,
                raw_state,
                None,
                {"state": "done", "event": "Stop", "timestamp": now - 1},
                now,
            ),
            "background",
        )
        self.assertEqual(
            daemon.resolve_state(
                bg_row,
                raw_state,
                None,
                {"state": "done", "event": "Stop", "timestamp": now + 1},
                now + 1,
            ),
            "background",
        )
        self.assertEqual(
            IndicatorDaemon.format_title(bg_row, "background", metadata, 0),
            ("⏳", "⏳ [tmux] codex/gpt-5.6-sol: topic"),
        )
        self.assertEqual(
            IndicatorDaemon.format_title(bg_row, "background", metadata, 1),
            ("⌛", "⌛ [tmux] codex/gpt-5.6-sol: topic"),
        )

        # Submitting a new prompt transitions immediately to running.
        self.assertEqual(
            daemon.resolve_state(
                bg_row,
                raw_state,
                {"at": now + 2, "saw_working": False},
                {"state": "running", "event": "UserPromptSubmit", "timestamp": now + 2},
                now + 2,
            ),
            "running",
        )

        # Durable active or blocked Goal still takes precedence over background terminals.
        daemon.runtime_times["s:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_active", now + 3)
        )
        self.assertEqual(daemon.raw_state("s:0", bg_row, metadata, now + 3), "working")

        daemon.runtime_times["s:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_blocked", now + 4)
        )
        self.assertEqual(daemon.raw_state("s:0", bg_row, metadata, now + 4), "blocked")

    def test_codex_background_process_promotes_idle_and_finished_turns_to_background(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        idle_row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
        )
        working_row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "working",
            "/repo",
            "",
            "/dev/pts/1",
            123,
            int(now - 100),
            "codex",
        )
        metadata = Metadata("codex", "gpt-5.6-sol", "topic", "thread-bg")
        daemon.metadata_resolver.has_codex_background_process = Mock(return_value=True)
        daemon.metadata_resolver.runtime_snapshot = Mock(return_value=("idle", now - 5))

        # Idle pane with a live thread-bound background process becomes background.
        raw_state = daemon.raw_state("s:0", idle_row, metadata, now)
        self.assertEqual(raw_state, "background")
        self.assertEqual(
            daemon.resolve_state(
                idle_row,
                raw_state,
                None,
                {"state": "done", "event": "Stop", "timestamp": now - 5},
                now,
            ),
            "background",
        )

        # Foreground working turn still takes precedence over background processes.
        daemon.runtime_times["s:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("working", now + 1)
        )
        self.assertEqual(
            daemon.raw_state("s:0", working_row, metadata, now + 1),
            "working",
        )

        # When a turn finishes or aborts while background processes remain alive,
        # transition cleanly to background instead of flickering to done.
        daemon.last_scan = now + 2
        daemon.runtime_times["s:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", now + 3)
        )
        self.assertEqual(
            daemon.raw_state("s:0", working_row, metadata, now + 4),
            "background",
        )

        daemon.runtime_times["s:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("aborted", now + 5)
        )
        self.assertEqual(
            daemon.raw_state("s:0", working_row, metadata, now + 6),
            "background",
        )

        # Active durable Goal still takes precedence over detached background processes.
        daemon.runtime_times["s:0"] = 0
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("goal_active", now + 7)
        )
        self.assertEqual(
            daemon.raw_state("s:0", idle_row, metadata, now + 8),
            "working",
        )

        # Side conversation still ignores parent thread background processes.
        side_row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "idle",
            "/repo",
            "",
            "/dev/pts/1",
            side_active=True,
        )
        self.assertEqual(daemon.raw_state("s:0", side_row, metadata, now + 9), "idle")

        # Once all thread background processes exit, the idle pane returns to done.
        daemon.runtime_times["s:0"] = 0
        daemon.metadata_resolver.has_codex_background_process = Mock(return_value=False)
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", now + 10)
        )
        raw_state = daemon.raw_state("s:0", idle_row, metadata, now + 10)
        self.assertEqual(raw_state, "idle")
        self.assertEqual(
            daemon.resolve_state(idle_row, raw_state, None, None, now + 10),
            "done",
        )

    def test_fresh_working_scan_supersedes_older_task_complete_and_stop(self):
        daemon = IndicatorDaemon()
        now = time.time()
        completed_at = now - 5
        daemon.last_scan = now
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "working",
            "/tmp",
            "",
            "/dev/pts/1",
            123,
            int(now - 100),
            "codex resume",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", completed_at)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "working")
        self.assertEqual(daemon.observation_time(row), now)
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                None,
                {"state": "done", "timestamp": completed_at},
                now,
            ),
            "running",
        )

    def test_newer_task_complete_still_beats_a_cached_working_scan(self):
        daemon = IndicatorDaemon()
        now = time.time()
        completed_at = now - 1
        daemon.last_scan = now - 5
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "working",
            "/tmp",
            "",
            "/dev/pts/1",
            123,
            int(now - 100),
            "codex resume",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("idle", completed_at)
        )

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "idle")
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                None,
                {"state": "done", "timestamp": completed_at},
                now,
            ),
            "done",
        )

    def test_fresh_idle_scan_supersedes_older_approval_hook(self):
        daemon = IndicatorDaemon()
        now = time.time()
        metadata = Metadata("codex", "model", "topic", "session")
        row = PaneRow(
            "%1", "s:0", "codex", "idle", "/tmp", "", "/dev/pts/1"
        )
        daemon.last_scan = now
        daemon.runtime_states["s:0"] = "working"
        daemon.runtime_event_times["s:0"] = now - 20

        raw_state = daemon.raw_state("s:0", row, metadata, now)

        self.assertEqual(raw_state, "idle")
        self.assertEqual(daemon.observation_time(row), now)
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                None,
                {
                    "state": "approval",
                    "event": "PermissionRequest",
                    "timestamp": now - 5,
                },
                now,
            ),
            "done",
        )

        blocked = PaneRow(
            "%2", "s:1", "codex", "blocked", "/tmp", "", "/dev/pts/2"
        )
        self.assertEqual(
            daemon.resolve_state(
                blocked,
                daemon.raw_state("s:1", blocked, metadata, now),
                None,
                {
                    "state": "approval",
                    "event": "PermissionRequest",
                    "timestamp": now - 5,
                },
                now,
            ),
            "approval",
        )

    def test_turn_aborted_overrides_stale_running_ui_and_hook(self):
        daemon = IndicatorDaemon()
        now = time.time()
        daemon.last_scan = now
        row = PaneRow(
            "%1", "s:0", "codex", "working", "/tmp", "", "/dev/pts/1", 123, 1, "codex"
        )
        metadata = Metadata("codex", "model", "topic", "session")
        aborted_at = now - 1
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("aborted", aborted_at)
        )
        raw_state = daemon.raw_state("s:0", row, metadata, now)
        self.assertEqual(raw_state, "done")
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                {"at": aborted_at - 5, "saw_working": False},
                {"state": "running", "timestamp": aborted_at - 5},
                now,
            ),
            "done",
        )
        self.assertEqual(
            daemon.resolve_state(
                row,
                raw_state,
                None,
                {"state": "running", "timestamp": aborted_at + 0.5},
                now,
            ),
            "running",
        )

    def test_runtime_event_before_process_start_is_ignored(self):
        daemon = IndicatorDaemon()
        daemon.last_scan = 110
        row = PaneRow(
            "%1",
            "s:0",
            "codex",
            "working",
            "/tmp",
            "",
            "/dev/pts/1",
            123,
            100,
            "codex resume",
        )
        metadata = Metadata("codex", "model", "topic", "session")
        daemon.metadata_resolver.runtime_snapshot = Mock(
            return_value=("aborted", 90)
        )

        self.assertEqual(
            daemon.raw_state("s:0", row, metadata, 110),
            "working",
        )
        self.assertEqual(daemon.observation_time(row), 110)

    def test_last_agent_exit_clears_managed_tmux_values(self):
        daemon = IndicatorDaemon()
        daemon.last_scan = time.time()
        daemon.rows = {}
        daemon.tmux_windows = {"s:0"}
        daemon.managed_tmux_windows = {"s:0"}
        daemon.applied = {"s:0": ("running", "🌒", "title")}
        daemon.metadata = {"s:0": Metadata("codex", "model", "topic", "session")}
        daemon.tmux.clear_many = Mock(return_value=True)
        daemon.tmux.refresh = Mock()

        self.assertFalse(daemon.update_once())
        daemon.tmux.clear_many.assert_called_once_with(["s:0"])
        daemon.tmux.refresh.assert_called_once_with()
        self.assertNotIn("s:0", daemon.applied)
        self.assertNotIn("s:0", daemon.metadata)
        self.assertNotIn("s:0", daemon.managed_tmux_windows)

    def test_startup_clears_managed_values_without_in_memory_state(self):
        daemon = IndicatorDaemon()
        daemon.last_scan = time.time()
        daemon.rows = {}
        daemon.tmux_windows = {"s:0"}
        daemon.managed_tmux_windows = {"s:0"}
        daemon.tmux.clear_many = Mock(return_value=True)
        daemon.tmux.refresh = Mock()

        self.assertFalse(daemon.update_once())
        daemon.tmux.clear_many.assert_called_once_with(["s:0"])
        self.assertNotIn("s:0", daemon.managed_tmux_windows)

    def test_scan_invalidates_metadata_when_foreground_process_changes(self):
        daemon = IndicatorDaemon()
        old = PaneRow(
            "%1", "s:0", "codex", "idle", "/repo", "", "/dev/pts/1", 101, 10, "codex"
        )
        new = PaneRow(
            "%1", "s:0", "codex", "idle", "/repo", "", "/dev/pts/1", 202, 20, "codex"
        )
        daemon.rows = {"s:0": old}
        daemon.row_identities = {"s:0": daemon.row_identity(old)}
        daemon.applied = {"s:0": ("done", "✅", "old")}
        daemon.metadata = {"s:0": Metadata("codex", "old", "old", "old-session")}
        daemon.semantic = {"s:0": ("done", "codex/old: old")}
        daemon.tmux_detector.scan = lambda: {"s:0": new}
        daemon.tmux.windows = lambda: {"s:0"}
        daemon.tmux.managed_windows = lambda: {"s:0"}

        daemon.scan()

        self.assertNotIn("s:0", daemon.metadata)
        self.assertNotIn("s:0", daemon.applied)
        self.assertNotIn("s:0", daemon.semantic)
        self.assertEqual(daemon.row_identities["s:0"], daemon.row_identity(new))

    def test_linked_tmux_windows_share_one_metadata_resolution(self):
        daemon = IndicatorDaemon()
        first = PaneRow("%1", "a:0", "codex", "idle", "/tmp", "", "/dev/pts/1")
        second = PaneRow("%1", "b:0", "codex", "idle", "/tmp", "", "/dev/pts/1")
        daemon.rows = {"a:0": first, "b:0": second}
        daemon.metadata_resolver.process_snapshot = Mock(return_value={})
        daemon.metadata_resolver.resolve = Mock(
            return_value=Metadata("codex", "model", "topic", "session")
        )

        refreshed = daemon.refresh_metadata_targets({"a:0", "b:0"}, time.time())
        self.assertEqual(refreshed, {"a:0", "b:0"})
        self.assertEqual(daemon.metadata_resolver.resolve.call_count, 1)

    def test_agy_hook_events_are_passed_to_metadata_resolution(self):
        daemon = IndicatorDaemon()
        row = PaneRow(
            "%2",
            "a:0",
            "agy",
            "idle",
            "/repo",
            "",
            "/dev/pts/4",
            321,
            900,
            "/opt/agy/bin/agy --model neon-xhigh",
        )
        events = {
            ("agy", "conv-1"): {
                "agent": "agy",
                "session_id": "conv-1",
                "state": "running",
                "timestamp": 901,
                "pid": 321,
                "started_at": 900,
                "tty": "/dev/pts/4",
            }
        }
        daemon.rows = {"a:0": row}
        daemon.metadata_resolver.resolve = Mock(
            return_value=Metadata("agy", "neon-xhigh", "topic", "conv-1")
        )

        refreshed = daemon.refresh_metadata_targets(
            {"a:0"},
            time.time(),
            hook_events=events,
        )

        self.assertEqual(refreshed, {"a:0"})
        daemon.metadata_resolver.resolve.assert_called_once_with(
            row,
            processes=None,
            hook_events=events,
        )

    def test_unmatched_recent_prompt_retries_metadata_immediately(self):
        daemon = IndicatorDaemon()
        row = PaneRow("%1", "s:0", "codex", "idle", "/tmp", "", "/dev/pts/1")
        now = time.time()
        daemon.rows = {"s:0": row}
        daemon.metadata = {"s:0": Metadata("codex", "old", "old", "old-session")}
        daemon.metadata_times = {"s:0": now}
        daemon.recent_prompt_events = {"new-session": now}
        self.assertEqual(daemon.metadata_due_targets(False), {"s:0"})

    def test_state_is_applied_before_scheduled_metadata_refresh(self):
        daemon = IndicatorDaemon()
        daemon.last_scan = time.time()
        row = PaneRow("%1", "s:0", "codex", "working", "/tmp", "", "/dev/pts/1")
        daemon.rows = {"s:0": row}
        daemon.row_identities = {"s:0": daemon.row_identity(row)}
        daemon.tmux_windows = {"s:0"}
        order = []
        daemon.poll_prompt_events = lambda _now: set()
        daemon.event_reader.poll = lambda _now: {}
        daemon.apply_targets = lambda *_args: order.append("apply") or False
        daemon.metadata_due_targets = lambda _force: {"s:0"}
        daemon.refresh_metadata_targets = (
            lambda _targets, _now, _events=None: order.append("metadata") or set()
        )

        self.assertTrue(daemon.update_once())
        self.assertEqual(order, ["apply", "metadata"])

    def test_tmux_refresh_targets_every_attached_client(self):
        client = TmuxClient()
        client.command = Mock(return_value="/dev/pts/1\n/dev/pts/2\n/dev/pts/5\n")
        client._run = Mock(return_value=True)

        client.refresh()

        client.command.assert_called_once_with(
            "list-clients", "-F", "#{client_tty}"
        )
        client._run.assert_called_once_with(
            [
                "refresh-client",
                "-S",
                "-t",
                "/dev/pts/1",
                ";",
                "refresh-client",
                "-S",
                "-t",
                "/dev/pts/2",
                ";",
                "refresh-client",
                "-S",
                "-t",
                "/dev/pts/5",
            ]
        )

    def test_tmux_write_timeout_is_recoverable(self):
        with patch(
            "tmuxcue.service.subprocess.run",
            side_effect=subprocess.TimeoutExpired("tmux", 5),
        ):
            client = TmuxClient()
            self.assertFalse(client.set_values("s:0", "running", "🌒", "title"))
            self.assertFalse(client.clear("s:0"))

    def test_scan_tracks_only_tmux_panes(self):
        daemon = IndicatorDaemon()
        pane = PaneRow("%1", "s:0", "codex", "idle", "/tmp", "", "/dev/pts/1")
        daemon.tmux_detector.scan = lambda: {"s:0": pane}
        daemon.tmux.windows = lambda: {"s:0"}
        daemon.tmux.managed_windows = lambda: set()

        daemon.scan()

        self.assertEqual(daemon.rows, {"s:0": pane})
        self.assertFalse(hasattr(daemon, "terminal_detector"))
        self.assertFalse(hasattr(daemon, "terminal_writer"))

    def test_titles_identify_tmux_windows(self):
        metadata = Metadata("codex", "gpt-test", "topic", "session")
        pane = PaneRow("%1", "s:0", "codex", "working", "/tmp", "")
        _, tmux_title = IndicatorDaemon.format_title(pane, "running", metadata, 2)
        self.assertIn("[tmux]", tmux_title)

    def test_agy_uses_the_shared_tmux_title_format(self):
        row = PaneRow(
            "%2",
            "agy:0",
            "agy",
            "working",
            "/repo",
            "",
            "/dev/pts/4",
        )
        metadata = Metadata(
            "agy",
            "neon-xhigh",
            "Analyze repository status",
            "conv-1",
        )

        icon, title = IndicatorDaemon.format_title(row, "running", metadata, 0)

        self.assertEqual(icon, "🌑")
        self.assertEqual(
            title,
            "🌑 [tmux] agy/neon-xhigh: Analyze repository status",
        )

    def test_static_title_pulses_and_restores_periodically_without_log_spam(self):
        daemon = IndicatorDaemon()
        daemon.title_resync_interval = 15.0
        now = 1000.0
        daemon.last_scan = now
        row = PaneRow(
            "%3",
            "work:0",
            "agy",
            "idle",
            "/repo",
            "",
            "/dev/pts/7",
            321,
            900,
            "/opt/agy/bin/agy --model gemini-4-neon",
        )
        metadata = Metadata("agy", "gemini-4-neon", "Audit report", "conv-1")
        daemon.rows = {"work:0": row}
        daemon.metadata = {"work:0": metadata}
        daemon.metadata_resolver.runtime_snapshot = Mock(return_value=("idle", now))
        daemon.tmux.set_many = Mock(return_value=True)
        canonical_title = "✅ [tmux] agy/gemini-4-neon: Audit report"

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(
                daemon.apply_targets({"work:0"}, {}, now, allow_title_resync=True)
            )
            self.assertEqual(
                daemon.tmux.set_many.call_args[0][0],
                [("work:0", "done", "✅", canonical_title)],
            )

            # Before resync interval elapses: no redundant write.
            daemon.tmux.set_many.reset_mock()
            self.assertFalse(
                daemon.apply_targets(
                    {"work:0"}, {}, now + 14.0, allow_title_resync=True
                )
            )
            daemon.tmux.set_many.assert_not_called()

            # Once interval elapses: pulse trailing space so tmux re-emits OSC 0.
            self.assertTrue(
                daemon.apply_targets(
                    {"work:0"}, {}, now + 15.0, allow_title_resync=True
                )
            )
            self.assertEqual(
                daemon.tmux.set_many.call_args[0][0],
                [("work:0", "done", "✅", f"{canonical_title} ")],
            )

            # Second pass in the same tick (allow_title_resync=False) keeps the pulse.
            daemon.tmux.set_many.reset_mock()
            self.assertFalse(
                daemon.apply_targets(
                    {"work:0"}, {}, now + 15.1, allow_title_resync=False
                )
            )
            daemon.tmux.set_many.assert_not_called()

            # Next tick restores the clean canonical title.
            self.assertTrue(
                daemon.apply_targets(
                    {"work:0"}, {}, now + 16.0, allow_title_resync=True
                )
            )
            self.assertEqual(
                daemon.tmux.set_many.call_args[0][0],
                [("work:0", "done", "✅", canonical_title)],
            )
            self.assertNotIn("work:0", daemon.title_resync_pulsed)

        # Only the initial semantic transition is logged; resync pulses are silent.
        self.assertEqual(output.getvalue().strip().splitlines(), [f"work:0: {canonical_title}"])

    def test_preexisting_managed_static_window_pulses_on_next_tick(self):
        daemon = IndicatorDaemon()
        daemon.title_resync_interval = 15.0
        now = 2000.0
        daemon.last_scan = now
        row = PaneRow(
            "%3",
            "work:0",
            "agy",
            "blocked",
            "/repo",
            "",
            "/dev/pts/7",
        )
        metadata = Metadata("agy", "gemini-4-neon", "Approval needed", "conv-1")
        daemon.rows = {"work:0": row}
        daemon.metadata = {"work:0": metadata}
        daemon.managed_tmux_windows = {"work:0"}
        daemon.tmux.set_many = Mock(return_value=True)
        canonical_title = "❓ [tmux] agy/gemini-4-neon: Approval needed"

        with redirect_stdout(io.StringIO()):
            # First tick after restart writes canonical title and schedules immediate resync.
            self.assertTrue(
                daemon.apply_targets({"work:0"}, {}, now, allow_title_resync=True)
            )
            self.assertEqual(
                daemon.tmux.set_many.call_args[0][0],
                [("work:0", "approval", "❓", canonical_title)],
            )
            self.assertEqual(daemon.title_resync_times["work:0"], 0.0)

            # Next tick pulses trailing space even before 15s elapsed.
            self.assertTrue(
                daemon.apply_targets(
                    {"work:0"}, {}, now + 1.0, allow_title_resync=True
                )
            )
            self.assertEqual(
                daemon.tmux.set_many.call_args[0][0],
                [("work:0", "approval", "❓", f"{canonical_title} ")],
            )

            # Following tick restores canonical title.
            self.assertTrue(
                daemon.apply_targets(
                    {"work:0"}, {}, now + 2.0, allow_title_resync=True
                )
            )
            self.assertEqual(
                daemon.tmux.set_many.call_args[0][0],
                [("work:0", "approval", "❓", canonical_title)],
            )

    def test_once_mode_never_leaves_trailing_space_pulse(self):
        daemon = IndicatorDaemon()
        daemon.title_resync_interval = 15.0
        now = time.time()
        daemon.last_scan = now
        row = PaneRow("%3", "work:0", "agy", "idle", "/repo", "", "/dev/pts/7")
        metadata = Metadata("agy", "gemini-4-neon", "Audit report", "conv-1")
        canonical = ("done", "✅", "✅ [tmux] agy/gemini-4-neon: Audit report")
        daemon.rows = {"work:0": row}
        daemon.row_identities = {"work:0": daemon.row_identity(row)}
        daemon.tmux_windows = {"work:0"}
        daemon.managed_tmux_windows = {"work:0"}
        daemon.metadata = {"work:0": metadata}
        daemon.metadata_times = {"work:0": now}
        daemon.applied = {"work:0": canonical}
        daemon.title_resync_times = {"work:0": 0.0}
        daemon.metadata_resolver.resolve = Mock(return_value=metadata)
        daemon.metadata_resolver.runtime_snapshot = Mock(return_value=("idle", now))
        daemon.poll_prompt_events = Mock(return_value=set())
        daemon.event_reader.poll = Mock(return_value={})
        daemon.tmux.set_many = Mock(return_value=True)
        daemon.tmux.refresh = Mock()

        with redirect_stdout(io.StringIO()):
            self.assertTrue(daemon.update_once(force_metadata=True))

        daemon.tmux.set_many.assert_not_called()
        self.assertEqual(daemon.applied["work:0"], canonical)
        self.assertNotIn("work:0", daemon.title_resync_pulsed)

    def test_resync_state_is_safe_on_write_failure_running_transition_and_drop(self):
        daemon = IndicatorDaemon()
        daemon.title_resync_interval = 15.0
        now = 3000.0
        daemon.last_scan = now
        idle_row = PaneRow("%3", "work:0", "agy", "idle", "/repo", "", "/dev/pts/7")
        working_row = PaneRow(
            "%3", "work:0", "agy", "working", "/repo", "", "/dev/pts/7"
        )
        metadata = Metadata("agy", "gemini-4-neon", "Audit report", "conv-1")
        canonical = ("done", "✅", "✅ [tmux] agy/gemini-4-neon: Audit report")
        daemon.rows = {"work:0": idle_row}
        daemon.metadata = {"work:0": metadata}
        daemon.applied = {"work:0": canonical}
        daemon.title_resync_times = {"work:0": now - 20.0}
        daemon.metadata_resolver.runtime_snapshot = Mock(return_value=("idle", now))

        # Failed tmux write must not record a pulse or advance resync timestamp.
        daemon.tmux.set_many = Mock(return_value=False)
        with redirect_stdout(io.StringIO()):
            self.assertFalse(
                daemon.apply_targets({"work:0"}, {}, now, allow_title_resync=True)
            )
        self.assertNotIn("work:0", daemon.title_resync_pulsed)
        self.assertEqual(daemon.title_resync_times["work:0"], now - 20.0)

        # Succeeding pulse, then transitioning to running clears resync tracking.
        daemon.tmux.set_many = Mock(return_value=True)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(
                daemon.apply_targets({"work:0"}, {}, now, allow_title_resync=True)
            )
            self.assertIn("work:0", daemon.title_resync_pulsed)

            daemon.rows["work:0"] = working_row
            self.assertTrue(
                daemon.apply_targets(
                    {"work:0"}, {}, now + 1.0, allow_title_resync=True
                )
            )
        self.assertNotIn("work:0", daemon.title_resync_pulsed)
        self.assertNotIn("work:0", daemon.title_resync_times)

        # drop_target also clears resync tracking.
        daemon.title_resync_times["work:0"] = now
        daemon.title_resync_pulsed["work:0"] = canonical
        daemon.drop_target("work:0")
        self.assertNotIn("work:0", daemon.title_resync_times)
        self.assertNotIn("work:0", daemon.title_resync_pulsed)

    def test_tmux_snippet_never_executes_shell_commands(self):
        snippet = (
            Path(__file__).parents[1] / "tmux" / "tmuxcue.conf"
        ).read_text(encoding="utf-8")
        self.assertNotIn("#(", snippet)

    def test_agy_ui_model_change_triggers_immediate_metadata_refresh(self):
        daemon = IndicatorDaemon()
        daemon.metadata_interval = 60.0
        now = time.time()
        daemon.last_scan = now
        switched_row = PaneRow(
            "%2",
            "work:0",
            "agy",
            "idle",
            "/repo",
            "",
            "/dev/pts/4",
            321,
            int(now - 100),
            "/opt/agy/bin/agy --model gemini-4-neon --effort xhigh",
            ui_model="gemini-4-carbon-high",
        )
        daemon.rows = {"work:0": switched_row}
        daemon.metadata = {
            "work:0": Metadata("agy", "gemini-4-neon-xhigh", "Audit report", "conv-1")
        }
        daemon.metadata_times = {"work:0": now}

        self.assertEqual(daemon.metadata_due_targets(force_metadata=False), {"work:0"})


if __name__ == "__main__":
    unittest.main()
