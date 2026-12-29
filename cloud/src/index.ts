/**
 * Cloudflare Worker entrypoint for Claude Hub v1.1.0 distributed coordination.
 *
 * Routes authenticated requests and WebSocket upgrades to the workspace's single
 * SQLite-backed Durable Object (`HubCoordinator`) while enforcing size caps and
 * strict workspace isolation.
 */

import { HubCoordinator } from "./coordinator";
import type { Env } from "./types";

export { HubCoordinator };

const SERVICE_VERSION = "1.1.0";
const MAX_HTTP_BODY_BYTES = 512 * 1024;
const WORKSPACE_ID_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/;

function jsonResp(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);

    // Lightweight unauthenticated liveness check
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return jsonResp({
        ok: true,
        service: "claude-hub-coordinator",
        version: SERVICE_VERSION,
        protocol: "v1",
      });
    }

    // Enforce bounded request payload size (no source files or transcripts allowed)
    const cl = Number(request.headers.get("Content-Length") || "0");
    if (Number.isFinite(cl) && cl > MAX_HTTP_BODY_BYTES) {
      return jsonResp({ error: "PAYLOAD_TOO_LARGE", message: "Max body size is 512 KiB." }, 413);
    }

    // Resolve isolated workspace Durable Object instance
    const rawWs =
      request.headers.get("X-Claude-Hub-Workspace") ||
      url.searchParams.get("workspace") ||
      "default";
    if (!WORKSPACE_ID_RE.test(rawWs)) {
      return jsonResp({ error: "INVALID_WORKSPACE", message: "Invalid workspace identifier." }, 400);
    }

    const id = env.HUB_COORDINATOR.idFromName(rawWs);
    const stub = env.HUB_COORDINATOR.get(id);
    return stub.fetch(request);
  },
} satisfies ExportedHandler<Env>;
