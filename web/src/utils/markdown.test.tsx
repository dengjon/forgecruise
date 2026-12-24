import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { countChecklistItems, MarkdownContent } from "./markdown";

describe("MarkdownContent security and GFM rendering", () => {
  it("blocks raw HTML, script tags, event attributes, and unsafe URL schemes in links and images", () => {
    const malicious = [
      "<script>window.__xss = 1</script>",
      '<img src="x" onerror="alert(1)" />',
      '<svg onload="alert(1)"></svg>',
      '<a href="javascript:alert(1)" onclick="alert(2)">Raw Anchor</a>',
      "",
      "[Lower JS](javascript:alert(1))",
      "[Mixed JS](JaVaScRiPt:alert(1))",
      "[Entity Dec](&#106;avascript:alert(1))",
      "[Entity Hex](&#x6a;avascript:alert(1))",
      "[Data Link](data:text/html,<script>alert(1)</script>)",
      "[VBScript](vbscript:msgbox(1))",
      "[Control Char](java\tscript:alert(1))",
      "[Safe HTTPS](https://docs.example.com/guide?a=1)",
      "",
      "![Tracker Pixel](https://tracker.example.com/pixel.png)",
      "![XSS Img](javascript:alert(1))",
      "![Data Img](data:image/svg+xml;base64,PHN2Zz4=)",
    ].join("\n");

    const { container } = render(<MarkdownContent markdown={malicious} />);

    // Zero raw script, img, svg, or inline event handlers in rendered DOM
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("svg")).toBeNull();
    for (const el of Array.from(container.querySelectorAll("*"))) {
      for (const attr of Array.from(el.attributes)) {
        expect(attr.name.toLowerCase().startsWith("on")).toBe(false);
      }
    }

    // Unsafe links never render as <a>
    for (const label of [
      "Lower JS",
      "Mixed JS",
      "Entity Dec",
      "Entity Hex",
      "Data Link",
      "VBScript",
      "Control Char",
    ]) {
      expect(screen.queryByRole("link", { name: label })).toBeNull();
    }

    // Safe https link renders with safe rel/target
    const safeLink = screen.getByRole("link", { name: "Safe HTTPS" });
    expect(safeLink).toHaveAttribute(
      "href",
      "https://docs.example.com/guide?a=1",
    );
    expect(safeLink).toHaveAttribute("rel", "noopener noreferrer");

    // Remote image does NOT auto-fetch via <img>; exposes explicit clickable link instead
    const imgLink = screen.getByRole("link", {
      name: "[image: Tracker Pixel]",
    });
    expect(imgLink).toHaveAttribute(
      "href",
      "https://tracker.example.com/pixel.png",
    );

    // Unsafe image schemes render as blocked text spans
    expect(screen.getByText("[blocked image: XSS Img]")).toBeInTheDocument();
    expect(screen.getByText("[blocked image: Data Img]")).toBeInTheDocument();
  });

  it("renders GFM tables, nested lists, checklists, fences, C# headings, and snake_case identifiers accurately", () => {
    const md = [
      "## C# Interop & `snake_case_helper`",
      "",
      "Plain identifier foo_bar_baz and max_autofix_rounds stay intact.",
      "",
      "| Column A | Column B |",
      "| --- | --- |",
      "| alpha_one | beta_two |",
      "",
      "- Parent item",
      "  - Nested child item",
      "",
      "- [x] Verify snake_case_value",
      "- [ ] Complete nested checklist",
      "",
      "```md",
      "- [ ] Checklist inside fenced code must not be counted",
      "```",
    ].join("\n");

    expect(countChecklistItems(md)).toEqual({ total: 2, checked: 1 });

    const { container } = render(<MarkdownContent markdown={md} />);

    // Heading preserves C# without stripping trailing #
    const heading = screen.getByRole("heading", { level: 2 });
    expect(heading.textContent).toContain("C# Interop");

    // Intraword underscores are NOT converted into <em>
    expect(container.querySelector("em")).toBeNull();
    expect(
      screen.getByText(
        "Plain identifier foo_bar_baz and max_autofix_rounds stay intact.",
      ),
    ).toBeInTheDocument();

    // GFM table renders real table cells
    const table = container.querySelector("table");
    expect(table).not.toBeNull();
    expect(screen.getByText("alpha_one")).toBeInTheDocument();
    expect(screen.getByText("beta_two")).toBeInTheDocument();

    // Nested list renders nested <ul>
    expect(container.querySelectorAll("ul ul").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("Nested child item")).toBeInTheDocument();

    // Checklist summary excludes fenced code block item
    expect(screen.getByText("1/2 completed")).toBeInTheDocument();
  });
});
