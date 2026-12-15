// opencode plugin: runs the mcm-engine hook around tool calls and prompts.
// Install: copy to .opencode/plugins/ (project) or ~/.config/opencode/plugins/ (all projects).
// Uses MCM_HOOK_BIN, else `mcm-hook` on PATH, else `mcm-engine hook`. Details: README, "opencode".
import { spawn } from "node:child_process";

const KEY = "mcm-engine";

function run(bin, args, input) {
  return new Promise((resolve) => {
    let out = "";
    let proc;
    try {
      proc = spawn(bin, args, { stdio: ["pipe", "pipe", "ignore"] });
    } catch {
      return resolve(null);
    }
    proc.on("error", () => resolve(null));
    proc.stdout.on("data", (d) => (out += d));
    proc.on("close", () => resolve(out));
    proc.stdin.on("error", () => {});
    proc.stdin.end(input);
  });
}

// The Go binary answers `version`; anything else is driven as `mcm-engine hook` always was.
let found;
function hookBinary() {
  found ??= (async () => {
    const named = process.env.MCM_HOOK_BIN;
    for (const bin of named ? [named] : ["mcm-hook"]) {
      if (((await run(bin, ["version"], "")) || "").startsWith("mcm-hook")) return { bin, go: true };
    }
    return { bin: named || "mcm-engine", go: false };
  })();
  return found;
}

// The hook always exits 0 and answers in JSON on stdout. No answer means allow.
async function ask(args, event) {
  const { bin } = await hookBinary();
  const out = (await run(bin, args, JSON.stringify(event))) || "";
  try {
    const hso = JSON.parse(out.trim().split("\n").pop()).hookSpecificOutput || {};
    return {
      deny: hso.permissionDecision === "deny",
      ask: hso.permissionDecision === "ask",
      text: hso.permissionDecisionReason || hso.additionalContext || "",
    };
  } catch {
    return { deny: false, ask: false, text: "" };
  }
}

async function decide(tool, sessionID, cwd, args) {
  const { go } = await hookBinary();
  const event = { tool_name: tool, session_id: sessionID, cwd, tool_input: args && typeof args === "object" ? args : {} };
  return go ? ask(["plugin", "hook"], { hook_event_name: "PreToolUse", ...event }) : ask(["hook"], event);
}

function resultText(result) {
  const parts = Array.isArray(result?.content) ? result.content.filter((c) => c?.type === "text").map((c) => c.text) : [];
  if (parts.length) return parts.join("");
  return typeof result?.output?.output === "string" ? result.output.output : "";
}

function failure(event) {
  const exit = event.result?.metadata?.exit ?? event.result?.output?.exit;
  if (typeof exit === "number" && exit !== 0) return `Exit code ${exit}\n${resultText(event.result)}`;
  if (event.status && event.status !== "completed") {
    return typeof event.error === "string" ? event.error : event.error?.message || resultText(event.result) || String(event.status);
  }
  return "";
}

export default {
  id: "mcm-engine.enforcement",

  // opencode 2.x
  async setup(ctx) {
    const cwd = ctx.location?.directory;
    const shown = new Map();
    const started = new Set();
    const note = async (sessionID, text, key = KEY) => {
      const slot = `${sessionID} ${key}`;
      if ((shown.get(slot) || "") === text) return;
      try {
        if (text) await ctx.session.instructions.entry.put({ sessionID, key, value: text });
        else await ctx.session.instructions.entry.remove({ sessionID, key });
        shown.set(slot, text);
      } catch {}
    };
    await ctx.tool.hook("execute.before", async (event) => {
      const d = await decide(event.tool, event.sessionID, cwd, event.input);
      if (d.deny) throw new Error(d.text || `mcm-engine hook refused ${event.tool}`);
      await note(event.sessionID, d.text);
      if (d.ask) {
        await ctx.permission.assert({
          sessionID: event.sessionID,
          agent: event.agent,
          source: { type: "tool", messageID: event.messageID, id: event.id },
          action: "mcm_consult",
          resources: [event.tool],
        });
      }
    });
    // The Go hook only: after `plugin` it follows MCM_PREPARED. Nothing below is sent to any other hook.
    await ctx.tool.hook("execute.after", async (event) => {
      try {
        if (!(await hookBinary()).go) return;
        const base = { tool_name: event.tool, session_id: event.sessionID, cwd, tool_input: event.input ?? {} };
        ask(["plugin", "prepare"], { hook_event_name: "PostToolUse", ...base, tool_response: resultText(event.result) });
        const error = failure(event);
        if (error) {
          const d = await ask(["plugin", "post-tool-use-failure"], { hook_event_name: "PostToolUseFailure", ...base, error });
          await note(event.sessionID, d.text, `${KEY}.failure`);
        }
      } catch {}
    });
    if (typeof ctx.session?.hook !== "function") return;
    await ctx.session.hook("prompt", async (event) => {
      try {
        if (!(await hookBinary()).go) return;
        const base = { session_id: event.sessionID, cwd };
        if (!started.has(event.sessionID)) {
          started.add(event.sessionID);
          const d = await ask(["plugin", "session-start"], { hook_event_name: "SessionStart", source: "startup", ...base });
          await note(event.sessionID, d.text, `${KEY}.session`);
        }
        const text = typeof event.prompt === "string" ? event.prompt : event.prompt?.text || "";
        const submit = { hook_event_name: "UserPromptSubmit", prompt: text, ...base };
        const d = await ask(["plugin", "user-prompt-submit"], submit);
        await note(event.sessionID, d.text, `${KEY}.prompt`);
        ask(["plugin", "prepare"], submit);
      } catch {}
    });
  },

  // opencode 1.x (object entrypoints, 1.18.29 and newer)
  async server({ directory }) {
    return {
      "tool.execute.before": async (input, output) => {
        const d = await decide(input.tool, input.sessionID, directory, output?.args ?? input.args);
        if (d.deny) throw new Error(d.text || `mcm-engine hook refused ${input.tool}`);
        if (d.text) console.warn(d.text);
      },
    };
  },
};
