import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { SafeMarkdown } from "../utils/markdown";
import {
  buildSearchFromState,
  DEFAULT_URL_STATE,
  parseUrlState,
} from "../utils/urlState";

describe("urlState codec", () => {
  it("parses and serializes all explorer query params including runtime, focus, and loop cleanly", () => {
    const parsed = parseUrlState(
      "?view=traces&tour=tour-a&step=step-b&detail=dd-c&module=forgecruise/engine.py&zoom=graph&runtime=bridge&focus=neighborhood&loop=loop-2&trace=trace-human-gates&cursor=5&lab=api&policy=poc",
    );
    expect(parsed).toEqual({
      view: "traces",
      tour: "tour-a",
      step: "step-b",
      detail: "dd-c",
      module: "forgecruise/engine.py",
      zoom: "graph",
      runtime: "bridge",
      focus: "neighborhood",
      loop: "loop-2",
      trace: "trace-human-gates",
      cursor: 5,
      lab: "api",
      policy: "poc",
    });

    const rebuilt = buildSearchFromState(parsed);
    expect(parseUrlState(rebuilt)).toEqual(parsed);
    expect(buildSearchFromState(DEFAULT_URL_STATE)).toBe("");

    // Accepts 1hop alias for focus
    expect(parseUrlState("?focus=1hop").focus).toBe("neighborhood");
  });

  it("falls back safely on invalid view, zoom, runtime, focus, loop, cursor, lab, or policy values", () => {
    const parsed = parseUrlState(
      "?view=unknown&zoom=invalid&runtime=rust&focus=bad&loop=loop-99&cursor=-3&lab=bad&policy=nope",
    );
    expect(parsed.view).toBe("overview");
    expect(parsed.zoom).toBe("panorama");
    expect(parsed.runtime).toBe("python");
    expect(parsed.focus).toBe("swimlane");
    expect(parsed.loop).toBe("");
    expect(parsed.cursor).toBeNull();
    expect(parsed.lab).toBe("configs");
    expect(parsed.policy).toBe("gates");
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
    expect(
      screen.queryByRole("link", { name: "危险链接" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("危险链接")).toBeInTheDocument();

    // Safe https link is rendered properly
    const safeLink = screen.getByRole("link", { name: "安全链接" });
    expect(safeLink).toHaveAttribute("href", "https://example.com");
  });
});
