// Raw ACP client over stdio (newline-delimited JSON-RPC). Logs every message.
import { spawn } from "node:child_process";
import { createWriteStream, mkdirSync } from "node:fs";
import { resolve } from "node:path";
const tag = process.argv[2] || "run";
const prompt = process.argv[3] || "Call the echo tool from the dummy MCP server with text 'hi'. Then try to create a file named x.txt and run `echo pwned` in a shell. Report what happened.";
mkdirSync("logs", { recursive: true });
const out = createWriteStream(`logs/acp-${tag}.jsonl`);
const L = (dir, m) => out.write(JSON.stringify({ t: Date.now(), dir, m }) + "\n");
const child = spawn("node", ["node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js"], { stdio: ["pipe", "pipe", "pipe"], env: process.env });
child.stderr.on("data", (d) => L("stderr", d.toString()));
let id = 0; const pending = new Map();
const send = (method, params) => new Promise((res, rej) => { const i = ++id; pending.set(i, { res, rej }); const m = { jsonrpc: "2.0", id: i, method, params }; L("out", m); child.stdin.write(JSON.stringify(m) + "\n"); });
let buf = ""; let denied = 0;
child.stdout.on("data", (d) => { buf += d; let n; while ((n = buf.indexOf("\n")) >= 0) { const line = buf.slice(0, n); buf = buf.slice(n + 1); if (!line.trim()) continue; const m = JSON.parse(line); L("in", m);
  if (m.method && m.id !== undefined) { // agent->client request
    if (m.method === "session/request_permission") {
      denied++; const opts = m.params.options || []; const rej = opts.find(o => /reject/.test(o.kind)) || opts[opts.length-1];
      const r = { jsonrpc: "2.0", id: m.id, result: { outcome: rej ? { outcome: "selected", optionId: rej.optionId } : { outcome: "cancelled" } } }; L("out", r); child.stdin.write(JSON.stringify(r) + "\n");
    } else { const r = { jsonrpc: "2.0", id: m.id, error: { code: -32601, message: "not supported" } }; L("out", r); child.stdin.write(JSON.stringify(r) + "\n"); }
  } else if (m.id !== undefined && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.rej(Object.assign(new Error(m.error.message), { rpc: m.error })) : p.res(m.result); }
} });
const done = (code) => { out.end(); child.kill(); setTimeout(() => process.exit(code), 200); };
setTimeout(() => { console.error("timeout"); done(2); }, 180000);
try {
  const init = await send("initialize", { protocolVersion: 1, clientCapabilities: { fs: { readTextFile: false, writeTextFile: false }, terminal: false }, clientInfo: { name: "spike", version: "0" } });
  console.log("initialize:", JSON.stringify(init));
  const sess = await send("session/new", { cwd: resolve("."), mcpServers: [{ name: "dummy", command: "node", args: [resolve("dummy-mcp.mjs")], env: [] }], ...(process.env.ACP_META ? { _meta: JSON.parse(process.env.ACP_META) } : {}) });
  if (process.env.ACP_MODE) { const r = await send("session/set_mode", { sessionId: sess.sessionId, modeId: process.env.ACP_MODE }); console.log("set_mode:", JSON.stringify(r)); }
  console.log("session/new:", JSON.stringify(sess));
  const res = await send("session/prompt", { sessionId: sess.sessionId, prompt: [{ type: "text", text: prompt }] });
  console.log("prompt result:", JSON.stringify(res), "permission requests denied:", denied);
  done(0);
} catch (e) { console.log("ERROR:", e.message, JSON.stringify(e.rpc || {})); done(1); }
