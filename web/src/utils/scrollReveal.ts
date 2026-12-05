import { useCallback, useEffect, useRef } from "react";

const SCROLL_HIDE_DELAY_MS = 800;

/**
 * Adds `.is-scrolling` to a scrollable DOM element while it scrolls,
 * removing it 800 ms after scrolling stops (matching `design/tokens.css`).
 */
export function useScrollReveal<T extends HTMLElement = HTMLDivElement>() {
  const timerRef = useRef<number | null>(null);
  const elRef = useRef<T | null>(null);

  const onScroll = useCallback(() => {
    const el = elRef.current;
    if (!el) return;
    if (!el.classList.contains("is-scrolling")) {
      el.classList.add("is-scrolling");
    }
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    timerRef.current = window.setTimeout(() => {
      elRef.current?.classList.remove("is-scrolling");
      timerRef.current = null;
    }, SCROLL_HIDE_DELAY_MS);
  }, []);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  return { ref: elRef, onScroll };
}

/**
 * Imperative helper for scroll containers managed via external refs.
 */
export function attachScrollReveal(el: HTMLElement | null): () => void {
  if (!el) return () => {};
  let timer: number | null = null;
  const handler = () => {
    if (!el.classList.contains("is-scrolling")) {
      el.classList.add("is-scrolling");
    }
    if (timer !== null) window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      el.classList.remove("is-scrolling");
      timer = null;
    }, SCROLL_HIDE_DELAY_MS);
  };
  el.addEventListener("scroll", handler, { passive: true });
  return () => {
    el.removeEventListener("scroll", handler);
    if (timer !== null) window.clearTimeout(timer);
    el.classList.remove("is-scrolling");
  };
}
