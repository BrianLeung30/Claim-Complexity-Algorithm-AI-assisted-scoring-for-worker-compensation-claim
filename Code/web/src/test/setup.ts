import "@testing-library/jest-dom/vitest";
import { cleanup, configure } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// Lazy-loaded pages (Insights) can take several seconds to import when the whole suite runs in
// parallel on a laptop. Waits only last this long when something is still loading.
configure({ asyncUtilTimeout: 10000 });

// Charts measure their container; jsdom has no ResizeObserver.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver ??= ResizeObserverStub as unknown as typeof ResizeObserver;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.location.hash = "";
});
