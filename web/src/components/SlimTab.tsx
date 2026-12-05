import type { PublicAgentState } from "../api/types";
import { BoardIcon, FolderIcon } from "./Icons";
import { getStateLabel, StateMark } from "./StateMark";

interface SlimTabProps {
  kind: "board" | "agent" | "folder";
  name: string;
  side: "left" | "right";
  subtitle?: string;
  agentState?: PublicAgentState;
  onClick: () => void;
}

export function SlimTab({
  kind,
  name,
  side,
  subtitle,
  agentState,
  onClick,
}: SlimTabProps) {
  const effectiveSub =
    subtitle ?? (kind === "agent" && agentState ? getStateLabel(agentState) : undefined);

  return (
    <button
      type="button"
      className={`slim-tab side-${side}${kind === "board" ? " is-board" : ""}`}
      aria-label={`Go to ${name}`}
      onClick={onClick}
    >
      {kind === "board" && <BoardIcon size={16} />}
      {kind === "agent" && agentState && <StateMark state={agentState} size={10} />}
      {kind === "folder" && <FolderIcon size={16} />}
      <span className="serif slim-tab-name">{name}</span>
      {effectiveSub && <span className="slim-tab-sub">{effectiveSub}</span>}
    </button>
  );
}
