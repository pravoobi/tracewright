# Feature: Coding-agent authoring backend (Claude Code / Codex / any ACP agent)

Drop this file at `docs/features/coding-agent-backend.md` and add one line to `CLAUDE.md`:
`Active feature spec: docs/features/coding-agent-backend.md — follow its phases in order.`

Inspired by e2e 0.23 (formerly TesterArmy), which runs agent-driven test steps through the
user's own Claude Code or Codex over the Agent Client Protocol (ACP) instead of a separate model key.

---

## 1. What we are building

Today every authoring-time LLM step (test plan generation, live locator exploration, Playwright
spec generation, heal proposals) goes through our API layer with our provider keys.

This feature adds:

1. **A pluggable authoring backend.** The same authoring steps can run through a coding agent the
   user already has: Claude Code, Codex, or any ACP-compatible agent.
2. **A step-tool MCP server (`qa-tools`).** The agent can only act through our tools
   (open page, snapshot, verify locator, submit plan, submit spec). It never writes to the repo itself.
3. **An authoring cache.** Plan once, reuse until the inputs change. Keyed on our content-based
   IDs and two-axis versions, so it reuses the staleness logic we already have.
4. **Provenance in the lineage model.** Every AI-authored artifact records which backend, agent,
   model and prompt produced it, plus the human who approved it. This is the part competitors
   don't have, and it's where the feature supports our compliance positioning.
5. **`qa doctor`.** A preflight that checks Node, Playwright browsers, config and every configured
   backend, including auth.
6. **`qa mcp`.** A developer-facing MCP server so someone in Claude Code can drive the platform
   (list requirements, generate a plan, run tests, propose a heal) from their editor.

## 2. Non-negotiables (unchanged principles)

- **Zero LLM at CI runtime.** This feature only touches authoring and healing. CI runs committed
  Playwright specs, as today.
- **Human-in-the-loop.** Plans and specs from any backend go through the same review and approval
  checkpoints before files are written.
- **Standard Playwright output** into the customer's own git repo.
- **Open-source first.** Use the official ACP adapters; don't write our own Claude wrapper.

## 3. Compliance boundary (read before writing any auth code)

Anthropic's Claude Code legal page says third-party developers may not offer Claude.ai login in
their apps, route requests through Free/Pro/Max plan credentials on behalf of their users, or
collect, store or intermediate Claude.ai credentials. Products built on the Agent SDK are expected
to use API key auth. Billing for headless/SDK use of subscriptions also changed during 2026.
Re-read https://code.claude.com/docs/en/legal-and-compliance before shipping.

Design rules that follow:

| Mode | Who runs the agent | Allowed auth | Notes |
|---|---|---|---|
| **Local dev (BYO agent)** | Developer's own machine, their own installed and logged-in `claude`/`codex` | Whatever the developer's CLI is already using | We spawn their binary. We never read, copy or proxy credentials. |
| **Self-hosted server / CI authoring job** | Customer's server or runner, serving a team | API key, Amazon Bedrock or Google Vertex only | Never one person's subscription for a team. `qa doctor` fails this combination. |

- The platform never touches `~/.claude` or any token file.
- The platform never offers a "Log in with Claude" button.
- Lineage records the **auth mode** (`api_key | bedrock | vertex | local_user_cli`), never the credential.
- Regulated buyers will mostly use Bedrock/Vertex in server mode. Make that the documented default.

## 4. Architecture

```
            ┌──────────────── Authoring pipeline (existing) ────────────────┐
 requirement│  plan  →  HITL approve  →  generate spec  →  HITL approve  → write files
            └───────┬───────────────────────────┬───────────────────────────┘
                    │ AuthoringBackend interface │
       ┌────────────┼──────────────┬────────────┴─────────┐
   ApiBackend    AcpBackend     HeadlessClaudeBackend   (future)
  (existing,    spawns ACP      `claude -p` fallback
   per-feature  agent over      when no ACP adapter
   routing)     stdio JSON-RPC
                    │
                    └── session gets ONE MCP server: qa-tools (stdio)
                         open_page · snapshot_a11y · verify_locator · perform_action
                         read_requirement · submit_plan · submit_spec · submit_heal
```

### 4.1 `AuthoringBackend` interface

```ts
interface AuthoringBackend {
  id: 'api' | 'acp' | 'headless-claude';
  describe(): Promise<BackendInfo>;          // agent name/version, model id if reported, auth mode
  plan(input: PlanInput): Promise<StepResult<TestPlan>>;
  generate(input: GenerateInput): Promise<StepResult<PlaywrightSpec>>;
  heal(input: HealInput): Promise<StepResult<HealProposal>>;
  dispose(): Promise<void>;
}

interface StepResult<T> {
  value: T;                    // validated against zod schema
  provenance: Provenance;      // see §4.5
  usage?: NormalizedUsage;     // reuse existing usage normalizer when the agent reports it
}
```

Route by feature in config, next to the existing per-feature model routing:

```yaml
authoring:
  plan:     { backend: acp, agent: claude }
  generate: { backend: acp, agent: claude }
  heal:     { backend: api, model: <pinned id> }
agents:
  claude: { command: npx, args: ["@agentclientprotocol/claude-agent-acp"] }
  codex:  { command: npx, args: ["@agentclientprotocol/codex-acp"] }
  custom: { command: ./my-agent, args: [] }
```

### 4.2 `AcpBackend`

- Spawn the agent command as a child process; talk ACP JSON-RPC over stdio.
- Flow (confirm exact method names and shapes in the Phase 0 spike): `initialize` →
  `session/new` (cwd + `mcpServers: [qa-tools]`) → `session/prompt` → stream `session/update`
  → agent calls our `submit_*` tool → we resolve.
- **Restrict the agent to our tools** (Phase 0 finding, see `spikes/acp/SPIKES.md`): not advertising
  `fs`/`terminal` client capabilities does NOT restrict the agent. In the default `auto` mode it
  wrote files and ran shell commands without any permission request. Use all three layers:
  1. `session/new` `_meta.claudeCode.options.tools: []` removes built-in tools (adapter-specific
     pass-through; isolate it in the one protocol module and pin the adapter version).
  2. `_meta.claudeCode.options.extraArgs: { "strict-mcp-config": null }` so account-level
     connectors (e.g. claude.ai MCP servers) don't leak into the session.
  3. `session/set_mode default`, so every tool call goes through `session/request_permission`.
  Add a contract test asserting the `session/new` params carry layers 1 and 2.
  Answer every `session/request_permission`
  for anything outside `mcp__qa-tools__*` with deny, and log it.
- **Structured output only through tools.** The agent must call `submit_plan` / `submit_spec` /
  `submit_heal` with JSON that passes our zod schema. Invalid → return the validation error to the
  agent as the tool result, max 2 retries, then fail the step. Never parse free text.
- **Limits per step:** wall-clock timeout, max tool calls, max prompt turns. All in config.
- **Auth failures mid-flow:** detect auth/session errors from the adapter (observed: `initialize`
  and `session/new` succeed while logged out; the failure arrives at `session/prompt` as JSON-RPC
  error `-32000` "Authentication required"), stop at once with a
  clear message (`Claude Code session expired, run "claude" to log in again`), and checkpoint
  whatever was already approved so the user can resume.
- Keep the full transcript (prompts, tool calls, results) in local storage. Lineage stores its hash.

### 4.3 `HeadlessClaudeBackend` (fallback)

For environments where the ACP adapter can't be installed. Same tools and same schema, via
`claude -p` with `--output-format stream-json --verbose`, an MCP config that only contains
`qa-tools`, `--strict-mcp-config`, `--tools ""`, `--allowedTools "mcp__qa-tools__*"`,
`--permission-mode dontAsk` and `--max-budget-usd`. Confirmed on Claude Code 2.1.336 in Phase 0;
`--max-turns` is not present in that version, so enforce turn/tool-call limits ourselves from the
stream plus a wall-clock timeout. Auth failures show as exit code 1 with `is_error: true` and
`api_error_status`/message (e.g. "Not logged in", 401). Pin a minimum CLI version.

**As built (Phase 6).** `backend/src/authoring/headless/`; route a step with `AUTHORING_PLAN_BACKEND=headless-claude`
(plan and generate; heal is not served by any agent backend yet). Shared code with `AcpBackend` lives in
`authoring/agent_common.py` (plan/generate normalisation, qa-tools env, transcript, provenance), so the two
backends cannot drift on the safety scan or the normaliser.
- **Command**: `claude -p --output-format stream-json --verbose --strict-mcp-config --mcp-config <qa-tools only>
  --tools "" --allowedTools "mcp__qa-tools__*" --permission-mode dontAsk --max-budget-usd N --no-session-persistence`,
  run in the empty per-run scratch dir. The prompt goes in on **stdin** (a plan prompt carries retrieved context and
  Windows limits a command line to ~32k characters). Verified against Claude Code 2.1.337 with one real plan
  (init event: exactly the 8 qa-tools tools, one MCP server; cost $0.043).
- **One prompt turn per step.** ACP re-prompts when the agent never submits; here that would need `--resume`, i.e. a
  persisted session inside `~/.claude`, which we never touch. `--no-session-persistence` is always set. qa-tools' own
  retry budget covers invalid submissions inside the turn. A run that ends without an accepted `submit_*` fails.
- **Init-event guard**: if the `system/init` event shows any tool or MCP server beyond qa-tools (a future CLI
  ignoring a flag), the process is killed and the step fails. This is the runtime check that `qa doctor` cannot do
  (no model-free way to list tools in `-p` mode: `/mcp` is not answered locally there).
- **Limits** (no `--max-turns` in the CLI): wall-clock timeout, tool-call count and assistant-turn count taken from
  the stream (each kills the process), plus the CLI's own `--max-budget-usd` (`error_max_budget_usd` -> `StepLimitError`).
- **Auth**: `result.is_error` with `api_error_status` 401/403, "Not logged in", "Invalid API key", or the synthetic
  `authentication_failed` assistant message -> `AuthExpiredError` (same hint rules and 401 mapping as ACP).
- **Denied attempts** = distinct tool_use blocks naming a tool outside the allowlist, or the CLI's
  `permission_denials` count, whichever is larger.
- **Version gate**: `claude --version` must be >= `AUTHORING_HEADLESS_MIN_CLI_VERSION` (default 2.1.336).
- Env is built explicitly, like ACP: `ANTHROPIC_API_KEY` is withheld unless `AUTHORING_HEADLESS_PASS_API_KEY_TO_AGENT=true`.
- Transcript = the raw stream-json events plus the argv and prompt sent; its hash goes to provenance. Provenance:
  backend `headless-claude`, agent `claude-code <cli version>`, model = the one with most tokens in `modelUsage`.
- `qa doctor` checks the CLI version, `claude auth status --json` (only the `loggedIn` flag is read; the response
  also carries the account email/org) and the shared qa-tools/auth-mode/server-mode rules.
- Tests: one contract suite runs against both backends (`test_authoring_agent_contract.py`, fake `claude` in
  `tests/fixtures/fake_claude.py` + the real qa-tools server); headless-specific flags, guards and stream parsing in
  `test_headless_backend.py`.

### 4.4 Authoring cache ("plan once, replay")

Our CI already replays deterministically (committed Playwright code). The cache saves model calls
during **authoring and regeneration**.

Cache key = hash of:
- requirement content-based ID + document version
- environment version
- app fingerprint: hash of the accessibility snapshots of the pages the step visited
- prompt template version
- backend id + agent id + model id

Rules:
- Hit → reuse the stored plan/spec, record `cache_hit: true` in provenance, still require HITL
  approval if the requirement version changed approval state.
- Any staleness signal from two-axis versioning invalidates the matching entries.
- `qa author --no-cache` forces a fresh run.

**As built (Phase 4b)** — where the implementation differs from the key above:
- **App fingerprint = the page-object registry hash** (plus the environment's `code_version`), not
  per-run accessibility snapshots: those are only known after the step has run. The registry is the
  verified model of the live app.
- **Plan requirement fingerprint covers all approved acceptance criteria / business rules and bugs
  of the tenant**, not only the chunks one plan retrieved (finding those needs an embedding call,
  which defeats the cache). It over-invalidates and never under-invalidates.
- **Model in the key** is the one the backend can name up front: the configured model for `api`,
  none for `acp` (the agent chooses). Provenance records the model that actually ran.
- **Scope:** `AUTHORING_CACHE=agent` (default: acp / headless only), `all`, or `off`. The API path
  stays "run every time" unless set to `all`.
- **Hit behaviour:** plans return the cards that already exist (no clones; if any were deleted the
  entry is unusable). Specs are written again from the stored text. Every hit adds an
  `authoring_runs` row (`cache_hit`, `source_run_id`, no tool calls) and appears under
  `cache_hits` in the audit export. Cards keep pointing at the run that actually authored them
  (plans) or at the latest run (specs).
- **Invalidation** is by key: a new requirements version, bug, environment version, registry, card
  edit, prompt, backend or agent is a different key. Only the latest entry per (tenant, step,
  subject) is kept. `no_cache: true` on the plan and generate endpoints forces a fresh run.

### 4.5 Provenance (lineage model change)

Add to each AI-authored artifact (plan, spec, heal):

```ts
interface Provenance {
  backend: 'api' | 'acp' | 'headless-claude';
  agent?: { name: string; version: string };      // e.g. claude-agent-acp 0.x, Claude Code 2.x
  modelId?: string;                               // as reported; null if the agent doesn't say
  authMode: 'api_key' | 'bedrock' | 'vertex' | 'local_user_cli';
  promptTemplateHash: string;
  transcriptHash: string;
  toolCallCount: number;
  deniedToolRequests: number;
  cacheHit: boolean;
  startedAt: string; finishedAt: string;
  approvedBy?: string; approvedAt?: string;       // filled by the HITL checkpoint
}
```

Show it in the Ingestion Review UI and in the audit export. This is the selling point:
"for every test, we can show which agent and model wrote it, from which requirement version,
and who approved it."

### 4.6 `qa doctor`

Checks, each with pass / warn / fail and a fix hint:
- Node version, Playwright installed, browsers downloaded
- config parses; every routed backend exists
- for each ACP agent: spawn, `initialize`, open a session with `qa-tools`, list tools, close
  (no model call)
- auth mode detection; **fail** if server mode is set and auth mode is `local_user_cli`
- warn if `ANTHROPIC_API_KEY` is set while the user expects their own plan, or the other way round
- `qa-tools` MCP server starts and lists its tools
- `--json` output for CI preflight

**As built (Phase 5).** Run with `uv run python -m backend.src.cli doctor [--json]` (the backend is not an
installed package yet, so there is no `qa` console script). Exit code 1 if any check fails; warnings exit 0.
Package: `backend/src/doctor/`.
- **No model call, verified against adapter 0.114.0** (SPIKES.md §9): login comes from the adapter's
  `auth/status` request; the MCP tool set comes from sending the adapter's own `/mcp` command, which it answers
  locally with each server's state and tool count (0 tokens). `/mcp` is Claude-adapter specific, so it is sent only
  to `@agentclientprotocol/claude-agent-acp`; any other agent gets a `warn` (it would be a model prompt). If the
  adapter ever starts spending tokens on `/mcp`, the check warns and stops trusting it.
- **What it cannot check**: that built-in tools (Write/Bash) are gone. That needs a model, so it stays covered by
  the `session/new` contract test (`tools: []` + `strict-mcp-config`). Doctor does check that **only** `qa-tools`
  is visible to the agent with exactly its 8 tools, which proves `strict-mcp-config` is taking effect.
- **Server mode** is a new setting, `AUTHORING_DEPLOYMENT=local|server` (default `local`). `server` +
  `local_user_cli` fails. The auth mode is computed from the agent's child env, so a key that is only in `.env`
  and is withheld from the agent (the default) correctly counts as `local_user_cli`; the CLI loads `.env` the
  way the server does (litellm) so doctor sees what the server sees.
- Warnings: key passed to the agent in `local` mode (bills the key, not the plan); `pass_api_key_to_agent`
  on with no key set; adapter version differs from the pin.
- Doctor never prints the account email/organization that `auth/status` returns.
- ACP, `qa-tools` and login checks run only when a step is routed to `acp`.


### 4.7 `qa mcp` (developer server)

A stdio MCP server for people working in Claude Code / Codex / Cursor. Tools:
`list_requirements`, `get_requirement`, `get_test_plan`, `run_tests` (deterministic Playwright run,
returns a short trace summary), `explore_page`, `verify_locator`, `resize_viewport`,
`propose_heal` (returns a patch proposal; does not apply it).

`qa init` offers to register it in `.mcp.json` (Claude Code), `.cursor/mcp.json` and `.codex/config.toml`.

**As built (Phase 7).** `backend/src/dev_mcp/` (server `tracewright`), started with `qa mcp`.
- Separate from `qa-tools`: never in an authoring agent's `--mcp-config`; no `submit_*`; writes nothing to the repo.
- Config is `QA_MCP_*` env only (`TENANT_ID` required; `ENVIRONMENT_ID`, `BASE_URL`, `SCAFFOLD_DIR`, `STORAGE_STATE_PATH`, `RUN_TIMEOUT_S`). No tool takes a tenant argument.
- `list_requirements`, `get_requirement`, `get_test_plan`: tenant-scoped reads (approved chunks only, `limit` 1-100, 200-char summaries).
- `run_tests`: `node test-scaffold/node_modules/@playwright/test/cli.js test --reporter=json`, argv list (no shell, no `.cmd` shim). Only a `TC-...` id (exact match, `TC-1` does not run `TC-10`) and a named environment are accepted. The child env drops anything named like a key/secret/token/password. Output is a summary: counts, up to 20 failures with 300-char errors, `failures_truncated`.
- `explore_page`, `verify_locator`, `resize_viewport`: delegate to `QaTools`, so they keep its guards (same origin only, one-element verification). `perform_action` is deliberately not exposed.
- `propose_heal`: listed, returns `not_implemented` (the healer is v2); it applies nothing.
- `qa init [--client claude|cursor|codex|all] --tenant-id T [--environment-id E] [--base-url U] [--dir D] [--yes] [--dry-run]`: merges the entry into `.mcp.json`, `.cursor/mcp.json`, `.codex/config.toml`. Idempotent; shows a diff and asks per file (non-interactive without `--yes` writes nothing); refuses unparseable files and writes nothing; Codex TOML is edited as text so comments and other tables survive, and the result is re-parsed and compared before writing. The entry holds an absolute Python path and the tenant id, no secrets.
- Doctor: `qa mcp registrations` warns when a registered Python path no longer exists.
- Not verifiable here: Cursor and Codex themselves (files are checked against their documented shapes only).

## 5. Build order

Each phase: own branch, plan mode first, tests green, one commit. Don't start the next phase
until the previous one is merged.

| Phase | Scope | Done when |
|---|---|---|
| 0 | Spike in `spikes/acp/`: 60-line script that spawns `@agentclientprotocol/claude-agent-acp`, opens a session with a dummy MCP server, sends one prompt, logs every message. Same with `claude -p`. Write `SPIKES.md`: versions, protocol version, method names, how permission requests look, whether built-in tools can be fully blocked, how auth errors surface. | `SPIKES.md` answers every question in this row |
| 1 | `AuthoringBackend` interface; move existing API path behind `ApiBackend`. No behavior change. | Existing tests pass unchanged |
| 2 | `qa-tools` MCP server wrapping existing live locator verification + `submit_*` tools with zod schemas | Unit tests per tool; schema rejection tests |
| 3 | `AcpBackend`: spawn, session, tool restriction, permission denial, retries, limits, auth-failure handling | Tests pass against a **fake scripted ACP agent** (no model calls) |
| 4 | Provenance fields + DB migration + Review UI display; authoring cache | Lineage export includes provenance; cache hit/miss tests |
| 5 | `qa doctor` | Each check has a passing and a failing test |
| 6 | `HeadlessClaudeBackend` | Same fake-agent contract tests as Phase 3 |
| 7 | `qa mcp` + `qa init` registration | Claude Code can list tools and run `run_tests` locally |
| 8 | Golden-set eval: run plan+generate on the golden apps with `api` vs `acp/claude`; compare pass rate, locator validity, time, cost | Results in `docs/evals/coding-agent-backend.md`; routing switch is eval-gated as with model switches |

## 6. Testing rules

- CI never calls a real model. Use a **fake ACP agent** fixture: a tiny script that speaks ACP
  and replays a recorded JSON-RPC exchange, including one that requests a forbidden tool, one
  that submits invalid JSON, and one that fails auth halfway.
- Real Claude Code / Codex integration tests are opt-in (`QA_REAL_AGENT=1`), local only.
- Contract tests for every `submit_*` schema.
- Never mark a step passed if the agent didn't call a `submit_*` tool.

## 7. Acceptance criteria

- [ ] With `authoring.plan.backend: acp` and a logged-in local Claude Code, `qa author <req-id>`
      produces a plan that goes through the normal review screen, with no provider key configured.
- [ ] The agent cannot write files or run shell commands; attempts are denied and counted.
- [ ] Second run with unchanged inputs makes zero agent calls (cache hit).
- [ ] Changing the requirement version invalidates the cache entry.
- [ ] Every generated spec has full provenance in the audit export.
- [ ] `qa doctor` fails server mode + `local_user_cli`.
- [ ] Session expiry mid-plan gives a clear message and keeps approved work.
- [ ] CI pipeline still has zero LLM dependency.

## 8. Risks

- **ACP is young and versioned** (v1, v2 draft). Pin adapter versions; isolate protocol calls in
  one module, like the WebMCP registration adapter.
- **Agent behavior varies by model.** Eval-gate each backend before routing a feature to it.
- **Policy changes.** Subscription rules for programmatic use changed several times in 2026. Keep
  the compliance table in §3 current and make API/Bedrock/Vertex the documented server default.
- **Positioning.** "Use your Claude Code subscription" removes cost friction, but competitors can
  copy it. The provenance trail (§4.5) is the part to talk about in sales.
