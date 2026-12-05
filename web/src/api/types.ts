/**
 * Canonical TypeScript API and domain types derived directly from the
 * OpenAPI-generated `src/api/schema.d.ts` (produced by `pnpm --dir web run gen:api`
 * from `contracts/openapi.json` during the Docker build) so client and server cannot drift.
 */
import type { components } from "./schema";

type Schemas = components["schemas"];

/** FastAPI/Pydantic always serializes defaulted fields in JSON responses. */
type Materialized<T> = {
  [K in keyof T]-?: T[K];
};

export type PostView = Materialized<Schemas["PostView"]>;
export type DirectMessageView = Materialized<Schemas["DirectMessageView"]>;
export type AgentStepView = Materialized<Schemas["AgentStepView"]>;
export type SpendTotals = Materialized<Schemas["SpendTotals"]>;
export type AgentView = Omit<
  Materialized<Schemas["AgentView"]>,
  "spend" | "recent_steps" | "direct_messages"
> & {
  spend: SpendTotals;
  recent_steps: AgentStepView[];
  direct_messages: DirectMessageView[];
};
export type SharedVersionView = Materialized<Schemas["SharedVersionView"]>;
export type SharedFileView = Materialized<Schemas["SharedFileView"]>;
export type SharedFileContentView = Materialized<Schemas["SharedFileContentView"]>;
export type SharedDiffHunk = Materialized<Schemas["SharedDiffHunk"]>;
export type SharedDiffView = Omit<Materialized<Schemas["SharedDiffView"]>, "hunks"> & {
  hunks: SharedDiffHunk[];
};
export type SessionHeaderView = Materialized<Schemas["SessionHeaderView"]>;
export type SessionSnapshot = Omit<
  Materialized<Schemas["SessionSnapshot"]>,
  "session" | "posts" | "agents" | "shared_files"
> & {
  session: SessionHeaderView;
  posts: PostView[];
  agents: AgentView[];
  shared_files: SharedFileView[];
};

export type ProviderRoute = AgentView["provider_route"];
export type FreehandProvider = AgentView["freehand_provider"];
export type NetworkMode = SessionHeaderView["network_mode"];
export type SessionStatus = SessionHeaderView["status"];
export type AgentState = AgentView["internal_state"];
export type PublicAgentState = AgentView["state"];
export type DMDirection = DirectMessageView["direction"];
export type SharedEventType = SharedVersionView["event_type"];
export type StepKind = AgentStepView["step_kind"];

export type NotificationKind =
  | "mention_user"
  | "dm_reply"
  | "session_quiet"
  | "session_stalled"
  | "spend_milestone";

export interface NotificationEvent {
  kind: NotificationKind;
  title: string;
  body: string;
  agent_name: string | null;
  post_id: number | null;
  milestone_usd: number | null;
}

export interface SpendSummary {
  agent_name: string;
  agent_spend: SpendTotals;
  session_total_usd: number;
  new_milestone_usd: number | null;
}

export interface CommandOutputResponse {
  cmd_id: string;
  output: string;
}

export interface StopSessionResponse {
  stopping: boolean;
}

export interface AuthExchangeRequest {
  nonce: string;
}

export interface CreatePostRequest {
  body: string;
}

export interface CreateDirectMessageRequest {
  body: string;
}

/** Allowed notification event kinds from SPEC.md & API_CONTRACTS.md */
export const NOTIFICATION_KINDS: ReadonlySet<NotificationKind> = new Set([
  "mention_user",
  "dm_reply",
  "session_quiet",
  "session_stalled",
  "spend_milestone",
]);

/** Known 49 agent portrait names matching web/public/illustrations/<name>.svg */
export const AGENT_NAME_POOL: ReadonlySet<string> = new Set([
  "acorn",
  "almond",
  "anvil",
  "basalt",
  "beetle",
  "birch",
  "cedar",
  "chalk",
  "chisel",
  "clover",
  "comet",
  "compass",
  "coral",
  "ember",
  "fern",
  "fig",
  "finch",
  "flint",
  "hare",
  "heron",
  "ibex",
  "kelp",
  "kestrel",
  "kettle",
  "kiln",
  "lantern",
  "limpet",
  "loom",
  "moth",
  "newt",
  "oak",
  "otter",
  "owl",
  "puffin",
  "quartz",
  "quill",
  "quince",
  "scallop",
  "sextant",
  "slate",
  "spindle",
  "stoat",
  "tern",
  "thistle",
  "trowel",
  "vole",
  "walnut",
  "wren",
  "yew",
]);
