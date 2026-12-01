// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TransferCameras, TransferDetail, TransferList, TransferPhotos, TransferSummary } from "$lib/api-types";
import { reply, serve } from "../test/server";
import Transfer from "./Transfer.svelte";

afterEach(() => vi.unstubAllGlobals());

const ID = (n: number) => `aaaaaaaa-aaaa-4aaa-8aaa-${String(n).padStart(12, "0")}`;
const ready: TransferCameras = {
  ready: true, code: null, reason: null, complete: true,
  cameras: [
    { id: "c1", label: "Example DemoPhone 1", count: 3, samples: [ID(3), ID(2), ID(1)], first: "2016-03-05", last: "2016-05-05", approximate: false },
    { id: "unknown", label: "Unknown camera", count: 2, samples: [ID(6), ID(5)], first: "2016-11-20", last: "2016-11-21", approximate: true },
  ],
  recipients: [{ id: 2, name: "Sam Example" }],
};
const grid: TransferPhotos = {
  camera: { id: "c1", label: "Example DemoPhone 1", count: 3, first: "2016-03-05", last: "2016-05-05", approximate: false },
  photos: [3, 2, 1].map((n) => ({ id: ID(n), name: `IMG_410${n}.JPG`, taken: `2016-0${n + 2}-05T10:30:00Z` })),
  total: 3,
  complete: true,
  recipients: ready.recipients,
};

function show(routes: Record<string, unknown> = {}) {
  const server = serve({ "GET /api/transfer/cameras": ready, "GET /api/transfer/cameras/c1/photos": grid, "GET /api/transfer/transfers": { transfers: [] }, ...routes });
  vi.stubGlobal("fetch", server.mock);
  render(Transfer);
  return server;
}

describe("the camera list", () => {
  it("lists each camera with its count and dates, thumbnails from the session proxy", async () => {
    show();
    const first = await screen.findByRole("button", { name: /Example DemoPhone 1/ });
    expect(first).toHaveTextContent("3 photos");
    expect(first).toHaveTextContent("5 Mar 2016 to 5 May 2016");
    expect(screen.getByRole("button", { name: /Unknown camera/ })).toHaveTextContent("2 photos");
    const sources = [...document.querySelectorAll("img")].map((image) => image.getAttribute("src"));
    expect(sources).toHaveLength(5);
    expect(sources.every((source) => source?.startsWith("/api/transfer/photos/") && source.endsWith("/thumb"))).toBe(true);
    expect(screen.getByText("Photos only for now: videos are not listed.")).toBeInTheDocument();
    expect(screen.queryByText(/only the first photos/)).toBeNull();
  });

  it("says which cards show UTC days because Immich gave no time zone", async () => {
    show();
    await screen.findByRole("button", { name: /Example DemoPhone 1/ });
    expect(screen.getByRole("button", { name: /Unknown camera/ })).toHaveTextContent("because Immich has no time zone");
    expect(screen.getByRole("button", { name: /Example DemoPhone 1/ })).not.toHaveTextContent("UTC");
  });

  it("says when the count is partial", async () => {
    show({ "GET /api/transfer/cameras": { ...ready, complete: false } });
    expect(await screen.findByText(/only the first photos Darkroom could read/)).toBeInTheDocument();
  });

  it("says there is nothing to pick from an empty library", async () => {
    show({ "GET /api/transfer/cameras": { ...ready, cameras: [] } });
    expect(await screen.findByText("No photos were found in your Immich library.")).toBeInTheDocument();
  });

  it("shows the reason when it is not ready, and no cameras", async () => {
    show({ "GET /api/transfer/cameras": { ...ready, ready: false, code: "no_key", reason: "Add your Immich key on the People page, then come back here.", cameras: [], recipients: [] } });
    expect(await screen.findByText("Add your Immich key on the People page, then come back here.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /camera/i })).toBeNull();
  });

  it("shows an Immich outage as a clear message with a way to try again", async () => {
    let attempts = 0;
    show({ "GET /api/transfer/cameras": () => (++attempts === 1 ? reply(503, { error: "Immich could not be reached (ConnectionRefusedError)" }) : ready) });
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: /Example DemoPhone 1/ })).toBeInTheDocument();
  });
});

describe("the review grid", () => {
  async function open() {
    const server = show();
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    return server;
  }

  it("shows the camera's photos all ticked, newest first, with the file names", async () => {
    await open();
    const boxes = screen.getAllByRole("checkbox");
    expect(boxes).toHaveLength(3);
    expect(boxes.every((box) => (box as HTMLInputElement).checked)).toBe(true);
    expect(screen.getAllByRole("listitem").map((item) => item.textContent?.trim())).toEqual(["IMG_4103.JPG", "IMG_4102.JPG", "IMG_4101.JPG"]);
    expect(screen.getByText("All 3 photos selected")).toBeInTheDocument();
  });

  it("says on the grid when its days are UTC", async () => {
    show({ "GET /api/transfer/cameras/c1/photos": { ...grid, camera: { ...grid.camera, approximate: true } } });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    expect(await screen.findByText(/because Immich has no time zone/)).toBeInTheDocument();
  });

  it("says on the grid when the listing was cut short, and not otherwise", async () => {
    show({ "GET /api/transfer/cameras/c1/photos": { ...grid, complete: false } });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    expect(await screen.findByText(/only the first photos Darkroom could read/)).toBeInTheDocument();
  });

  it("says nothing about a cut-short listing when it was read whole", async () => {
    await open();
    expect(screen.queryByText(/only the first photos/)).toBeNull();
  });

  it("counts what is ticked and updates the summary as photos are unticked", async () => {
    await open();
    await userEvent.click(screen.getByRole("checkbox", { name: "IMG_4102.JPG" }));
    expect(screen.getByText("2 of 3 photos selected")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Move 2 photos" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Untick all" }));
    expect(screen.getByText("Tick at least one photo to see what a transfer would do.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Tick all" }));
    expect(screen.getByText("All 3 photos selected")).toBeInTheDocument();
  });

  it("says what a transfer will do once a person is chosen, and the confirm button is disabled with its reason", async () => {
    await open();
    expect(screen.getByText("3 photos would move to the person you choose, leave your library and be kept in your Immich trash.")).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    expect(screen.getByText("3 photos would move to Sam Example, leave your library and be kept in your Immich trash.")).toBeInTheDocument();
    expect(screen.getByText("Albums, stacks, faces and favourites are not carried over.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Move 3 photos" })).toBeEnabled();
  });

  it("keeps the move button off, with the reason, until a person and a photo are chosen", async () => {
    await open();
    const confirm = screen.getByRole("button", { name: "Move 3 photos" });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription("Choose who receives them to continue.");
    await userEvent.click(screen.getByRole("button", { name: "Untick all" }));
    expect(screen.getByRole("button", { name: "Move 0 photos" })).toHaveAccessibleDescription("Tick at least one photo to continue.");
  });

  it("keeps the move button off when more photos are ticked than one move takes", async () => {
    const many: TransferPhotos = { ...grid, photos: Array.from({ length: 1001 }, (_, n) => ({ id: ID(n + 1), name: `IMG_${n}.JPG`, taken: "2016-03-05T10:30:00Z" })), total: 1001 };
    show({ "GET /api/transfer/cameras/c1/photos": many });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    expect(screen.getByRole("button", { name: "Move 1001 photos" })).toBeDisabled();
    expect(screen.getByText("A move takes at most 1000 photos at once. Untick some photos or narrow the dates.")).toBeInTheDocument();
  });

  it("asks again with the dates when they change, and ticks everything that comes back", async () => {
    const server = await open();
    await userEvent.click(screen.getByRole("checkbox", { name: "IMG_4101.JPG" }));
    const narrower: TransferPhotos = { ...grid, photos: grid.photos.slice(0, 2), total: 2 };
    const again = serve({ "GET /api/transfer/cameras/c1/photos?from=2016-04-01": narrower });
    vi.stubGlobal("fetch", again.mock);
    await userEvent.type(screen.getByLabelText("From"), "2016-04-01");
    await waitFor(() => expect(screen.getAllByRole("checkbox")).toHaveLength(2));
    expect(screen.getByText("All 2 photos selected")).toBeInTheDocument();
    expect(server.sent("GET /api/transfer/cameras/c1/photos")).toHaveLength(1);
    expect(again.sent("GET /api/transfer/cameras/c1/photos?from=2016-04-01").length).toBeGreaterThan(0);
  });

  it("says so when the dates leave no photos", async () => {
    await open();
    const none = serve({ "GET /api/transfer/cameras/c1/photos?to=2000-01-01": { ...grid, photos: [], total: 0 } });
    vi.stubGlobal("fetch", none.mock);
    await userEvent.type(screen.getByLabelText("To"), "2000-01-01");
    expect(await screen.findByText("No photos from this camera fall in those dates.")).toBeInTheDocument();
  });

  it("says there is no one to move photos to when no one else has a key", async () => {
    show({ "GET /api/transfer/cameras/c1/photos": { ...grid, recipients: [] } });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    expect(await screen.findByText(/No one else has an Immich key saved yet/)).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("shows a failed grid with a way to try again and goes back to the cameras", async () => {
    let attempts = 0;
    show({ "GET /api/transfer/cameras/c1/photos": () => (++attempts === 1 ? reply(503, { error: "Immich could not be reached" }) : grid) });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    expect(await screen.findByRole("button", { name: /Unknown camera/ })).toBeInTheDocument();
    expect(within(document.body).queryByRole("list", { name: "Photos" })).toBeNull();
  });
});


const counts = (over: Partial<TransferSummary["counts"]> = {}): TransferSummary["counts"] => ({ planned: 0, verified: 0, trash_requested: 0, trashed: 0, refused: 0, held: 0, total: 3, ...over });
const summary = (over: Partial<TransferSummary> = {}): TransferSummary => ({ id: 7, recipient: "Sam Example", state: "active", started: 1_800_000_000, counts: counts({ planned: 3 }), ...over });
const detail = (state: TransferSummary["state"], items: TransferDetail["items"], over: Partial<TransferSummary["counts"]> = {}, recipient = "Sam Example"): TransferDetail => ({
  transfer: summary({ state, recipient, counts: counts(over) }),
  items,
});
const item = (n: number, state: TransferDetail["items"][number]["state"], reason: string | null = null, held = false, live = false) => ({ id: n, photo: ID(n), live, state, reason, held });

describe("moving photos", () => {
  async function ready() {
    const routes = { "POST /api/transfer/transfers": { transfer: summary(), planned: 3, reopened: 0, refused: 0, skipped: 0 }, "GET /api/transfer/transfers/7": detail("active", [item(1, "planned")], { planned: 3 }) };
    const server = show(routes);
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    return server;
  }

  it("asks again in a dialog that says what happens, and sends nothing until it is confirmed", async () => {
    const server = await ready();
    await userEvent.click(screen.getByRole("button", { name: "Move 3 photos" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Move 3 photos to Sam Example?")).toBeInTheDocument();
    expect(within(dialog).getAllByText("3 photos move to Sam Example, leave your library and are kept in your Immich trash.").length).toBeGreaterThan(0);
    expect(within(dialog).getByText(/copies each photo into their library and checks the copy first/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Darkroom never empties it/)).toBeInTheDocument();
    expect(server.sent("POST /api/transfer/transfers")).toHaveLength(0);
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(server.sent("POST /api/transfer/transfers")).toHaveLength(0);
  });

  it("sends the receiver and only the ticked photos, then shows the progress page", async () => {
    const server = await ready();
    await userEvent.click(screen.getByRole("checkbox", { name: "IMG_4102.JPG" }));
    await userEvent.click(screen.getByRole("button", { name: "Move 2 photos" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Move 2 photos" }));
    expect(await screen.findByRole("region", { name: "Progress" })).toHaveTextContent("Moving to Sam Example");
    expect(server.sent("POST /api/transfer/transfers")[0].body).toEqual({ recipient: 2, photos: [ID(3), ID(1)] });
    expect(screen.getByText("Waiting to copy")).toBeInTheDocument();
  });

  it("shows the prompt, and moves nothing, when the key is not an administrator's", async () => {
    const message = "Darkroom can move a photo to Immich's trash only when the person's Immich user is an administrator: make the person's Immich user an administrator, or move these photos in Immich itself";
    const server = show({ "POST /api/transfer/transfers": () => reply(409, { error: message, code: "not_admin" }) });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    await userEvent.click(screen.getByRole("button", { name: "Move 3 photos" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Move 3 photos" }));
    const prompt = await screen.findByRole("region", { name: "Key cannot move photos" });
    expect(prompt).toHaveTextContent("Your Immich key can't move photos yet");
    expect(prompt).toHaveTextContent(message);
    expect(prompt).toHaveTextContent("Nothing was moved. Your photos are all still in your library.");
    expect(screen.queryByRole("region", { name: "Progress" })).toBeNull();
    expect(server.sent("POST /api/transfer/transfers")).toHaveLength(1);
  });

  it("shows another refusal in the dialog and keeps the page as it was", async () => {
    show({ "POST /api/transfer/transfers": () => reply(409, { error: "choose a person who has an Immich key saved in Darkroom", code: "refused" }) });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    await userEvent.click(screen.getByRole("button", { name: "Move 3 photos" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Move 3 photos" }));
    expect(await screen.findByText("choose a person who has an Immich key saved in Darkroom")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Key cannot move photos" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Progress" })).toBeNull();
  });

  it("says nothing new was started when every photo was already planned or moved", async () => {
    show({ "POST /api/transfer/transfers": { transfer: null, planned: 0, reopened: 0, refused: 0, skipped: 3 } });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    await userEvent.click(screen.getByRole("button", { name: "Move 3 photos" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Move 3 photos" }));
    expect(await screen.findByText("Nothing new to move: those photos are already being moved or were moved.")).toBeInTheDocument();
  });
});

describe("recent moves and the progress page", () => {
  const recent: TransferList = { transfers: [summary({ id: 7, counts: counts({ trashed: 2, refused: 1 }) }), summary({ id: 6, recipient: "Kit Example", state: "finished", counts: counts({ trashed: 3 }) })] };

  it("lists recent moves on the camera list and opens one", async () => {
    show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/7": detail("active", [item(1, "trashed")], { trashed: 2, refused: 1 }) });
    const list = await screen.findByRole("region", { name: "Recent moves" });
    expect(within(list).getAllByRole("button")).toHaveLength(2);
    expect(within(list).getByRole("button", { name: /3 photos to Sam Example/ })).toHaveTextContent("2 of 3 moved, 1 failed");
    await userEvent.click(within(list).getByRole("button", { name: /3 photos to Sam Example/ }));
    expect(await screen.findByRole("region", { name: "Progress" })).toBeInTheDocument();
  });

  it("shows a failed recent-moves request with its message and a way to try again, while the cameras still show", async () => {
    let attempts = 0;
    show({ "GET /api/transfer/transfers": () => (++attempts === 1 ? reply(503, { error: "Immich could not be reached" }) : recent) });
    const list = await screen.findByRole("region", { name: "Recent moves" });
    expect(await within(list).findByRole("alert")).toHaveTextContent("Immich could not be reached");
    expect(screen.getByRole("button", { name: /Example DemoPhone 1/ })).toBeInTheDocument();
    await userEvent.click(within(list).getByRole("button", { name: "Try again" }));
    const again = await screen.findByRole("region", { name: "Recent moves" });
    expect(await within(again).findByRole("button", { name: /3 photos to Sam Example/ })).toBeInTheDocument();
    expect(within(again).queryByRole("alert")).toBeNull();
  });

  it("still lists recent moves, and opens one, when the cameras cannot load", async () => {
    show({ "GET /api/transfer/cameras": reply(503, { error: "Immich could not be reached" }), "GET /api/transfer/transfers": recent,
      "GET /api/transfer/transfers/7": detail("active", [item(1, "trashed")], { trashed: 2, refused: 1 }) });
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    const list = await screen.findByRole("region", { name: "Recent moves" });
    await userEvent.click(within(list).getByRole("button", { name: /3 photos to Sam Example/ }));
    expect(await screen.findByRole("region", { name: "Progress" })).toHaveTextContent("Moving to Sam Example");
  });

  it("still lists recent moves when the person has no Immich key any more", async () => {
    show({ "GET /api/transfer/cameras": { ...ready, ready: false, code: "no_key", reason: "Add your Immich key on the People page, then come back here.", cameras: [], recipients: [] },
      "GET /api/transfer/transfers": recent });
    expect(await screen.findByText("Add your Immich key on the People page, then come back here.")).toBeInTheDocument();
    expect(within(await screen.findByRole("region", { name: "Recent moves" })).getAllByRole("button")).toHaveLength(2);
  });

  it("shows a refused recent-moves request on its own while the cameras still show", async () => {
    show({ "GET /api/transfer/cameras": ready, "GET /api/transfer/transfers": reply(409, { error: "Darkroom does not know which person you are" }) });
    await screen.findByRole("button", { name: /Example DemoPhone 1/ });
    expect(await within(await screen.findByRole("region", { name: "Recent moves" })).findByRole("alert")).toHaveTextContent("does not know which person");
  });

  it("refreshes the cameras when it returns from a move, so moved photos and emptied cameras go", async () => {
    let moved = false;
    const afterMove: TransferCameras = { ...ready, cameras: [ready.cameras[1]] };
    const server = show({
      "GET /api/transfer/cameras": () => (moved ? afterMove : ready),
      "GET /api/transfer/transfers": recent,
      "POST /api/transfer/transfers": () => { moved = true; return { transfer: summary(), planned: 3, reopened: 0, refused: 0, skipped: 0 }; },
      "GET /api/transfer/transfers/7": detail("active", [item(1, "planned")], { planned: 3 }),
    });
    await userEvent.click(await screen.findByRole("button", { name: /Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    await userEvent.click(screen.getByRole("button", { name: "Move 3 photos" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Move 3 photos" }));
    await screen.findByRole("region", { name: "Progress" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: /Example DemoPhone 1/ })).toBeNull());
    expect(screen.getByRole("button", { name: /Unknown camera/ })).toBeInTheDocument();
    expect(server.sent("GET /api/transfer/cameras").length).toBeGreaterThan(1);
  });

  it("shows no recent moves section when there are none", async () => {
    show({ "GET /api/transfer/transfers": { transfers: [] } });
    await screen.findByRole("button", { name: /Example DemoPhone 1/ });
    expect(screen.queryByRole("region", { name: "Recent moves" })).toBeNull();
  });

  it("shows each photo's state and reason, from waiting to failed, and what stays in the library", async () => {
    show({
      "GET /api/transfer/transfers": recent,
      "GET /api/transfer/transfers/7": detail("active", [
        item(1, "trashed"), item(2, "trash_requested"), item(3, "verified", "a Pixel still holds a copy that is checked against this photo in Immich", true), item(4, "planned", null, false, true),
        item(5, "refused", "the photo's date changed in Immich after it was copied, so nothing was moved out of the library"),
      ], { trashed: 1, trash_requested: 1, verified: 1, planned: 1, refused: 1, held: 1, total: 5 }),
    });
    await userEvent.click(await screen.findByRole("button", { name: /3 photos to Sam Example/ }));
    const photos = await screen.findByRole("region", { name: "Photos in this move" });
    for (const label of ["Moved", "Moving out of your library", "Waiting", "Waiting to copy", "Failed"]) expect(within(photos).getByText(label)).toBeInTheDocument();
    expect(within(photos).getByText("Live Photo")).toBeInTheDocument();
    expect(within(photos).getByText(/a Pixel still holds a copy/)).toBeInTheDocument();
    expect(within(photos).getByText(/nothing was moved out of the library/)).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Photos moved" })).toHaveAttribute("aria-valuenow", "40");
    expect(screen.getByText("A photo that failed stays in your library. Pick it again to try again.")).toBeInTheDocument();
  });

  it("says a finished move finished and stops asking for news", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/6": detail("finished", [item(1, "trashed")], { trashed: 3 }, "Kit Example") });
      await userEvent.click(await screen.findByRole("button", { name: /3 photos to Kit Example/ }));
      expect(await screen.findByText("Moved to Kit Example")).toBeInTheDocument();
      expect(screen.getByRole("progressbar", { name: "Photos moved" })).toHaveAttribute("aria-valuenow", "100");
      expect(screen.queryByText(/A photo that failed stays/)).toBeNull();
      await vi.advanceTimersByTimeAsync(20_000);
      expect(server.sent("GET /api/transfer/transfers/6")).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks again while a move is running", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/7": detail("active", [item(1, "planned")], { planned: 3 }) });
      await userEvent.click(await screen.findByRole("button", { name: /3 photos to Sam Example/ }));
      await screen.findByRole("region", { name: "Progress" });
      await vi.advanceTimersByTimeAsync(11_000);
      expect(server.sent("GET /api/transfer/transfers/7").length).toBeGreaterThan(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a move that cannot load with a way to try again and goes back to the cameras", async () => {
    let attempts = 0;
    show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/7": () => (++attempts === 1 ? reply(503, { error: "Immich could not be reached" }) : detail("active", [item(1, "planned")], { planned: 3 })) });
    await userEvent.click(await screen.findByRole("button", { name: /3 photos to Sam Example/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByRole("region", { name: "Progress" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    expect(await screen.findByRole("button", { name: /Example DemoPhone 1/ })).toBeInTheDocument();
  });
});
