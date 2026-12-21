# Task collaboration (0.52.0)

`invoke` can carry a short coding task across more than one call. Each call is one JSON object on stdin and one JSON object on stdout. A long task is `task-open`, then `task-status` / `task-continue` / `task-propose` / `task-apply` / `task-check`. Nothing here opens a port or edits Grok's configuration. Install and the setup report are in `docs/SETUP.md`.

The Bot's handle is `task_id`. If Grok's JSON result includes a session id, the bridge stores it in a private task file and does not return it. Each task keeps one private `0700` directory for every model turn, under `$XDG_STATE_HOME/grok-bot-build-bridge/task-cwd/<16 hex>` or `~/.local/state/grok-bot-build-bridge/task-cwd/<16 hex>`. It is not under `/tmp`, so a reboot does not delete it. `task-close`, and a task older than 24 hours, deletes that directory and drops the session id. If the directory is already gone, the error is `session_cwd_missing` and `error.hint` is `Start a new task-open.` `--resume` is added only when a session id was captured. Selected files are packed again on every turn. The grok path is stored as given. Its realpath is pinned in the consent binding, so a symlink whose name is `grok` can point at a versioned binary.

Every model call is dry-run first. The execute call repeats the envelope with `execute`, `allow_model_call`, and `confirm_send`. `max_turns` stays 1. Tools stay denied. A task does not write the workspace.

## `task-open`

Required: `executable`, `model` (`custom_local`), `source`, `files` (1..4), `goal`. Optional: `turns_max` (1..4, default 4), `timeout_sec` (default 180, rejected above the model ceiling), `show_report` (execute only).

Dry-run returns `consent_token`, `context` (per-file byte counts and the prompt budget), and does not create a task. `show_report` on a dry-run is `field_invalid`. Execute requires `allow_model_call` and `confirm_send`. It returns `gbbb.task_report/v1` with `task_id`, `turn`, `has_session`, `phase`, and `report` only when `show_report` is true. An identity mismatch is the error code `model_identity_mismatch` (not only `execution_needs_review`). It includes `reported_usage_keys` and a hint to copy those names into `expect_usage_keys`. Seeing the key costs this one model call. A timeout is the error code `timeout`, with a hint to raise `timeout_sec` on the next dry-run.

## `task-status`

Required: `task_id`. No model call. The report is included only if a previous call stored one.

## `task-continue`

Required: `task_id`, `follow_up`. Optional: `show_report` (execute only), `timeout_sec`. Refuses with `session_unavailable` when no session was captured, `session_cwd_missing` when the task directory is gone (`error.hint` is `Start a new task-open.`), and `turn_cap` when `turns_used` is already `turns_max`. Execute requires `allow_model_call`. It reuses the task directory and passes `--resume` plus the same deny, sandbox, and one-turn flags. A follow-up does not change `phase` away from `applied` or `proposal_ready`. A dry-run cannot include `show_report`.

```json
{"schema":"gbbb.invoke/v1","op":"task-continue","task_id":"<task_id>","follow_up":"What remains?"}
```

The execute envelope repeats that object and adds the flags:

```json
{"schema":"gbbb.invoke/v1","op":"task-continue","task_id":"<task_id>","follow_up":"What remains?","execute":true,"allow_model_call":true,"confirm_send":"<consent_token>","show_report":true}
```

## `task-propose`

Required: `task_id`, `instruction`. Optional: `files` (a subset of the task files), `edit_mode` (`full` or `hunk`), `file_ranges`, `save_proposal`, `return_replacement`, `show_proposal`, `timeout_sec`. `hunk` is the right mode for a small fix on a small local model. Ask for at most 2 files per proposal. Those three display flags require execute. Format is `json-v1`. An accepted proposal counts toward `turns_max`. A rejected proposal does not: the error `code` is the parser reason (`proposal_malformed`, `proposal_chatter`, `proposal_wrong_schema`, and the other proposal codes), and `message` is that reason, not a generic refusal. The task id stays. The bridge drops the resumed Grok session and the next `task-propose` uses a new private directory with no `--resume`, so a rejected reply is not sent back to the model. For `proposal_chatter`, `hint` says that the next `task-propose` starts a fresh Grok session in this same task. Execute requires `allow_model_call`. The response includes `result_status` and `model_identity`. `save_proposal: true` stores the set in the task file (`proposal_saved`). It does not write the workspace. `return_replacement: true` includes the replacement object and `base_sha256`. A dry-run cannot include `save_proposal`.

```json
{"schema":"gbbb.invoke/v1","op":"task-propose","task_id":"<task_id>","instruction":"Change both files."}
```

```json
{"schema":"gbbb.invoke/v1","op":"task-propose","task_id":"<task_id>","instruction":"Change both files.","execute":true,"allow_model_call":true,"confirm_send":"<consent_token>","save_proposal":true,"show_proposal":true}
```

## `task-apply`

Required: `task_id`. A saved proposal is required. No model call. Preview (no `confirm_apply`) returns `apply_token`, `source_writes: false`, unless a syntax error is present and `allow_syntax_errors` is not true. `show_diff` is part of that preview, so the preview may set it. The write repeats the preview, including the same `show_diff`, with `confirm_apply`. A different `show_diff` is `confirm_flag_mismatch`. This is not a model-execute display flag. Files are checked before the first rename. The set is not atomic: if a later file fails, earlier files may already be replaced, `partial` is true, and there is no rollback. `files_written` lists the relative paths that were replaced.

## `task-check`

Required: `task_id`, `check`. The only catalog id is `pytest-quiet`. Execute first runs `python -m pytest --version`. If that fails, the result is `check_unavailable` with reason `pytest not importable` and a bounded stderr tail. The test command is not started. `python` defaults to the interpreter running the bridge, which often cannot import pytest. Set `python` to an absolute interpreter that can, including a system interpreter with pytest in the user site. `setup --live` reports whether the interpreter it used can. The test command is `<python> -m pytest -q --tb=line -p no:cacheprovider` with a minimal `PATH` (`/usr/bin:/bin`). User-site packages stay visible. Dry-run returns the argument shape and a consent token, without this machine's interpreter path. A missing interpreter is `check_unavailable`. Its `stderr_tail` redacts the interpreter path to the basename. A timeout is `check_timeout`. Neither includes a traceback. A check is not a model command. It can still write tool caches. It does not change `phase` when that phase is `applied` or `proposal_ready`. Any other check id is `check_refused`.

## `task-close`

Required: `task_id`. Optional `keep_session`. A private task removes its directory, its event log, and the task file. A `project` task keeps the directory, the session id, the event log, and the task file. `keep_session: true` does the same for a private task. No model call.

## Watch, resume, and adopt

Headless Grok 1.0.100 (`--output-format json`) returns one JSON object when the process exits. The bridge keeps that stdout for the invoke contract. There is no verified flag that makes the interactive TUI refresh turns another process appends. The live view is the bridge event log.

`workdir` `project` on `task-open` uses the source directory as `--cwd`. The response includes `grok_session_id`, `human_resume`, and `human_watch`.

```text
grok-bot-build-bridge watch --follow <task_id>
'<path-ending-in-grok>' --cwd '<project>' --model '<alias>' --resume '<session-id>'
```

The watch log is mode 0600 under the user state directory. It records turn start, a bounded model excerpt, proposal accept or reject, and apply paths. It does not record consent tokens or file bytes. Start watch before the next turn to see it as it is written. Then resume the same session in the Grok CLI with `human_resume.paste`. After that, adopt the id the CLI is using:

```json
{"schema":"gbbb.invoke/v1","op":"task-adopt","task_id":"<task_id>","session_id":"<session-id>"}
```

Execute repeats that object with `execute` and `confirm_send`. Adopt does not call the model. The next `task-continue` or `task-propose` passes `--resume` in the same project directory.

The consent token binds `timeout_sec`. Changing it between dry-run and execute is `consent_mismatch`. The user instruction limit is 4096 bytes. An instruction past that limit is `field_invalid` and names the limit and the byte count, for example `instruction must be 1..4096 bytes, got 4500`. `\r\n` and a bare `\r` are normalized to `\n`, and a multi-line instruction is accepted. Any other ASCII control character is `field_invalid` with `instruction must not contain control characters`. Bridge notes, including the new-file sentence and a re-injected goal, are not counted against that limit. Three rejected proposals in a row are `reject_cap` and do not call the model again. A rejection includes `parse_offset`, `parse_reason`, `reply_head`, and `reply_tail`. `task-continue` with no session says to `task-propose` or `task-open`. `task-list` returns up to 32 tasks, including a kept project session.

`watch --follow` prints the same readable lines as a one-shot `watch`, plus a heartbeat while a model call is running. Human CLI turns are not copied into the log: the bridge does not read `~/.grok`. Do not attach `codedb.snapshot`; that name is refused. Optional `context_files` on `task-open` are read-only. A `task-propose` that omits `files` does not include them. After a rejection the next propose re-injects the task goal.

`task-apply` preview adds `preview_warnings` for a large shrink and dropped definitions. Unless `syntax_check` is false, it also runs `py_compile` or `node --check` when that tool exists. `task-check` exit 5 is a warning. `task-repin` updates the pinned grok realpath and keeps the session. If the caller dies mid-turn, `task-status` shows `turn_state` and `task-recover` finishes the turn when Grok's result was spooled.

Grok's stdout for a task turn is the spool file itself, so the bytes remain when the caller is killed. `task-recover` reads that file and does not start a new model call. `task-status` and `task-recover` clear a stale `running` turn when that process is gone and the spool is empty or not a finished result. The hint says the turn was not counted. A json-v1 proposal repairs only an unambiguous slip: one trailing `}` or `]}`, whitespace around a known key (`schema`, `files`, `path`, `content`), or an extra file whose bytes match the current file. Accepted repairs are listed in `repairs` and in the watch log. The task-open prompt treats the goal as work to remember, including paths that are not quoted yet.

`grok-bot-build-bridge selftest` checks preview warnings (shrink, a dropped definition, a syntax error), CRLF instruction handling, line-scope warnings, and `task-repin` after a stand-in executable changes inode. It does not call a model, does not read `~/.grok`, and does not write the project.

`turn_state` on `task-status` includes `pid`, `pid_start` (the process start token, so a reused pid is not treated as the same process), and `since`. `task-recover` of an interrupted `task-propose` parses the spool the same way a live propose does: repairs, a saved proposal, and `proposal_*` errors. An interrupted `task-continue` stores the answer and counts the turn. The spool file is removed after a turn that returned; it stays only while `turn_state` is `running`, until recover or a stale clear.

`edit_mode` `hunk` asks for search/replace or line-range edits instead of a whole file. Optional `file_ranges` maps a selected path to `[start_line, end_line]` (1-based, inclusive). `file_ranges` requires `hunk`. The prompt then quotes only that line window, with a `RANGE` header naming the path, the packed lines, and the file's total line count. Returned hunks still apply to the full on-disk file, so lines outside the window stay unchanged. Each `search` is matched in that line window first. One match in the window is applied even when the same text appears elsewhere. Two or more matches in the window are `edit_ambiguous`. Zero matches in the window fall back to the whole file, which must then contain exactly one match. Without `file_ranges`, each `search` must match the file exactly once. That is the mode to use for a small fix. `full` remains the default and still returns whole files. Its preview warns when an identifier is renamed to a near-match the instruction does not name. It warns that changed lines are unnamed only when the instruction pins line numbers, such as `L12`, `line 12`, or `lines 10-20`. A general instruction, or one that points at a context file without line numbers, does not get that line-scope warning. For a small local model, ask for at most 2 files in one proposal. If the reply includes only some of them, the proposal is saved for those files, `missing_files` lists the rest, and the call does not fail.

Preview also treats a removed `<script src>`, `<link href>`, or element `id` as a dropped definition, and warns when a dropped name is still referenced in another project code file. Markdown, text, and reStructuredText files are not scanned. A syntax warning is `path:line:column: syntax error`. The line comes from the checked file, not from a Node loader frame. The column comes from the caret line.

Dropped names are top-level only: `function`, `class`, `const`/`let`/`var` at column 0, `module.exports.name =`, and `Namespace.fn = function`, arrow, class, or object literal. Indented locals and property writes such as `ctx.font =` are not definitions. A Python `def`, `class`, or assignment at the start of a line is still a definition. A file created by `create` is added to the task selection after a confirmed apply, so a later proposal can edit it. An empty `files` list with the right schema and a `note` is `model_declined` and includes that note.

In hunk mode, a search that starts at column 0 keeps that line's indentation on the replacement. When only spaces or tabs sit before the match, that same prefix is applied to every line of the replacement, including an anchor line the model inserts before or after. Whitespace-only changes to lines the hunks did not touch are a preview warning. `edit_not_found` and `edit_ambiguous` name the file, the edit index, the match count, and the nearest line with its leading whitespace. If the indent differs, the message says `search has N leading spaces, nearest line has M`. When the indents match, `edit_not_found` also includes `search_excerpt`, `nearest_excerpt`, and `diff_column`, the 1-based column of the first character that differs. A dropped definition that the instruction names, such as rewriting `state.fire`, is not warned. `cleanup` removes a spool when the task is closed or its recorded process is not alive.

Syntax findings are `syntax_errors` on every `task-apply` preview and write response when the check runs. A preview with a syntax error also adds `preview_warnings` `syntax error blocks apply: ...` and omits `apply_token` unless `allow_syntax_errors` is true. `task-apply` will not write a file with a syntax error unless the envelope sets `allow_syntax_errors` to true. `syntax_check: false` skips that check.

`context_too_large` includes `needed_bytes`, `budget_bytes`, and a hint to split the selection or use hunk mode with `file_ranges` and fewer context files. The prompt budget is 16 KiB. `cleanup`, and `setup`, delete spool files that are not an in-progress turn. `grok-bot-build-bridge selftest` also checks hunk indentation, HTML drops, a cross-file reference, `file_ranges` packing, range-scoped hunk search, and that JS property writes and Markdown words are not treated as dropped definitions.

`task-propose` may set `create` to relative paths that do not exist and `delete` to existing files. Both are in the reviewed preview. Confirm creates a mode `0644` file or unlinks the named file. The set is not atomic. `files` may be `[]` when the call only creates or deletes.

## Display flags

On task ops, `show_report`, `show_proposal`, `save_proposal`, and `return_replacement` require `execute`. A dry-run that sets one is `field_invalid`, and the consent token does not bind them, so the execute call can add them. `show_diff` on `task-apply` is the preview itself and is described above. The one-shot `propose` op in `docs/INVOKE.md` is different: its token binds `show_proposal`, so that dry-run may include the flag and the execute call must repeat it.

## Limits

- Not a coding agent. The model is not given tools and cannot authorize apply or a check.
- A missing session id does not become a silent new conversation.
- Same-user races around rename remain.
- Windows invoke is refused. Setup does not install Grok and does not write `~/.grok`.
- There is no cheaper way to learn `modelUsage` key names than one model call (`--probe-alias` plus `--confirm-probe`, or the call that returned `model_identity_mismatch`).
