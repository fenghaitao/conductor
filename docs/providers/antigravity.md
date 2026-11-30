# Google Antigravity SDK Provider

The experimental `antigravity` provider runs agents through the official
[`google-antigravity`](https://github.com/google-antigravity/antigravity-sdk-python)
Python SDK and its bundled local runtime harness (`localharness`).

Install the optional extra via `pip` or `uv` (platform-specific wheels bundle
the compiled Antigravity runtime binary):

```sh
uv pip install 'conductor-cli[antigravity]'
# or directly:
pip install 'google-antigravity>=0.1.24'
```

Select the provider in workflow YAML or on the CLI (`run` and `resume`):

```sh
conductor run workflow.yaml --provider antigravity
```

```yaml
workflow:
  runtime:
    provider: antigravity
    default_model: gemini-3.8-flash
```

## Capabilities and Behavior

- **Models & Reasoning Effort**: Defaults to `gemini-3.8-flash` when neither
  the agent nor `runtime.default_model` specifies a model. Unified
  `reasoning.effort` levels (`low`, `medium`, `high`, `xhigh`) map to
  `GeminiModelOptions(thinking_level=...)` (`low`, `medium`, `high`,
  `extra_high`) via `ModelTarget`.
- **Built-in Tools & Allowlists**: When an agent omits `tools:`, Conductor
  enables `CapabilitiesConfig()` with an unattended `allow_all` policy so the
  agent can read/edit files, run commands, and search within its workspace.
  Setting `tools: []` disables all built-in and MCP tools for that agent.
  Non-empty `tools:` allowlists are rejected because workflow tool names do not
  map 1:1 to Antigravity `BuiltinTools`.
- **Working Directory**: Agent `working_dir` is forwarded as
  `LocalAgentConfig(workspaces=[working_dir])`.
- **MCP Servers & Skills**: Workflow `runtime.mcp_servers` entries of type
  `stdio` (`McpStdioServer`) and `http` (`McpStreamableHttpServer`) are
  forwarded to `LocalAgentConfig.mcp_servers`. Legacy `sse` MCP servers are
  rejected (use Streamable HTTP `type: http`). Workflow `skill_directories`
  are forwarded as `LocalAgentConfig.skills_paths`.
- **Streaming Events**: Streams `Thought`, `Text`, `ToolCall`, and `ToolResult`
  chunks from `response.chunks` into Conductor's `agent_reasoning`,
  `agent_message`, `agent_tool_start`, and `agent_tool_complete` events.
- **Structured Output**: Appends the expected JSON schema to the prompt and
  validates the response, running up to 2 in-session recovery turns if parsing
  or schema validation fails.
- **Session Persistence & Checkpoint Resume**: Trajectories are saved under
  `$CONDUCTOR_ANTIGRAVITY_SAVE_DIR` (defaulting to
  `<conductor_tmp>/antigravity-sessions`) and reattached via `conversation_id`
  on `conductor resume`.
- **Sampling Controls**: `runtime.temperature` and `runtime.max_tokens` are
  rejected at provider creation because sampling is owned by the Antigravity
  harness.

## Authentication & Binary Resolution

Authentication is handled by the Antigravity SDK environment (Gemini API key,
CLI sign-in, or Vertex AI Application Default Credentials). If running against
a custom harness build rather than a PyPI wheel, point
`ANTIGRAVITY_HARNESS_PATH` to the `localharness` executable.
