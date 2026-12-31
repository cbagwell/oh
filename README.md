# `oh` — a gh-style CLI for OpenHands

One command line for **OpenHands Cloud** and **Agent Canvas** (a local agent
server).

Pre-1.0. Conversation, sandbox, resource and LLM-key commands are implemented;
settings/profile editing is deliberately not (that API surface is still moving).

![oh conv list --tree](https://raw.githubusercontent.com/cbagwell/oh/main/docs/conv-list-tree.svg)

## Install

```bash
uv tool install openhands-oh    # from PyPI; also: pipx install openhands-oh
```

The distribution is `openhands-oh` because `oh` is taken on PyPI; the import
package and the command are both `oh`.

From a checkout, for development:

```bash
uv sync                 # create the venv
uv run oh --help
uv tool install .       # optional: put `oh` on PATH
```

## Log in

```bash
oh auth login                          # finds a running agent-canvas and uses its key
oh auth login --host https://app.all-hands.dev   # cloud, via browser device flow
oh auth login --host https://openhands.acme.internal --name acme   # self-hosted Enterprise
# a remote --backend-only agent-canvas or public frontend behind TLS reverse proxy
echo $LOCAL_BACKEND_API_KEY | oh auth login --host http://mylocalhost:8000 --api-key-stdin
# an agent-server you started by hand
echo $OH_SESSION_API_KEYS_0 | oh auth login --host http://localhost:18000 --api-key-stdin
oh auth status                         # every host, checked live
oh auth switch acme                    # move the current host
oh auth refresh                        # renew the current host's token in place
oh auth refresh cloud --api-key-stdin < key.txt   # install a long-lived key from a file
```

Hosts are named entries in `~/.config/oh/config.yml` (`0600`), with a `kind`
inferred by probing, not asked for. Credentials live there too;
`--token-env VAR` stores a reference instead, for CI (the variable must be set
at login, so the credential can be verified). Local keys are read from
`$LOCAL_BACKEND_API_KEY` or `~/.openhands/agent-canvas/api-key.txt` and re-read
on each use, so rotating them needs no re-login.

If both are given, the one closest to the command wins, and `OH_HOST` is the
fallback when neither is.

Anything that prints a credential (`auth token`, `auth export`, `llm key`,
`llm rotate`, `llm export`) refuses when stdout is a terminal unless `--force`
is given, so a credential does not land in scrollback by accident; pipes and
redirects are unaffected.

## Use

```bash
# conversations
oh conv list --status running
oh conv list --title-contains pagination --tag team=platform --since 7d
oh conv list --workspace ~/workspace/project   # local: conversations in that directory
oh conv list --status finished --ids   # ids only, one per line: feed a loop
oh conv list --tree              # nest sub-conversations under the parent that launched them
oh conv list --parent 68c7d7ad   # just the conversations that one launched
oh conv list --roots             # only conversations nobody launched
oh conv list --wide              # every column, token counts included
oh conv find "squash all commits"   # which conversation was that?
oh conv show 68c7d7ad            # short ids expand like git SHAs (and a trailing … is fine)
oh conv show 68c7d7ad --json     # ... including `usage`: tokens, cache, price when priced
oh conv usage 68c7d7ad          # where the tokens went: agent, sub-agents, condenser
oh usage                         # spend and tokens across every conversation on the host
oh usage --by model --since 7d   # where last week's spend went
oh usage --since mtd             # month to date: what this month has cost so far
oh conv logs 68c7d7ad            # ends with what it cost: tokens, cache, price when priced
oh conv logs 68c7d7ad --json     # raw events for scripts (no footer, nothing extra read)
oh conv logs 68c7d7ad --tool terminal -xx   # the shell session, every line of output
oh conv logs 68c7d7ad --kind ActionEvent,ObservationEvent -x   # just the steps, no chatter
oh conv logs 68c7d7ad --source agent --kind MessageEvent -x   # just what the model said and did
oh conv logs 68c7d7ad --kind ConversationErrorEvent   # why it stopped, when it ended in `error`
oh conv logs 68c7d7ad -f         # keep the view, print new steps as they arrive (full output)
oh conv subagents 68c7d7ad       # sub-agents the agent delegated to, with tokens and their ids
oh conv logs 68c7d7ad/3f2a       # one sub-agent's own timeline
oh conv logs 68c7d7ad --sub-agents          # fold each sub-agent into one line at its step
oh conv logs 68c7d7ad --sub-agents -x       # ... and open them in place
oh conv logs 68c7d7ad --sub-agents=merge    # interleave their steps (approximate order)
oh conv new -t "add pagination to /users" --repo acme/api --branch main
oh conv send 68c7d7ad -t "also update the tests"   # starts a stopped sandbox first, like the UI
oh conv pause 68c7d7ad           # after the current step, on either plane (the sandbox keeps running)
oh conv pause 68c7d7ad --interrupt   # cancel the running step now
oh conv resume 68c7d7ad          # continue a paused agent
oh conv stop 68c7d7ad            # cloud: stop the sandbox (the UI's Stop); `oh conv start` brings it back
oh conv delete 68c7d7ad --yes    # one id or several; sandbox ids go to `oh sandbox`
oh conv tags 68c7d7ad --set team=platform
oh conv download 68c7d7ad -o ./trajectories

# inside the sandbox
oh conv exec 68c7d7ad -- git status --short   # runs in the conversation's workspace
oh conv exec 68c7d7ad --start -- git status   # cloud: resume a stopped sandbox first
oh conv exec 68c7d7ad --cwd /tmp -- ls -la    # elsewhere; exit code is the remote one
oh conv file put 68c7d7ad ./local.txt /workspace/project/local.txt
oh conv file get 68c7d7ad /workspace/project/README.md
oh conv open 68c7d7ad --vscode   # public editor URL on cloud

# resources
oh sandbox list                  # cloud sandboxes, with warm/cold
oh sandbox stop <id>             # the same pod pause as `oh conv stop`, addressed by sandbox id
oh secret list | set NAME --value-stdin | unset NAME
oh key list | create NAME | delete ID   # cloud *access* keys, not LLM keys
oh key create laptop --expire 1y        # a calendar year (12 months), from now (UTC)
oh key create deploy --expires-at 2027-01-31T00:00:00Z   # an absolute expiry
oh key create ci --access agent_runner  # what the key may do; default full_access
oh key list --wide                      # ...with LEVEL and ORG (bound org, or all orgs)
oh key list --status expired            # active, pending or expired, as the UI shows it
oh key list --status expired --ids      # one id per line, for a loop
oh key list --status expired --ids | xargs oh key delete --yes   # the cleanup loop
oh llm export                    # `eval "$(oh llm export)"`: LLM_API_KEY + LLM_BASE_URL
oh llm export --shell fish       # posix (default), fish, powershell or cmd
oh api /health                   # escape hatch: any path on the resolved host
oh api /api/conversations/count  # local agent server: paths start with /api
```

## Scripting

`--json` makes every command scriptable. The ids it prints are what the other
commands accept:

```bash
# every conversation that mentions a ticket, as ids
oh conv find "PROJ-1234" --json | jq -r '.matches[].conversation.id'

# one row per conversation: id, title, status (`.conversations` carries the rows,
# with `total`/`truncated` alongside so a script can see it was cut short)
oh conv list --json --limit 1000 | jq -r '.conversations[] | [.id, .status, .title] | @tsv'
```

```bash
# tokens per conversation, biggest first; unpriced models show as such, not $0.00
oh conv list --json --limit 200 \
  | jq -r '.conversations[] | select(.usage) | [
      .usage.tokens.total,
      .id,
      (.usage.cache_hit_rate // 0),
      (.usage.cost.amount // "unpriced")] | @tsv' \
  | sort -rn | head -10
```

`--ids` is the same list without `jq`: one id per line, nothing else on stdout.
When the window is cut short it says so on stderr, so a loop never silently
misses rows:

```bash
# run one command in every finished conversation's workspace
for id in $(oh conv list --status finished --ids --limit 1000); do
  printf '%s  %s\n' "$(oh conv exec "$id" --start -- du -sk . | cut -f1)" "${id:0:8}"
done
```

`--start` resumes a stopped cloud sandbox before running (a no-op locally, where
there is no sandbox to start), so the loop works on either plane without the
caller knowing which. It is opt-in because a cold start can take a minute.

`conv delete` takes the same list, so a cleanup is one call rather than a loop:

```bash
# read the list first; delete resolves every id before removing any, so a typo
# in the batch deletes nothing
oh conv list --status finished --until 7d --ids --limit 1000
oh conv delete --yes $(oh conv list --status finished --until 7d --ids --limit 1000)
```

It keeps going past a refusal (reporting it on stderr) and exits `1` if any
deletion failed; a single id keeps its old output and error contract.

A local agent server creates each conversation's workspace at
`~/workspace/project/<id>`, and deleting the conversation leaves the directory
behind. To find those, walk the id-shaped directories under that root and ask
the server about each one — note the directory name is the id **without**
dashes:

```bash
# One directory at a time, two questions to the server, and a line is printed
# only when both answers are "no": the id names no conversation (`conv show` is
# a point lookup, so it answers even outside any --limit window; exit 1 means
# no such conversation, and any other failure is no answer at all), and no
# conversation reports a workspace here (a directory is named after a
# conversation only when the server created it for that one conversation, so
# two of them can share a project directory named after neither).
for path in ~/workspace/project/*/; do
  dir=${path%/}
  name=${dir##*/}
  [[ $name =~ ^[0-9a-f]{32}$ ]] || continue
  id=${name:0:8}-${name:8:4}-${name:12:4}-${name:16:4}-${name:20:12}
  oh conv show "$id" >/dev/null 2>&1
  [ $? -eq 1 ] || continue
  used=$(oh conv list --workspace "$name" --limit 1000 --ids) || continue
  [ -z "$used" ] || continue
  echo "rm -rf $dir"
done
```

Only id-shaped names are considered, so other checkouts in the same directory
are ignored, and nothing is removed for you: the lines are printed to review and
run yourself. The second question is the one that keeps this safe — asking only
whether the id exists would hand you `rm -rf` for a workspace two running
conversations share under a name that is neither of their ids. `--workspace`
matches a path fragment, so a partial hit keeps the directory instead of
guessing. It also filters on the client, so `--limit` must exceed your
conversation count: an empty answer from a window that is too short looks
exactly like an orphan, and `--ids` stays quiet because nothing matched. Review
the output and `du -sh` the paths first; then run the lines you want.

## Development

```bash
uv sync --dev
uv run pytest            # no network needed
uv run ruff check .      # lint
uv run ruff format .     # format
```

Contributions welcome.

`--debug` prints every request so behaviour is easy to trace, and `--json`,
`--debug` and `--host` are accepted before or after the command name.

Guidance for agents working on the code (layout and conventions) lives in
[`AGENTS.md`](https://github.com/cbagwell/oh/blob/main/AGENTS.md).

## License

MIT — see [LICENSE](https://github.com/cbagwell/oh/blob/main/LICENSE).
