/**
 * Python 后端适配器（TS Activity 内调用）：版本化内部接口 + 服务间 HMAC 鉴权。
 * 所有调用都携带关联 ID（X-Request-Id）与超时；与 Python 侧一致的错误与重试约定
 * （幂等键 / X-Request-Id 贯穿，结果未知时先查询业务结果再决定重试）。
 */
import crypto from "node:crypto";

export interface AdapterConfig {
  baseUrl: string;
  hmacSecret: string;
  timeoutMs: number;
}

export function adapterConfigFromEnv(): AdapterConfig {
  return {
    baseUrl: (process.env.PYTHON_BACKEND_URL || "http://127.0.0.1:5001").replace(/\/$/, ""),
    hmacSecret: process.env.WORKFLOW_TS_HMAC_SECRET || process.env.SECRET_KEY || "vibe-blog-workflow-dev-secret",
    timeoutMs: Number(process.env.PYTHON_INTERNAL_TIMEOUT_MS || "60000"),
  };
}

export function signInternalRequest(
  method: string,
  path: string,
  body: string,
  secret: string,
  service = "workflow-ts",
  timestamp = Math.floor(Date.now() / 1000),
): Record<string, string> {
  const ts = String(timestamp);
  const digest = crypto.createHash("sha256").update(body).digest("hex");
  const payload = `${ts}\n${method.toUpperCase()}\n${path}\n${digest}`;
  const signature = crypto.createHmac("sha256", secret).update(payload).digest("hex");
  return {
    "X-VB-Service": service,
    "X-VB-Timestamp": ts,
    "X-VB-Signature": signature,
  };
}

export class AdapterError extends Error {
  constructor(
    message: string,
    public readonly statusCode: number,
    /** 结果未知（网络/超时/5xx）时可先查询再重试 */
    public readonly ambiguous: boolean,
  ) {
    super(message);
    this.name = "AdapterError";
  }
}

export async function callPython<T>(
  method: string,
  path: string,
  payload: Record<string, unknown> | null,
  cfg: AdapterConfig,
  requestId = "",
): Promise<T> {
  const body = payload ? JSON.stringify(payload) : "";
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...signInternalRequest(method, path, body, cfg.hmacSecret),
  };
  if (requestId) headers["X-Request-Id"] = requestId;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), cfg.timeoutMs);
  let resp: Response;
  try {
    resp = await fetch(`${cfg.baseUrl}${path}`, {
      method,
      headers,
      body: payload ? body : undefined,
      signal: controller.signal,
    });
  } catch (err) {
    clearTimeout(timer);
    throw new AdapterError(`python adapter unreachable: ${method} ${path}: ${(err as Error).message}`, 0, true);
  }
  clearTimeout(timer);
  const text = await resp.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { raw: text.slice(0, 1000) };
  }
  if (!resp.ok) {
    throw new AdapterError(`python adapter ${resp.status}: ${text.slice(0, 500)}`, resp.status, resp.status >= 500);
  }
  return data as T;
}
