import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { SafeMarkdown } from "../utils/markdown";
import {
  buildSearchFromState,
  DEFAULT_URL_STATE,
  parseUrlState,
} from "../utils/urlState";

describe("urlState codec", () => {
  it("parses and serializes explorer query params cleanly", () => {
    const parsed = parseUrlState(
      "?view=tours&tour=tour-a&step=step-b&detail=dd-c&module=forgecruise/engine.py&zoom=graph",
    );
    expect(parsed).toEqual({
      view: "tours",
      tour: "tour-a",
      step: "step-b",
      detail: "dd-c",
      module: "forgecruise/engine.py",
      zoom: "graph",
    });

    const rebuilt = buildSearchFromState(parsed);
    expect(parseUrlState(rebuilt)).toEqual(parsed);
    expect(buildSearchFromState(DEFAULT_URL_STATE)).toBe("");
  });

  it("falls back safely on invalid view or zoom values", () => {
    const parsed = parseUrlState("?view=unknown&zoom=invalid");
    expect(parsed.view).toBe("overview");
    expect(parsed.zoom).toBe("panorama");
  });
});

describe("SafeMarkdown", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders headings, tables, blockquotes, lists, and fenced code blocks without XSS", () => {
    const sample = [
      "# 核心说明",
      "",
      "> 关键提示：使用 **只读视图** 与 `forgecruise run`。",
      "",
      "| 列一 | 列二 |",
      "| --- | --- |",
      "| 值A | 值B |",
      "",
      "[危险链接](javascript:alert(1)) 与 [安全链接](https://example.com)",
      "",
      "```python",
      "x = 1",
      "```",
    ].join("\n");

    render(<SafeMarkdown markdown={sample} />);
    expect(screen.getByRole("heading", { name: "核心说明" })).toBeInTheDocument();
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText("值A")).toBeInTheDocument();
    expect(screen.getByText("x = 1")).toBeInTheDocument();

    // Unsafe javascript: link is rendered as inert span, NOT <a>
    expect(screen.queryByRole("link", { name: "危险链接" })).not.toBeInTheDocument();
    expect(screen.getByText("危险链接")).toBeInTheDocument();

    // Safe https link is rendered properly
    const safeLink = screen.getByRole("link", { name: "安全链接" });
    expect(safeLink).toHaveAttribute("href", "https://example.com");
  });
});
