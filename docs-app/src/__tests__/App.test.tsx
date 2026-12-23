import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";
import { createFixtureExplorerData } from "./fixtures";

describe("App shell", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState(null, "", "/");
    document.documentElement.dataset.theme = "";
  });

  afterEach(() => {
    cleanup();
  });

  it("navigates across all 5 live views and syncs URL query parameters", () => {
    const data = createFixtureExplorerData();
    render(<App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />);

    // Default overview tab
    expect(screen.getByTestId("overview-view")).toBeInTheDocument();
    expect(screen.getByText("ForgeCruise 交互式架构与源码浏览器")).toBeInTheDocument();
    expect(screen.getByTestId("extraction-meta-badge")).toHaveTextContent("5 模块");

    // Switch to Architecture tab
    fireEvent.click(screen.getByTestId("nav-tab-architecture"));
    expect(screen.getByTestId("architecture-panorama")).toBeInTheDocument();
    expect(window.location.search).toContain("view=architecture");

    // Switch to Tours tab
    fireEvent.click(screen.getByTestId("nav-tab-tours"));
    expect(screen.getByTestId("tours-theater")).toBeInTheDocument();
    expect(window.location.search).toContain("view=tours");

    // Switch to Real Execution Trace Time-Travel Player
    fireEvent.click(screen.getByTestId("nav-tab-traces"));
    expect(screen.getByTestId("trace-player-view")).toBeInTheDocument();
    expect(window.location.search).toContain("view=traces");

    // Switch to Live Contract, Config & Policy Truth Lab
    fireEvent.click(screen.getByTestId("nav-tab-contracts"));
    expect(screen.getByTestId("policy-lab-view")).toBeInTheDocument();
    expect(window.location.search).toContain("view=contracts");
  });

  it("persists Light/Dark theme toggle to localStorage and document dataset", () => {
    const data = createFixtureExplorerData();
    render(<App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />);

    expect(document.documentElement.dataset.theme).toBe("light");
    expect(window.localStorage.getItem("forgecruise-explorer-theme")).toBe("light");

    fireEvent.click(screen.getByTestId("theme-toggle"));
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(window.localStorage.getItem("forgecruise-explorer-theme")).toBe("dark");

    fireEvent.click(screen.getByTestId("theme-toggle"));
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(window.localStorage.getItem("forgecruise-explorer-theme")).toBe("light");
  });

  it("restores exact deep-link navigation state from URL query string", () => {
    window.history.replaceState(
      null,
      "",
      "/?view=tours&tour=tour-autonomous-loop&step=step-claim-worktree&detail=dd-path-guard",
    );
    const data = createFixtureExplorerData();
    render(<App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />);

    expect(screen.getByTestId("tours-theater")).toBeInTheDocument();
    expect(screen.getByTestId("deep-dive-body-dd-path-guard")).toBeInTheDocument();
  });

  it("opens and closes Global Command Palette via button and Cmd+K / Ctrl+K shortcuts", () => {
    const data = createFixtureExplorerData();
    render(<App initialData={data} initialMeta={{ repoRoot: "", mode: "static" }} />);

    expect(screen.queryByTestId("command-palette-modal")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("cmdk-trigger"));
    expect(screen.getByTestId("command-palette-modal")).toBeInTheDocument();

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("command-palette-modal")).not.toBeInTheDocument();

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(screen.getByTestId("command-palette-modal")).toBeInTheDocument();

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(screen.queryByTestId("command-palette-modal")).not.toBeInTheDocument();
  });
});
