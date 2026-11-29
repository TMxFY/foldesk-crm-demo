import { neutralTheme } from "@astryxdesign/theme-neutral/built";
import type { ThemeMode } from "./types";

const SANS_STACK = "'Inter', -apple-system, BlinkMacSystemFont, 'SF Pro Text', sans-serif";
const MONO_STACK = "'JetBrains Mono', ui-monospace, 'SF Mono', Menlo, monospace";

export const softugcThemeDark = {
  ...neutralTheme,
  tokens: {
    ...neutralTheme.tokens,
    "--font-family-body": SANS_STACK,
    "--font-family-heading": SANS_STACK,
    "--font-family-code": MONO_STACK,
    "--color-background-body": "#0A0B0E",
    "--color-background-surface": "#121318",
    "--color-background-card": "#1B1D24",
    "--color-background-popover": "rgba(24, 26, 32, 0.94)",
    "--color-background-muted": "#1B1D24",
    "--color-border": "rgba(255, 255, 255, 0.06)",
    "--color-border-emphasized": "rgba(255, 255, 255, 0.11)",
    "--color-text-primary": "#F5F6FA",
    "--color-text-secondary": "#9A9FAA",
    "--color-info": "#1E7CF5",
    "--color-accent": "#1E7CF5",
    "--color-on-accent": "#FFFFFF",
    "--shadow-low": "0 8px 28px rgba(0, 0, 0, 0.36)",
    "--shadow-med":
      "0 20px 50px rgba(0, 0, 0, 0.55), 0 0 0 0.5px rgba(255, 255, 255, 0.11)",
  },
};

export const softugcThemeLight = {
  ...neutralTheme,
  tokens: {
    ...neutralTheme.tokens,
    "--font-family-body": SANS_STACK,
    "--font-family-heading": SANS_STACK,
    "--font-family-code": MONO_STACK,
    "--color-background-body": "#F5F5F7",
    "--color-background-surface": "#FFFFFF",
    "--color-background-card": "#FFFFFF",
    "--color-background-popover": "rgba(255, 255, 255, 0.94)",
    "--color-background-muted": "rgba(0, 0, 0, 0.04)",
    "--color-border": "#ECECEF",
    "--color-border-emphasized": "rgba(0, 0, 0, 0.11)",
    "--color-text-primary": "#1D1D1F",
    "--color-text-secondary": "#6E6E73",
    "--color-info": "#007AFF",
    "--color-accent": "#007AFF",
    "--color-on-accent": "#FFFFFF",
    "--shadow-low": "0 4px 18px rgba(0, 0, 0, 0.06), 0 0 0 0.5px rgba(0, 0, 0, 0.07)",
    "--shadow-med":
      "0 18px 44px rgba(0, 0, 0, 0.14), 0 0 0 0.5px rgba(0, 0, 0, 0.09)",
  },
};

export const softugcTheme = softugcThemeDark;

export function getSoftugcTheme(mode: ThemeMode = "dark") {
  return mode === "light" ? softugcThemeLight : softugcThemeDark;
}

/** Backward-compatible export alias until all components switch to softugcTheme */
export const foldeskTheme = softugcThemeDark;
