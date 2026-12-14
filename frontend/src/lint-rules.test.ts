import { fileURLToPath } from "node:url";
import { ESLint } from "eslint";
import { describe, expect, it } from "vitest";

const root = fileURLToPath(new URL("../..", import.meta.url));
const eslint = new ESLint({ cwd: root, overrideConfigFile: `${root}frontend/eslint.config.js` });

async function flagged(code: string, file = "frontend/src/lib/example.ts"): Promise<string[]> {
  const [result] = await eslint.lintText(code, { filePath: `${root}${file}` });
  return result.messages.map((m) => m.ruleId ?? `parse error: ${m.message}`);
}

describe("no fetch() outside lib/api.ts", () => {
  it("flags fetch, window.fetch and globalThis.fetch", async () => {
    expect(await flagged('export const r = fetch("/api/x");')).toEqual(["no-restricted-syntax"]);
    expect(await flagged('export const r = window.fetch("/api/x");')).toEqual(["no-restricted-syntax"]);
    expect(await flagged('export const r = globalThis.fetch("/api/x");')).toEqual(["no-restricted-syntax"]);
  });
  it("flags it in a component's script too", async () => {
    expect(await flagged('<script lang="ts">\n  fetch("/api/x");\n</script>\n', "frontend/src/Example.svelte")).toEqual(["no-restricted-syntax"]);
  });
  it("leaves api() and apiCall() alone, and lib/api.ts itself", async () => {
    expect(await flagged('import { api } from "./api";\nexport const r = api("/api/x");')).toEqual([]);
    expect(await flagged('import { apiCall } from "./contract";\nexport const r = apiCall<"GET /api/me">("/api/me");')).toEqual([]);
    expect(await flagged('export const r = fetch("/api/x");', "frontend/src/lib/api.ts")).toEqual([]);
  });
});

describe("a Loader takes its abort signal", () => {
  const rule = "darkroom/loader-signal";
  it("flags a callback without the signal, in a component too", async () => {
    expect(await flagged('import { Loader } from "./loader.svelte";\nexport const l = new Loader(() => Promise.resolve(1));')).toEqual([rule]);
    expect(await flagged('<script lang="ts">\n  import { Loader } from "$lib/loader.svelte";\n  const l = new Loader<number>(async () => 1);\n  void l;\n</script>\n', "frontend/src/Example.svelte")).toEqual([rule]);
  });
  it("flags a named function passed as the callback, since the rule can't see what it does with the signal", async () => {
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { load } from "./load";\nexport const l = new Loader(load);')).toEqual([rule]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { pages } from "./load";\nexport const l = new Loader(pages.load);')).toEqual([rule]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nexport const l = new Loader();')).toEqual([rule]);
  });
  it("flags a callback that takes the signal but never passes it on", async () => {
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { load } from "./load";\nexport const l = new Loader((signal) => load("/api/x"));')).toEqual([rule, "@typescript-eslint/no-unused-vars"]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nexport const l = new Loader((signal) => Promise.resolve(signal.aborted));')).toEqual([rule]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { load } from "./load";\nexport const l = new Loader(async (_signal) => load("/api/x"));')).toEqual([rule]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { load } from "./load";\nexport const l = new Loader(({ aborted }) => load("/api/x", { aborted }));')).toEqual([rule]);
    expect(await flagged('<script lang="ts">\n  import { Loader } from "$lib/loader.svelte";\n  import { load } from "$lib/load";\n  const l = new Loader((signal: AbortSignal) => load(String(signal.reason)));\n  void l;\n</script>\n', "frontend/src/Example.svelte")).toEqual([rule]);
  });
  it("leaves a callback that passes the signal to a call, as an argument or in its options, and the Loader's own tests", async () => {
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { load } from "./load";\nexport const l = new Loader((signal) => load("/api/x", { signal }));')).toEqual([]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { load } from "./load";\nexport const l = new Loader<number>(async function (signal: AbortSignal) {\n  return load("/api/x", signal);\n});')).toEqual([]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nimport { load } from "./load";\nexport const l = new Loader(async (signal) => ({ n: await load("/api/x", { failed: "x", signal: signal }) }));')).toEqual([]);
    expect(await flagged('<script lang="ts">\n  import { Loader } from "$lib/loader.svelte";\n  import { load } from "$lib/load";\n  const l = new Loader<number>((signal) => load("/api/x", { signal }), () => {});\n  void l;\n</script>\n', "frontend/src/Example.svelte")).toEqual([]);
    expect(await flagged('import { Loader } from "./loader.svelte";\nexport const l = new Loader(() => Promise.resolve(1));', "frontend/src/lib/loader.svelte.test.ts")).toEqual([]);
  });
});

describe("no comments", () => {
  it("flags line and block comments, in a component too", async () => {
    expect(await flagged("// says what the next line does\nexport const n = 1;")).toEqual(["darkroom/no-comments"]);
    expect(await flagged("export const n = 1; /* trailing */")).toEqual(["darkroom/no-comments"]);
    expect(await flagged('<script lang="ts">\n  // a note\n  export const n = 1;\n</script>\n', "frontend/src/Example.svelte")).toEqual(["darkroom/no-comments"]);
    expect(await flagged("// a note\nexport default {};", "frontend/vite.config.ts")).toEqual(["darkroom/no-comments"]);
  });
  it("leaves the tools' directives and strings that look like comments alone", async () => {
    expect(await flagged("// @ts-expect-error: the point of the test\nexport const n: string = 1;")).toEqual([]);
    expect(await flagged('// @vitest-' + 'environment jsdom\nexport const u = "https://example.com/a//b";')).toEqual([]);
    expect(await flagged("// svelte-ignore state_referenced_locally\nexport const n = 1;")).toEqual([]);
    expect(await flagged('/// <reference types="node" />\nexport const n = 1;')).toEqual([]);
  });
});

describe("no console.log", () => {
  it("flags console.log and console.info", async () => {
    expect(await flagged('console.log("x");')).toEqual(["no-console"]);
    expect(await flagged('console.info("x");')).toEqual(["no-console"]);
  });
  it("leaves console.error and console.warn alone", async () => {
    expect(await flagged('console.error("x");\nconsole.warn("y");')).toEqual([]);
  });
});

describe("no (x as Error).message", () => {
  it("flags the cast", async () => {
    expect(await flagged("declare const e: unknown;\nexport const m = (e as Error).message;")).toEqual(["no-restricted-syntax"]);
  });
  it("leaves errMsg and other uses of a cast alone", async () => {
    expect(await flagged('import { errMsg } from "./act";\nexport const m = errMsg(new Error("x"));')).toEqual([]);
    expect(await flagged("declare const e: unknown;\nexport const n = (e as Error).name;")).toEqual([]);
  });
});

describe("no .catch(() => {})", () => {
  it("flags an empty handler", async () => {
    expect(await flagged("declare const work: () => Promise<void>;\nexport const p = work().catch(() => {});")).toEqual(["darkroom/no-silent-catch"]);
  });
  it("leaves ignoreFailure alone", async () => {
    expect(await flagged('import { ignoreFailure } from "./act";\ndeclare const work: () => Promise<void>;\nexport const p = work().catch(ignoreFailure);')).toEqual([]);
  });
});
