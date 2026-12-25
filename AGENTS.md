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

## Before you push

Run what CI runs:

```bash
uv run ruff check . && uv run ruff format --check . && uv run pytest -q
HOME=/tmp/emptyhome uv run pytest -q    # the CI condition
```

The second line is not optional. `tests/conftest.py` points `HOME` at
`tmp_path`, but the empty-`HOME` run is what proves nothing reads the
developer's real config — a test that passed locally and failed on CI has
happened here.

Add to that when the change reaches beyond the Python code:

- **`pyproject.toml` or `uv.lock` changed** → `uv lock --check`. CI runs
  `uv sync --locked`, which fails on a stale lock. A version bump always needs
  `uv lock` (see Releasing).
- **`README.md`, metadata or build config changed** → `uv build && uvx twine
  check --strict dist/*`. The publish workflow runs this before uploading, so
  catching it here beats discovering it on a tag that cannot be re-uploaded.
- **Anything a user installs changed** (entry points, `py.typed`, LICENSE) →
  CI's `build` job lists the wheel and runs `oh --version` from a clean venv;
  `uv build` and installing `dist/*.whl` into a throwaway venv reproduces it.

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
- `subagents.py` — a `task` sub-agent's own timeline, read from the conversation's
  `subagents/` archive (the events API has no route for it); display-only, never
  written to disk, and `--json` carries raw tool output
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

**Parent/child conversations.** A conversation launched by another one names
it in `parent_conversation_id`, and both planes report it on every row, so
`oh` carries it as `Conversation.parent_id` and `--json` prints it as
`parent_conversation_id`/`sub_conversation_ids`. `conv list --tree` nests with
`models.nest_conversations`, which mirrors `nestSubConversations` in the UI:
sort the flat list first, *then* nest, so a parent keeps the position its own
`updated_at` earned (a busy child does not pull it up) and siblings stay in the
same order. Do not "promote" a parent to its subtree's newest activity — the UI
does not, and a row that moves for reasons the user cannot see is worse than one
that stays put. A conversation whose parent is not in the result set stays at
the top level rather than disappearing; the UI does the same when a parent falls
outside the loaded page. `--roots` is a different question: it filters on the
field (`parent_id` is empty), so it stays stable under pagination and does *not*
include those orphans.

**Sub-conversations in a search.** The cloud app server excludes them unless the
request passes `include_sub_conversations=true` (`Filters.with_children` does
that), and its `/count` endpoint has no such parameter, so a count is honest only
where `Target.COUNTS_SUB_CONVERSATIONS` is true (`conv list` and `conv find` drop
the total otherwise). Two related traps: a cloud *search* row always carries an
empty `sub_conversation_ids` (only `get`/`batch_get` fill it), so nesting must
work from `parent_conversation_id` alone — which is why `--tree` counts the
children it actually rendered, like the UI does. That count is window-scoped, so
`conv list` also says how many of a parent's children fell outside the window;
it can only do that where the plane reports child ids on the row (the agent
server does, a cloud search row does not), and stays quiet rather than guessing.
Id resolution passes `with_children=True` on purpose, so a child's short id
resolves on a plane that hides children from a plain search.

**A cloud child link is only as good as its creator.** Cloud has two stores: the
app server's SQL row (what `conv list`, the UI and `oh` read) and the agent
server's catalog inside the sandbox. `POST
/api/v1/webhooks/conversations/{id}/children` (sandbox session key) writes both:
it starts an app conversation with `parent_conversation_id` and inherits the
parent's `sandbox_id`. The SDK tool's *default* launcher is `POST
{agent-server}/api/conversations/{id}/children` inside the sandbox, which writes
only the sandbox-local catalog, so that child is a root everywhere else forever.
Never "fix" a missing link by reaching into a sandbox: that needs a running
sandbox per conversation. `ChildConversationLauncher` takes a `launch_url` for
exactly this ("a hosting backend can point it at its own launcher"), and the SDK
now reads `OH_CHILD_CONVERSATION_LAUNCH_URL` (a `{conversation_id}` template) in
`default_launch_url`, so the repair is one deployment env var.

Verified against the live cloud host: a child created through the webhooks route
nests under its parent in `conv list --tree`, appears in `conv show` and
`--parent`, and is reachable by `conv find`; one created through the sandbox
route is a root in all four. Do not probe a route with an unauthenticated
request: `/api/v1/conversations/{id}/children` answers `401` from a broader
mount but `405` with a valid key, which is how that wrong path was mistaken for
the real one.

**Destructive commands.** `conv delete`, `sandbox delete`, `secret unset` and
`key delete` take `--yes`, confirm on a tty, and raise `UsageError` (exit 2)
*before* any request when stdin is not a tty. New destructive commands follow
that shape. A command that takes several ids resolves every one before deleting
any (`key delete`, `conv delete`): a typo must not leave the batch half-applied.

**API keys.** The cloud reports `expires_at`/`not_before` and no status, so
`models.api_key_status` derives `active`/`pending`/`expired` exactly as the cloud
UI does (expiry wins over not-yet-valid). Never filter or colour keys from
anything else, or the CLI and the UI will disagree about what is expired.
`oh auth refresh` records the new key's id on the host entry (`key_id`) because
an expired token can no longer answer `/api/keys/current` — that id is how a
later refresh identifies the dead key it replaced. It deletes that key only
once it has actually expired: a still-valid key may be in use on another machine
or in CI, so it is reported and left alone. Keys created outside `oh` have no
host entry pointing at them, so `oh key list --status expired --ids` remains the
way to clean those up.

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
release does not free the name. `0.1.0` is published, so history is append-only
from here — ordinary commits, never an amend, and never a force-push, which
would orphan the commit the tag names.

1. Bump `version` in `pyproject.toml`, then run `uv lock`, and commit both.
   `uv.lock` records the project's own version and CI runs `uv sync --locked`,
   so a bump without a re-lock fails the build with "the lockfile needs to be
   updated". This is the only version number written by hand: `oh --version`
   reads installed metadata.
2. Rehearse on TestPyPI — optional. Actions → Publish → Run workflow
   (`index: testpypi`, from `main`). Worth it when packaging changed
   (dependencies, entry points, README/metadata, build config); a code-only
   patch is already covered by CI and the workflow's own `twine check`. It
   burns that version on TestPyPI only — PyPI's name for it stays free.
3. `git tag -a v0.1.1 -m "0.1.1" && git push origin v0.1.1`. A plain `git push`
   does not push tags. The workflow refuses a tag that disagrees with
   `pyproject.toml`, builds, runs the tests and `twine check`, then publishes.

**Never move a tag that has published**, and never re-upload a version with
different content. A mistake after publishing is a new patch version, not an
edited tag. `uv publish --check-url` is in the workflow so a retry after a
half-finished upload (wheel landed, sdist failed) finishes the job instead of
stranding the version; that is its only purpose.

**Release notes.** One release per published version, created from the existing
tag: the tag is the artifact, the release is what a human reads. Do *not* use
`--generate-notes` here — GitHub builds those from merged pull requests, and
commits pushed straight to `main` produce nothing but the compare link (the two
commits after `0.1.0` generated zero bullets). Take the subjects instead:
`gh release create v0.1.1 --notes "$(git log --pretty='- %s' v0.1.0..v0.1.1)"`.

Auth is Trusted Publishing (OIDC), so there is no token in the repo: the jobs
declare `environment: pypi` / `environment: testpypi`, and the pending publisher
on each index must name the same workflow file (`publish.yml`), repository and
environment. Renaming the file or the environment breaks the publish. The first
successful upload turns the pending publisher into the project's trusted
publisher; later releases need no new setup.

## Dependencies

`uv.lock` is generated; never edit it by hand. Three commands, and knowing
which one you want is the whole trick:

- `uv lock -U` — newest release of everything the constraints allow and that
  has cleared the cooldown below. This is the routine upgrade. The bounds here
  are open (`click>=8.1`, `rich>=13`), so it can also cross a major — rich
  already sits on 15 — and that is a diff to read, not skim.
- `uv lock -P click` — the same for one package. Use it to bisect a bad
  upgrade, or to move a package whose changelog you want to read alone.
- Edit `dependencies` in `pyproject.toml`, then `uv lock` — only to add a
  package or raise a floor (a floor, or an `!=`, is how a known-bad version is
  kept out). That is a decision, not a refresh, and it deserves its own commit.

**Seven-day cooldown.** `[tool.uv] exclude-newer = "7 days"` in
`pyproject.toml` refuses any artifact uploaded in the last week, so a
compromised release is a week old before it can reach the lock. It applies to
every resolution — `uv lock`, `uv lock -U`, `uv add`, CI — and the window rolls
forward, so a lock that was valid yesterday is still valid today. `uv.lock`
records the span (`exclude-newer-span = "P7D"`), not a timestamp, so a relative
cooldown never makes the lock stale overnight.

The one thing it blocks is a fix you need the day it ships:
`uv lock -U --exclude-newer false` overrides it for that run (a date or a
duration works too). Override deliberately, and say why in the commit message.

Change the cooldown in the setting, never per command, and re-lock in the same
commit: the existing lock is re-resolved against the new window, and that can
move versions *down*. Adding the seven days pulled markdown-it-py, pyyaml and
ruff back one patch.

When: at the start of a release cycle, not in the release commit, so a
regression can be blamed on the upgrade or on the code, but not both. Also
immediately for a security advisory — overriding the cooldown for that run.
Nothing updates on a schedule, so an untouched lock drifts silently; four
direct dependencies make this a five-minute job.

Verify by reading the diff, not the exit code: `git diff uv.lock` names every
package that moved, and a major bump deserves its changelog. Then
`uv sync --locked` and the tests. The lock resolves for every supported Python
(3.10+), so a dependency that dropped 3.10 fails in the resolver rather than at
runtime on a user's machine.

