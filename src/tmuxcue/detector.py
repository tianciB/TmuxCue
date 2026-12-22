from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Callable

from .agy import normalize_agy_model
from .core import PaneRow, PRIORITY
from .metadata import default_command
from .processes import ProcessSnapshot, discover_agent_processes

BRAILLE_START = 0x2800
BRAILLE_END = 0x28FF

CODEX_APPROVAL_PATTERNS = (
    r"press enter to confirm or esc to cancel",
    r"enter to submit (?:answer|all)",
    r"allow (?:this )?command\?",
    r"approval (?:is )?required",
    r"requires approval",
    r"do you want to (?:allow|run|execute|continue)",
    r"\[y/n\]",
    r"yes \(y\)",
)

CLAUDE_APPROVAL_PATTERNS = (
    r"do you want to proceed\?",
    r"allow (?:this )?(?:tool|command|action)",
    r"permission (?:required|requested)",
    r"enter to select.*esc to cancel",
    r"elicitation",
)

AGY_APPROVAL_PATTERNS = (
    r"do you want to proceed\?",
    r"run this command\?",
    r"accept this file edit\?",
    r"yes,\s*allow\s+(?:access|creation|tool call)",
    r"yes,\s*accept this change",
    r"waiting for approval",
    r"permission (?:required|requested)",
)

WORKING_PATTERNS = (
    r"esc to interrupt",
    r"ctrl\+c to interrupt",
)

AGY_WORKING_PATTERNS = WORKING_PATTERNS + (
    r"esc to cancel",
    r"press .+ to edit queued messages",
)

AGY_SPINNER_LINE = re.compile(
    r"^\s*[⠀-⣿]\s+\S+",
)
AGY_SUBAGENT_COUNT = re.compile(
    r"(?:·|•)\s*[1-9]\d*\s+(?:subagent|task)\(s\)(?:\s|·|•|$)",
    re.I,
)
AGY_ACTIVE_SUBAGENT_LINE = re.compile(
    r"^\s*●\s+Agent\(.+\)\s+(?!Done\b|Completed\b|Idle\b|Failed\b|Stopped\b)\S+",
    re.I,
)
AGY_ACTIVE_TASK_LINE = re.compile(
    r"^\s*●\s+\[\d{2}:\d{2}:\d{2}\]\s+.+\s+running\s*$",
    re.I,
)
AGY_PROMPT = re.compile(r"^\s*>(?:\s|$)")
AGY_SEPARATOR = re.compile(r"^[─━]{3,}$")
AGY_STATUS_SUPPLEMENT = re.compile(
    r"^\s*(?:└\s*Tip:|⎿|✓|●|○|▸|•)",
)
AGY_EFFORT_LEVELS = {"minimal", "low", "medium", "high", "xhigh", "max"}
AGY_LEFT_HINT_PREFIX = re.compile(
    r"^(?:\?\s+for\s+shortcuts|esc\s+to\s+(?:cancel|interrupt)|ctrl\+c\s+to\s+interrupt|press\s+.+?\s+to\s+edit\s+queued\s+messages)\s*",
    re.I,
)
AGY_NON_MODEL_STATUS = re.compile(
    r"\b(?:subagent|task)\(s\)|^(?:ai\s+credits|available\s+ai\s+credits|quota|initializing)\b",
    re.I,
)
AGY_KNOWN_MODEL_PREFIX = re.compile(
    r"^(?:gemini|claude|gpt|orchestrator|auto)\b",
    re.I,
)
AGY_SLUG_MODEL = re.compile(
    r"^[a-z0-9]+(?:[._:-][a-z0-9]+)+$",
    re.I,
)

CLAUDE_ACTIVITY = re.compile(
    r"^[·✢✳✶✻✽]\s+(?:"
    r"Waiting for [1-9]\d* background agents? to finish"
    r"|[^\r\n]+(?:…|\.{3})\s+"
    r"\(\d+[hms](?:\s+\d+[hms])*\s+·\s+"
    r"[↑↓]\s*\d+(?:[.,]\d+)*[kKmM]?\s+tokens"
    r"(?:\s+·\s+[^)\r\n]+)?\))$",
    re.I,
)
CLAUDE_PROMPT = re.compile(r"^\s*❯(?:\s|$)")
CLAUDE_SEPARATOR = re.compile(r"^[─━]{3,}$")

SIDE_CONTEXT = re.compile(
    r"^\s*Side from (?:main thread|parent thread(?:\s*\([^)]*\))?)"
    r"(?:\s|·|$)",
    re.I,
)
CODEX_SIDE_FOOTER = re.compile(
    r"(?:^|[·•])\s*Side [1-9]\d*/[1-9]\d* from (?:main|parent)\s*(?:[·•]|$)",
    re.I,
)
CODEX_PROMPT = re.compile(r"^\s*›(?:\s|$)")
CODEX_SEPARATOR = re.compile(r"^[─━]{3,}$")
CODEX_JOINED_SEPARATOR = re.compile(r"^([─━]{3,})(.+)$")
CODEX_BACKGROUND_STATUS_LINE = re.compile(
    r"^\s*(?:[•◦·]\s+)?"
    r"[1-9]\d*\s+background\s+terminal(?:\(s\)|s)?\s+running"
    r"(?:\s*[·•]\s*/ps\s+to\s+view(?:\s*[·•]\s*/stop\s+to\s+close)?)?"
    r"\s*$",
    re.I,
)
CODEX_BACKGROUND_STATUS_STRICT = re.compile(
    r"^\s*(?:[•◦·]\s+)?"
    r"[1-9]\d*\s+background\s+terminal(?:\(s\)|s)?\s+running"
    r"\s*[·•]\s*/ps\s+to\s+view(?:\s*[·•]\s*/stop\s+to\s+close)?"
    r"\s*$",
    re.I,
)
CODEX_BACKGROUND_FOOTER = re.compile(
    r"(?:^\s*|[·•]\s*|\s{2,})"
    r"[1-9]\d*\s+background\s+terminal(?:\(s\)|s)?\s+running"
    r"(?:\s*[·•]\s*/ps\s+to\s+view(?:\s*[·•]\s*/stop\s+to\s+close)?)?"
    r"(?:\s*[·•]|\s*$)",
    re.I,
)
CODEX_BACKGROUND_FOOTER_STRICT = re.compile(
    r"(?:^\s*|[·•]\s*|\s{2,})"
    r"[1-9]\d*\s+background\s+terminal(?:\(s\)|s)?\s+running"
    r"\s*[·•]\s*/ps\s+to\s+view(?:\s*[·•]\s*/stop\s+to\s+close)?"
    r"(?:\s*[·•]|\s*$)",
    re.I,
)


class TmuxDetector:
    """Detect Codex, Claude, and Agy panes from native tmux state."""

    def __init__(
        self,
        command: Callable[[tuple[str, ...], float], str] = default_command,
        capture_lines: int = 50,
        proc_root: Path = Path("/proc"),
        uid: int | None = None,
        process_provider: Callable[[Path, int], ProcessSnapshot] = discover_agent_processes,
    ):
        self.command = command
        self.capture_lines = capture_lines
        self.proc_root = Path(proc_root)
        self.uid = os.getuid() if uid is None else uid
        self.process_provider = process_provider
        self.processes: ProcessSnapshot = {}

    def run(self, *args: str, timeout: float = 5) -> str:
        return self.command(tuple(args), timeout)

    def scan(self) -> dict[str, PaneRow]:
        format_string = "\t".join(
            (
                "#{pane_id}",
                "#{session_name}:#{window_index}.#{pane_index}",
                "#{pane_current_command}",
                "#{pane_current_path}",
                "#{pane_title}",
                "#{pane_tty}",
            )
        )
        output = self.run("tmux", "list-panes", "-a", "-F", format_string)
        self.processes = self.process_provider(self.proc_root, self.uid)
        selected: dict[str, PaneRow] = {}
        for line in output.splitlines():
            fields = line.split("\t", 5)
            if len(fields) != 6:
                continue
            pane, location, current_command, cwd, title, tty = fields
            agent = self.identify_agent(current_command, tty, self.processes)
            if not agent:
                continue
            screen = self.run(
                "tmux",
                "capture-pane",
                "-p",
                "-J",
                "-t",
                pane,
                "-S",
                f"-{self.capture_lines}",
                timeout=5,
            )
            state = self.detect_state(agent, title, screen)
            window = location.rsplit(".", 1)[0]
            process = self.processes.get((tty, agent))
            pid, started_at, cmdline = process or (0, 0, "")
            row = PaneRow(
                pane,
                window,
                agent,
                state,
                cwd,
                self.title_subject(title),
                tty,
                pid,
                started_at,
                cmdline,
                side_active=agent == "codex" and self.side_conversation_active(screen),
                ui_model=(
                    self.agy_footer_model(screen.splitlines())
                    if agent == "agy"
                    else ""
                ),
            )
            previous = selected.get(window)
            if previous is None or PRIORITY.get(state, 0) > PRIORITY.get(previous.state, 0):
                selected[window] = row
        return selected

    def identify_agent(
        self, current_command: str, tty: str, processes: ProcessSnapshot | None = None
    ) -> str:
        command = current_command.lower()
        if command in {"codex", "claude", "claude-code", "agy"}:
            if command.startswith("claude"):
                return "claude"
            return command
        if not tty:
            return ""
        processes = self.processes if processes is None else processes
        candidates = [
            (process[0], agent)
            for (process_tty, agent), process in processes.items()
            if process_tty == tty
        ]
        return max(candidates, default=(0, ""))[1]

    @staticmethod
    def title_is_working(title: str) -> bool:
        stripped = title.lstrip()
        return bool(stripped) and BRAILLE_START <= ord(stripped[0]) <= BRAILLE_END

    @classmethod
    def title_subject(cls, title: str) -> str:
        value = (title or "").strip()
        if cls.title_is_working(value):
            value = value[1:].lstrip()
        return value.rsplit(" | ", 1)[0].strip()

    @staticmethod
    def matches_any(patterns: tuple[str, ...], text: str) -> bool:
        return any(re.search(pattern, text, flags=re.I | re.S) for pattern in patterns)

    @classmethod
    def side_conversation_active(cls, screen: str) -> bool:
        tail = (screen or "").splitlines()[-20:]
        if any(SIDE_CONTEXT.search(line) for line in tail):
            return True

        # Numbered side labels share the shortcuts footer. Ignore quoted labels
        # in the transcript when the current composer is visible.
        footer = cls._split_codex_lines(tail)
        bounds = cls._codex_composer_bounds(footer)
        if bounds is not None:
            footer = footer[bounds[1] + 1 :]
        return any(CODEX_SIDE_FOOTER.search(line) for line in footer)

    @staticmethod
    def _split_codex_lines(screen_lines: list[str]) -> list[str]:
        """Split full-width horizontal rules joined by `tmux capture-pane -J`."""
        logical: list[str] = []
        for line in screen_lines:
            stripped = line.strip()
            if not stripped:
                continue
            match = CODEX_JOINED_SEPARATOR.match(stripped)
            if match:
                logical.append(match.group(1))
                remainder = match.group(2)
                if remainder.strip():
                    logical.append(remainder)
            else:
                logical.append(line)
        return logical[-35:]

    @staticmethod
    def _codex_composer_bounds(nonblank: list[str]) -> tuple[int, int] | None:
        """Locate the last bounded Codex input composer (`---`, `›`, `---`)."""
        for index in range(len(nonblank) - 1, -1, -1):
            if not CODEX_PROMPT.match(nonblank[index]):
                continue
            upper = index - 1
            while upper >= 0 and not CODEX_SEPARATOR.fullmatch(nonblank[upper].strip()):
                if index - upper >= 6:
                    upper = -1
                    break
                upper -= 1
            if upper < 0:
                continue
            lower = index + 1
            while lower < len(nonblank) and not CODEX_SEPARATOR.fullmatch(nonblank[lower].strip()):
                if lower - index >= 6:
                    lower = len(nonblank)
                    break
                lower += 1
            if lower < len(nonblank):
                return upper, lower
        return None

    @classmethod
    def codex_footer_has_background_work(cls, screen_lines: list[str]) -> bool:
        """Detect active Codex background terminals from the bounded composer/footer."""
        nonblank = cls._split_codex_lines(screen_lines)
        if not nonblank:
            return False
        bounds = cls._codex_composer_bounds(nonblank)
        if bounds is not None:
            upper, lower = bounds
            if any(
                CODEX_BACKGROUND_FOOTER.search(line)
                for line in nonblank[lower + 1 :]
            ):
                return True
            return upper > 0 and bool(
                CODEX_BACKGROUND_STATUS_LINE.match(nonblank[upper - 1])
            )

        tail = nonblank[-8:]
        for index in range(len(tail) - 1, -1, -1):
            if not CODEX_PROMPT.match(tail[index]):
                continue
            if index > 0 and CODEX_BACKGROUND_STATUS_STRICT.match(tail[index - 1]):
                return True
            if any(
                CODEX_BACKGROUND_FOOTER_STRICT.search(line)
                for line in tail[index + 1 :]
            ):
                return True
            return False
        return False

    @staticmethod
    def claude_footer_is_working(screen: str) -> bool:
        """Read only the status immediately above the current bounded composer."""
        lines = (screen or "").splitlines()[-20:]
        for index in range(len(lines) - 1, -1, -1):
            if not CLAUDE_PROMPT.match(lines[index]):
                continue
            if index < 2 or not CLAUDE_SEPARATOR.fullmatch(lines[index - 1].strip()):
                return False
            if not any(
                CLAUDE_SEPARATOR.fullmatch(line.strip())
                for line in lines[index + 1 :]
            ):
                return False
            candidate = index - 2
            while candidate >= 0 and not lines[candidate].strip():
                candidate -= 1
            return candidate >= 0 and bool(
                CLAUDE_ACTIVITY.fullmatch(lines[candidate].strip())
            )
        return False

    @staticmethod
    def _agy_composer_bounds(nonblank: list[str]) -> tuple[int, int] | None:
        """Locate the last bounded Agy input composer (`---`, `>`, `---`)."""
        for index in range(len(nonblank) - 1, -1, -1):
            if not AGY_PROMPT.match(nonblank[index]):
                continue
            upper = index - 1
            while upper >= 0 and not AGY_SEPARATOR.fullmatch(nonblank[upper].strip()):
                if index - upper >= 6:
                    upper = -1
                    break
                upper -= 1
            if upper < 0:
                continue
            lower = index + 1
            while lower < len(nonblank) and not AGY_SEPARATOR.fullmatch(nonblank[lower].strip()):
                if lower - index >= 6:
                    lower = len(nonblank)
                    break
                lower += 1
            if lower < len(nonblank):
                return upper, lower
        return None

    @classmethod
    def agy_footer_state(cls, screen_lines: list[str]) -> str:
        """Classify an Agy TUI pane footer as 'working', 'background', or 'idle'."""
        nonblank = [line for line in screen_lines if line.strip()][-35:]
        if not nonblank:
            return "idle"
        bounds = cls._agy_composer_bounds(nonblank)
        if bounds is not None:
            upper, lower = bounds
            footer_lines = nonblank[lower + 1 :]
            footer = "\n".join(footer_lines)
            if any(
                re.search(pattern, footer, flags=re.I | re.S)
                for pattern in AGY_WORKING_PATTERNS
            ):
                return "working"
            # Walk up across optional queued messages, tip lines, and checklist
            # entries above the composer to find an active Braille spinner.
            cursor = upper - 1
            steps = 0
            while cursor >= 0 and steps < 12:
                line = nonblank[cursor]
                if AGY_SPINNER_LINE.match(line):
                    return "working"
                if not AGY_STATUS_SUPPLEMENT.match(line):
                    break
                cursor -= 1
                steps += 1
            if AGY_SUBAGENT_COUNT.search(footer) or any(
                AGY_ACTIVE_SUBAGENT_LINE.match(line)
                or AGY_ACTIVE_TASK_LINE.match(line)
                for line in footer_lines
            ):
                return "background"
            return "idle"

        tail = nonblank[-12:]
        tail_text = "\n".join(tail)
        if any(
            re.search(pattern, tail_text, flags=re.I | re.S)
            for pattern in AGY_WORKING_PATTERNS
        ):
            return "working"
        if any(AGY_SPINNER_LINE.match(line) for line in tail[-6:]):
            return "working"
        if AGY_SUBAGENT_COUNT.search(tail_text):
            return "background"
        return "idle"

    @classmethod
    def agy_footer_model(cls, screen_lines: list[str]) -> str:
        """Extract the normalized active model slug from a bounded Agy TUI footer."""
        nonblank = [line for line in screen_lines if line.strip()][-35:]
        if not nonblank:
            return ""
        bounds = cls._agy_composer_bounds(nonblank)
        if bounds is None:
            return ""
        _upper, lower = bounds
        footer_lines = nonblank[lower + 1 :]
        if not footer_lines:
            return ""

        after_dock = footer_lines
        for index in range(len(footer_lines) - 1, -1, -1):
            if AGY_SEPARATOR.fullmatch(footer_lines[index].strip()):
                after_dock = footer_lines[index + 1 :]
                break
        candidates = [
            line.strip()
            for line in after_dock
            if line.strip()
            and not AGY_SEPARATOR.fullmatch(line.strip())
            and not AGY_STATUS_SUPPLEMENT.match(line)
        ]
        if not candidates:
            return ""

        stripped = AGY_LEFT_HINT_PREFIX.sub("", candidates[-1]).strip()
        if not stripped:
            return ""
        right_column = re.split(r"\s{2,}", stripped)[-1].strip()
        if not right_column or AGY_LEFT_HINT_PREFIX.fullmatch(right_column):
            return ""

        parts = [
            part.strip()
            for part in re.split(r"\s+[\u00b7\u2022]\s+", right_column)
            if part.strip()
        ]
        if not parts:
            return ""
        head = parts[0]
        if head.startswith("/") or AGY_NON_MODEL_STATUS.search(head):
            return ""
        effort = (
            parts[1].lower()
            if len(parts) >= 2 and parts[1].lower() in AGY_EFFORT_LEVELS
            else ""
        )
        has_valid_shape = (
            bool(AGY_KNOWN_MODEL_PREFIX.match(head))
            or bool(AGY_SLUG_MODEL.fullmatch(head))
            or (
                bool(effort)
                and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._:-]{0,48}", head))
            )
        )
        if not has_valid_shape:
            return ""
        return normalize_agy_model(head, effort)

    @classmethod
    def agy_footer_is_working(cls, screen_lines: list[str]) -> bool:
        """Check whether an Agy TUI pane has active foreground or background work."""
        return cls.agy_footer_state(screen_lines) in {"working", "background"}

    def detect_state(self, agent: str, title: str, screen: str) -> str:
        title_text = title or ""
        screen_lines = (screen or "").splitlines()

        if agent == "codex":
            approval_patterns = CODEX_APPROVAL_PATTERNS
            working_patterns = WORKING_PATTERNS
        elif agent == "claude":
            approval_patterns = CLAUDE_APPROVAL_PATTERNS
            working_patterns = WORKING_PATTERNS
        elif agent == "agy":
            approval_patterns = AGY_APPROVAL_PATTERNS
            working_patterns = AGY_WORKING_PATTERNS
        else:
            approval_patterns = ()
            working_patterns = WORKING_PATTERNS

        stripped_title = title_text.lstrip()
        lowered_title = stripped_title.lower()
        if agent == "agy":
            nonblank_tail = "\n".join(
                [line for line in screen_lines if line.strip()][-12:]
            )
            if self.matches_any(approval_patterns, nonblank_tail):
                return "blocked"
            return self.agy_footer_state(screen_lines)

        approval_tail = "\n".join(screen_lines[-12:])
        has_approval_dialog = self.matches_any(approval_patterns, approval_tail)
        if "action required" in lowered_title:
            return "blocked"
        if self.title_is_working(title_text):
            return "working"
        if has_approval_dialog:
            return "blocked"
        if agent == "claude" and self.claude_footer_is_working(screen):
            return "working"
        working_tail = "\n".join(screen_lines[-12:])
        if self.matches_any(working_patterns, working_tail):
            return "working"
        if agent == "codex" and self.codex_footer_has_background_work(screen_lines):
            return "background"
        return "idle"
