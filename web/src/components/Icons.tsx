import type { CSSProperties } from "react";

interface IconProps {
  size?: number;
  className?: string;
  style?: CSSProperties;
}

const baseStyle: CSSProperties = { flex: "none" };

export function GlobeIcon({ size = 14, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <circle cx="8" cy="8" r="5.5" />
      <path d="M2.5 8h11M8 2.5c1.8 1.6 2.6 3.4 2.6 5.5S9.8 11.9 8 13.5M8 2.5C6.2 4.1 5.4 5.9 5.4 8s.8 3.9 2.6 5.5" />
    </svg>
  );
}

export function LockIcon({ size = 14, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <rect x="3.5" y="7" width="9" height="6.5" rx="1.5" />
      <path d="M5.5 7V5a2.5 2.5 0 015 0v2" />
    </svg>
  );
}

export function BellIcon({ size = 17, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M4 11V7.5a4 4 0 018 0V11l1 1.5H3z" />
      <path d="M6.5 14h3" />
    </svg>
  );
}

export function BellOffIcon({ size = 17, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M5.5 4.4A4 4 0 0112 7.5V10" />
      <path d="M4 7.5V11l-1 1.5h8.5" />
      <path d="M6.5 14h3" />
      <path d="M2.5 2.5l11 11" />
    </svg>
  );
}

export function PauseIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M5.5 3.5v9M10.5 3.5v9" />
    </svg>
  );
}

export function PlayIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M5 3.5l7.5 4.5L5 12.5z" />
    </svg>
  );
}

export function StopIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <rect x="3.5" y="3.5" width="9" height="9" rx="1.5" />
    </svg>
  );
}

export function InterruptIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <circle cx="8" cy="8" r="5.5" />
      <path d="M6 6l4 4M10 6l-4 4" />
    </svg>
  );
}

export function RestartIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M3.5 8a4.5 4.5 0 108-2.8" />
      <path d="M11.8 2.5v2.9H8.9" />
    </svg>
  );
}

export function OpenDeskIcon({ size = 14, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M9.5 2.5h4v4M13.5 2.5L8.5 7.5M6.5 3.5h-3v9h9v-3" />
    </svg>
  );
}

export function BackToRowIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M6.5 13.5v-4h-4M9.5 2.5v4h4M6.5 9.5l-4 4M9.5 6.5l4-4" />
    </svg>
  );
}

export function ArrowLeftIcon({ size = 18, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M13 8H3M7 4L3 8l4 4" />
    </svg>
  );
}

export function ArrowRightIcon({ size = 16, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M3 8h9.5M8.5 4l4 4-4 4" />
    </svg>
  );
}

export function ChevronDownIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M4.5 6.5L8 10l3.5-3.5" />
    </svg>
  );
}

export function ChevronUpIcon({ size = 14, className, style }: IconProps) {
  return (
    <ChevronDownIcon
      size={size}
      className={className}
      style={{ transform: "rotate(180deg)", ...style }}
    />
  );
}

export function ChevronRightIcon({ size = 14, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M6.5 4.5L10 8l-3.5 3.5" />
    </svg>
  );
}

export function SearchIcon({ size = 16, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <circle cx="7" cy="7" r="4.25" />
      <path d="M10.2 10.2l3.3 3.3" />
    </svg>
  );
}

export function BoardIcon({ size = 14, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <rect x="2" y="3" width="12" height="2" rx="1" fill="var(--ink2)" />
      <rect x="2" y="7" width="9" height="2" rx="1" fill="var(--ink2)" />
      <rect x="2" y="11" width="11" height="2" rx="1" fill="var(--ink2)" />
    </svg>
  );
}

export function FolderIcon({ size = 14, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, color: "var(--ink2)", ...style }}
    >
      <path d="M2.5 4.5a1 1 0 011-1h3l1.5 1.5h4.5a1 1 0 011 1v6a1 1 0 01-1 1h-9a1 1 0 01-1-1z" />
    </svg>
  );
}

export function FileIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M4 2.5h5l3 3v8H4z" />
      <path d="M9 2.5v3h3" />
    </svg>
  );
}

export function SymlinkIcon({ size = 15, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M6.5 9.5l3-3" />
      <path d="M8.5 4.5h3v3" />
      <path d="M12.5 10.5v2h-9v-9h2" />
    </svg>
  );
}

export function FileCardPageIcon({ style }: { style?: CSSProperties }) {
  return (
    <svg
      width="22"
      height="26"
      viewBox="0 0 22 26"
      aria-hidden="true"
      style={{ ...baseStyle, ...style }}
    >
      <path
        d="M1.5 1.5h13l6 6v17h-19z"
        fill="var(--bg)"
        stroke="var(--ink3)"
        strokeWidth="1"
      />
      <path d="M14.5 1.5v6h6" fill="none" stroke="var(--ink3)" strokeWidth="1" />
      <path
        d="M5 11h10M5 14h12M5 17h8M5 20h11"
        stroke="var(--ink3)"
        strokeWidth="1.2"
      />
    </svg>
  );
}

export function WakeWaveIcon({ style }: { style?: CSSProperties }) {
  return (
    <svg
      width="14"
      height="10"
      viewBox="0 0 14 10"
      aria-hidden="true"
      style={{ ...baseStyle, ...style }}
    >
      <path
        d="M1.5 8.5 A5.5 5.5 0 0 1 12.5 8.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
      />
      <circle cx="7" cy="8.5" r="1.3" fill="currentColor" />
    </svg>
  );
}

export function HarnessMarkIcon({
  isFailure,
  style,
}: {
  isFailure: boolean;
  style?: CSSProperties;
}) {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 18 18"
      aria-hidden="true"
      style={{ ...baseStyle, marginTop: 3, ...style }}
    >
      <path
        d="M2 12 L5 4 L11 2 L16 6 L15 13 L8 16Z"
        fill={isFailure ? "var(--fail)" : "var(--ink3)"}
      />
      <path
        d="M5 4 L9 9 L15 13 M9 9 L8 16"
        fill="none"
        stroke="var(--bg2)"
        strokeWidth="1.2"
      />
    </svg>
  );
}

export function MacMonitorIcon({ size = 14, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <rect x="2.5" y="3" width="11" height="7.5" rx="1" />
      <path d="M6 13.5h4M8 10.5v3" />
    </svg>
  );
}

export function CloseIcon({ size = 16, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M4.5 4.5l7 7M11.5 4.5l-7 7" />
    </svg>
  );
}

export function ReturnKeyIcon({ size = 16, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M13 3.5v4.5a2 2 0 01-2 2H3.5M6.5 7L3.5 10l3 3" />
    </svg>
  );
}

export function MenuIcon({ size = 18, className, style }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={{ ...baseStyle, ...style }}
    >
      <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" />
    </svg>
  );
}
