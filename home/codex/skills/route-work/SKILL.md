---
name: route-work
description: Route a task to a local repository and dispatch a separate Codex worker in a Jujutsu workspace and Rex tab. Use when acting as the user's work entry point or when explicitly asked to dispatch work, rather than implement it in the current checkout.
---

# Route work

Keep this conversation available as the user's entry point. Choose the repository
and prepare a useful handoff; use `work` for workspace and pane creation.

1. Read `work repos --json` and `work list --live --json`. Prefer a matching
   existing task when the user is continuing work. Canonical repo names win over
   aliases. Read candidate README and AGENTS files when the catalog is not enough.
   Ask one focused question if the repository or intended scope remains ambiguous.
   For a task spanning repositories, explain the split before dispatching its parts.
2. Pick a short lowercase task name with single hyphens. Save the user's original
   request verbatim to a task file in the router's home. Save any additional context
   to a separate handoff file: the concrete problem, constraints already agreed,
   useful evidence or links, and what completion requires. Distinguish known facts
   from assumptions. Do not put credentials in either file.
3. Dispatch with:

   ```sh
   work launch REPO --name TASK --task-file /absolute/path/request.txt --handoff-file /absolute/path/handoff.txt --json
   ```

   The launcher uses local `trunk()` by default. Use `--from REVISION` only when
   the user wants a particular starting point or to build on an existing change.
   Repository names and task names are arguments, never shell code. Let the launcher
   pick the current Rex session; supply `--session ID` when the user chose one.
4. Report the chosen repo, workspace, and tab from the returned record. If the
   launcher reports an incomplete launch, inspect `work show REPO/TASK --json` and
   use `work resume REPO/TASK --json`. Do not reimplement the launcher with ad hoc
   `jj`, `rex send`, or terminal keystrokes. A pending creation with an uncertain
   outcome must be reconciled before retrying; `--retry` is for an inspected failure
   where the user agrees to retry. Explain permission failures and request only the
   access needed for the launcher, without using Rex to bypass the sandbox.

Workers inherit the normal Codex configuration and the repository's instructions.
The second pane is the user's normal shell in the same workspace. Leave pushes,
merges, and deployment actions to the user unless the task explicitly delegates
them; the existing cloud-resource restrictions still apply.

Use `work resume REPO/TASK` to restore closed panes. It resumes the most recent
Codex thread in that workspace. Use `--new-thread` only when the user wants a fresh
thread or the original worker never created a thread. Closing a tab keeps its
workspace and task record.

When the user asks to remove a task, run `work cleanup REPO/TASK`. Cleanup can
finish after the task's own pane exits. It closes the managed panes, forgets the
workspace, and removes a clean checkout while keeping the task record. If it
reports local changes or extra files, tell the user what to save or move before
retrying. If cleanup is interrupted, inspect `work show REPO/TASK` and retry the
same cleanup command after resolving the error.
