// opencode plugin: runs `mcm-engine hook` before every tool call.
// Install: copy to .opencode/plugins/ (project) or ~/.config/opencode/plugins/ (all projects).
// `mcm-engine` must be on PATH, or set MCM_HOOK_BIN. Details: README, "opencode".
import { spawn } from "node:child_process";

const KEY = "mcm-engine";

function runHook(event) {
  return new Promise((resolve) => {
    let out = "";
    let proc;
    try {
      proc = spawn(process.env.MCM_HOOK_BIN || "mcm-engine", ["hook"], {
        stdio: ["pipe", "pipe", "ignore"],
      });
    } catch {
      return resolve("");
    }
    proc.on("error", () => resolve(""));
    proc.stdout.on("data", (d) => (out += d));
    proc.on("close", () => resolve(out));
    proc.stdin.on("error", () => {});
    proc.stdin.end(JSON.stringify(event));
  });
}

// The hook always exits 0 and answers in JSON on stdout. No answer means allow.
async function decide(tool, sessionID, cwd, args) {
  const out = await runHook({
    tool_name: tool,
    session_id: sessionID,
    cwd,
    tool_input: args && typeof args === "object" ? args : {},
  });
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

export default {
  id: "mcm-engine.enforcement",

  // opencode 2.x
  async setup(ctx) {
    const cwd = ctx.location?.directory;
    const shown = new Map();
    const note = async (sessionID, text) => {
      if ((shown.get(sessionID) || "") === text) return;
      try {
        if (text) await ctx.session.instructions.entry.put({ sessionID, key: KEY, value: text });
        else await ctx.session.instructions.entry.remove({ sessionID, key: KEY });
        shown.set(sessionID, text);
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
