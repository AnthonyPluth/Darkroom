import { describe, expect, it } from "vitest";
import { fieldsOf, lineKey, logsAddress, noneMatch, stampOf } from "./logs";

describe("logs", () => {
  it("asks for a page, with the filter trimmed and the older-than time when there is one", () => {
    expect(logsAddress("")).toBe("/api/logs?limit=100");
    expect(logsAddress("  ")).toBe("/api/logs?limit=100");
    expect(logsAddress(" pixel ")).toBe("/api/logs?limit=100&q=pixel");
    expect(logsAddress("a&b=c", 1765600000.123456)).toBe("/api/logs?limit=100&q=a%26b%3Dc&before=1765600000.123456");
    expect(logsAddress("", 0)).toBe("/api/logs?limit=100&before=0");
  });
  it("names what matched nothing", () => {
    expect(noneMatch(" syncthing ")).toBe("No lines contain “syncthing”.");
  });
  it("shows every field as text, in order", () => {
    expect(fieldsOf({ time: 1, process: "app", event: "e", fields: { placed: 2, held: false, reason: "none" } })).toEqual([
      { name: "placed", value: "2" }, { name: "held", value: "false" }, { name: "reason", value: "none" },
    ]);
  });
  it("gives the time to the second and a key per line", () => {
    expect(stampOf(0)).toMatch(/\d{2}:\d{2}:\d{2}/);
    expect(lineKey({ time: 5, process: "app", event: "e", fields: {} }, 3)).toBe("5-app-3");
  });
});
