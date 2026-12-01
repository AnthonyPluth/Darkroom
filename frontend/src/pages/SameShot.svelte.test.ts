// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SameShotList, SameShotView } from "$lib/api-types";
import { reply, serve } from "../test/server";
import SameShot from "./SameShot.svelte";

afterEach(() => vi.unstubAllGlobals());

const ASSET = (n: number) => `aaaaaaaa-aaaa-4aaa-8aaa-${String(n).padStart(12, "0")}`;
const candidate = (n: number, extra: Partial<SameShotView["candidates"][number]> = {}): SameShotView["candidates"][number] => ({
  asset_id: ASSET(n), library: "managed", kind: "IMAGE", camera: true, size: false, more_pixels: true, locked: false, ...extra,
});
const hold = (id: number, extra: Partial<SameShotView> = {}): SameShotView => ({
  id, taken: "2016-03-05T02:30:00-08:00", edited: false, crowded: false, source: "backfill", bulk: false, candidates: [candidate(id)], ...extra,
});
const list = (holds: SameShotView[], extra: Partial<SameShotList> = {}): SameShotList => ({
  ready: true, reason: null, holds, total: holds.length, bulk: holds.filter((row) => row.bulk).length, immich_url: "http://immich.example.test", ...extra,
});

function show(initial: SameShotList, routes: Record<string, unknown> = {}) {
  let current = initial;
  const server = serve({
    "GET /api/same-shot": () => current,
    ...routes,
  });
  vi.stubGlobal("fetch", server.mock);
  render(SameShot);
  return { server, set: (next: SameShotList) => (current = next) };
}

describe("the list", () => {
  it("shows each photo with Darkroom's picture beside Immich's, the facts and one button for each choice", async () => {
    show(list([hold(1), hold(2, { edited: true, candidates: [candidate(2), candidate(3, { camera: false })] })]));
    expect(await screen.findByRole("heading", { name: "2 photos waiting for you" })).toBeInTheDocument();
    const first = within(screen.getAllByRole("article")[0]);
    expect(screen.getAllByRole("article")[0]).toHaveAccessibleName("Taken 5 Mar 2016, 02:30 (UTC-08:00)");
    expect(first.getAllByRole("img").map((image) => image.getAttribute("src"))).toEqual(["/api/same-shot/1/photo/thumb", `/api/same-shot/1/candidates/${ASSET(1)}/thumb`]);
    expect(first.getByText("Found while checking your older photos.")).toBeInTheDocument();
    expect(first.getByText("Same camera").nextElementSibling).toHaveTextContent("Yes");
    expect(first.getByText("Same size").nextElementSibling).toHaveTextContent("No");
    expect(first.getByText("Darkroom's copy has more pixels").nextElementSibling).toHaveTextContent("Yes");
    expect(first.getByText("Where it is").nextElementSibling).toHaveTextContent("In Immich's own storage");
    expect(first.getByRole("button", { name: "Already in Immich" })).toBeEnabled();
    expect(first.getByRole("button", { name: "Upload it too" })).toBeEnabled();
    expect(first.getByRole("link", { name: "Open in Immich" })).toHaveAttribute("href", `http://immich.example.test/photos/${ASSET(1)}`);
    const second = within(screen.getAllByRole("article")[1]);
    expect(second.getByText("Edited copy")).toBeInTheDocument();
    expect(second.getAllByRole("button", { name: "Already in Immich" })).toHaveLength(2);
  });

  it("falls back to a words tile when a picture can't be shown", async () => {
    show(list([hold(1)]));
    const image = (await screen.findAllByRole("img"))[0];
    image.dispatchEvent(new Event("error"));
    expect(await screen.findByText("No preview")).toBeInTheDocument();
  });

  it("offers only upload for a crowded window and for a candidate Immich doesn't keep in its own storage", async () => {
    show(list([hold(1, { crowded: true, candidates: [] }), hold(2, { candidates: [candidate(2, { library: "trashed" })] })]));
    await screen.findByText("Too many to list");
    const [crowded, trashed] = screen.getAllByRole("article");
    expect(within(crowded).queryByRole("button", { name: "Already in Immich" })).toBeNull();
    expect(within(crowded).getByText(/Too many photos in Immich were taken at that moment/)).toBeInTheDocument();
    expect(within(crowded).getByRole("button", { name: "Upload it too" })).toBeEnabled();
    expect(within(trashed).queryByRole("button", { name: "Already in Immich" })).toBeNull();
    expect(within(trashed).getByText("Only uploading can settle this one, because the Immich photo isn't in Immich's own storage.")).toBeInTheDocument();
    expect(within(trashed).getByText("In Immich's trash")).toBeInTheDocument();
  });

  it("says how many are shown when the list is cut short", async () => {
    show(list([hold(1)], { total: 130 }));
    expect(await screen.findByRole("heading", { name: "Showing 1 of 130 photos waiting for you" })).toBeInTheDocument();
  });

  it("says nothing is waiting", async () => {
    show(list([]));
    expect(await screen.findByText(/Nothing is waiting for you/)).toBeInTheDocument();
    expect(screen.queryByRole("article")).toBeNull();
  });

  it("shows the reason when it is not ready", async () => {
    show(list([], { ready: false, reason: "Darkroom does not know which person you are: your sign-in email must match a person's email on the People page." }));
    expect(await screen.findByText(/sign-in email must match/)).toBeInTheDocument();
  });

  it("says when it can't load and loads again on Try again", async () => {
    let attempts = 0;
    const { server } = show(list([hold(1)]), { "GET /api/same-shot": () => (++attempts === 1 ? reply(500, { error: "the database is busy" }) : list([hold(1)])) });
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the same-shot photos. the database is busy");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("article")).toBeInTheDocument();
    expect(server.sent("GET /api/same-shot")).toHaveLength(2);
  });

  it("shows loading first", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(SameShot);
    expect(screen.getByRole("status")).toHaveTextContent("Loading...");
  });
});

describe("deciding", () => {
  async function ask(button: string) {
    await userEvent.click(within((await screen.findAllByRole("article"))[0]).getByRole("button", { name: button }));
  }

  it("asks before uploading, says what it does and sends nothing until confirmed", async () => {
    const { server } = show(list([hold(1)]));
    await ask("Upload it too");
    const panel = screen.getByRole("group", { name: "Upload this photo too?" });
    expect(panel).toHaveTextContent("Darkroom sends this photo to Immich at its next run");
    expect(panel).toHaveTextContent("Nothing in Immich is changed, replaced or deleted");
    expect(panel).toHaveTextContent("after that it can't be taken back out of Immich");
    expect(server.sent("POST /api/same-shot/1/resolve")).toHaveLength(0);
    await userEvent.click(within(panel).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("group", { name: "Upload this photo too?" })).toBeNull();
    expect(screen.getByRole("button", { name: "Upload it too" })).toHaveFocus();
    expect(server.sent("POST /api/same-shot/1/resolve")).toHaveLength(0);
  });

  it("uploads on confirm and the photo leaves the list, with a way to undo", async () => {
    const { server, set } = show(list([hold(1), hold(2)]), { "POST /api/same-shot/1/resolve": () => ({ hold: { id: 1, status: "upload" } }) });
    await ask("Upload it too");
    set(list([hold(2)]));
    await userEvent.click(screen.getByRole("button", { name: "Yes, upload it" }));
    await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(1));
    expect(server.sent("POST /api/same-shot/1/resolve")[0].body).toEqual({ action: "upload" });
    expect(screen.getByText("Will be uploaded at the next run.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "1 photo waiting for you" })).toBeInTheDocument();
  });

  it("asks before marking a photo as already in Immich, names the asset it sends and says what it does", async () => {
    const { server, set } = show(list([hold(1, { candidates: [candidate(1), candidate(5)] })]), { "POST /api/same-shot/1/resolve": () => ({ hold: { id: 1, status: "represented" } }) });
    const article = await screen.findByRole("article");
    await userEvent.click(within(article).getAllByRole("button", { name: "Already in Immich" })[1]);
    const panel = screen.getByRole("group", { name: "Is this Immich photo the same photo?" });
    expect(panel).toHaveTextContent("reads that photo back from Immich");
    expect(panel).toHaveTextContent("does not count as a Google backup");
    expect(panel).toHaveTextContent("You can undo this until a Pixel copy or the backfill comes to rely on that Immich photo.");
    expect(server.sent("POST /api/same-shot/1/resolve")).toHaveLength(0);
    set(list([]));
    await userEvent.click(within(panel).getByRole("button", { name: "Yes, it's already in Immich" }));
    await screen.findByText("Recorded as already in Immich.");
    expect(server.sent("POST /api/same-shot/1/resolve")[0].body).toEqual({ action: "represented", asset_id: ASSET(5) });
    expect(screen.getByText(/Nothing is waiting for you/)).toBeInTheDocument();
  });

  it("says in advance when a decision can't be undone because Darkroom already relies on that Immich photo", async () => {
    show(list([hold(1, { candidates: [candidate(1, { locked: true })] })]));
    await userEvent.click(await screen.findByRole("button", { name: "Already in Immich" }));
    expect(screen.getByRole("group", { name: "Is this Immich photo the same photo?" })).toHaveTextContent("You will not be able to undo this, because Darkroom already relies on that Immich photo for the original from your phone.");
  });

  it("keeps the photo and shows the refusal when Immich can't be asked, and lets the person try again", async () => {
    let attempts = 0;
    const { server } = show(list([hold(1)]), {
      "POST /api/same-shot/1/resolve": () => (++attempts === 1 ? reply(503, { error: "Immich could not be asked, so nothing changed; try again" }) : { hold: { id: 1, status: "represented" } }),
    });
    await ask("Already in Immich");
    await userEvent.click(screen.getByRole("button", { name: "Yes, it's already in Immich" }));
    const article = screen.getByRole("article");
    expect(await within(article).findByRole("alert")).toHaveTextContent("Immich could not be asked, so nothing changed; try again");
    expect(within(article).queryByRole("group", { name: "Is this Immich photo the same photo?" })).toBeNull();
    await userEvent.click(within(article).getByRole("button", { name: "Already in Immich" }));
    await userEvent.click(screen.getByRole("button", { name: "Yes, it's already in Immich" }));
    await screen.findByText("Recorded as already in Immich.");
    expect(server.sent("POST /api/same-shot/1/resolve")).toHaveLength(2);
  });

  it("reloads and says so when the photo was already decided elsewhere", async () => {
    const { set } = show(list([hold(1), hold(2)]), { "POST /api/same-shot/1/resolve": () => reply(409, { error: "this hold is not waiting for a decision" }) });
    await ask("Upload it too");
    set(list([hold(2)]));
    await userEvent.click(screen.getByRole("button", { name: "Yes, upload it" }));
    expect(await screen.findByRole("status")).toHaveTextContent("this hold is not waiting for a decision");
    await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(1));
  });

  it("keeps a photo whose Immich copy changed, with the reason on its card", async () => {
    show(list([hold(1)]), { "POST /api/same-shot/1/resolve": () => reply(409, { error: "that asset holds other bytes than when the hold was made, so it can't stand for the photo; upload is still possible" }) });
    await ask("Already in Immich");
    await userEvent.click(screen.getByRole("button", { name: "Yes, it's already in Immich" }));
    const article = screen.getByRole("article");
    expect(await within(article).findByRole("alert")).toHaveTextContent("holds other bytes than when the hold was made");
    expect(within(article).getByRole("button", { name: "Upload it too" })).toBeEnabled();
  });

  it("undoes a decision and brings the photo back", async () => {
    const { server, set } = show(list([hold(1)]), {
      "POST /api/same-shot/1/resolve": (body: unknown) => ({ hold: { id: 1, status: (body as { action: string }).action === "undo" ? "pending" : "upload" } }),
    });
    await ask("Upload it too");
    set(list([]));
    await userEvent.click(screen.getByRole("button", { name: "Yes, upload it" }));
    await screen.findByText("Will be uploaded at the next run.");
    set(list([hold(1)]));
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    await screen.findByRole("article");
    expect(screen.queryByText("Will be uploaded at the next run.")).toBeNull();
    expect(server.sent("POST /api/same-shot/1/resolve").map((call) => call.body)).toEqual([{ action: "upload" }, { action: "undo" }]);
  });

  it("keeps the undo and shows why when it can't be undone any more", async () => {
    const { set } = show(list([hold(1)]), {
      "POST /api/same-shot/1/resolve": (body: unknown) => ((body as { action: string }).action === "undo" ? reply(409, { error: "already sent, so it can't be undone: Darkroom never takes a photo back out of Immich" }) : { hold: { id: 1, status: "upload" } }),
    });
    await ask("Upload it too");
    set(list([]));
    await userEvent.click(screen.getByRole("button", { name: "Yes, upload it" }));
    await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("already sent, so it can't be undone");
    expect(screen.getByText("Will be uploaded at the next run.")).toBeInTheDocument();
  });
});

describe("settling several at once", () => {
  it("is not offered when no photo qualifies", async () => {
    show(list([hold(1)]));
    await screen.findByRole("article");
    expect(screen.queryByRole("button", { name: "Mark them as already in Immich" })).toBeNull();
  });

  it("asks first, then reports what it did, including the ones left and the ones Immich couldn't be asked about", async () => {
    const { server, set } = show(list([hold(1, { bulk: true }), hold(2, { bulk: true }), hold(3)]), { "POST /api/same-shot/bulk": { resolved: 1, left: 1, unavailable: 1 } });
    expect(await screen.findByText("2 of these photos are the same photo you already sent to Immich from your phone, just with other bytes. You can settle them in one step.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Mark them as already in Immich" }));
    const panel = screen.getByRole("group", { name: "Mark these photos as already in Immich?" });
    expect(panel).toHaveTextContent("Nothing is uploaded, and nothing in Immich or on your photo share is changed or deleted");
    expect(panel).toHaveTextContent("You will not be able to undo these");
    expect(server.sent("POST /api/same-shot/bulk")).toHaveLength(0);
    set(list([hold(2, { bulk: true }), hold(3)]));
    await userEvent.click(within(panel).getByRole("button", { name: "Yes, mark them" }));
    expect(await screen.findByText("Marked 1 photo as already in Immich. 1 photo left for you. Immich couldn't be asked about 1 photo, so nothing changed for it; try again.")).toBeInTheDocument();
    expect(server.sent("POST /api/same-shot/bulk")[0].body).toEqual({ hold_ids: [1, 2] });
    await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(2));
  });

  it("can be cancelled", async () => {
    show(list([hold(1, { bulk: true })]));
    await userEvent.click(await screen.findByRole("button", { name: "Mark them as already in Immich" }));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("group", { name: "Mark these photos as already in Immich?" })).toBeNull();
  });

  it("reloads the list and says so when the request fails, so no decided photo is shown as waiting", async () => {
    const { server, set } = show(list([hold(1, { bulk: true }), hold(2)]), { "POST /api/same-shot/bulk": () => reply(500, { error: "the database is busy" }) });
    await userEvent.click(await screen.findByRole("button", { name: "Mark them as already in Immich" }));
    set(list([hold(2)]));
    await userEvent.click(screen.getByRole("button", { name: "Yes, mark them" }));
    expect(await screen.findByRole("status")).toHaveTextContent("the database is busy The list has been reloaded, because some photos may already have been decided.");
    await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(1));
    expect(server.sent("GET /api/same-shot")).toHaveLength(2);
  });
});
