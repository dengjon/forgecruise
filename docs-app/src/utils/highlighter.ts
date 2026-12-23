/**
 * Fine-grained Shiki syntax highlighter using `shiki/core` + pure JS regex engine.
 * Bundles strictly the 6 languages needed by ForgeCruise Explorer:
 * `python`, `typescript`, `tsx`, `yaml`, `bash`, `markdown`.
 */

import {
  createHighlighterCore,
  type HighlighterCore,
  type ThemedToken,
} from "shiki/core";
import { createJavaScriptRegexEngine } from "shiki/engine/javascript";
import langBash from "shiki/langs/bash.mjs";
import langMarkdown from "shiki/langs/markdown.mjs";
import langPython from "shiki/langs/python.mjs";
import langTsx from "shiki/langs/tsx.mjs";
import langTypescript from "shiki/langs/typescript.mjs";
import langYaml from "shiki/langs/yaml.mjs";
import themeDark from "shiki/themes/github-dark.mjs";
import themeLight from "shiki/themes/github-light.mjs";
import type {
  SupportedHighlightLanguage,
  ThemeMode,
} from "../types/explorer";

let highlighterPromise: Promise<HighlighterCore> | null = null;
let cachedHighlighter: HighlighterCore | null = null;

export function getExplorerHighlighter(): Promise<HighlighterCore> {
  if (cachedHighlighter) {
    return Promise.resolve(cachedHighlighter);
  }
  if (!highlighterPromise) {
    highlighterPromise = createHighlighterCore({
      themes: [themeLight, themeDark],
      langs: [
        langPython,
        langTypescript,
        langTsx,
        langYaml,
        langBash,
        langMarkdown,
      ],
      engine: createJavaScriptRegexEngine(),
    }).then((instance) => {
      cachedHighlighter = instance;
      return instance;
    });
  }
  return highlighterPromise;
}

export function normalizeHighlightLang(
  rawLang: string | undefined,
): SupportedHighlightLanguage {
  const lowered = (rawLang ?? "").trim().toLowerCase();
  switch (lowered) {
    case "py":
    case "python":
      return "python";
    case "ts":
    case "typescript":
      return "typescript";
    case "tsx":
      return "tsx";
    case "yml":
    case "yaml":
      return "yaml";
    case "sh":
    case "shell":
    case "bash":
      return "bash";
    case "md":
    case "markdown":
      return "markdown";
    default:
      return "python";
  }
}

export function tokenizeSourceSync(
  code: string,
  language: string,
  theme: ThemeMode,
): ThemedToken[][] | null {
  if (!cachedHighlighter) return null;
  const lang = normalizeHighlightLang(language);
  const shikiTheme = theme === "dark" ? "github-dark" : "github-light";
  const result = cachedHighlighter.codeToTokens(code, {
    lang,
    theme: shikiTheme,
  });
  return result.tokens;
}

export async function tokenizeSource(
  code: string,
  language: string,
  theme: ThemeMode,
): Promise<ThemedToken[][]> {
  const highlighter = await getExplorerHighlighter();
  const lang = normalizeHighlightLang(language);
  const shikiTheme = theme === "dark" ? "github-dark" : "github-light";
  const result = highlighter.codeToTokens(code, {
    lang,
    theme: shikiTheme,
  });
  return result.tokens;
}
