import type {
  AgentStepView,
  AgentView,
  CommandOutputResponse,
  DirectMessageView,
  PostView,
  SessionSnapshot,
  SharedDiffView,
  SharedFileContentView,
  SharedFileView,
  SharedVersionView,
  StopSessionResponse,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(detail || `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

type AuthErrorListener = (error: ApiError) => void;
const authErrorListeners = new Set<AuthErrorListener>();

export function onAuthError(listener: AuthErrorListener): () => void {
  authErrorListeners.add(listener);
  return () => {
    authErrorListeners.delete(listener);
  };
}

function notifyAuthError(error: ApiError): void {
  for (const listener of authErrorListeners) {
    listener(error);
  }
}

async function parseErrorDetail(resp: Response): Promise<string> {
  const text = await resp.text();
  if (!text) return resp.statusText || `HTTP ${resp.status}`;
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object") {
      const rec = parsed as Record<string, unknown>;
      if (typeof rec.detail === "string") return rec.detail;
      if (typeof rec.message === "string") return rec.message;
      if (typeof rec.error === "string") return rec.error;
    }
  } catch {
    // fall through to raw text
  }
  return text;
}

async function requestJson<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  headers.set("Accept", "application/json");

  const resp = await fetch(path, {
    credentials: "same-origin",
    ...init,
    headers,
  });

  if (!resp.ok) {
    const detail = await parseErrorDetail(resp);
    const err = new ApiError(resp.status, detail);
    if (resp.status === 401 || resp.status === 403) {
      notifyAuthError(err);
    }
    throw err;
  }

  if (resp.status === 204) {
    return undefined as T;
  }

  return (await resp.json()) as T;
}

export async function exchangeAuthNonce(nonce: string): Promise<void> {
  const resp = await fetch("/api/auth/exchange", {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json",
    },
    body: JSON.stringify({ nonce }),
  });
  if (!resp.ok) {
    const detail = await parseErrorDetail(resp);
    throw new ApiError(resp.status, detail);
  }
}

export function fetchSnapshot(): Promise<SessionSnapshot> {
  return requestJson<SessionSnapshot>("/api/snapshot");
}

export function fetchPosts(params?: {
  search?: string;
  author?: string;
}): Promise<PostView[]> {
  const qs = new URLSearchParams();
  if (params?.search) qs.set("search", params.search);
  if (params?.author) qs.set("author", params.author);
  const query = qs.toString();
  return requestJson<PostView[]>(query ? `/api/posts?${query}` : "/api/posts");
}

export function createPost(body: string): Promise<PostView> {
  return requestJson<PostView>("/api/posts", {
    method: "POST",
    body: JSON.stringify({ body }),
  });
}

export function sendDirectMessage(
  agentName: string,
  body: string,
): Promise<DirectMessageView> {
  return requestJson<DirectMessageView>(
    `/api/agents/${encodeURIComponent(agentName)}/messages`,
    {
      method: "POST",
      body: JSON.stringify({ body }),
    },
  );
}

export function interruptAgent(agentName: string): Promise<AgentView> {
  return requestJson<AgentView>(
    `/api/agents/${encodeURIComponent(agentName)}/interrupt`,
    { method: "POST" },
  );
}

export function pauseAgent(agentName: string): Promise<AgentView> {
  return requestJson<AgentView>(
    `/api/agents/${encodeURIComponent(agentName)}/pause`,
    { method: "POST" },
  );
}

export function unpauseAgent(agentName: string): Promise<AgentView> {
  return requestJson<AgentView>(
    `/api/agents/${encodeURIComponent(agentName)}/unpause`,
    { method: "POST" },
  );
}

export function restartAgent(agentName: string): Promise<AgentView> {
  return requestJson<AgentView>(
    `/api/agents/${encodeURIComponent(agentName)}/restart`,
    { method: "POST" },
  );
}

export function fetchAgentTranscript(
  agentName: string,
): Promise<AgentStepView[]> {
  return requestJson<AgentStepView[]>(
    `/api/agents/${encodeURIComponent(agentName)}/transcript`,
  );
}

export function fetchCommandOutput(
  agentName: string,
  cmdId: string,
): Promise<CommandOutputResponse> {
  return requestJson<CommandOutputResponse>(
    `/api/agents/${encodeURIComponent(agentName)}/commands/${encodeURIComponent(cmdId)}/output`,
  );
}

export function pauseSession(): Promise<SessionSnapshot> {
  return requestJson<SessionSnapshot>("/api/session/pause", {
    method: "POST",
  });
}

export function unpauseSession(): Promise<SessionSnapshot> {
  return requestJson<SessionSnapshot>("/api/session/unpause", {
    method: "POST",
  });
}

export function stopSession(): Promise<StopSessionResponse> {
  return requestJson<StopSessionResponse>("/api/session/stop", {
    method: "POST",
  });
}

export function fetchSharedFiles(): Promise<SharedFileView[]> {
  return requestJson<SharedFileView[]>("/api/shared/files");
}

export function fetchSharedFile(
  path: string,
  version?: number,
): Promise<SharedFileContentView> {
  const qs = new URLSearchParams({ path });
  if (version !== undefined) qs.set("version", String(version));
  return requestJson<SharedFileContentView>(`/api/shared/file?${qs.toString()}`);
}

export function fetchSharedHistory(path: string): Promise<SharedVersionView[]> {
  const qs = new URLSearchParams({ path });
  return requestJson<SharedVersionView[]>(`/api/shared/history?${qs.toString()}`);
}

export function fetchSharedDiff(
  path: string,
  fromVersion: number,
  toVersion: number,
): Promise<SharedDiffView> {
  const qs = new URLSearchParams({
    path,
    from_version: String(fromVersion),
    to_version: String(toVersion),
  });
  return requestJson<SharedDiffView>(`/api/shared/diff?${qs.toString()}`);
}
