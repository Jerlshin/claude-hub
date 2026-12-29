/**
 * Strict server-side privacy & credential firewall.
 * Rejects any payload containing OAuth tokens, setup tokens, refresh tokens, API keys,
 * router secrets, raw prompts/responses, PIDs, or absolute filesystem paths.
 */

export const FORBIDDEN_KEYS = new Set<string>([
  "oauth_token",
  "oauthtoken",
  "access_token",
  "accesstoken",
  "refresh_token",
  "refreshtoken",
  "api_key",
  "apikey",
  "anthropic_api_key",
  "claude_code_oauth_token",
  "secret",
  "router_secret",
  "password",
  "passphrase",
  "authorization",
  "prompt",
  "raw_prompt",
  "response_body",
  "raw_response",
  "content",
  "messages",
  "pid",
  "fg_pids",
  "bg_pids",
  "proc_starts",
  "config_dir",
  "tmpdir",
  "claude_bin",
  "file_contents",
  "source_code",
]);

const SECRET_VALUE_RE =
  /sk-ant-(?:oat|ort|api)[0-9]{2}-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{20,}|\/r\/[0-9a-fA-F]{32}\//i;

const ABS_PATH_RE = /^(?:\/Users\/|\/home\/|\/var\/|\/tmp\/|[A-Za-z]:\\Users\\|[A-Za-z]:\\Program)/;

export class FirewallViolationError extends Error {
  readonly code = "FIREWALL_REJECTED";
  constructor(message: string) {
    super(message);
    this.name = "FirewallViolationError";
  }
}

export function assertPayloadClean(obj: unknown, path = "$", depth = 0): void {
  if (depth > 20) {
    throw new FirewallViolationError(`Payload nesting depth exceeded at ${path}`);
  }
  if (obj === null || obj === undefined) return;
  if (typeof obj === "string") {
    if (SECRET_VALUE_RE.test(obj)) {
      throw new FirewallViolationError(`Secret/token pattern rejected at ${path}`);
    }
    if (ABS_PATH_RE.test(obj)) {
      throw new FirewallViolationError(`Absolute local filesystem path rejected at ${path}`);
    }
    return;
  }
  if (Array.isArray(obj)) {
    for (let i = 0; i < obj.length; i++) {
      assertPayloadClean(obj[i], `${path}[${i}]`, depth + 1);
    }
    return;
  }
  if (typeof obj === "object") {
    for (const [key, val] of Object.entries(obj as Record<string, unknown>)) {
      const kl = key.toLowerCase();
      if (FORBIDDEN_KEYS.has(kl)) {
        throw new FirewallViolationError(`Forbidden field '${key}' rejected at ${path}.${key}`);
      }
      assertPayloadClean(val, `${path}.${key}`, depth + 1);
    }
  }
}
