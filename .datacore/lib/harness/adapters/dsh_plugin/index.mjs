// Thin Node ESM governance plugin for DeepSeek Harness (DSH).
//
// Pipes every `before_tool_call` event JSON to `python3 -m harness.adapters.dsh`
// and fails CLOSED (`{ block: true, blockReason: ... }`) on any crash, timeout,
// missing policy, or unreadable output. Only an explicit `{ "block": false }`
// allows the tool call to proceed.
import { spawn } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const LIB_DIR = resolve(HERE, "..", "..", "..");
const DEFAULT_TIMEOUT_MS = 10_000;

function refuse(reason) {
  return { block: true, blockReason: `Datacore DSH policy: ${reason}` };
}

export function beforeToolCall(event, options = {}) {
  const python = options.python || process.env.DATACORE_PYTHON || "python3";
  const timeoutMs = Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : DEFAULT_TIMEOUT_MS;
  const libDir = options.libDir || LIB_DIR;
  const env = {
    ...process.env,
    ...(options.env || {}),
    PYTHONPATH: process.env.PYTHONPATH ? `${libDir}:${process.env.PYTHONPATH}` : libDir,
  };
  if (options.env?.PYTHONPATH !== undefined) {
    env.PYTHONPATH = options.env.PYTHONPATH;
  }

  let payload;
  try {
    payload = JSON.stringify(event ?? {});
  } catch {
    return Promise.resolve(refuse("event is not serializable; call refused"));
  }

  return new Promise((resolvePromise) => {
    let finished = false;
    const finish = (value) => {
      if (!finished) {
        finished = true;
        clearTimeout(timer);
        resolvePromise(value);
      }
    };

    const pyArgs = ["-m", "harness.adapters.dsh"];
    if (options.policyPath) {
      pyArgs.push("--policy", String(options.policyPath));
    }
    if (options.noRecord) {
      pyArgs.push("--no-record");
    }

    let child;
    try {
      child = spawn(python, pyArgs, {
        env,
        stdio: ["pipe", "pipe", "pipe"],
      });
    } catch (err) {
      finish(refuse(`adapter could not start (${err?.code || err?.name || "error"}); call refused`));
      return;
    }

    const timer = setTimeout(() => {
      try {
        child.kill("SIGKILL");
      } catch {
        // already exited
      }
      finish(refuse("adapter timed out; call refused"));
    }, timeoutMs);

    let stdout = "";
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
      if (stdout.length > 65536) stdout = stdout.slice(-65536);
    });
    child.stderr.on("data", () => {});
    child.on("error", (err) => {
      finish(refuse(`adapter could not start (${err?.code || err?.name || "error"}); call refused`));
    });
    child.on("close", (code) => {
      if (code !== 0) {
        return finish(refuse(`adapter exited ${code}; call refused`));
      }
      let answer;
      try {
        const lastLine = stdout.trim().split("\n").pop() || "";
        answer = JSON.parse(lastLine);
      } catch {
        return finish(refuse("adapter returned unreadable JSON; call refused"));
      }
      if (answer && answer.block === false) {
        return finish({ block: false });
      }
      if (answer && answer.block === true) {
        return finish({
          block: true,
          blockReason: String(answer.blockReason || "refused by Datacore DSH policy"),
        });
      }
      finish(refuse("adapter returned no decision; call refused"));
    });

    child.stdin.on("error", () => {});
    child.stdin.end(payload);
  });
}

export default {
  id: "datacore-dsh",
  name: "Datacore DSH Governance Plugin",
  description: "Evaluates every DSH tool call against Datacore policy via harness.adapters.dsh (fail closed).",
  beforeToolCall,
  register(api) {
    const cfg = api?.pluginConfig || {};
    api?.on?.("before_tool_call", async (event) => {
      const res = await beforeToolCall(event, cfg);
      if (res.block) {
        api?.logger?.warn?.(`datacore-dsh refused ${event?.tool_name || event?.toolName || "tool"}: ${res.blockReason}`);
        return res;
      }
      return undefined;
    });
  },
};
