# AGENTS.md

Guidance for agents and people working in this repository. Keep it short and
true: if a statement here stops being true, fix it in the same change.

## What this is

`oh` is a gh-style command line over **two** OpenHands APIs a user should not
have to think about: the cloud app server (which starts a sandbox and lists
conversations) and the agent server inside that sandbox (which runs them). One
command surface, two transports.

- Distribution `openhands-oh`; import package and command both `oh`.
- MIT, Python 3.10+, pre-1.0. Settings/profile editing is deliberately not
  implemented while that API surface is still moving.
- Hosts are named entries in `~/.config/oh/config.yml` (0600); their `kind` is
  inferred by probing, not asked for.

## Setup and commands

```bash
uv sync --dev            # venv + dev tools
uv run pytest -q         # offline: no network, no real host
uv run ruff check .      # lint
uv run ruff format .     # format (line length 100)
uv build                 # wheel + sdist into dist/
```

Before calling a change done, run what CI runs:

```bash
uv run ruff check . && uv run ruff format --check . && uv run pytest -q
HOME=/tmp/emptyhome uv run pytest -q    # the CI condition
```

The second line is not optional. `tests/conftest.py` points `HOME` at
`tmp_path`, but the empty-`HOME` run is what proves nothing reads the
developer's real config — a test that passed locally and failed on CI has
happened here.

CI tests one interpreter (3.12), not a matrix, while `requires-python` says
3.10. Keep that honest: `[tool.ruff] target-version = "py310"` rejects syntax
newer than 3.10, but nothing guards against 3.11+ *stdlib* APIs (`datetime.UTC`,
`typing.Self`, `itertools.batched`). Before reaching for one of those, run
`uv run --python 3.10 --isolated pytest -q` once, or add a 3.10 leg back to
`ci.yml`.

## Layout

Commands, in `oh/cli/`:

- `common.py` — root group, global flags, `handles_errors`, `load_resolved`
- `conv.py` — the `conv` group and shared helpers; the commands themselves live
  in `conv_read.py` (list/show/find/logs) and `conv_actions.py`
  (new/send/lifecycle/tags/delete/download)
- `auth.py`, `status.py`, `sandbox.py`, `workspace.py`, `resources.py`,
  `dev.py` — the other commands and groups

Data, in `oh/`:

- `targets.py` — facade; import the target model from here, not the pieces
- `models.py` — pure types: `Conversation`, `Filters`, `event_text`, id helpers
- `transport.py` — HTTP plumbing, request logging, response → error mapping
- `base.py` — the abstract `Target`: resolve, list, scan, lifecycle
- `cloud.py`, `local.py` — the two planes
- `sandbox.py` — the agent server *inside* a sandbox
- `config.py`, `auth.py`, `resolve.py`, `errors.py` — config, credentials, host
  resolution, exception types
- `ui.py`, `render.py` — tables, colours, chat rendering

Two planes means two implementations of most things: put the shared shape on
`base.Target` and implement it in both planes, or say in the code why one plane
cannot.

## Conventions

**Exit codes.** `0` ok, `1` error, `2` usage, `4` authentication required;
`oh conv exec` propagates the remote command's own code. Do not invent new ones.

**`conv exec` cwd.** It runs in the conversation's own workspace when the plane
reports one (local does, via `working_dir`); the cloud app server reports none, so
a cloud sandbox keeps the server default — measured at `/workspace/project`, which
is already right. `--cwd PATH` overrides and `--cwd ""` asks for the server
default. Do not hardcode `/workspace/project` as a fallback: it is the server's
job, and a wrong guess would break every cloud exec instead of one.

**Global flags.** `--json`, `--debug` and `--host` work before the group, on
the group, or on the command (`add_global_flags`). A command's own `--host`
wins over the global one, then `OH_HOST`, then the configured current host.

**Errors.** Every command is wrapped in `@handles_errors`; map exception types
there, never with a per-command `try`/`except`. A failing command still prints
its `--json` payload before the error line, so scripts get structure either way.

**Destructive commands.** `conv delete`, `sandbox delete` and `secret unset`
take `--yes`, confirm on a tty, and raise `UsageError` (exit 2) *before* any
request when stdin is not a tty. New destructive commands follow that shape.

**One status column.** `conv list` shows a single STATUS word per conversation,
from `Conversation.display_status()`: `archived` (the tag, or a MISSING sandbox),
else the agent's own `execution_status`, else the sandbox state — the cloud app
server reports no execution status once the sandbox stops. Sandbox states use
our vocabulary: the API's `PAUSED` is `stopped` (`models.sandbox_label`), because
`pause` here already means the agent loop (`oh conv pause`). There is no SANDBOX
column; `conv show` keeps a sandbox row (id included) only on planes that have
sandboxes (`Target.HAS_SANDBOXES`), and `--json` keeps the raw API values. The
last execution status survives in the event log (`ConversationStateUpdateEvent`,
key `execution_status`) but costs one request per conversation, so the list does
not use it.

**Honest totals.** Show a count as a total only when the plane applied the
filters (`Target.SERVER_FILTERS`); a client-side filter means `total: null` and
a hint that more may match. Never print a total the server did not compute.

**One project column.** `conv list` names a conversation's project the way its
plane does: `REPO` on cloud (`Target.HAS_REPOS`), `WORKSPACE` elsewhere, in the
same slot. A local workspace is a long path under one shared root, so
`short_workspace` abbreviates `$HOME` to `~` and cuts the trailing name rather
than the directory: the name is usually the conversation id (already a column)
and a conversation can run in *another* conversation's directory, which is what
the column is for. `--repo` and `--workspace` are the matching filters; the one
the plane has no concept of is a `UsageError` (`check_plane_filters`), never a
silently empty list. `conv show` prints the same single row.

**One JSON schema, with `kind`.** Human output shows only what the plane has;
`--json` keeps one shape on both. Every conversation record (`conv list` rows,
`conv show`, `conv find` matches, `conv new`) goes through
`common.conversation_json`, which adds `kind` (`cloud`/`local`). A field a plane
cannot fill is `null` — local never has `repo`, `branch`, `trigger`,
`sandbox_status` or `sandbox_id`; cloud never has `workspace` — and `kind` is
what tells that null from a value the plane could have but has not set. Never
print `kind` in human output.

**Filters.** Name them after the payload: `--kind` (event kind: `ActionEvent`,
`MessageEvent`, …), `--source` (`user`/`agent`/`environment`), `--tool`
(`tool_name`, free-form — the enabled tool set is per conversation, so never
validate against a fixed list). `--kind` and `--tool` take repeats and comma
lists; the events API takes one kind, so push a kind down only when it is a
single value. Only `kind` is filterable on both planes; `source` is filterable
on the agent server and **silently ignored** by the cloud API (it drops unknown
params rather than rejecting them), and neither plane filters by tool. So
re-check every filter client-side, and keep `--limit` (matches to show)
separate from `--scan` (events to examine) — see `_collect_events` in
`conv_read.py`.

**Verbosity, not views.** `conv logs` has one shape flag (`--raw`) and one
detail knob: `-x` expands each step with a capped output preview, `-xx` with
all of it (`preview_lines=0`). Do not add a "steps"/"expanded" view: it is the
same renderer at a different cap.

**Following.** `-f` keeps whichever view you asked for and defaults to `-xx`,
because a preview hides the work you are watching. A window and a stream need
different renderers: `ConversationRenderer` groups a whole window and knows
each step's outcome, so it cannot print incrementally — `StreamRenderer`
prints a step when its action arrives and its output when the observation does.
Follow only events newer than the newest one already shown; a poll returns the
newest page, which with a small `--limit` still holds older events that were
never displayed.

**Ids.** Every command takes a *conversation* id; `oh sandbox` is the only
group that also takes a sandbox id. Short ids expand like git SHAs; an
ambiguous one lists candidates on stderr and exits 2.

**Secrets.** `guard_secret` refuses to print a credential to a terminal unless
`--force`; pipes and redirects keep working. Never log a token, even with
`--debug`.

**Output.** Human output goes through `ui`/`render` so width, `NO_COLOR` and
`COLUMNS` are honoured; do not hand-format tables inside a command. Colour
carries meaning, gh-style: ids cyan, live work green, in-flight yellow,
breakage red, settled states and timestamps grey. Reach for `ui.status_style`,
`ui.ID_STYLE` or `ui.META_STYLE` instead of literal styles, and
give a table a styled cell as `(text, style)` or `ui.cell(text, style)`.

**Tests.** Offline and deterministic. Point a command at a fake with
`_fake_target(monkeypatch, target)` in `tests/test_cli.py`: it patches every
`oh.cli` module, discovering them rather than listing them, so moving a command
cannot silently un-patch it. Every bug fix gets a test that fails without it.

**Prose.** Code is 100 columns (ruff); README prose is wrapped at 80.

## Releasing

PyPI filenames are immutable: a version uploads once, ever, and deleting a
release does not free the name. So the release path is a tag, not a branch:

1. Bump `version` in `pyproject.toml` and commit it (pre-1.0 this repo amends
   its single commit; afterwards a normal commit is fine).
2. Rehearse: Actions → Publish → Run workflow (`index: testpypi`, from `main`).
   This publishes to TestPyPI, which burns that version *there* only — PyPI's
   name for it stays free.
3. `git tag -a v0.1.0 -m "0.1.0" && git push origin v0.1.0`. The workflow
   refuses a tag that disagrees with `pyproject.toml`, builds, runs the tests
   and `twine check`, then publishes to PyPI.

**Never move a tag that has published**, and never re-upload a version with
different content. A mistake after publishing is a new patch version, not an
edited tag. `uv publish --check-url` is in the workflow so a retry after a
half-finished upload (wheel landed, sdist failed) finishes the job instead of
stranding the version; that is its only purpose.

Auth is Trusted Publishing (OIDC), so there is no token in the repo: the jobs
declare `environment: pypi` / `environment: testpypi`, and the pending publisher
on each index must name the same workflow file (`publish.yml`), repository and
environment. Renaming the file or the environment breaks the publish. The first
successful upload turns the pending publisher into the project's trusted
publisher; later releases need no new setup.

