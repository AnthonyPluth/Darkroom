import { describe, expect, it } from "vitest";
import type { AssistantConnection } from "./api-types";
import { assistantName, connectionLine, disconnectMessage } from "./assistants";

const connection = (extra: Partial<AssistantConnection> = {}): AssistantConnection => ({ id: 1, client: "Claude", who: "jo@example.test", created: 0, last_used: null, ...extra });

describe("assistant connections", () => {
  it("names the assistant, or says an assistant when it gave no name", () => {
    expect(assistantName(connection())).toBe("Claude");
    expect(assistantName(connection({ client: null }))).toBe("An assistant");
    expect(assistantName(connection({ client: "  " }))).toBe("An assistant");
  });
  it("says who approved it, when, and when it was last used", () => {
    expect(connectionLine(connection(), 3 * 86_400)).toBe("Approved by jo@example.test 3 days ago, not used yet");
    expect(connectionLine(connection({ last_used: 3600 * 2 }), 3600 * 3)).toBe("Approved by jo@example.test 3 hours ago, last used 1 hour ago");
  });
  it("says what disconnecting does", () => {
    expect(disconnectMessage(connection())).toContain("Claude will no longer be able to read Darkroom's diagnostics or start jobs");
  });
});
