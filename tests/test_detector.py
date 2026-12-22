import unittest

from tmuxcue.detector import TmuxDetector


class DetectorTests(unittest.TestCase):
    def setUp(self):
        self.detector = TmuxDetector(command=lambda _args, _timeout=5: "")

    def test_side_conversation_active_matches_main_thread_label(self):
        self.assertTrue(
            self.detector.side_conversation_active(
                "output\nSide from main thread · ctrl+c to close"
            )
        )

    def test_side_conversation_active_matches_named_parent_label(self):
        self.assertTrue(
            self.detector.side_conversation_active(
                "Side from parent thread (task) · ctrl+c to close"
            )
        )

    def test_side_conversation_active_matches_numbered_footer(self):
        for footer in (
            "  ← for agents · ? for shortcuts · Side 1/1 from main · ^/ to cycle · ^c to stop & leave",
            "  Side 2/3 from main · ^/ to cycle",
            "  Side 1/2 from main",
            "  ? for shortcuts · Side 1/2 from parent · ^/ to cycle",
        ):
            with self.subTest(footer=footer):
                self.assertTrue(self.detector.side_conversation_active(footer))

    def test_side_conversation_active_ignores_parent_view_hint_and_prose(self):
        for line in (
            "ctrl+x for side",
            "  ← for agents · ? for shortcuts · ^/ for side",
            "The footer says Side 1/1 from main · ^/ to cycle",
            "Side 1/1 from main is a footer label",
        ):
            with self.subTest(line=line):
                self.assertFalse(self.detector.side_conversation_active(line))

    def test_side_conversation_active_ignores_numbered_label_above_composer(self):
        screen = (
            "  Side 1/1 from main · ^/ to cycle\n"
            "────────› Ask Codex to do anything\n"
            "────────  gpt-test · ~/repo · Agent\n"
            "  ← for agents · ? for shortcuts · ^/ for side\n"
        )
        self.assertFalse(self.detector.side_conversation_active(screen))

    def test_side_conversation_active_is_bounded_to_last_twenty_lines(self):
        tail = "\n".join(f"output {index}" for index in range(20))
        for label in ("Side from main thread", "Side 1/1 from main · ^/ to cycle"):
            with self.subTest(label=label):
                self.assertFalse(self.detector.side_conversation_active(f"{label}\n{tail}"))

    def test_scan_propagates_active_side_context(self):
        def command(args, _timeout=5):
            if args[:3] == ("tmux", "list-panes", "-a"):
                return "%1\ts:0.0\tcodex\t/tmp\tCodex\t/dev/pts/1"
            if len(args) > 1 and args[1] == "capture-pane":
                return "Side from main thread · ctrl+c to close"
            return ""

        detector = TmuxDetector(
            command=command,
            process_provider=lambda _root, _uid: {},
        )

        rows = detector.scan()

        self.assertTrue(rows["s:0"].side_active)

    def test_scan_reuses_process_snapshot_for_wrapped_agent(self):
        commands = []

        def command(args, _timeout=5):
            commands.append(args)
            if args[:3] == ("tmux", "list-panes", "-a"):
                return "%1\ts:0.0\tbash\t/tmp\t⠙ Codex\t/dev/pts/1"
            if len(args) > 1 and args[1] == "capture-pane":
                return ""
            return ""

        processes = {("/dev/pts/1", "codex"): (123, 100, "codex resume")}
        detector = TmuxDetector(
            command=command,
            process_provider=lambda _root, _uid: processes,
        )
        rows = detector.scan()
        self.assertEqual(set(rows), {"s:0"})
        self.assertEqual(rows["s:0"].pid, 123)
        self.assertEqual(rows["s:0"].agent, "codex")
        self.assertEqual(rows["s:0"].state, "working")
        self.assertFalse(any(args[0] == "ps" for args in commands))

    def test_scan_recognizes_wrapped_agy_process(self):
        def command(args, _timeout=5):
            if args[:3] == ("tmux", "list-panes", "-a"):
                return "%2\ts:0.0\tbash\t/tmp\thostname\t/dev/pts/4"
            if len(args) > 1 and args[1] == "capture-pane":
                return (
                    "⣷  Running command... 18s\n"
                    "────────\n"
                    ">\n"
                    "────────\n"
                    "esc to cancel          Gemini 4 Neon · xhigh\n"
                    + "\n" * 40
                )
            return ""

        processes = {
            ("/dev/pts/4", "agy"): (
                202,
                100,
                "/opt/agy/bin/agy --model neon-xhigh --effort xhigh",
            )
        }
        detector = TmuxDetector(
            command=command,
            process_provider=lambda _root, _uid: processes,
        )

        rows = detector.scan()

        self.assertEqual(rows["s:0"].pid, 202)
        self.assertEqual(rows["s:0"].agent, "agy")
        self.assertEqual(rows["s:0"].state, "working")
        self.assertEqual(rows["s:0"].ui_model, "gemini-4-neon-xhigh")

    def test_braille_title_is_working(self):
        self.assertEqual(self.detector.detect_state("codex", "⠙ Codex", ""), "working")

    def test_native_title_subject_strips_spinner_and_repository(self):
        self.assertEqual(
            self.detector.title_subject("⠙ Exact thread name | repository"),
            "Exact thread name",
        )
        self.assertEqual(
            self.detector.title_subject("Exact thread name | repository"),
            "Exact thread name",
        )

    def test_codex_approval_prompt_is_blocked(self):
        screen = "Press Enter to confirm or Esc to cancel"
        self.assertEqual(self.detector.detect_state("codex", "Codex", screen), "blocked")

    def test_claude_question_dialog_is_blocked(self):
        screen = "Enter to select · Esc to cancel"
        self.assertEqual(self.detector.detect_state("claude", "Claude Code", screen), "blocked")

    def test_static_claude_session_title_is_not_working_evidence(self):
        self.assertEqual(
            self.detector.detect_state(
                "claude",
                "✳ Derived session title",
                "",
            ),
            "idle",
        )

    def test_agy_states_handle_trailing_blank_lines(self):
        working = (
            "⣷  Running command... 18s\n"
            "────────\n"
            ">\n"
            "────────\n"
            "esc to cancel\n"
            + "\n" * 40
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", working),
            "working",
        )

        spinner_only = (
            "⣯  Thinking... 5s\n"
            "────────\n"
            ">\n"
            "────────\n"
            + "\n" * 40
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", spinner_only),
            "working",
        )

        approval = (
            "Run this command?\n"
            "Yes, allow tool call\n"
            "No, deny tool call\n"
            + "\n" * 40
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", approval),
            "blocked",
        )

        queued_checklist = (
            "● Edited 1 file (plan.md) (ctrl+o to expand)\n"
            "⣷  2/3 steps · Editing files... 18s\n"
            "  ⎿  ✓ Audit git worktrees, mounts, and paths\n"
            "     ✓ Map active path dependencies\n"
            "     ● Design zero-breakage reorganization plan\n"
            "▸ Show target layout (alt+m to send immediately)\n"
            "────────\n"
            ">\n"
            "────────\n"
            "  Press up to edit queued messages\n"
            + "\n" * 40
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", queued_checklist),
            "working",
        )

        checklist_without_footer = (
            "⣷  2/3 steps · Editing files... 18s\n"
            "  ⎿  ✓ Step one\n"
            "     ● Step two\n"
            "     ○ Step three\n"
            "└ Tip: Press ctrl+o to expand.\n"
            "────────\n"
            ">\n"
            "────────\n"
            + "\n" * 40
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", checklist_without_footer),
            "working",
        )

        prose_mentioning_esc = (
            "You can press esc to cancel a running turn.\n"
            "────────\n"
            ">\n"
            "────────\n"
            "? for shortcuts\n"
            + "\n" * 40
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", prose_mentioning_esc),
            "idle",
        )

        idle = (
            "Analysis finished.\n"
            "────────\n"
            ">\n"
            "────────\n"
            "Gemini 4 Neon · xhigh\n"
            + "\n" * 40
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", idle),
            "idle",
        )

    def test_agy_swarm_and_subagent_dock_detection(self):
        active_swarm = (
            "Coordinator handed off work to the swarm.\n"
            "────────\n"
            ">\n"
            "────────\n"
            "  ● Swarm(Refactor Plan)  coordinator: @monitor · 6 posts · alt+s board · alt+x dismiss\n"
            "  ● Agent(worker: Swarm Worker (scout))  Running command · 3m22s\n"
            "  ● Agent(worker: Swarm Worker (planner))  Reading file · 3m22s\n"
            "────────\n"
            "? for shortcuts          Gemini 4 Neon · xhigh · 2 subagent(s)\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", active_swarm),
            "background",
        )

        foreground_with_swarm = (
            "⣾  Working...\n"
            "────────\n"
            ">\n"
            "────────\n"
            "  ● Swarm(Refactor Plan)  coordinator: @monitor · 6 posts · alt+s board\n"
            "  ● Agent(worker: Swarm Worker (scout))  Running command · 3m22s\n"
            "────────\n"
            "esc to cancel            Gemini 4 Neon · xhigh · 1 subagent(s)\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", foreground_with_swarm),
            "working",
        )

        narrow_active_dock = (
            "────────\n"
            ">\n"
            "────────\n"
            "  ● Agent(worker: Swarm Worker (scout))  Inspecting module · 1m05s\n"
            "────────\n"
            "? for shortcuts\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", narrow_active_dock),
            "background",
        )

        idle_swarm_banner_only = (
            "All workers are asleep.\n"
            "────────\n"
            ">\n"
            "────────\n"
            "  ● Swarm(Refactor Plan)  coordinator: summary posted · 12 posts · alt+s board · alt+x dismiss\n"
            "────────\n"
            "? for shortcuts          Gemini 4 Neon · xhigh\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", idle_swarm_banner_only),
            "idle",
        )

        prose_mentioning_subagents = (
            "  ● Agent(worker: Swarm Worker (scout))  Running command · 3m22s\n"
            "Gemini 4 Neon · xhigh · 4 subagent(s)\n"
            "────────\n"
            ">\n"
            "────────\n"
            "? for shortcuts          Gemini 4 Neon · xhigh\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", prose_mentioning_subagents),
            "idle",
        )

    def test_agy_background_task_dock_and_counter_detection(self):
        active_task = (
            "Started background job on GPU 0.\n"
            "────────\n"
            ">\n"
            "────────\n"
            "  ● [15:02:13] docker run --rm -i python3 train.py ... running\n"
            "────────\n"
            "? for shortcuts          Gemini 4 Neon · xhigh · 1 task(s) · /tasks\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", active_task),
            "background",
        )

        narrow_active_task_dock = (
            "────────\n"
            ">\n"
            "────────\n"
            "  ● [15:02:13] pytest -q ... running\n"
            "────────\n"
            "? for shortcuts\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", narrow_active_task_dock),
            "background",
        )

        finished_task_or_zero_count = (
            "  ● [15:02:13] docker run --rm -i python3 train.py ... running\n"
            "Gemini 4 Neon · xhigh · 1 task(s) · /tasks\n"
            "────────\n"
            ">\n"
            "────────\n"
            "  ● [15:02:13] docker run --rm -i python3 train.py ... exited\n"
            "────────\n"
            "? for shortcuts          Gemini 4 Neon · xhigh · 0 task(s)\n"
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", finished_task_or_zero_count),
            "idle",
        )

    def test_agy_old_approval_outside_nonblank_tail_is_ignored(self):
        screen = (
            "Run this command?\n"
            "Yes, allow tool call\n"
            + "\n".join(f"output {index}" for index in range(13))
            + "\n" * 30
        )
        self.assertEqual(
            self.detector.detect_state("agy", "build-host", screen),
            "idle",
        )

    def test_current_working_title_beats_old_approval_text(self):
        screen = "Press Enter to confirm or Esc to cancel"
        self.assertEqual(self.detector.detect_state("codex", "⠙ Codex", screen), "working")

    def test_old_approval_text_outside_dialog_tail_is_ignored(self):
        screen = "Press Enter to confirm or Esc to cancel\n" + "\n".join(
            f"output {index}" for index in range(13)
        )
        self.assertEqual(self.detector.detect_state("codex", "Codex", screen), "idle")

    def test_old_interrupt_text_outside_status_tail_is_ignored(self):
        screen = "Esc to interrupt\n" + "\n".join(
            f"output {index}" for index in range(13)
        )
        self.assertEqual(self.detector.detect_state("codex", "Codex", screen), "idle")

    def test_plain_prompt_is_idle(self):
        self.assertEqual(self.detector.detect_state("codex", "repo", "› next prompt"), "idle")

    def test_codex_background_terminal_detection(self):
        above_composer = (
            "  Worked for 2m 10s\n"
            "• 1 background terminal running · /ps to view · /stop to close\n"
            "\n"
            "────────────────────────\n"
            "› Ask Codex to do anything\n"
            "────────────────────────\n"
            "  gpt-5.6-sol max · ~/repo · Run tests\n"
            "  ← for agents · ? for shortcuts · ^/ for side\n"
        )
        self.assertEqual(
            self.detector.detect_state("codex", "Run tests | repo", above_composer),
            "background",
        )

        # tmux capture-pane -J joins full-width horizontal rules with the next line.
        joined_rules = (
            "• 2 background terminals running · /ps to view · /stop to close\n"
            "────────────────────────› Ask Codex to do anything\n"
            "────────────────────────  gpt-5.6-sol max · ~/repo · Run tests\n"
            "  ← for agents · ? for shortcuts · ^/ for side\n"
        )
        self.assertEqual(
            self.detector.detect_state("codex", "Run tests | repo", joined_rules),
            "background",
        )

        footer_standalone = (
            "────────────────────────\n"
            "› Ask Codex to do anything\n"
            "────────────────────────\n"
            "  1 background terminal running · /ps to view · /stop to close\n"
            "  gpt-5.6-sol max · ~/repo · Run tests\n"
        )
        self.assertEqual(
            self.detector.detect_state("codex", "Run tests | repo", footer_standalone),
            "background",
        )

        footer_inline = (
            "────────────────────────\n"
            "› Ask Codex to do anything\n"
            "────────────────────────\n"
            "  gpt-5.6-sol max · 3 background terminal(s) running · /ps to view\n"
        )
        self.assertEqual(
            self.detector.detect_state("codex", "Run tests | repo", footer_inline),
            "background",
        )

        separatorless = (
            "  1 background terminal running · /ps to view · /stop to close\n"
            "› Ask Codex to do anything\n"
            "  ? for shortcuts\n"
        )
        self.assertEqual(
            self.detector.detect_state("codex", "Run tests | repo", separatorless),
            "background",
        )

        # Active foreground turn or approval prompt still takes precedence.
        working_with_bg = (
            "• Working (3m 35s • esc to interrupt) · 1 background terminal running · /ps to view · /stop to close\n"
            "────────────────────────› Ask Codex to do anything\n"
            "────────────────────────  gpt-5.6-sol max · ~/repo · Run tests\n"
        )
        self.assertEqual(
            self.detector.detect_state("codex", "Run tests | repo", working_with_bg),
            "working",
        )
        self.assertEqual(
            self.detector.detect_state("codex", "⠙ Run tests | repo", above_composer),
            "working",
        )
        approval_with_bg = (
            "Allow this command?\n"
            "Press Enter to confirm or Esc to cancel\n"
            "• 1 background terminal running · /ps to view · /stop to close\n"
            "────────────────────────\n"
            "› Ask Codex to do anything\n"
            "────────────────────────\n"
        )
        self.assertEqual(
            self.detector.detect_state("codex", "Run tests | repo", approval_with_bg),
            "blocked",
        )

        # Zero counts, empty /ps messages, prose, quotes, and old scrollback must remain idle.
        for idle_screen in (
            (
                "• No background terminals running.\n"
                "────────────────────────\n"
                "› Ask Codex to do anything\n"
                "────────────────────────\n"
            ),
            (
                "• 0 background terminals running · /ps to view · /stop to close\n"
                "────────────────────────\n"
                "› Ask Codex to do anything\n"
                "────────────────────────\n"
            ),
            (
                "Note: 1 background terminal running · /ps to view should stay bounded.\n"
                "────────────────────────\n"
                "› Ask Codex to do anything\n"
                "────────────────────────\n"
            ),
            (
                "> 1 background terminal running · /ps to view · /stop to close\n"
                "────────────────────────\n"
                "› Ask Codex to do anything\n"
                "────────────────────────\n"
            ),
            (
                "`1 background terminal running · /ps to view`\n"
                "────────────────────────\n"
                "› Ask Codex to do anything\n"
                "────────────────────────\n"
            ),
            (
                "• 1 background terminal running · /ps to view · /stop to close\n"
                "  Worked for 2m 10s\n"
                "────────────────────────\n"
                "› Ask Codex to do anything\n"
                "────────────────────────\n"
            ),
        ):
            with self.subTest(idle_screen=idle_screen):
                self.assertEqual(
                    self.detector.detect_state("codex", "Run tests | repo", idle_screen),
                    "idle",
                )

    def test_agy_footer_model_extraction_and_non_model_rejection(self):
        self.assertEqual(
            self.detector.agy_footer_model(
                [
                    "────────",
                    ">",
                    "────────",
                    "esc to cancel          Gemini 4 Carbon · high",
                ]
            ),
            "gemini-4-carbon-high",
        )
        self.assertEqual(
            self.detector.agy_footer_model(
                [
                    "────────",
                    ">",
                    "────────",
                    "  ● [06:37:48] pytest -q ... running",
                    "────────",
                    "? for shortcuts          Gemini 4 Carbon · high · 1 task(s) · /tasks",
                ]
            ),
            "gemini-4-carbon-high",
        )
        self.assertEqual(
            self.detector.agy_footer_model(
                [
                    "────────",
                    ">",
                    "────────",
                    "? for shortcuts          Gemini 3.1 Flash Lite · 2 subagent(s)",
                ]
            ),
            "gemini-3.1-flash-lite",
        )
        self.assertEqual(
            self.detector.agy_footer_model(
                [
                    "────────",
                    ">",
                    "────────",
                    "? for shortcuts          custom-gateway-v2 · xhigh",
                ]
            ),
            "custom-gateway-v2-xhigh",
        )
        # Prose above composer must never be read as the footer model.
        self.assertEqual(
            self.detector.agy_footer_model(
                [
                    "Switched from Gemini 4 Neon · xhigh to another profile.",
                    "────────",
                    ">",
                    "────────",
                    "? for shortcuts",
                ]
            ),
            "",
        )
        for non_model_footer in (
            "? for shortcuts",
            "esc to cancel",
            "  Press up to edit queued messages",
            "? for shortcuts          1 task(s) · /tasks",
            "? for shortcuts          AI Credits: 500",
        ):
            self.assertEqual(
                self.detector.agy_footer_model(
                    ["────────", ">", "────────", non_model_footer]
                ),
                "",
            )


if __name__ == "__main__":
    unittest.main()
