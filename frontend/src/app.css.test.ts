import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const css = readFileSync(new URL("./app.css", import.meta.url), "utf8");
const theme = css.slice(css.indexOf("@theme {"), css.indexOf("}", css.indexOf("@theme {")));
const declared = Object.fromEntries([...theme.matchAll(/--([\w-]+):\s*([^;]+);/g)].map((m) => [m[1], m[2].trim()]));

const design = readFileSync(new URL("../../docs/design/proposals/redesign/mockups/redesign.css", import.meta.url), "utf8");
const designed = Object.fromEntries([...design.slice(0, design.indexOf(";container-type")).matchAll(/--([\w-]+):(#[0-9a-f]+)/g)].map((m) => [m[1], m[2]]));

const DESIGN_NAMES: Record<string, string> = {
  bg: "color-bg", card: "color-card", raised: "color-raised", line: "color-line", ink: "color-ink", mut: "color-muted", brand: "color-brand", "on-brand": "color-on-brand",
  route: "color-route", hold: "color-hold", holdbg: "color-hold-bg", holdline: "color-hold-line", ok: "color-ok", okbg: "color-ok-bg", off: "color-off",
};

const ALIASES = {
  "color-canvas": "var(--color-bg)",
  "color-rail": "var(--color-card)",
  "color-surface": "var(--color-card)",
  "color-ink-muted": "var(--color-muted)",
  "color-line-strong": "var(--color-line)",
  "color-accent": "var(--color-brand)",
  "color-accent-ink": "var(--color-on-brand)",
  "color-warn": "var(--color-hold)",
  "color-warn-bg": "var(--color-hold-bg)",
};

const KEPT_FROM_16 = { "color-danger": "#f08a84", "color-danger-bg": "#3a1a1a" };

describe("the theme", () => {
  it("holds exactly the colour tokens of the approved redesign, the old names as aliases of them, and the danger pair the redesign does not draw", () => {
    const colours = Object.fromEntries(Object.entries(declared).filter(([name]) => name.startsWith("color-")));
    expect(Object.keys(designed).sort()).toEqual(Object.keys(DESIGN_NAMES).sort());
    const expected = { ...Object.fromEntries(Object.entries(designed).map(([name, value]) => [DESIGN_NAMES[name], value])), ...ALIASES, ...KEPT_FROM_16 };
    expect(colours).toEqual(expected);
  });

  it("draws borders and empty stops at 3:1 against the card, the page and the raised surface (WCAG 1.4.11)", () => {
    const luminance = (hex: string) => {
      const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const ratio = (a: string, b: string) => (Math.max(luminance(a), luminance(b)) + 0.05) / (Math.min(luminance(a), luminance(b)) + 0.05);
    for (const stroke of ["color-line", "color-off"]) {
      for (const ground of ["color-card", "color-bg", "color-raised"]) expect(ratio(declared[stroke], declared[ground]), `${stroke} on ${ground}`).toBeGreaterThanOrEqual(3);
    }
  });

  it("loads Archivo with its width axis from the build, never from Google", () => {
    const main = readFileSync(new URL("./main.ts", import.meta.url), "utf8");
    const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
    expect(main).toContain('import "@fontsource-variable/archivo/wdth.css";');
    expect(`${main}${page}${css}`).not.toMatch(/fonts\.(googleapis|gstatic)\.com/);
  });

  it("respects a request for reduced motion", () => {
    expect(css).toMatch(/@media \(prefers-reduced-motion: reduce\)/);
  });

  it("is dark only", () => {
    expect(css).toMatch(/:root\s*{\s*color-scheme:\s*dark;\s*}/);
    expect(css).not.toContain("prefers-color-scheme");
  });

  it("keeps no placeholder token or marker", () => {
    expect(css).not.toContain("placeholder");
    expect(css).not.toContain("--design");
  });

  it("names the fonts, the spacing unit and the radii of the design", () => {
    expect(declared["font-sans"]).toMatch(/^"Archivo Variable", system-ui/);
    expect(declared["font-mono"]).toContain("ui-monospace");
    expect(declared["spacing"]).toBe("0.25rem");
    expect(["radius-sm", "radius-md", "radius-lg"].map((name) => declared[name])).toEqual(["0.25rem", "0.5rem", "0.75rem"]);
  });
});
