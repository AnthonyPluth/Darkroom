// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TransferCameras, TransferPhotos } from "$lib/api-types";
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
  const server = serve({ "GET /api/transfer/cameras": ready, "GET /api/transfer/cameras/c1/photos": grid, ...routes });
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
    const confirm = screen.getByRole("button", { name: "Move 3 photos" });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription("Transfers arrive in the next change, so this button does nothing yet.");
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
