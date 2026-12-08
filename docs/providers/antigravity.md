# Google Antigravity CLI Provider

The experimental `antigravity` provider delegates agent execution to the local
Antigravity CLI (`agy`) over its headless `--output-format stream-json`
protocol. Like `claude-agent-sdk` and `codex`, it uses your logged-in **`agy`
CLI subscription** out of the box—no `GEMINI_API_KEY` or cloud project
environment variables are required.

> [!NOTE]
> The separate `google-antigravity` Python SDK (`localharness`) only supports
> direct Gemini Developer API keys (`GEMINI_API_KEY`) or Vertex AI projects and
> cannot use a personal or enterprise `agy` CLI subscription. Driving `agy`
> directly supports `agy` OAuth subscriptions as well as `GEMINI_API_KEY` and
> Application Default Credentials (`AGY_ADC_AUTH`) configured inside `agy`.

## Prerequisites

1. Install the `agy` CLI (`PATH` or `~/.local/bin/agy`, or point
   `ANTIGRAVITY_CLI_PATH` to the binary).
2. Sign in once interactively by running `agy` in your terminal.
3. (Optional) Run `agy models` to inspect the model IDs available on your plan
   (for example `gemini-3.8-flash`, `gemini-4-hydrogen`, `gemini-4-neon`,
   `gemini-4-carbon`).

Select the provider in workflow YAML or on the CLI (`run` and `resume`):

```sh
conductor run examples/antigravity-basic.yaml --input topic="What is Antigravity"
```

```yaml
workflow:
  runtime:
    provider: antigravity
    default_model: gemini-3.8-flash
    default_reasoning_effort: high
```

## Capabilities and Behavior

- **Models & Reasoning Effort**: Defaults to `gemini-3.8-flash` when neither
  the agent nor `runtime.default_model` specifies a model. Unified
  `reasoning.effort` levels (`low`, `medium`, `high`, `xhigh`) map directly to
  `agy --effort <level>`. Note that effort availability is per model (`agy models`
  lists the variants offered on your account).
- **Built-in Tools & Allowlists**: When an agent omits `tools:`, Conductor runs
  `agy` with `--dangerously-skip-permissions` so unattended workflows can read
  and edit files, run commands, and search within the agent's working directory.
  Setting `tools: []` runs an isolated toolless custom agent definition
  (`tools: []`, `inheritCustomizations: false`) that disables all built-in and
  MCP tools. Non-empty `tools:` allowlists are rejected because workflow tool
  names do not map 1:1 to `agy` tool IDs.
- **Offline Mode**: Set `CONDUCTOR_ANTIGRAVITY_OFFLINE=1` to keep tool-enabled
  agents off the network. Each `agy` turn then gets `--add-dir` on a temporary
  folder whose `.agents/hooks.json` registers a `PreToolUse` hook. The hook
  denies `search_web`, `read_url_content`, the browser tools, MCP tool calls,
  and `run_command` invocations of `gh`, `curl`, `wget`, `ssh`, `scp`, `rsync`,
  network `git` subcommands (`fetch`, `pull`, `clone`, `ls-remote`, `push`,
  `remote`), or any command line containing a URL. File tools and other shell
  commands stay on. The setting is saved in `provider_state.antigravity`, so a
  resumed run stays offline. The person's own `agy` settings are not changed.
- **Deny Paths**: Set `CONDUCTOR_ANTIGRAVITY_DENY_PATHS` to a JSON array of
  regular expressions to keep tool-enabled agents out of locations a workflow
  must not read (for example reference answers next to the inputs). The same
  run-scoped hook then denies any tool call whose path, directory, file, cwd,
  command, target, search or URL argument matches one of them, and tells the
  agent only the pattern's number. Invalid JSON or regular expressions fail at
  provider creation. The list is saved in `provider_state.antigravity`, so a
  resumed run keeps it.
- **Allowed Commands**: Set `CONDUCTOR_ANTIGRAVITY_ALLOW_COMMANDS` to a JSON
  array of regular expressions to let a workflow's own vetted fetch command
  through the offline check. A `run_command` line is exempt only when the
  whole line matches one of them and it holds no shell operator, redirection,
  backtick or `$(`/`${` substitution anywhere. Deny paths still apply. Saved in
  `provider_state.antigravity` like the other guards.
- **Guard Log**: Set `CONDUCTOR_ANTIGRAVITY_GUARD_LOG` to a file path to have
  the hook append one JSON line per checked tool call: the tool, its
  path-like arguments in full (not file contents), the decision, and the rule
  that decided (`deny-path:<n>`, `network`, `allowed-command`, or empty). The
  event log may shorten long tool arguments, so audits should read this file.
- **Working Directory**: Agent `working_dir` is passed as the `agy` subprocess
  working directory (`cwd`).
- **MCP Servers**: Like `claude-agent-sdk` and `codex`, MCP servers are managed
  through `agy`'s own configuration (`agy mcp` / `~/.gemini/config/mcp_config.json`).
  Workflow-level `runtime.mcp_servers` is rejected at provider creation.
- **Streaming Events**: Streams `step_update` (`agent_response` text deltas and
  `tool` `ACTIVE`/`DONE` updates) into Conductor's `agent_message`,
  `agent_tool_start`, and `agent_tool_complete` events.
- **Structured Output**: Passes the translated JSON Schema via `agy --json-schema`,
  appends a short completion reminder to the initial prompt, and runs up to 2
  parse-recovery turns with schema guidance
  if validation fails. Tool-enabled agents recover in the same conversation;
  `tools: []` agents recover in a fresh isolated custom agent with the original
  prompt and correction instructions.
- **Checkpoint Resume**: Captures `conversation_id` from the initial `init`
  event so tool-enabled agents can reconnect via `agy --conversation <id>`.
  Agents with `tools: []` do not checkpoint conversation IDs and restart in a
  fresh isolated custom agent on workflow resume, preserving completed upstream
  outputs without reusing potentially unrestricted conversations. Public backend
  routing settings (`native` vs `cth`, gateway URL, models, key file path—never
  credentials) are saved under `provider_state.antigravity` so resumed workflows
  stay on the original backend even in a fresh shell.
- **Sampling Controls**: `runtime.temperature` and `runtime.max_tokens` are
  rejected at provider creation because sampling is controlled by `agy`.

## CTH Gemini (`agy_cth`) Backend

To route `agy` through the local `agent-providers` CTH Gemini gateway (matching
the `agy_cth` launcher), select the `cth` backend explicitly:

```sh
export CONDUCTOR_ANTIGRAVITY_BACKEND=cth
# Optional if the CTH service is already running on this host:
export AGENT_PROVIDERS_ROOT=/path/to/agent-providers
conductor run examples/antigravity-cth.yaml --input topic="What is Conductor"
```

How `cth` routing works:

- **Gateway discovery & auto-start**: Conductor connects to the running CTH
  service discovered via `CTH_SERVICE_PORT` or the live PID record in
  `$XDG_STATE_HOME/agent-providers/cth/service-<hostname>.pid` (default port
  `4100`), reading the bearer key from `CTH_SERVICE_KEY`,
  `CTH_SERVICE_KEY_FILE`, the PID record's `key_file`,
  `$XDG_STATE_HOME/agent-providers/cth/service-key`, or
  `$AGENT_PROVIDERS_ROOT/.cth-service-key`. If the gateway is not yet running
  and `AGENT_PROVIDERS_ROOT` is set, Conductor starts `cth-service`
  automatically via `agent-providers/launch.py` (sourcing `cth/cth_env.sh` in a
  subshell).
- **Subprocess environment**: Each `agy` subprocess receives
  `AGY_LLM_GATEWAY_URL`, `AGY_LLM_GATEWAY_API_KEY`,
  `AGY_LLM_GATEWAY_WIRE_PROTOCOL=openai`, and `AGY_LLM_GATEWAY_MODELS` (with
  stale inherited `AGY_LLM_GATEWAY_*` variables stripped). The service key is
  never written to checkpoints, logs, or events.
- **Models & Effort**: Defaults to `CTH_AGY_MODEL` or `gemini-4-argon`, and
  exposes `gemini-4-argon-{low,medium,high}` and
  `gemini-3.8-flash-{low,medium,high}` (override with `CTH_AGY_MODELS`). Bare
  model IDs default to `--effort=high` (matching `agy_cth`), effort-suffixed
  model IDs (such as `gemini-4-argon-low`) omit `--effort` so `agy` does not
  reject the invocation, and `xhigh` is rejected with a `ValidationError`.
- **Checkpoints**: Conversations created under `cth` are tied to the CTH
  gateway; `provider_state.antigravity` persists the public CTH route so
  `conductor resume` stays on CTH without needing `CONDUCTOR_ANTIGRAVITY_BACKEND`
  re-exported in the shell.
- **Wrapper fallback**: Pointing `ANTIGRAVITY_CLI_PATH` at `agy_cth.sh` also
  works because suffixed model IDs omit conflicting `--effort` flags, though
  `CONDUCTOR_ANTIGRAVITY_BACKEND=cth` is recommended because it invokes `agy`
  directly without per-turn shell/Python wrapper overhead and preserves
  checkpoint backend state.
