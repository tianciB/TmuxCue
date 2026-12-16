# Architecture

```text
Codex / Claude / Agy lifecycle hooks ─┐
Codex / Claude / Agy local metadata  ─┼─> one user-level Python service ─> tmux window options
native tmux pane detector            ─┘
```

## Detection

TmuxCue uses native operating-system and tmux interfaces only:

- `tmux list-panes` for pane identity, process, cwd, title, and TTY;
- process inspection for foreground Codex, Claude, and Agy CLI processes
  running in tmux panes;
- `tmux capture-pane` for a short, bounded tmux screen tail;
- Codex, Claude, and Agy lifecycle hooks for prompt, approval, completion,
  and session events;
- local Codex, Claude, and Agy metadata for model and topic labels;
- exact-thread Codex Goal state from the read-only `goals_*.sqlite`
  `thread_goals` table.
- the Codex TUI side-context label, matched only within the final 20 captured
  pane lines.

TmuxCue tracks tmux panes exclusively and does not detect, maintain, or write
to terminals outside tmux.

Agy CLI is identified from foreground `agy` processes on the pane TTY (even
when launched through a shell wrapper). Each Agy pane binds to its active
conversation ID from open `presence/*.lock` file descriptors under
`~/.gemini/antigravity-cli` (or the process's `ANTIGRAVITY_APP_DATA_DIR`),
ignoring transient `conversations/*.db` file descriptors opened during startup
list or reconciliation. It falls back to bound lifecycle hooks (matched by
PID, process start time, and TTY) or `--conversation`/`--resume` flags. Live
status reads the bounded Agy composer footer and preceding status/checklist
block (including queued-message footers and Braille spinners) and supplements
it with waiting-step approval checks from read-only `conversations/<id>.db`.

Codex metadata resolution distinguishes earlier binding evidence from its
final cwd-only fallback. For tmux panes, that final fallback is disabled:
when command-line identity, open rollout/writer-lock files, process logs,
unique native titles, and the existing creation-time-proximity heuristic
all fail to select a candidate, the pane stays unbound. An empty session ID
cannot select another thread's runtime snapshot or hooks. The existing
native subject/directory label and native pane state remain available.
This restriction does not make the remaining creation-time heuristic an
exact binding.

## Output safety

Tmux formats contain no shell interpolation and never use `#(...)`. The updater
runs outside tmux's redraw path and writes only tmux window options. It never
opens or writes to `/dev/pts/*` TTY devices.

Because `tmux` caches the last title emitted to each client and skips `OSC 0`
when `set-titles-string` evaluates to identical bytes, static states (`done`
and `approval`) are periodically resynced (`TMUXCUE_TITLE_RESYNC_INTERVAL`,
default `15` seconds) by pulsing `@agent_title` with a trailing space for one
tick and restoring the canonical title on the next tick. This forces `tmux` to
re-emit `OSC 0` cleanly through its normal window-option path so outer
terminals (such as VS Code Remote persistent terminals after reconnection,
whose buffer replay omits `OSC 0/2` titles) cannot stay stuck on an old moon
phase while the tmux status line already shows `✅` or `❓`.

No input bytes, signals, attach commands, or process-control commands are sent.

## State model

- `approval`: a lifecycle hook or tmux UI indicates an approval request;
- `running`: a prompt was submitted, a lifecycle event is active, or runtime
  metadata indicates active foreground work;
- `background`: the main turn is idle and ready for input, while Agy background
  tasks / Swarm / subagent workers or Codex background terminals / thread-bound
  background processes are still running;
- `done`: the turn completed or was interrupted, and the agent is waiting for the next prompt.

All three agents share the visual mapping (`❓`, the rotating tmux moon,
the alternating hourglass `⏳` ↔ `⌛` for background-only work, or `✅`).

For Agy tmux panes, the detector locates the bounded input composer (`---`,
`>`, `---`) within the non-blank tail, checks the footer below it for
`esc to cancel`, queued-message hints, active `● Agent(...)` subagent/swarm
dock entries, active `● [HH:MM:SS] ... running` background task dock entries,
or a positive `· N subagent(s)` / `· N task(s)` counter, and walks up across
optional tip, checklist, and queued-message lines above it for an active
Braille spinner. Active foreground indicators take precedence (`working` /
rotating moon). Because `conversation_summaries.db` can lag behind live main-turn
TUI state in both directions, the live pane observation is authoritative for
single-turn running vs. idle, while active non-killed descendant subagents or
swarm workers (`parent_conversation_id` tree in `conversation_summaries.db`)
and active background tasks (`CASCADE_RUN_STATUS_IDLE` with `not_fully_idle=1`
plus a running step in `conversations/<id>.db`) show `background` (`⏳` ↔ `⌛`)
when the main turn is idle or an overlay (`/swarm board` or `/tasks`) hides
the composer, and a `WAITING` step in `conversations/<id>.db` (root or active
descendant) or a visible approval prompt still promotes the pane to `❓`.

For Claude tmux panes, a bound local session whose live status is `busy` is
authoritative working evidence even when the native title is a static derived
session name. Each current read of that busy state can supersede an older
intermediate `Stop` event from a custom model backend. A blocked pane remains
approval. An idle runtime without newer native working evidence remains done.
The static `✳` title prefix is not independently treated as a spinner.

Claude activity detection also locates the last input composer within the
final 20 captured lines, requiring its upper and lower separators. Only the
nearest nonblank status line above the upper separator is considered:
an elapsed/token progress meter or a positive background-agent wait is
working evidence. Earlier output, other composers, and completed summaries
are ignored. This uses the existing capture and adds no transcript/task
inspection or persistent data. Existing scan/runtime/hook timestamps resolve
fresh activity against older idle/Stop evidence and still allow newer
completion or approval to supersede a stale scan.

Codex Goal state is distinct from turn state and background process state. An
exact Goal status of `active` is current working evidence even while the thread
is between continuation turns. `blocked` maps to approval; `paused`, `complete`,
`usage_limited`, and `budget_limited` map to done (unless the live Codex pane
still has active background terminals or thread-bound background processes).
When the foreground turn is idle and either the bounded Codex composer/footer
reports one or more active background terminals (`N background terminal(s)
running`, handling `tmux capture-pane -J` joined horizontal rules while ignoring
zero counts, empty `/ps` messages, and transcript prose) or `/proc` contains
live user-owned non-stopped processes carrying the pane's exact
`CODEX_THREAD_ID` (or `CODEX_SESSION_ID`) environment variable, the pane maps to
`background` (`⏳` ↔ `⌛`) while yielding to foreground working evidence,
approval dialogs, active/blocked Goals, and active `/side` conversations.
Ordinary rollout `task_started` evidence cannot promote an idle pane unless the
native pane also shows work, which prevents stale rollout events from reviving
completed non-Goal sessions.

A current Codex tmux observation is authoritative over an older blocked Goal.
A visible approval dialog remains blocked, while a current native working
spinner remains working even if the durable Goal is still `blocked` from an
earlier stall. Exact Goal state continues to supplement an idle pane. This
exception is limited to `goal_blocked`; ordinary runtime completion and abort
events still pass through the existing freshness rules and can clear a stale
spinner.

When a Codex pane displays a `/side` conversation, its bounded live UI is the
authoritative state source. The pane detector's working, blocked, or idle
result bypasses the parent thread's Goal/runtime snapshot, lifecycle hook, and
prompt-grace state. The side-active boolean is part of both row identity and
metadata-source identity, so closing the side conversation immediately drops
cached state and restores normal parent-thread resolution.

Side detection does not query `thread_spawn_edges`; those records describe
subagents rather than the transient TUI side conversation. TmuxCue stores only
the side-active boolean and does not persist side text, history, labels, or
thread IDs.

## Installation layout

```text
~/.local/share/tmuxcue/current
~/.local/bin/tmuxcue
~/.local/bin/tmuxcue-hook
~/.local/bin/tmuxcue-service
~/.config/systemd/user/tmuxcue.service
```

Install, update, and uninstall scripts verify that the tmux server, all pane
PIDs, and all detected Codex, Claude, and Agy process identities remain
unchanged.
