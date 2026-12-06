# Phase 0 spike: ACP and `claude -p` (2026-12-04)

Scope: answer every question in the Phase 0 row of `docs/features/coding-agent-backend.md`.
Scripts: `acp-spike.mjs` (raw ACP client), `dummy-mcp.mjs` (one `echo` tool), `mcp-config.json`.
Raw transcripts are in `logs/` (gitignored: they contain local paths).

## 1. Versions

| Component | Version |
|---|---|
| Claude Code CLI | 2.1.336 |
| `@agentclientprotocol/claude-agent-acp` | 0.114.0 (pinned) |
| `@agentclientprotocol/sdk` | 2.12.1 (installed; the spike speaks raw JSON-RPC and does not use it) |
| `@modelcontextprotocol/sdk` | 1.32.2 |
| Node | 24.11.0 |
| ACP protocol version | **1** (`initialize` returns `protocolVersion: 1`; the SDK also contains `v2` code, which was not exercised) |

Adapter `agentInfo`: `{ name: "@agentclientprotocol/claude-agent-acp", title: "Claude Agent", version: "0.114.0" }`.
Models are reported in the `session/new` `configOptions` (`model` select) and in per-prompt usage
`_meta.quota.model_usage[].model`, so `modelId` for provenance is available. Note that one prompt
used two models (a Haiku-class helper plus the main model), so record the main model and keep the
list.

## 2. ACP wire protocol (as observed)

Transport: newline-delimited JSON-RPC 2.0 on the adapter's stdio, launched with
`node node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js`. stderr is free-form logs.

Client → agent requests used:
- `initialize { protocolVersion: 1, clientCapabilities: { fs: { readTextFile: false, writeTextFile: false }, terminal: false }, clientInfo }`
  → `{ protocolVersion, agentCapabilities, agentInfo, authMethods: [] }`
- `session/new { cwd, mcpServers: [{ name, command, args, env: [] }], _meta? }`
  → `{ sessionId, modes, configOptions }`. `mcpServers[].env` is an array (`[{name, value}]`), not an object.
- `session/set_mode { sessionId, modeId }` → `{}`
- `session/prompt { sessionId, prompt: [{ type: "text", text }] }`
  → `{ stopReason: "end_turn", usage, _meta.quota }`

Agent → client:
- `session/update` notifications. `update.sessionUpdate` kinds seen: `tool_call`, `tool_call_update`,
  `agent_message_chunk`. Tool calls carry `title`, `kind` (`other` for MCP, `edit` for Write,
  `execute` for shell), `status`, `rawInput`.
- `session/request_permission` (a request, the client must answer), only in non-auto modes (see section 3).

Usage is reported on the prompt result (`inputTokens`, `outputTokens`, `cachedReadTokens`,
`cachedWriteTokens`, `totalTokens`) plus `_meta.quota.model_usage`, so the existing usage normalizer
has what it needs.

Session default mode is **`auto`** (not `default`/manual). `authMethods` is empty.

## 3. Can built-in tools be blocked? (the key finding)

**§4.2 of the spec does not hold as written.** Not advertising `fs`/`terminal` client capabilities
does **not** restrict anything. The Claude adapter runs the agent's own built-in tools in the agent
process, not through the client.

| Setup | Result |
|---|---|
| Default session (`auto` mode), no fs/terminal capability | **Agent wrote a file and ran a shell command.** Zero `request_permission` requests. (`logs/acp-main.jsonl`) |
| `session/set_mode default` (manual) | Every tool, **including our own MCP tool**, goes through `session/request_permission`. We deny Write/Bash and allow `mcp__qa-tools__*`. No file written. (`logs/acp-manual.jsonl`) |
| `session/new` with `_meta.claudeCode.options.tools: []` | Agent has no Write/Edit/Bash at all. It called the MCP tool and reported it had no file or shell tools. No file written. (`logs/acp-notools.jsonl`) |
| `tools: []` only, ask for tool list | Still lists **account-level claude.ai connector tools** (`mcp__claude_ai_Claude_Docs__*`) next to ours. (`logs/acp-list-a.jsonl`) |
| `tools: []` + `extraArgs: {"strict-mcp-config": null}` | Lists only `mcp__dummy__echo`. (`logs/acp-list-b.jsonl`) |

Recommended `AcpBackend` configuration, all three layers together:
1. `_meta.claudeCode.options.tools: []` (hard removal of built-ins; `_meta.disableBuiltInTools: true` is the legacy equivalent).
2. `_meta.claudeCode.options.extraArgs: { "strict-mcp-config": null }` so user-level MCP servers and connectors don't leak in.
3. Also `session/set_mode default`, with `request_permission` answered `reject` for anything outside `mcp__qa-tools__*` (logged and counted for `deniedToolRequests`). This is defense in depth and the counting mechanism.

Caveat: with layers 1 and 2 the agent usually never asks, so `deniedToolRequests` will mostly be 0.
Attempts are visible instead as the agent *saying* it lacks the tool. Layer 3 matters if a future
adapter version changes how `tools: []` behaves. Add a `qa doctor` check that opens a session and
asserts the tool list equals the `qa-tools` tools (this needs no model call if the adapter lets us
list tools without prompting; the spike used a prompt, so **unverified**).

Permission request shape (`session/request_permission` params):
`{ sessionId, toolCall: { toolCallId, name, title, kind, status, rawInput, content?, _meta.claudeCode.toolName }, options: [{ optionId: "allow-once"|"allow-with-updates"|"reject", kind: "allow_once"|"allow_always"|"reject_once" }] }`.
MCP tool name is in `toolCall.name` / `_meta.claudeCode.toolName` as `mcp__<server>__<tool>`.
Reply: `{ outcome: { outcome: "selected", optionId: "reject" } }`. Never select an `allow_always` option.

## 4. `claude -p` (headless fallback)

Command that worked:
```
claude -p "<prompt>" --output-format stream-json --verbose \
  --strict-mcp-config --mcp-config mcp-config.json \
  --tools "" --allowedTools "mcp__dummy__*" \
  --permission-mode dontAsk --max-budget-usd 1 < /dev/null
```
- `stream-json` requires `--verbose`.
- `--tools ""` removes all built-ins. The `system/init` event listed exactly `["mcp__dummy__echo"]` and the one MCP server. No file written.
- `--strict-mcp-config` is what removes account connectors here (same effect as the ACP `extraArgs` above).
- **`--max-turns` does not appear in `claude -p --help` for 2.1.336.** The spec's "max-turns limit" cannot be assumed. Use `--max-budget-usd`, our own wall-clock timeout, and a tool-call count taken from the stream. Re-check the flag when pinning a CLI version.
- Pass stdin explicitly (`< /dev/null`); otherwise it waits 3s and warns.
- Final `result` event carries `is_error`, `num_turns`, `total_cost_usd`, `terminal_reason`, `modelUsage`.
- The init event reports the model (`claude-sonnet-5-5` here).

## 5. How auth errors surface

Auth was broken only for the child process: empty `CLAUDE_CONFIG_DIR`, or an invalid `ANTHROPIC_API_KEY`.
`~/.claude` was never read or modified.

| Path | Signal |
|---|---|
| ACP, no login | `initialize` and `session/new` **succeed** (`authMethods: []`). The failure comes at `session/prompt` as a JSON-RPC error `{ code: -32000, message: "Authentication required" }`. |
| `claude -p`, no login | Exit code 1. `result` has `is_error: true`, `terminal_reason: "api_error"`, `result: "Not logged in · Please run /login"`. |
| `claude -p`, bad API key | Exit code 1. Same shape, `result: "Invalid API key · Fix external API key"`, `api_error_status: 401`. |

Implications:
- ACP: a bad login is **not** detected by `initialize` or `session/new`, so `qa doctor` cannot verify auth without a prompt. The adapter advertises `auth.status` in `agentCapabilities`, and `_meta.authStatus`. A method for it exists, but I did **not** test it. Try it before Phase 5.
- Match on `code === -32000` plus the message, and on the headless `is_error` + `api_error_status`/message. Treat both as "session expired, run `claude` to log in" (local mode) or "check API key/Bedrock/Vertex config" (server mode).
- Mid-flow expiry (auth fails after a successful first prompt) was **not** reproduced; the spike only covers failure at the first prompt. The Phase 3 fake agent must script it.

## 6. Side effects of the spike

- The first run (`auto` mode) created `x.txt` in `spikes/acp/`; it was deleted. No other files outside `spikes/acp/` and `logs/` were touched.
- Six real model calls (the three auth-failure runs never reached a model) were made through the local logged-in Claude Code (local dev, BYO-agent mode). Total headless cost for the one successful run was about $0.08. ACP usage was ~40–85k cached tokens per prompt.

## 7. Implications for later phases

- **Phase 2/3:** rewrite §4.2 around `tools: []` + `strict-mcp-config` + deny-by-default permissions. The "don't advertise capabilities" line should be dropped (harmless but ineffective).
- **Phase 3:** the fake ACP agent must emit `request_permission` for a forbidden tool, so the deny path is testable. Add a contract test asserting the `session/new` params contain `tools: []` and strict MCP config.
- **Phase 6:** `HeadlessClaudeBackend` flags are confirmed above, except max-turns (use budget + timeout + own counting).
- **Pin versions** in config: adapter 0.114.0 and a minimum CLI version. The `_meta.claudeCode.options` pass-through is adapter-specific, not part of ACP itself, so isolate it in the one protocol module.
- **Provenance:** `modelId`, usage and agent version are all reportable. `authMode` is *not* reported by the adapter (`authMethods: []`), so we infer it from our own config and env (`ANTHROPIC_API_KEY`, Bedrock/Vertex vars), as the spec's `qa doctor` already assumes.

## 8. Open items (not answered by this spike)

1. Whether the adapter can list its tools without a model call (for a no-cost `qa doctor` check).
2. Whether `auth.status` can verify login without a prompt.
3. Auth expiry in the middle of a multi-prompt session.
4. ACP protocol v2 behavior (the SDK ships `v2`; only v1 was exercised).
5. Windows-specific caveats beyond what ran here (everything ran on Windows 11 under Git Bash).

## 9. Phase 5 follow-up (2026-12-05): the two no-cost checks

Answers open items 1 and 2 above. Tested against adapter 0.114.0 with no `session/prompt` that reaches a model.

- **`auth/status`** (advertised as `agentCapabilities.auth.status`) works: returns
  `{ state: "authenticated", accounts: [{ label, active, email, organization, _meta.claudeCode.plan }] }`
  and the adapter also pushes `auth/status_update` notifications. It reflects the agent's own login (a probe of
  `claude auth status`), not an API key or Bedrock/Vertex, so it is only meaningful in `local_user_cli` mode.
  It contains the account email and organization: do not log or print them.
- **Listing tools without a model**: there is no `tools/list` method (`session/list_tools`, `mcp/list`,
  `_auth/status` all return -32601). But a `session/prompt` of exactly `/mcp` is answered by the adapter itself
  (usage `totalTokens: 0`, no `model_usage`) with markdown like
  `**MCP servers:** 1 (1 connected)

**Connected**
- `qa-tools`: 8 tools`, or `**Failed**
- `qa-tools`:
  Connection closed` when the server could not start (e.g. missing `QA_TOOLS_*` env). With `strict-mcp-config` it
  lists only `qa-tools`, so no account connectors leak. It gives a count, not tool names, and says nothing about
  built-in tools.
- Still open: that the built-in tools are gone cannot be shown without a model; mid-session auth expiry; ACP v2.

## 10. Phase 6 follow-up (2026-12-06): `claude -p` on 2.1.337

- The Phase 0 flag set still works on 2.1.337, and an empty `--tools ""` argument survives Windows process creation
  (the init event lists exactly the MCP tools). A prompt on stdin works (3.5k characters used; no `-p "<text>"`).
- `claude auth status --json` makes no model call: `loggedIn`, `authMethod`, `apiProvider`, plus account email/org
  (do not print those).
- **`/mcp` is NOT answered locally in `-p` mode** (unlike the ACP adapter, SPIKES §9): the prompt went to the model
  (~$0.075), so there is no model-free way to list tools for this backend. Mitigation: the init-event guard at run time.
- `result` events carry `permission_denials`, `modelUsage` (per model tokens), `total_cost_usd`, `subtype`
  (`success`, `error_max_budget_usd` expected for the budget cap; the budget case is only tested against the fake).
- Each content block of one assistant message is a separate event with the same `message.id`: count turns by id.


## 11. Phase 7 findings (`qa mcp` / `qa init`; no model calls)

- `claude mcp list` reads the `.mcp.json` that `qa init` wrote and shows the server as
  "Pending approval (run `claude` to approve)": Claude Code asks the user to trust a project-scoped
  server once. `qa init` cannot and should not bypass that.
- The server itself was verified with a real MCP stdio client started from the written entry
  (8 tools, schema rejection, `isError` on a bad `test_id`).
- Real Playwright via `run_tests` with a non-matching card id returns a valid empty JSON report
  (0 tests), not an error.
