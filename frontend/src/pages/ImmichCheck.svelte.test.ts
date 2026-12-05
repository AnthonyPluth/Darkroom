// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ParityReport } from "$lib/api-types";
import { router } from "$lib/nav.svelte";
import { reply, serve } from "../test/server";
import ImmichCheck from "./ImmichCheck.svelte";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(1_000_000));
  history.replaceState(null, "", "/immich-check");
  router.sync();
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const clean: ParityReport = {
  ready: true, code: null, reason: null, receipts: 12, versions: 30, compounds: 2, backfill_on: true, imports_state: "on", checked: 44, at_parity: 44, limit: 200,
  capped: false, stopped: false, mismatch_total: 0, mismatches: [], exception_total: 0, sections: [], checked_at: 999_970,
};
const messy: ParityReport = {
  ...clean, at_parity: 40, mismatch_total: 4, exception_total: 3,
  mismatches: [
    { code: "gone", text: "Immich has no such photo that you can read", count: 3, link: null },
    { code: "trashed", text: "The photo is in Immich's trash", count: 1, link: null },
  ],
  sections: [
    { group: "held", title: "Held photos", count: 3, lines: [{ code: "unknown_offset", text: "The time zone is not known, so the photo waits for you", count: 3, link: { path: "/exceptions?type=unknown_offset&person=1", label: "Exceptions" } }] },
  ],
};

function show(report: unknown) {
  const server = serve({ "GET /api/parity": report });
  vi.stubGlobal("fetch", server.mock);
  render(ImmichCheck);
  return server;
}

describe("the Immich check", () => {
  it("shows the counts first, then what disagrees, then what waits", async () => {
    show(messy);
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    const matched = await screen.findByLabelText("Match Immich");
    expect(matched).toHaveTextContent("40");
    expect(matched).toHaveTextContent("of 44 records checked");
    expect(screen.getByLabelText("Disagree")).toHaveTextContent("4");
    expect(screen.getByLabelText("Waiting or held")).toHaveTextContent("3");
    expect(screen.getByRole("status")).toHaveTextContent("Immich disagrees with Darkroom about 4 photos.");
    const disagree = screen.getByRole("region", { name: "Where Immich disagrees" });
    expect(within(disagree).getAllByRole("listitem")).toHaveLength(2);
    expect(within(disagree).getByText("Immich has no such photo that you can read")).toBeInTheDocument();
    const held = screen.getByRole("article", { name: "Held photos" });
    expect(held).toHaveTextContent("Held photos, 3");
  });

  it("links a held photo to Exceptions", async () => {
    show(messy);
    await screen.findByLabelText("Match Immich");
    await userEvent.click(screen.getByRole("link", { name: "Open Exceptions" }));
    expect(router.path).toBe("/exceptions");
    expect(router.search).toBe("?type=unknown_offset&person=1");
  });

  it("still links a line that names Review's old address, which opens Exceptions on possible duplicates", async () => {
    const line = { code: "review_pending", text: "Waiting in Review", count: 1, link: { path: "/review", label: "Review" } };
    show({ ...messy, sections: [{ group: "x", title: "A group", count: 1, lines: [line] }] });
    await screen.findByLabelText("Match Immich");
    await userEvent.click(screen.getByRole("link", { name: "Open Review" }));
    expect(router.path).toBe("/exceptions");
    expect(router.search).toBe("?type=possible_duplicate");
  });

  it("shows no link to a page that does not exist", async () => {
    const line = { code: "unknown_offset", text: "Some reason", count: 1, link: { path: "/nowhere", label: "Nowhere" } };
    show({ ...messy, sections: [{ group: "x", title: "A group", count: 1, lines: [line] }] });
    await screen.findByLabelText("Match Immich");
    expect(screen.getByText("Some reason")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Nowhere/ })).toBeNull();
  });

  it("says everything matches when nothing disagrees or waits, with the quick-check and command notes", async () => {
    show(clean);
    expect(await screen.findByText("Everything that was compared matches Immich. Nothing is waiting.")).toBeInTheDocument();
    expect(screen.getByText("Immich agrees with everything that was compared.")).toBeInTheDocument();
    expect(screen.getByText("Nothing is waiting or held.")).toBeInTheDocument();
    expect(screen.getByText(/does not download the originals again/)).toBeInTheDocument();
    expect(screen.getByText(/python run\.py managed-parity/)).toBeInTheDocument();
    expect(screen.getByText("Recorded by Darkroom: 12 sent records, 30 mapped photos, 2 Live Photos.")).toBeInTheDocument();
    expect(screen.getByText("Checked just now.")).toBeInTheDocument();
    expect(screen.queryByText(/Showing the first/)).toBeNull();
  });

  it("says when only part of a large library was compared", async () => {
    show({ ...clean, capped: true, checked: 200, at_parity: 200 });
    expect(await screen.findByText("Showing the first 200 records. Larger libraries are checked in part here, so the rest was not compared.")).toBeInTheDocument();
  });

  it("says Immich stopped answering and does not call it a match", async () => {
    show({ ...clean, stopped: true });
    await screen.findByLabelText("Match Immich");
    expect(screen.getByRole("status")).toHaveTextContent("Immich stopped answering partway through, so this check is incomplete.");
    expect(screen.getByRole("status")).not.toHaveTextContent("matches Immich");
  });

  it("has no button that changes anything and no file name", async () => {
    show(messy);
    await screen.findByLabelText("Match Immich");
    expect(screen.getAllByRole("button").map((button) => button.textContent)).toEqual(["Check again"]);
    expect(document.body.textContent).not.toMatch(/\.(jpg|heic|jpeg|png)\b/i);
  });

  it("checks again on request and shows the new answer", async () => {
    let attempts = 0;
    show(() => (++attempts === 1 ? clean : { ...clean, mismatch_total: 1, mismatches: messy.mismatches.slice(0, 1) }));
    await screen.findByLabelText("Match Immich");
    await userEvent.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(screen.getByLabelText("Disagree")).toHaveTextContent("1"));
    expect(attempts).toBe(2);
  });
});

describe("when the check cannot run", () => {
  it("says there is no person for this sign-in, with no counts", async () => {
    show({ ...clean, ready: false, code: "no_person", reason: "Darkroom has no person for this sign-in, so there is nothing to compare", checked_at: null, receipts: 0, versions: 0, compounds: 0 });
    const card = await screen.findByRole("region", { name: "Nothing to compare yet" });
    expect(card).toHaveTextContent("Darkroom has no person for this sign-in");
    expect(screen.queryByLabelText("Match Immich")).toBeNull();
  });

  it("sends a person with no Immich key to People", async () => {
    show({ ...clean, ready: false, code: "no_key", reason: "You have no Immich user and key saved, so there is nothing to compare with Immich yet", checked_at: null });
    await screen.findByRole("region", { name: "Nothing to compare yet" });
    await userEvent.click(screen.getByRole("link", { name: "Open People" }));
    expect(router.path).toBe("/people");
  });

  it("shows Immich's refusal with a way to check again", async () => {
    show({ ...clean, ready: false, code: "refused", reason: "Immich did not accept this person's user and key: refused", checked_at: null });
    const card = await screen.findByRole("region", { name: "Nothing to compare yet" });
    expect(within(card).getByRole("button", { name: "Check again" })).toBeInTheDocument();
  });

  it("shows an Immich outage with its message and a way to try again", async () => {
    let attempts = 0;
    show(() => (++attempts === 1 ? reply(503, { error: "Immich could not be reached (made up)" }) : clean));
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByLabelText("Match Immich")).toBeInTheDocument();
  });

  it("shows a server failure as a failed load with a way to try again", async () => {
    let attempts = 0;
    show(() => (++attempts === 1 ? reply(500, { error: "internal error" }) : clean));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByLabelText("Match Immich")).toBeInTheDocument();
  });
});
