import type { PublicAgentState } from "../api/types";

interface StateMarkProps {
  state: PublicAgentState;
  size?: number;
}

/**
 * Shape-and-colour-distinct agent state marks for the 4 SPEC.md states:
 * - working: filled amber dot
 * - idle: short horizontal dash in --ink3
 * - paused: quiet || bars in --ink3
 * - failed: × in --fail
 */
export function StateMark({ state, size = 10 }: StateMarkProps) {
  switch (state) {
    case "working":
      return (
        <svg
          width={size}
          height={size}
          viewBox="0 0 10 10"
          aria-hidden="true"
          style={{ flex: "none" }}
        >
          <circle cx="5" cy="5" r="4.5" fill="var(--amber)" />
        </svg>
      );
    case "idle":
      return (
        <svg
          width={size}
          height={size}
          viewBox="0 0 10 10"
          aria-hidden="true"
          style={{ flex: "none" }}
        >
          <path
            d="M1.5 5h7"
            stroke="var(--ink3)"
            strokeWidth="1.8"
            strokeLinecap="round"
          />
        </svg>
      );
    case "paused":
      return (
        <svg
          width={size}
          height={size}
          viewBox="0 0 10 10"
          aria-hidden="true"
          style={{ flex: "none" }}
        >
          <path
            d="M3.2 2v6M6.8 2v6"
            stroke="var(--ink3)"
            strokeWidth="1.7"
            strokeLinecap="round"
          />
        </svg>
      );
    case "failed":
      return (
        <svg
          width={size}
          height={size}
          viewBox="0 0 10 10"
          aria-hidden="true"
          style={{ flex: "none" }}
        >
          <path
            d="M2 2l6 6M8 2L2 8"
            stroke="var(--fail)"
            strokeWidth="1.8"
            strokeLinecap="round"
          />
        </svg>
      );
  }
}

export function getStateLabel(state: PublicAgentState): string {
  switch (state) {
    case "working":
      return "Working";
    case "idle":
      return "Idle";
    case "paused":
      return "Paused";
    case "failed":
      return "Failed";
  }
}

export function getStateLabelColor(state: PublicAgentState): string {
  switch (state) {
    case "working":
      return "var(--amberink)";
    case "idle":
      return "var(--ink2)";
    case "paused":
      return "var(--ink3)";
    case "failed":
      return "var(--fail)";
  }
}
