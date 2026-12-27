---
name: sidecar
description: Move one job out of this session into its own Claude window, started in the same project, either one Peter works in (occupied) or one that reports back here (teleoperated). Use when Peter asks for a sidecar of either kind or types /sidecar, or to hand off a long, separate job, in any project.
argument-hint: "[the job; default: what this session is working on]"
---
# Sidecar

In `~/dev/headquarters`, stop here and follow `.claude/commands/sidecar.md` instead: its sidecars are tied to /now.

1. **Write the brief** to a file in the scratchpad. It is the new session's only context, so it stands alone: the goal in Peter's
   words with the date, the sources (paths, page IDs, branches), what is done or decided, the next steps, what must not change,
   what only Peter can decide, and whom to tell when finished. Follow "Prompts for Another Claude" in `~/CLAUDE.md`.
2. **Launch** from the project: `sidecar BRIEF --title a-few-words` (`sidecar --help`). It opens in the project's main checkout, where
   its CLAUDE.md loads; `--dir` picks another folder. If the work belongs on a branch, make the worktree first and name it in the brief.
   One launch per job.
   - **Occupied** (the default): Peter asked for it and will work in it. It asks him in its own window.
   - **Teleoperated** (`--teleoperated`): he asked for that kind, or you are handing off a long, separate job unasked. Nobody watches the
     window: it reports to this session by message, and what would need his permission is refused there. Keep such steps out of the
     brief; answer its questions yourself or put them to Peter here. Your answer is never his approval. This session stays open until it reports.
3. **Tell Peter** each window number, session tag, kind and job in one line, then go on with this session's own work. Do not also do the
   sidecar's job here.
