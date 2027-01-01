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
- `usage.py` — `oh usage`: a window of conversations summed with `oh/usage.py`'s
  arithmetic, one page walk of the records `conv list` already fetches
  (`--include-deleted` walks the organization list instead, the only route that
  still returns a deleted row)
- `budget.py` — `oh budget`: spend against a budget, from the LLM proxy's ledger
  rather than from conversation records (two shapes: an Enterprise cycle cap, a
  hosted credits balance)

Data, in `oh/`:

- `targets.py` — facade; import the target model from here, not the pieces
- `models.py` — pure types: `Conversation`, `Filters`, `event_text`, id helpers
- `usage.py` — tokens, cache, context and (when priced) money, read off a
  record already fetched; no request of its own, nothing written to disk
- `budget.py` — the two budget shapes and their arithmetic: a cycle cap
  (`spent`/`limit`/`left`, plus `available` when both caps are known) and a
  hosted credits balance whose spend figures are `--json` only, plus the
  per-member rows; pure data, no requests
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

The README image, `docs/conv-list-tree.svg`, is generated from the real
`conv list --tree` rendering code with fabricated data: regenerate it with
`uv run python docs/conv-list-screenshot.py`, never by hand.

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

**The editor URL's `tkn` is the editor's own token.** `conv open --vscode` prints
the public URL the platform publishes (`exposed_urls["VSCODE"]`) with its `tkn`
replaced by the one the agent server reports on `/api/vscode/url`, which is the
token the editor process was started with (`VSCodeService.connection_token`,
random per process since the switch to code-server). The `tkn` the app server
puts in the exposed URL is the sandbox's *session API key* — valid while the
editor was OpenVSCode, seeded from `config.session_api_keys` — and the editor's
proxy answers 401 to it, so printing the exposed URL unchanged hands out a dead
link. Keep the public host and `folder` and swap only the token, the way the web
UI's `withEditorToken` does; never drop `tkn`, since a request with neither
token nor cookie is a 401 too.

**A local editor URL is the host origin plus the path the server served.** Local
has no exposed URL: `/api/vscode/url` answers
`http://localhost:<vscode_port>/<vscode_base_path>/?tkn=…` built from the
configured port, and a container does not publish that port — agent-canvas routes
`<origin>/vscode` to it instead. So `oh` takes scheme, host and port from the
host it was pointed at (the REST call has just succeeded against it, and a
browser reaches the same one) and keeps the path, `tkn` and `folder` exactly as
the server answered: one request, no `base_url`, no prefix invented or doubled —
the rewrite the UI makes with `base_url=window.location.origin`. The folder is
the conversation's own `working_dir`, as the UI resolves it. **The gate is the
prefix the server advertises:** an answer with one (`<port>/vscode/?tkn=…`, what
a container serves) is assumed to be fronted by that origin; an answer without
one (`<port>/?tkn=…`, a bare agent server with no `vscode_base_path`) keeps its
own URL — that port is reachable where `oh` runs and there is no editor path at
the origin to point at, so rewriting it would 404. `--raw` prints the server's
answer verbatim instead — the escape for someone running their own agent server
who publishes the editor's port — and is a usage error both on cloud, where the
editor is reachable only through the exposed URL and the answer is an internal
`localhost:<port>` address, and without `--vscode`. For the same reason
`auth login` without `--host` offers only the ingress
(`config.LOCAL_CANDIDATES`): suggesting the bare agent server's port would walk a
user into the one URL the gate leaves unrewritten. An explicit
`--host http://localhost:18000` still works.

**Global flags.** `--json`, `--debug`, `--host` and `-T`/`--tty` work
before the group, on the group, or on the command (`add_global_flags`). A
command's own `--host` wins over the global one, then `OH_HOST`, then the
configured current host. `-T` (`--tty`) rebuilds `ui.console` and
`ui.err_console` for a terminal while stdout stays a pipe: colour, the width of
the terminal `stderr` is attached to (not the 200-column pipe default), and
therefore the usage footer. That is what `oh conv logs … | less -R` needs — rich
alone cannot see the terminal the pager draws on — and it makes `guard_secret`
refuse, since a pager shows the secret on the same screen a terminal would.
`-T` is the only free capital left (`-t`, `-f`, `-x`, `-o`, `-d`, `-X` and `-h`
are taken), and it follows `docker run -t`/`kubectl exec -t`'s meaning: pretend
there is a terminal. Do not reuse the word for `conv exec`, where a real pty
for the remote command is a different thing.

**Errors.** Every command is wrapped in `@handles_errors`; map exception types
there, never with a per-command `try`/`except`. A failing command still prints
its `--json` payload before the error line, so scripts get structure either way.

**Bulk tag edits.** `conv tags` takes several ids and applies one
`--set`/`--unset` patch to each: every id is resolved before any change
(`_unique_by_id`, as `conv delete` does), a per-id failure is reported with its
id and the rest still apply, and the run exits `1` if anything failed. One id
keeps the old shape — the resulting tags, `--json`, and the error surfacing —
and a repeated id is applied once, which is why `aa aa` reads as a single id.
Reading several ids is a usage error, and so is `--json` with several: neither
has a shape worth inventing, so that is one call per id. There is no
confirmation prompt, because a tag is reversible where a delete is not; a batch
echoes each id it changed and ends with a count, so a bulk edit is visible.
A key the server will not take is that server's own error, not something to
reconcile: cloud answers 422 and `errors.error_detail` flattens FastAPI's
`detail[].msg` into one readable line, so `oh` prints the server's reason
("Tag key 'acpserver' is managed by the server and cannot be changed"). Do not
add a read-back comparison for keys that "did not stick": live cloud refuses
them instead of keeping its own value, and the local plane never refuses one.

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

**Usage on the conversation record.** `oh/usage.py` is the only reader. Both
planes put usage on the record `conv list` and `conv show` already fetch, so
surfaces read it and **never ask for it**: cloud sends one `MetricsSnapshot`
under `metrics`, the agent server sends a snapshot per LLM bucket under
`stats.usage_to_metrics`. `Conversation.usage` parses `raw` and returns None when
the record carries none (an older conversation, a cloud row the webhook has not
synced), which is why every surface guards on truthiness — a row of dashes would
claim the conversation spent nothing. Prefer `stats` when both are present: it is
the only form that carries the per-bucket split, and summing it is the only way
to see where the tokens went. A record whose metric fields are all null is None
too, never a zeroed object a surface would print as `0 tok`.

**What a token total counts.** `Tokens.input_tokens` is the single place that
decides, and `total`, `cache_hit_rate` and every text figure derive from it, so
they cannot disagree: `total == input_tokens + completion`, and the underlying
`in / out` figures add up to the underlying total (the *printed* ones are
abbreviated independently, so `994K` + `60K` can sit beside `1.05M`). The planes
differ on where a cached token lives: LiteLLM counts a cached read *inside*
`prompt_tokens` and reports no write bucket outside it, so `prompt` is already the
whole input, while an ACP agent books `input_tokens`, `cached_read_tokens` and
`cached_write_tokens` as three buckets and prices a write as input — so both
cached buckets are added, or a cache-only turn reports having consumed nothing and
a priming turn (200 fresh + an 8k written prefix + 100 out) reports 300 instead of
8,300. The discriminator is `cache_read > prompt or cache_write > prompt`, a
heuristic on a record that carries no agent kind: an ACP turn whose cached buckets
are both smaller than its fresh input reads as LiteLLM-shaped and is
under-reported. `cache_hit_rate` is `cache_read / input_tokens`: a hit is a read,
so a cache *write* is in the denominator without being a hit and lowers the rate.
This mirrors `MetricsSnapshot.cache_hit_rate` where the SDK has an opinion; do not
change one side alone.

**Money is shown only when it is a fact.** A free model and an unpublished price
are indistinguishable on the record (cost 0 with tokens spent), so `cost` stays
`None` and text surfaces print nothing rather than `$0.00`; `--json` carries
`usage.cost: null`. Never print a currency symbol for an unpriced record, and
never sum across currencies — with more than one entry `accumulated_cost` has no
unit at all, so the per-currency map is the only readable form. Older records
written before that map existed read as USD (`MetricsSnapshot` does the same). A
price too small to render at four decimals prints as a bound (`<$0.0001`) instead
of rounding to the zero this whole rule exists to avoid, and a record that mixes
currencies lists each amount (`USD 1.0000 + EUR 2.0000`) rather than showing no
money at all.

**Delegated usage, and which instant each figure is.** A `task` sub-agent's usage
lands in the parent's own stats under `task:<Task.id>` — the prefix
(`usage.SUBAGENT_PREFIX`) is what separates it from the agent's own, the
condenser's and title generation — and the SDK writes that bucket when the task
*ends* (`task/manager.py`, the `finally`). `conv subagents` instead reads each
sub-agent's own `base_state.json` out of the archive it already downloads, which
is what lets a row carry a number at all. The two are different snapshots, so the
rule between them is: **`conv show`'s `sub-agents:` line counts settled
delegations. On a settled conversation it equals the per-row sum; while a
delegation is running it is a floor, and when it has a figure to show `conv show`
marks it** (`UNSETTLED_STATUSES`). With nothing settled there is **no row at all,
by design**: "a delegation is running" is not on the record — a `task` sub-agent
is not a catalog child, so `sub_conversation_ids` cannot see it, and its bucket
appears only when the task ends — so the alternative would be telling a running
conversation that never delegated apart from one mid-delegation, which needs an
events read the zero-request rule forbids. `conv subagents` reads the archive and
does list a live delegation, so that is where to look while the first task runs.
Do not reconcile the two numbers by nudging either: bucket → row mapping needs the
`task` ObservationEvent's `task_id`, which neither command fetches, and
ordering-based inference misattributes the moment one task is still running. A
sub-agent with no readable state shows `-` and the hint says how many had no
recorded usage, rather than 0; `--json` carries the same per-row number as
`tokens`, `null` for that case.

**Two token gaps to keep honest.** `reasoning_tokens` is stored by the cloud app
server but dropped when it rebuilds the snapshot, so it always reads 0 there;
`oh/usage.py` keeps it out of the *text* surfaces for that reason (a printed
`reasoning 0` would look measured) and leaves it in `--json`. And there is no
call count or latency on the wire at all — `Metrics.token_usages` and
`response_latencies` are dropped by `use_snapshot` — so do not add a CALLS or
LATENCY column without a server change first.

**Width.** The `conv subagents` row puts tokens before the clock range and drops
the range below 92 columns (`ui.Col` gating in `conv list` is the same rule). Two
fields give way, in this order: the time range (below 92) and then the agent name,
truncated to the remaining budget — rich wraps a `Text`, it never cuts one, so an
untruncated label would push the row past the edge. The fixed fields alone exceed
a very narrow terminal; that was true before the column existed.

**Where usage shows up, and what each surface costs.** `conv show` and
`conv list --json` read the record they already fetch — nothing. `conv list`'s
TOKENS column is gated at 100 columns (appended after the project column, so it
never reorders the others) and also rides the row it prints: still nothing. That
column is not free in *width*, though: below 100 columns the table is
byte-identical to before it existed, but at 100 and above its 8 columns plus
padding come out of the flexible TITLE, which truncates ~10 characters earlier
than it used to. The `conv logs` footer is the one that can cost a request:
`conv logs` never read the record, so it resolves through
`Target.resolve_conversation`, which returns the row the prefix scan already
produced (free for a short id) and falls back to one `get` for an id given in
full. It also only runs when a human will see it — `_wants_footer` requires a
terminal, no `--json` and no `-f` — so a redirected run is byte-identical and
pays nothing. Under `-f` there is deliberately no footer: the numbers are partial
while the stream runs and it only ends on a signal, so a total there would be a
lie or a nuisance. A record read that fails (403, 404, 429, 5xx) drops the footer
with one line on stderr and still prints the log: the view must never be lost to
a summary line added for it. In the sub-agent view
(`conv logs <conv>/<sel>`) the footer is **that sub-agent's own** usage, taken
from the state already in the archive it read — the one place the footer's number
is not the parent conversation's.

**`conv usage`: the one surface that shows the split.** Bucket keys are the SDK's
LLM-registry ids, so read them literally: `agent` is the agent's own LLM,
`task:<id>` a delegated sub-agent (its usage lands here only once the task ends),
`condenser` the condenser's own spend, `title` title generation,
`profile:<name>` a switched-in LLM profile, `acp-managed` an ACP agent. Anything
else is shown verbatim rather than guessed at — a live record already carried a
`resolution_judge` bucket nobody had documented. A parenthetical is added only
where it says something the key does not, and truncation shortens the *key* so
the parenthetical survives: `profile:<very long> (switched-in profile)` keeps its
hint. Buckets are tier 2, so a cloud record never has them: say `by <cut>
unavailable (this plane reports one total, not a breakdown)` instead of printing
an empty table, and keep that distinct from a local record whose buckets are
missing. Rows default to biggest first because tokens are the measure every model
has and money is not; `--sort cost` is refused when the conversation is unpriced
rather than silently ordering by zero. There is no `--since/--until` and no
per-bucket event count: both would need data the tiers do not carry, so the flags
are absent rather than approximate.

**The day series differences cumulative snapshots, and the walk must ask for them
newest first.** `oh/days.py` differences consecutive `stats` snapshots and files each
delta on the later one's local day; the first retained snapshot is a baseline row, never
a day. Both planes' event search defaults to `sort_order=TIMESTAMP` (ascending), so
`Target.stats_events` names `TIMESTAMP_DESC` explicitly: asked plainly, a spent
`--scan-events` budget keeps the *start* of the conversation and the newest days vanish
— the reverse of what the truncation note promises, and invisible because the remaining
answer still looks plausible. Page cursors are order-agnostic and `day_series` sorts, so
the order only decides *which* events a cut keeps. A day row carries its raw counters
(`Day.tokens`, so `cache_read`/`cache_write` and the hit rate are measured) plus a
`resolved_input` (`Day.ledger`), because `Tokens.input_tokens`'s shape heuristic is
defined on one ledger and misreads a single cached day; `Total.record` resolves each
conversation before summing for the same reason, or a window mixing an ACP-shaped
record with a LiteLLM-shaped one drops the ACP cache. `--by day` is the one view where
the window is a *date* filter, so it prints the scope line the ungrouped view prints and
clips day rows to `--since`/`--until`, saying what it hid in a note and in `--json`'s
`outside_window`; `_day_notes`' coverage sentence counts only the rows and the baseline,
so a conversation the budget never read is not claimed as covered.

**`default` means two different things, and the verb keeps them apart.** A
*bucket* named `default` is the LLM's own default usage id — the agent itself —
so it prints as `default (agent)`. A *`model_name`* of `default` is the SDK's
sentinel for a rollup that mixes models; it is not a model, prints as
`unattributed`, and is the `models` key in `--json`. Never let the bare word
stand for both in one table.

**`context` is a window, not a peak.** `context_window` on the wire is
`effective_max_input_tokens` (`llm.py`), the model's capacity — the same number
for every conversation on that model. The verb prints the run's last turn beside
it (`26.31K last turn, 3% of a 1.05M window`), because calling the window a peak
printed a 1.05M "peak" for a run that spent 26K. The window takes the `max()`
across buckets (a capacity); the turn does not (an event). Which bucket the turn
comes from, in the order a reader would ask:

1. the first agent bucket (`AGENT_BUCKETS`) that **actually records a turn** —
   `per_turn_token` non-zero — with `default` before `agent`. Both ids name the
   conversation's own LLM (the SDK's `usage_id` and the agent server's label), so
   when both carry a turn either is right and the fixed order makes the pick
   stable rather than dict-ordered;
2. failing that, the first agent bucket present — so a record with no turn drops
   the clause instead of borrowing one;
3. failing that, the largest bucket, which only happens when the record has no
   agent bucket at all.

So a turn-less `default` never shadows an `agent` that has one, and a sub-agent's
turn is never reported as the conversation's.

**A budget never invents a fraction, and never misstates one.** `Usage.cost` is
None for an unpriced run and for one that mixes currencies, so a percentage there
would be a fabricated `0%`. The cap is shown and the spend reported unknown, and
the meter prints no bar at all rather than an empty one. One calculation feeds
both the cost line and the meter, so they always carry the *same phrase*. That
phrase says **`of budget`**, never `over budget` — `150% over budget` reads as
2.5x the cap when the spend is 1.5x of it — and going over is *stated* rather than
left to the rounding: 5.02 against 5.00 is 100.4%, which would print a bare
`100%`, so the boundary keeps a decimal and gains `, over cap`
(`100.4% of budget, over cap`). Two figures disagreeing on adjacent lines, or one
figure claiming more than it measured, is worse than one honest line.

**Sub-conversations in a search.** The cloud app server excludes them unless the
request passes `include_sub_conversations=true` (`Filters.with_children` does
that), and its `/count` endpoint has no such parameter, so a count is honest only
where `Target.COUNTS_SUB_CONVERSATIONS` is true (`conv list` and `conv find` drop
the total otherwise). Two related traps: a cloud *search* row always carries an
empty `sub_conversation_ids` (only `get`/`batch_get` fill it), so nesting must
work from `parent_conversation_id` alone — which is why `--tree` counts the
children it actually rendered, like the UI does. That count is window-scoped, so
`conv list` also says how many of a parent's children are not in the result. It
counts from the ids the result holds, not from what nesting rendered, so flat
mode and `--tree` always agree (a listed child that cannot be nested still
counts as present), and it stays silent under `--roots`/`--parent`, which leave
children out on purpose. Say "not in this result", never "outside the window": a
filter or a stale child id keeps a child out just as a page edge does. It can
only do that where the plane reports child ids on the row (the agent server
does, a cloud search row does not), and stays quiet rather than guessing.
Id resolution passes `with_children=True` on purpose, so a child's short id
resolves on a plane that hides children from a plain search.

**A deleted conversation keeps its row, and one route still lists it.** Cloud
delete is a soft delete: the row keeps `deleted_at`, its totals and its events,
and only the read paths filter it out — `/api/v1/app-conversations/search`,
`?ids=` and `/count` all drop it, so `conv list`, `conv find` and `conv usage`
cannot see one, and their totals understate what was spent (measured on a host
with six deletions: 8 rows listed, 14 in the organization list). `GET
/api/organizations/{org_id}/conversations?page=&per_page=&include_sub_conversations=true`
returns them, and is the one cloud route that does; it needs the
`view_org_conversations` permission (org admin or owner, and `/users/me` reports
it, so refuse before asking), pages with `page`/`per_page` plus `total_items`
and `total_pages`, and takes `search` (title) but **no date filter**, so a window
runs client-side. Its rows carry the same `accumulated_cost`/`prompt_tokens`/
`completion_tokens`/`cache_read_tokens` totals the app server's `metrics`
snapshot does — verified equal on the same conversation — so `CloudTarget._org_map`
re-shapes them into `metrics` and `usage_of` reads them unchanged. Three
differences: ids arrive **dashed** (normalise, or `--by conversation` disagrees
with `conv list`), there is no `parent_conversation_id` (so `children`/`parent_id`
are dropped from the filter rather than emptied by it, and the tree is asked for
with `include_sub_conversations=true`), and there are no per-bucket stats, so a
`--by kind` row is one bucket. `Target.HAS_DELETED` gates the flag, `oh usage
--include-deleted` is the only user of it, and its `deleted_source` guard
compares the route's `total_items` with a **whole-host** `/count` — no window, no
archived partition, sub-conversations included — because the organization list
reports the whole list and takes no date filter, so a windowed count is a
different population and would either miss a short list or invent one. Fewer rows
there than the host counts means the route is not the superset this assumes, so
say so rather than quietly reporting a total. The same list has no archived
partition and reports no sandbox state for a deleted row, so `--archived` /
`--active` with `--include-deleted` is a usage error rather than a silent no-op
(`--active` would keep every deleted row while reading as a filter).

**`oh budget` reads the proxy's ledger, not conversation rows.** That is what
makes it survive the deletion that costs `oh usage --include-deleted` its rows —
and what makes it impossible to window: the routes are cycle-to-date or lifetime,
never per-day or per-conversation. Two shapes, chosen by `budgets/me`'s `enabled`
rather than by host:

- Enterprise: `GET /api/organizations/{org_id}/budgets/me` gives the caller's own
  block plus the org's two totals. `GET .../budgets` adds the policy (`reset_day`,
  `unmapped_spend`, `reconciliation_state`, `budget_policy_matches`) and a member
  page, and needs `edit_org_settings`, so a plain member gets the first route
  only: the org line then comes from `budgets/me`'s `org_monthly_limit` /
  `org_current_spend`, and the notes say what could not be read. `current_spend`
  is already re-baselined at rollover, so `left` is `monthly_limit -
  current_spend` computed in `oh/budget.py`, never a server field.
- Hosted: `GET .../members/financial` for the caller's row (`lifetime_spend`,
  `current_budget`) plus `GET /api/billing/credits` for the balance, which
  arrives as a *string* (`"8.74"`) and is clamped at zero. The member list is
  walked page by page even without `--users`, because `team_lifetime_spend` is
  its sum: the route pages by `next_page_id` and carries no total, so a partial
  read is reported as unreadable rather than summed as if it were the team.
  `spend_status` travels per page and is `live` unless the read was stale, and the
  page carries **no observation time** (unlike the Enterprise budget routes), so
  the credits block reports the status itself and has no `spend_observed_at` to
  fill. `limit` is capped at 100 there (`Query(gt=0, le=100)`), so a larger
  `--limit` is read as 100 and said, never sent as a page the server refuses.
  Every route here has its own gate: a **403** is that gate and becomes a note,
  while a **401** is the credential and propagates (exit 4) — a dead key must not
  render as a table of dashes.

**Two display-honesty rules, both forced by what the API sends.**

1. No *allocation* on the hosted plane. `max_budget` there is `lifetime_spend +
   current_budget` (19.9929 = 11.2565 + 8.7364), so a third figure only restates
   the two and reads as a cap the spend is eating into. The block is `credits`
   alone, and `lifetime spend` / `team_lifetime_spend` are `--json` only — the
   user's call: the console does not tell every member what they have spent in
   total, still less what the team has, and JSON is where the API already
   exposes both. Do not "fix" this by putting either back in the table. The same
   rule governs `--users` on that plane: a hosted member row is `USER` plus
   `BALANCE` alone, never their lifetime spend, and
   `test_budget_cloud_user_rows_never_print_a_lifetime_spend` fails if one comes
   back. Enterprise rows keep `SPENT`/`LIMIT`/`LEFT`/`NOTE`, because those cycle
   figures are what its own console shows.
2. No *gateway* budget on the Enterprise plane. `team_max_budget` /
   `applied_team_max_budget` are `cycle_start_spend + monthly_limit`
   (`enterprise/server/services/org_budget_service.py:342`) — a lifetime cap that
   climbs by one allowance every cycle, so a 200/month plan reads 200, then 300,
   then 400. `Budget` does not keep those fields at all; only
   `budget_policy_matches` survives, as a boolean note, because the disagreement
   is worth knowing and the figures are not. A member row's `max_budget` is the
   same number, so per-user rows print `monthly_limit` /
   `effective_monthly_limit` and `current_spend` only.

**The `available` line is the tighter of the two caps.** `min(me.left, org.left)`,
the same figure the console's Your Budget page shows
(`enterprise/frontend/.../your-budget.tsx:158-166`), with an over-cap side floored
at zero so an overspent cap reads `$0.00` rather than a negative: the proxy
enforces both caps, so when the organization's is the smaller one the spend stops
before the caller's own limit does. It is printed only when **both** sides are
known: the console falls back to the one it has (`remaining ?? orgRemaining`), but
the smaller of one figure is not a `min`, so an exempt member or an uncapped
organization prints no line rather than a number that reads as a comparison.
Enterprise-only — a hosted workspace has one balance, not two caps — and it
travels in `--json` as `available`, `null` when either side is unknown. The two
blocks are separate reads of the proxy, so when their `spend_status` disagree the
notes say so instead of printing two contradicting freshness notes.

`Target.HAS_BUDGETS` gates the command — the agent server has no budget route, so
a local host is a usage error — and only `--users` needs a role above member.
There is deliberately no conversation list here: the console's "recent" usage is
the last six conversations by `updated_at` with record-cost figures and no
`deleted_at` filter, which `oh usage --by conversation --since mtd
--include-deleted` answers better.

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
way to clean those up. An expiry is fixed at creation: `POST /api/keys` is the
only writer (`expires_at` is optional, and omitting it stores none) and there is
no `PATCH`, so a different lifetime means creating another key
(`oh key create NAME --expire 1y`). Never present the requested expiry as fact:
print `expires_at` from the response, which is the row that was persisted, and
warn when it is not the one the command asked for. `--expire` units are
`h`/`d`/`w`/`m`/`y`, where `m` is **calendar** months and `y` is 12 of them
(clamped: Jan 31 + 1m is Feb 28): a lifetime is never expressed in minutes here,
and saying `m` means months is the whole point of the flag.

**Key access levels.** `POST /api/keys` takes `token_role`, one of
`read_only`, `agent_runner`, `automation_builder`, `org_auditor`, `org_admin`,
`provisioner`, `full_access` (omitted, the server's `full_access` default
stands). `oh` enforces exactly **one** level locally — `org_admin`, via
`API_KEY_LEVEL_ORG_ROLE_GATES` and `models.api_key_levels_available` — because
`edit_org_settings` is in no super role, so the org-role answer from `/users/me`
is the whole truth. Everything else is sent through on purpose:

- `provisioner` needs `create_organization`, granted only in
  `SUPER_ROLE_PERMISSIONS` (`server/auth/authorization.py:323`).
- `org_auditor` needs `view_org_conversations`, which a superadmin also gets from
  `SUPER_ADMIN_DASHBOARD_PERMISSIONS` while `ENABLE_SUPER_ADMIN` is on.

`/users/me` reports org-role permissions only (`SaasUserAuth.get_org_info`), so
gating either level refused it for the super-admins who hold it. The console can
show both because it reads the org-scoped `/organizations/{id}/me`, whose
permissions union the super role (`server/routes/org_models.py:715-722`); `oh`
lets the server answer instead. Unreadable org-role permissions also pass
through. Only `org_admin` costs the `/users/me` request.

A refused level is a **403** — `Your role cannot create a key with access level
'X'` — which `raise_for_error` maps to `AuthRejected`, so it exits 4 with a
`credential rejected:` prefix; a 422 there means a malformed body, not a role
refusal. Never test a role refusal with a fabricated 422.

**Key orgs.** A key is bound to one organization, or to none ("all orgs", which
follows the account's `current_org_id` and therefore the browser — never a good
default). `key list` shows the binding: LEVEL and ORG take the two slots
CREATED/LAST USED held, so they appear from 110 columns (NAME borrows the last
few characters to fit six columns) and the timestamps return at 150; `--wide`
forces all eight at any width, and `ui.table(width=…)` with `natural_width` is
what makes that work below those widths. An unbound key must never render
blank: it is `all orgs` in `ATTENTION_STYLE`, and when the ORG column is hidden
the hint below the table names it. Org names come from one best-effort
`GET /api/organizations`, asked for only when some key is bound **and** the
output shows them (`--ids` never does), falling back to the id; `--json` gains
`org_name` without touching `org_id`.

`oh auth refresh --api-key` (or `--api-key-stdin`) installs a key created by
hand in the cloud UI instead of running the device flow: an Enterprise device
key expires within a week, while a manual key can be long-lived, so this is both
how a host switches to one and how that key is renewed later. The key is
verified with `authlib.verify` before anything is written, `key_id` is learned
from the host as usual, and a rejected key leaves the config untouched. A
supplied key is a credential: never print it, log it, or put it in a `--json`
payload — identify it by `key_id`, and use `ui.masked` if text must show
something of it. `--api-key` lands in shell history and the process list, so its
help text points at `--api-key-stdin`, which reads exactly one line and strips
it — a second non-empty line is refused, because a pipe carrying more than one
key must not have one of them guessed as the credential.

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
`conv_read.py`. `conv logs --limit` also takes `all` (no cap: the whole stream,
spelled like `--since all`), and `--scan` is never smaller than `--limit`: an
explicit smaller value is raised to it, because a budget below the limit could
only return fewer events than were asked for. `all` with an explicit `--scan`
is a usage error — a cap cannot promise a whole stream — and a walk with no cap
ends only at the end of the stream, so it is never reported as truncated.
`conv list`, `conv find` and `usage` keep their numeric `--limit`: there it is
a host-wide scan, and their hints already name the total to raise it to.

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

**Every event kind shows something, or is plumbing on purpose.** `NOISE` is the
list of kinds this view hides *by decision* (state pushes, streaming fragments,
condensations) — anything else gets a line, even a kind nothing here has a
treatment for, because an event that renders as nothing is indistinguishable
from an event that never arrived. That is not hypothetical: `render.py` matched
`"ErrorEvent"` for the project's whole life, no OpenHands server has ever sent
that kind, and every errored conversation therefore read as an empty view. The
error kinds are `ConversationErrorEvent` (the run loop could not continue),
`AgentErrorEvent` (a tool failure the run continues past) and the agent server's
`ServerErrorEvent`; all three print `✗ <what failed> · <classification>` and then
the message, and none of them may ever be added to `NOISE` (a test enforces it).
`oh/models.py` holds the inventory (`KNOWN_EVENT_KINDS`, transcribed from the
SDK's `get_known_concrete_subclasses(Event)` plus `ServerErrorEvent` because this
CLI speaks REST and cannot import them) and `error_parts`, the single place that
decides an error's text — so `--raw`'s one-line form and the chat view's two-line
form cannot drift. `tests/test_error_events.py` requires a sample event for every
kind in the inventory, renders each through both renderers, and refuses a `NOISE`
entry the inventory does not carry — so a kind *added to the inventory* fails the
suite until it has a sample and renders, or is declared plumbing. A kind the
inventory has never heard of is not caught: nothing here can see a server start
sending one, and the comparison against the SDK's own event classes runs only
where `openhands.sdk` is importable, which CI is not. Fixtures must come from
a real payload: a hand-written `{"kind": "..."}` that no server sends is how the
bug above stayed green.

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

**Numbers in tables.** A column of numbers is `ui.Col(..., justify="right")`, so
its last digits line up under a header that follows it; text, ids and timestamps
stay left. Alignment is the whole of the rule: values keep the formatting their
own command gives them (`-` for an unpriced row, `<$0.0001` for a fraction of a
cent, the `K`/`M` suffixes), because padding to a common precision would invent
digits, and because right-alignment lines up decimals in any locale.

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

