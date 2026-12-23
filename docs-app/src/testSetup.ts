import "@testing-library/jest-dom";
import { beforeAll } from "vitest";
import { getExplorerHighlighter } from "./utils/highlighter";

beforeAll(async () => {
  await getExplorerHighlighter();
});

// Clean jsdom mocks for `@xyflow/react` and theme detection
class ResizeObserverMock {
  private callback: ResizeObserverCallback;

  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
  }

  observe(target: Element) {
    this.callback(
      [
        {
          target,
          contentRect: {
            width: 1000,
            height: 640,
            top: 0,
            left: 0,
            bottom: 640,
            right: 1000,
            x: 0,
            y: 0,
            toJSON: () => ({}),
          },
          borderBoxSize: [],
          contentBoxSize: [],
          devicePixelContentBoxSize: [],
        } as ResizeObserverEntry,
      ],
      this,
    );
  }

  unobserve() {}
  disconnect() {}
}

if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = ResizeObserverMock;
}

if (typeof globalThis.DOMMatrixReadOnly === "undefined") {
  class DOMMatrixReadOnlyMock {
    m22 = 1;
    m11 = 1;
    m41 = 0;
    m42 = 0;
  }
  globalThis.DOMMatrixReadOnly =
    DOMMatrixReadOnlyMock as unknown as typeof DOMMatrixReadOnly;
}

if (typeof window !== "undefined" && typeof window.matchMedia !== "function") {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}

// Ensure React Flow containers report non-zero layout dimensions in jsdom
Object.defineProperties(HTMLElement.prototype, {
  offsetHeight: {
    configurable: true,
    get() {
      return Number.parseFloat(this.style?.height || "640") || 640;
    },
  },
  offsetWidth: {
    configurable: true,
    get() {
      return Number.parseFloat(this.style?.width || "1000") || 1000;
    },
  },
});

if (
  typeof SVGElement !== "undefined" &&
  !("getBBox" in SVGElement.prototype)
) {
  (SVGElement.prototype as unknown as { getBBox: () => DOMRect }).getBBox =
    () =>
      ({
        x: 0,
        y: 0,
        width: 100,
        height: 40,
      }) as DOMRect;
}
