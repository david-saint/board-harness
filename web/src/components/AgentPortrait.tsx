import { useState } from "react";
import { AGENT_NAME_POOL } from "../api/types";

interface AgentPortraitProps {
  name: string;
  working: boolean;
  size?: "row" | "focus";
}

/**
 * Renders one of the 49 halftone agent portraits via `<img src="/illustrations/${name}.svg" />`
 * so each SVG's internal `#htD`/`#htA`/`#spotg` filter IDs remain cleanly isolated.
 *
 * When not `working`, applies the single SVG color-matrix filter `#bh-idle-portrait`
 * to hide the amber `.glow` sun disc while keeping the `#3b342c` ink halftone at full fidelity.
 */
export function AgentPortrait({
  name,
  working,
  size = "row",
}: AgentPortraitProps) {
  const [errored, setErrored] = useState(false);
  const safeName = name.toLowerCase();
  const hasIllustration = !errored && AGENT_NAME_POOL.has(safeName);

  return (
    <div
      className={`agent-portrait-wrap${size === "focus" ? " size-focus" : ""}`}
    >
      {hasIllustration ? (
        <img
          src={`/illustrations/${safeName}.svg`}
          alt={`${name} portrait${working ? ", working" : ""}`}
          className={`agent-portrait-img${working ? "" : " is-quiet"}`}
          draggable={false}
          onError={() => setErrored(true)}
        />
      ) : (
        <div
          className="agent-portrait-fallback"
          role="img"
          aria-label={`${name} portrait placeholder`}
        />
      )}
    </div>
  );
}
