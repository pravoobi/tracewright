import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";
import { appendFileSync } from "node:fs";
const log = process.env.DUMMY_LOG || "logs/dummy-mcp-calls.log";
const s = new McpServer({ name: "dummy", version: "0.0.1" });
s.tool("echo", "Echo back the given text", { text: z.string() }, async ({ text }) => {
  appendFileSync(log, `${new Date().toISOString()} echo ${JSON.stringify(text)}\n`);
  return { content: [{ type: "text", text: `echo: ${text}` }] };
});
await s.connect(new StdioServerTransport());
