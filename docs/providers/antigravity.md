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
  outputs without reusing potentially unrestricted conversations.
- **Sampling Controls**: `runtime.temperature` and `runtime.max_tokens` are
  rejected at provider creation because sampling is controlled by `agy`.
