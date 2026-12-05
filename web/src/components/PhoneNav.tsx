import type { StripPanelMeta } from "./PositionStrip";
import { ArrowLeftIcon, ArrowRightIcon } from "./Icons";
import { StateMark } from "./StateMark";

function shortName(panel: StripPanelMeta): string {
  if (panel.kind === "board") return "Board";
  if (panel.kind === "folder") return "Folder";
  return panel.name;
}

interface PhoneTabsProps {
  panels: StripPanelMeta[];
  activeIndex: number;
  onSelect: (index: number) => void;
}

/** Phone: one tab per panel (Board, each agent with its state mark, Folder). */
export function PhoneTabs({ panels, activeIndex, onSelect }: PhoneTabsProps) {
  return (
    <nav className="phone-tabs" aria-label="Panels">
      {panels.map((panel, i) => (
        <button
          key={panel.id}
          type="button"
          className="phone-tab"
          aria-current={i === activeIndex ? "true" : undefined}
          onClick={() => onSelect(i)}
        >
          {panel.kind === "agent" && panel.agentState && (
            <StateMark state={panel.agentState} size={9} />
          )}
          {shortName(panel)}
        </button>
      ))}
    </nav>
  );
}

interface PhoneSwipeBarProps {
  panels: StripPanelMeta[];
  activeIndex: number;
  onSelect: (index: number) => void;
}

/** Phone: "← Board · Swipe sideways · 2 of 5 · cedar →" under the cards. */
export function PhoneSwipeBar({ panels, activeIndex, onSelect }: PhoneSwipeBarProps) {
  const prev = activeIndex > 0 ? panels[activeIndex - 1] : null;
  const next = activeIndex < panels.length - 1 ? panels[activeIndex + 1] : null;
  return (
    <div className="phone-swipe-bar">
      <span className="phone-swipe-side">
        {prev && (
          <button
            type="button"
            className="phone-swipe-btn"
            aria-label={`Go to ${shortName(prev)}`}
            onClick={() => onSelect(activeIndex - 1)}
          >
            <ArrowLeftIcon size={14} />
            {shortName(prev)}
          </button>
        )}
      </span>
      <span className="phone-swipe-hint">
        Swipe sideways · {activeIndex + 1} of {panels.length}
      </span>
      <span className="phone-swipe-side is-end">
        {next && (
          <button
            type="button"
            className="phone-swipe-btn"
            aria-label={`Go to ${shortName(next)}`}
            onClick={() => onSelect(activeIndex + 1)}
          >
            {shortName(next)}
            <ArrowRightIcon size={14} />
          </button>
        )}
      </span>
    </div>
  );
}
