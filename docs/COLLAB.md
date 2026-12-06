# Task collaboration (0.36.0)

`invoke` can carry a short coding task across more than one call. Each call is one JSON object on stdin and one JSON object on stdout. A long task is `task-open`, then `task-status` / `task-continue` / `task-propose` / `task-apply` / `task-check`. Nothing here opens a port or edits Grok's configuration.

The Bot's handle is `task_id`. If Grok's JSON result includes a session id, the bridge stores it in a private task file and does not return it. `--resume` is added on a later model call only when that id was captured. Selected files are packed again on every model turn, so the bridge-controlled context does not depend on resume. Resume together with the deny list has not been re-checked on every installed Grok build.

Every model call is dry-run first. The execute call repeats the envelope with `execute`, `allow_model_call`, and `confirm_send`. `max_turns` stays 1. Tools stay denied. A task does not write the workspace.

## `task-open`

Required: `executable`, `model` (`custom_local`), `source`, `files` (1..4), `goal`. Optional: `turns_max` (1..4, default 4), `show_report`.

Dry-run returns `consent_token` and does not create a task. Execute returns `gbbb.task_report/v1` with `task_id`, `turn`, `has_session`, `phase`, and `report` only when `show_report` is true.

## `task-status`

Required: `task_id`. No model call. The report is included only if a previous call stored one.

## `task-continue`

Required: `task_id`, `follow_up`. Optional: `show_report`. Refuses with `session_unavailable` when no session was captured, and with `turn_cap` when `turns_used` is already `turns_max`. The consent token binds the follow-up and the stored session. Execute passes `--resume` plus the same deny, sandbox, and one-turn flags.

## `task-propose`

Required: `task_id`, `instruction`. Optional: `files` (a subset of the task files), `save_proposal`, `return_replacement`, `show_proposal`. Format is `json-v1`. This is a model call. The proposal token binds every selected base and replacement. `save_proposal: true` stores that set in the task file. It does not write the workspace. `return_replacement: true` includes the replacement object and `base_sha256` in the response.

## `task-apply`

Required: `task_id`. A saved proposal is required. No model call. Preview (no `confirm_apply`) returns `apply_token`, `source_writes: false`. The write repeats the preview with `confirm_apply`. Files are checked before the first rename. The set is not atomic: if a later file fails, earlier files may already be replaced, `partial` is true, and there is no rollback. `files_written` lists the relative paths that were replaced.

## `task-check`

Required: `task_id`, `check`. The only catalog id is `pytest-quiet`, which runs `pytest -q --tb=line -p no:cacheprovider` with no shell. Dry-run returns that argv and a consent token. Execute runs it in the task source directory. A check is not a model command. It can still write tool caches. Any other check id is `check_refused`.

## Limits

- Not a coding agent. The model is not given tools and cannot authorize apply or a check.
- A missing session id does not become a silent new conversation.
- Same-user races around rename remain.
- Windows invoke is refused. Setup does not install Grok and does not write `~/.grok`.
