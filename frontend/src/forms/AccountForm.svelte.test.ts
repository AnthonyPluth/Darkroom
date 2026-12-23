// @vitest-environment jsdom
import { render, screen } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { familyAccount, jo, reply, sam, serve } from "../test/server";
import AccountForm from "./AccountForm.svelte";

afterEach(() => vi.unstubAllGlobals());

describe("AccountForm", () => {
  it("adds an account for the first person unless another is chosen", async () => {
    const server = serve({ "POST /api/accounts": reply(201, { account: familyAccount }) });
    vi.stubGlobal("fetch", server.mock);
    const onsaved = vi.fn();
    render(AccountForm, { account: null, people: [jo, sam], onsaved, oncancel: vi.fn() });
    expect(screen.queryByRole("button", { name: "Delete account" })).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Google account email"), "new@example.com");
    await userEvent.click(screen.getByRole("button", { name: "Add account" }));
    expect(server.sent("POST /api/accounts")[0].body).toEqual({ email: "new@example.com", default_person_id: 1 });
    expect(onsaved).toHaveBeenCalledOnce();
  });

  it("edits an account, shows a refusal, and offers delete", async () => {
    const server = serve({ "PATCH /api/accounts/11": reply(409, { error: "there is already a Google account with that email" }) });
    vi.stubGlobal("fetch", server.mock);
    const ondelete = vi.fn();
    const onsaved = vi.fn();
    render(AccountForm, { account: familyAccount, people: [jo, sam], onsaved, oncancel: vi.fn(), ondelete });
    expect(screen.getByLabelText("Default person")).toHaveValue("2");
    await userEvent.selectOptions(screen.getByLabelText("Default person"), "Jo Example");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("already a Google account");
    expect(server.sent("PATCH /api/accounts/11")[0].body).toEqual({ email: "family.photos@example.com", default_person_id: 1 });
    expect(onsaved).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Delete account" }));
    expect(ondelete).toHaveBeenCalledOnce();
  });

  it("sends a typed password exactly as it is, and never one that wasn't typed", async () => {
    const server = serve({ "POST /api/accounts": reply(201, { account: familyAccount }) });
    vi.stubGlobal("fetch", server.mock);
    render(AccountForm, { account: null, people: [jo], onsaved: vi.fn(), oncancel: vi.fn() });
    const field = screen.getByLabelText("Google password");
    expect(field).toHaveAttribute("type", "password");
    expect(field).toHaveAttribute("autocomplete", "new-password");
    expect(field).toHaveAccessibleDescription(/^Optional. Stored encrypted/);
    expect(screen.queryByLabelText("Remove the saved password")).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Google account email"), "new@example.com");
    await userEvent.type(field, "  made up  ");
    await userEvent.click(screen.getByRole("button", { name: "Add account" }));
    expect(server.sent("POST /api/accounts")[0].body).toEqual({ email: "new@example.com", default_person_id: 1, google_password: "  made up  " });
  });

  it("says a password is saved, removes it when asked, and replaces it when a new one is typed", async () => {
    const server = serve({ "PATCH /api/accounts/11": { account: familyAccount } });
    vi.stubGlobal("fetch", server.mock);
    render(AccountForm, { account: { ...familyAccount, google_password: "saved" }, people: [jo, sam], onsaved: vi.fn(), oncancel: vi.fn() });
    const field = screen.getByLabelText("Google password");
    expect(field).toHaveValue("");
    expect(field).toHaveAccessibleDescription(/^A password is saved and is never shown again/);
    const remove = screen.getByLabelText("Remove the saved password");
    await userEvent.click(remove);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await userEvent.type(field, "made up");
    expect(remove).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(server.sent("PATCH /api/accounts/11").map(({ body }) => (body as { google_password?: string | null }).google_password)).toEqual([null, "made up"]);
  });

  it("warns that another email drops the saved password", async () => {
    render(AccountForm, { account: { ...familyAccount, google_password: "saved" }, people: [jo, sam], onsaved: vi.fn(), oncancel: vi.fn() });
    expect(screen.queryByText("Changing the email removes the saved password.")).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Google account email"), "x");
    expect(screen.getByText("Changing the email removes the saved password.")).toBeInTheDocument();
  });

  it.each([["refused", /Google didn't accept the saved password/], ["unreadable", /can't read the saved password any more/]] as const)("asks for a %s password again", (state, words) => {
    render(AccountForm, { account: { ...familyAccount, google_password: state }, people: [jo, sam], onsaved: vi.fn(), oncancel: vi.fn() });
    expect(screen.getByText(words)).toBeInTheDocument();
    expect(screen.getByLabelText("Remove the saved password")).toBeInTheDocument();
  });

  it("copes with no people at all", () => {
    render(AccountForm, { account: null, people: [], onsaved: vi.fn(), oncancel: vi.fn() });
    expect(screen.getByLabelText("Default person")).toBeInTheDocument();
  });
});
