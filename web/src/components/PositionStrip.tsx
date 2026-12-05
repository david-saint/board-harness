import type { PublicAgentState } from "../api/types";
import {
  ArrowLeftIcon,
  ArrowRightIcon,
  BoardIcon,
  FolderIcon,
} from "./Icons";
import { StateMark } from "./StateMark";

export interface StripPanelMeta {
  id: string;
  kind: "board" | "agent" | "folder";
  name: string;
  width: number;
  offset: number;
  subtitle: string;
  agentState?: PublicAgentState;
}

interface PositionStripProps {
  panels: StripPanelMeta[];
  totalWidth: number;
  viewportLeftPct: number;
  viewportWidthPct: number;
  isFocusMode: boolean;
  activePanelId: string;
  canMoveLeft: boolean;
  canMoveRight: boolean;
  onMoveLeft: () => void;
  onMoveRight: () => void;
  onSelectPanel: (panelId: string) => void;
}

export function PositionStrip({
  panels,
  totalWidth,
  viewportLeftPct,
  viewportWidthPct,
  isFocusMode,
  activePanelId,
  canMoveLeft,
  canMoveRight,
  onMoveLeft,
  onMoveRight,
  onSelectPanel,
}: PositionStripProps) {
  const gridTemplateColumns = panels.map((p) => `${p.width}fr`).join(" ");
  const clampedLeft = Math.max(0, Math.min(100, viewportLeftPct));
  const clampedWidth = Math.max(
    0,
    Math.min(100 - clampedLeft, viewportWidthPct),
  );

  return (
    <nav
      className="position-strip"
      aria-label="Where you are along the row"
      data-total-width={totalWidth}
    >
      <button
        type="button"
        className="strip-arrow"
        aria-label="Move left along the row"
        disabled={!canMoveLeft}
        onClick={onMoveLeft}
      >
        <ArrowLeftIcon size={18} />
      </button>

      <div className="strip-track">
        <div className="strip-grid" style={{ gridTemplateColumns }}>
          <div
            aria-hidden="true"
            className={`strip-viewport-sheet${isFocusMode ? " is-snapped" : ""}`}
            style={{
              left: `${clampedLeft.toFixed(3)}%`,
              width: `${clampedWidth.toFixed(3)}%`,
            }}
          >
            <span className="strip-viewport-thumb" />
          </div>

          {panels.map((panel) => {
            const isCurrent = panel.id === activePanelId;
            return (
              <button
                key={panel.id}
                type="button"
                className="strip-segment"
                aria-current={isCurrent ? "true" : undefined}
                onClick={() => onSelectPanel(panel.id)}
              >
                <span className="strip-segment-head">
                  {panel.kind === "board" && <BoardIcon size={14} />}
                  {panel.kind === "agent" && panel.agentState && (
                    <StateMark state={panel.agentState} size={9} />
                  )}
                  {panel.kind === "folder" && <FolderIcon size={14} />}
                  <span>{panel.name}</span>
                </span>
                <span className="strip-segment-sub">{panel.subtitle}</span>
              </button>
            );
          })}
        </div>
      </div>

      <button
        type="button"
        className="strip-arrow"
        aria-label="Move right along the row"
        disabled={!canMoveRight}
        onClick={onMoveRight}
      >
        <ArrowRightIcon size={18} />
      </button>

      {!isFocusMode && (
        <p className="strip-hint">
          Scroll sideways,
          <br />
          or press ← →
        </p>
      )}
    </nav>
  );
}
