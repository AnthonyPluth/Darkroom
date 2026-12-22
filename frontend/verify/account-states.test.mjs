import { describe, expect, it, vi } from "vitest";
import { ACCOUNT_STATES, openForm, prepareAccounts, withPasswords } from "./account-states.mjs";
import { PAGES } from "./verify.mjs";

describe("the made-up states of a saved Google password", () => {
  it("belong to pages make verify visits", () => {
    for (const name of Object.keys(ACCOUNT_STATES)) expect(PAGES).toContain(name);
  });

  it("are given to the demo's accounts in order, and the rest have none saved", () => {
    expect(withPasswords([{ id: 1 }, { id: 2 }, { id: 3 }], ["refused", "unreadable"])).toEqual([{ id: 1, google_password: "refused" }, { id: 2, google_password: "unreadable" }, { id: 3, google_password: "none" }]);
  });

  it("answer the page's own request with the demo's accounts", async () => {
    const fulfill = vi.fn();
    const ctx = { route: vi.fn((_, answer) => answer({ fulfill })), request: { get: async () => ({ json: async () => ({ accounts: [{ id: 1 }] }) }) } };
    await prepareAccounts(ctx, "http://127.0.0.1:1", ["saved"]);
    expect(ctx.route.mock.calls[0][0]).toBe("http://127.0.0.1:1/api/accounts");
    expect(fulfill).toHaveBeenCalledWith({ json: { accounts: [{ id: 1, google_password: "saved" }] } });
  });

  it("open the form only on the pages that show it", async () => {
    const pressed = [];
    const page = { locator: (selector) => ({ first: () => ({ click: async () => pressed.push(selector), waitFor: async () => undefined }) }) };
    await openForm(page, "people-passwords");
    expect(pressed).toEqual([]);
    await openForm(page, "account-form");
    await openForm(page, "account-form-saved");
    expect(pressed).toEqual(["button:text-is('Add account')", "button[aria-label^='Edit avery.photos']"]);
  });
});
