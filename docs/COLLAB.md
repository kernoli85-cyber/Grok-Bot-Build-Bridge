# Task collaboration (0.37.0)

`invoke` can carry a short coding task across more than one call. Each call is one JSON object on stdin and one JSON object on stdout. A long task is `task-open`, then `task-status` / `task-continue` / `task-propose` / `task-apply` / `task-check`. Nothing here opens a port or edits Grok's configuration.

The Bot's handle is `task_id`. If Grok's JSON result includes a session id, the bridge stores it in a private task file and does not return it. Each task keeps one private `0700` directory for every model turn, because resume fails after that directory is removed. `task-close`, and a task older than 24 hours, deletes that directory and drops the session id. `--resume` is added only when a session id was captured. Selected files are packed again on every turn. The grok path is stored as given. Its realpath is pinned in the consent binding, so a symlink whose name is `grok` can point at a versioned binary.

Every model call is dry-run first. The execute call repeats the envelope with `execute`, `allow_model_call`, and `confirm_send`. `max_turns` stays 1. Tools stay denied. A task does not write the workspace.

## `task-open`

Required: `executable`, `model` (`custom_local`), `source`, `files` (1..4), `goal`. Optional: `turns_max` (1..4, default 4), `timeout_sec` (default 180, rejected above the model ceiling), `show_report` (execute only).

Dry-run returns `consent_token`, `context` (per-file byte counts and the prompt budget), and does not create a task. `show_report` on a dry-run is `field_invalid`. Execute requires `allow_model_call` and `confirm_send`. It returns `gbbb.task_report/v1` with `task_id`, `turn`, `has_session`, `phase`, and `report` only when `show_report` is true. An identity mismatch includes `reported_usage_keys`.

## `task-status`

Required: `task_id`. No model call. The report is included only if a previous call stored one.

## `task-continue`

Required: `task_id`, `follow_up`. Optional: `show_report` (execute only), `timeout_sec`. Refuses with `session_unavailable` when no session was captured, `session_cwd_missing` when the task directory is gone, and `turn_cap` when `turns_used` is already `turns_max`. Execute requires `allow_model_call`. It reuses the task directory and passes `--resume` plus the same deny, sandbox, and one-turn flags. A follow-up after apply does not change `phase` away from `applied`.

## `task-propose`

Required: `task_id`, `instruction`. Optional: `files` (a subset of the task files), `save_proposal`, `return_replacement`, `show_proposal`, `timeout_sec`. Those three display flags require execute. Format is `json-v1`. This is a model call and it counts toward `turns_max`. Execute requires `allow_model_call`. The response includes `result_status` and `model_identity`. `save_proposal: true` stores the set in the task file (`proposal_saved`). It does not write the workspace. `return_replacement: true` includes the replacement object and `base_sha256`.

## `task-apply`

Required: `task_id`. A saved proposal is required. No model call. Preview (no `confirm_apply`) returns `apply_token`, `source_writes: false`. The write repeats the preview, including the same `show_diff`, with `confirm_apply`. A different `show_diff` is `confirm_flag_mismatch`. Files are checked before the first rename. The set is not atomic: if a later file fails, earlier files may already be replaced, `partial` is true, and there is no rollback. `files_written` lists the relative paths that were replaced.

## `task-check`

Required: `task_id`, `check`. The only catalog id is `pytest-quiet`. Execute runs `<python> -m pytest -q --tb=line -p no:cacheprovider` with a minimal environment, not the inherited `PATH`. `python` defaults to this interpreter. An optional absolute `python` path overrides it. Dry-run returns the argument shape and a consent token, without this machine's interpreter path. A missing interpreter is `check_unavailable`. A timeout is `check_timeout`. Neither includes a traceback. A check is not a model command. It can still write tool caches. Any other check id is `check_refused`.

## `task-close`

Required: `task_id`. Removes the private working directory and the task file, including the stored session id. No model call.

## Limits

- Not a coding agent. The model is not given tools and cannot authorize apply or a check.
- A missing session id does not become a silent new conversation.
- Same-user races around rename remain.
- Windows invoke is refused. Setup does not install Grok and does not write `~/.grok`.
