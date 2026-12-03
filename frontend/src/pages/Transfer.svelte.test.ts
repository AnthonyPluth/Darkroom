// @vitest-environment jsdom
import { render, screen, waitFor, within } from "@testing-library/svelte";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TransferCameraMoveView, TransferCameraMoves, TransferCameras, TransferDetail, TransferList, TransferPhotos, TransferSummary } from "$lib/api-types";
import { reply, serve } from "../test/server";
import Transfer from "./Transfer.svelte";

afterEach(() => vi.unstubAllGlobals());

const ID = (n: number) => `aaaaaaaa-aaaa-4aaa-8aaa-${String(n).padStart(12, "0")}`;
const ready: TransferCameras = {
  ready: true, code: null, reason: null, hidden: [],
  cameras: [
    { id: "c1", label: "Example DemoPhone 1", count: 3, samples: [ID(3), ID(2), ID(1)], first: "2016-03-05", last: "2016-05-05", approximate: false, estimate: false },
    { id: "unknown", label: "Unknown camera", count: 2, samples: [ID(6), ID(5)], first: "2016-11-20", last: "2016-11-21", approximate: true, estimate: false },
  ],
  recipients: [{ id: 2, name: "Sam Example" }],
};
const grid: TransferPhotos = {
  camera: { id: "c1", label: "Example DemoPhone 1", count: 3, first: "2016-03-05", last: "2016-05-05", approximate: false, estimate: false },
  photos: [3, 2, 1].map((n) => ({ id: ID(n), name: `IMG_410${n}.JPG`, taken: `2016-0${n + 2}-05T10:30:00Z` })),
  total: 3,
  recipients: ready.recipients,
};

function show(routes: Record<string, unknown> = {}) {
  const server = serve({ "GET /api/transfer/moves": { moves: [] }, "GET /api/transfer/cameras": ready, "GET /api/transfer/cameras/c1/photos": grid, "GET /api/transfer/transfers": { transfers: [] }, ...routes });
  vi.stubGlobal("fetch", server.mock);
  render(Transfer);
  return server;
}

describe("the camera list", () => {
  it("lists each camera with its count and dates, thumbnails from the session proxy", async () => {
    show();
    const first = await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    expect(first).toHaveTextContent("3 photos");
    expect(first).toHaveTextContent("5 Mar 2016 to 5 May 2016");
    expect(screen.getByRole("button", { name: /^Unknown camera/ })).toHaveTextContent("2 photos");
    const sources = [...document.querySelectorAll("img")].map((image) => image.getAttribute("src"));
    expect(sources).toHaveLength(5);
    expect(sources.every((source) => source?.startsWith("/api/transfer/photos/") && source.endsWith("/thumb"))).toBe(true);
    expect(screen.getByText("Photos only for now: videos are not listed.")).toBeInTheDocument();
    expect(screen.queryByText(/only the first photos/)).toBeNull();
  });

  it("says which cards show UTC days because Immich gave no time zone", async () => {
    show();
    await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    expect(screen.getByRole("button", { name: /^Unknown camera/ })).toHaveTextContent("because Immich has no time zone");
    expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).not.toHaveTextContent("UTC");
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
    expect(await screen.findByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
  });
});

describe("hiding a camera", () => {
  const withHidden: TransferCameras = { ...ready, cameras: [ready.cameras[1]], hidden: [{ id: "c1", label: "Example DemoPhone 1", count: 3 }] };

  function gated(routes: Record<string, unknown>) {
    const server = serve({ "GET /api/transfer/moves": { moves: [] }, "GET /api/transfer/cameras": ready, "GET /api/transfer/cameras/c1/photos": grid, "GET /api/transfer/transfers": { transfers: [] }, ...routes });
    let open: () => void = () => {};
    const gate = new Promise<void>((resolve) => (open = resolve));
    vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => (init.method === "POST" ? gate.then(() => server.mock(url, init)) : server.mock(url, init)));
    render(Transfer);
    return { server, open: () => open() };
  }

  function twoHides(answers: { c1: boolean; unknown: boolean }) {
    const opens: Record<string, () => void> = {};
    const gates: Record<string, Promise<void>> = {};
    for (const id of ["c1", "unknown"]) gates[id] = new Promise<void>((resolve) => (opens[id] = resolve));
    const failed = reply(503, { error: "Immich could not be reached" });
    const server = serve({
      "GET /api/transfer/moves": { moves: [] }, "GET /api/transfer/cameras": ready, "GET /api/transfer/transfers": { transfers: [] },
      "POST /api/transfer/cameras/c1/hide": () => (answers.c1 ? { hidden: true } : failed),
      "POST /api/transfer/cameras/unknown/hide": () => (answers.unknown ? { hidden: true } : failed),
    });
    vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => {
      const id = /cameras\/([^/]+)\/hide$/.exec(url)?.[1];
      return id === undefined ? server.mock(url, init) : gates[id].then(() => server.mock(url, init));
    });
    render(Transfer);
    const settle = async (id: string) => {
      opens[id]();
      await waitFor(() => expect(server.sent(`POST /api/transfer/cameras/${id}/hide`)).toHaveLength(1));
      await new Promise((resolve) => setTimeout(resolve, 20));
    };
    return { settle };
  }

  async function hideBoth(): Promise<void> {
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    await userEvent.click(screen.getByRole("button", { name: "Hide Unknown camera" }));
    expect(screen.getByText("Unknown camera is hidden.")).toBeInTheDocument();
    expect(screen.queryByText("Example DemoPhone 1 is hidden.")).toBeNull();
  }

  for (const order of [["c1", "unknown"], ["unknown", "c1"]]) {
    it(`shows no notice and both cameras when hiding two cameras fails, the ${order[0]} answer first`, async () => {
      const { settle } = twoHides({ c1: false, unknown: false });
      await hideBoth();
      await settle(order[0]);
      await settle(order[1]);
      expect(screen.queryByText(/ is hidden\./)).toBeNull();
      expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
      expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /^Unknown camera/ })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /hidden camera/ })).toBeNull();
    });
  }

  it("keeps the notice of the second camera when hiding the first fails and the second succeeds", async () => {
    const { settle } = twoHides({ c1: false, unknown: true });
    await hideBoth();
    await settle("c1");
    await settle("unknown");
    expect(screen.getByText("Unknown camera is hidden.")).toBeInTheDocument();
    expect(screen.queryByText("Example DemoPhone 1 is hidden.")).toBeNull();
    expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 hidden camera" })).toBeInTheDocument();
  });

  it("brings back no older notice when hiding the first camera succeeds and the second fails", async () => {
    const { settle } = twoHides({ c1: true, unknown: false });
    await hideBoth();
    await settle("c1");
    await settle("unknown");
    expect(screen.queryByText(/ is hidden\./)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    expect(screen.getByRole("button", { name: /^Unknown camera/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 hidden camera" })).toBeInTheDocument();
  });

  function slowReload(hiddenAtStart: boolean) {
    let hidden = hiddenAtStart;
    let lists = 0;
    let open: () => void = () => {};
    const gate = new Promise<void>((resolve) => (open = resolve));
    const server = serve({
      "GET /api/transfer/moves": { moves: [] },
      "GET /api/transfer/cameras": () => (hidden ? withHidden : ready),
      "POST /api/transfer/cameras/c1/hide": () => { hidden = true; return { hidden: true }; },
      "POST /api/transfer/cameras/c1/show": () => { hidden = false; return { hidden: false }; },
      "GET /api/transfer/transfers": { transfers: [summary()] },
      "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }),
    });
    vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => {
      const answer = server.mock(url, init);
      return url === "/api/transfer/cameras" && ++lists > 1 ? answer.then((response) => gate.then(() => response)) : answer;
    });
    render(Transfer);
    return { server, open: () => open() };
  }

  async function reloadByLeaving(): Promise<void> {
    await userEvent.click(await screen.findByRole("button", { name: /3 photos to Sam Example/ }));
    await screen.findByRole("region", { name: "Progress" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
  }

  it("keeps a camera hidden when a list read before the hide was confirmed comes back after it", async () => {
    const { server, open } = slowReload(false);
    await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    await reloadByLeaving();
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    await waitFor(() => expect(server.sent("POST /api/transfer/cameras/c1/hide")).toHaveLength(1));
    open();
    await waitFor(() => expect(server.sent("GET /api/transfer/cameras")).toHaveLength(2));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    expect(screen.getByRole("button", { name: "1 hidden camera" })).toBeInTheDocument();
  });

  it("keeps a camera shown when a list read before its show was confirmed comes back after it", async () => {
    const { server, open } = slowReload(false);
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    await waitFor(() => expect(server.sent("POST /api/transfer/cameras/c1/hide")).toHaveLength(1));
    await reloadByLeaving();
    await userEvent.click(await screen.findByRole("button", { name: "1 hidden camera" }));
    await userEvent.click(screen.getByRole("button", { name: "Show Example DemoPhone 1" }));
    await waitFor(() => expect(server.sent("POST /api/transfer/cameras/c1/show")).toHaveLength(1));
    open();
    await waitFor(() => expect(server.sent("GET /api/transfer/cameras")).toHaveLength(2));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /hidden camera/ })).toBeNull();
  });

  it("keeps a camera hidden when a list read before the hide comes back while the hide is still on its way", async () => {
    let hidden = false;
    let lists = 0;
    let openList: () => void = () => {};
    let openHide: () => void = () => {};
    const listGate = new Promise<void>((resolve) => (openList = resolve));
    const hideGate = new Promise<void>((resolve) => (openHide = resolve));
    const server = serve({
      "GET /api/transfer/moves": { moves: [] },
      "GET /api/transfer/cameras": () => (hidden ? withHidden : ready),
      "POST /api/transfer/cameras/c1/hide": () => { hidden = true; return { hidden: true }; },
      "GET /api/transfer/transfers": { transfers: [summary()] },
      "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }),
    });
    vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => {
      if (init.method === "POST") return hideGate.then(() => server.mock(url, init));
      const answer = server.mock(url, init);
      return url === "/api/transfer/cameras" && ++lists > 1 ? answer.then((response) => listGate.then(() => response)) : answer;
    });
    render(Transfer);
    await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    await reloadByLeaving();
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    openList();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    openHide();
    await waitFor(() => expect(server.sent("POST /api/transfer/cameras/c1/hide")).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    expect(screen.getByRole("button", { name: "1 hidden camera" })).toBeInTheDocument();
  });

  it("hides a camera at once, says so with an undo, and does not read the list again", async () => {
    const { server, open } = gated({ "POST /api/transfer/cameras/c1/hide": { hidden: true } });
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    expect(screen.getByText("Example DemoPhone 1 is hidden.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 hidden camera" })).toBeInTheDocument();
    expect(server.sent("POST /api/transfer/cameras/c1/hide")).toHaveLength(0);
    open();
    await waitFor(() => expect(server.sent("POST /api/transfer/cameras/c1/hide")).toHaveLength(1));
    await Promise.resolve();
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    expect(screen.getByText("Example DemoPhone 1 is hidden.")).toBeInTheDocument();
    expect(server.sent("GET /api/transfer/cameras")).toHaveLength(1);
  });

  it("puts a camera back where it was with the error when hiding fails after it left the list", async () => {
    const { open } = gated({ "POST /api/transfer/cameras/c1/hide": () => reply(503, { error: "Immich could not be reached" }) });
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    const cards = screen.getAllByRole("button", { name: /^(Example DemoPhone 1|Unknown camera)/ });
    expect(cards).toHaveLength(2);
    expect(cards[0]).toHaveTextContent("Example DemoPhone 1");
    expect(cards[1]).toHaveTextContent("Unknown camera");
    expect(screen.queryByText("Example DemoPhone 1 is hidden.")).toBeNull();
    expect(screen.queryByRole("button", { name: /hidden camera/ })).toBeNull();
  });

  it("shows a camera hidden on this page again at once and keeps it hidden when showing fails", async () => {
    const { open } = gated({ "POST /api/transfer/cameras/c1/hide": { hidden: true }, "POST /api/transfer/cameras/c1/show": () => reply(503, { error: "Immich could not be reached" }) });
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    expect(screen.queryByText("Example DemoPhone 1 is hidden.")).toBeNull();
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
    expect(screen.getByText("Example DemoPhone 1 is hidden.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 hidden camera" })).toBeInTheDocument();
  });

  it("drops a camera that left the library when the list is read again after it was hidden and shown", async () => {
    let gone = false;
    show({
      "GET /api/transfer/cameras": () => (gone ? { ...ready, cameras: [ready.cameras[1]] } : ready),
      "POST /api/transfer/cameras/c1/hide": { hidden: true },
      "POST /api/transfer/cameras/c1/show": { hidden: false },
      "GET /api/transfer/transfers": { transfers: [summary()] },
      "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }),
    });
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
    expect(await screen.findByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    gone = true;
    await userEvent.click(screen.getByRole("button", { name: /3 photos to Sam Example/ }));
    await screen.findByRole("region", { name: "Progress" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    expect(await screen.findByRole("button", { name: /^Unknown camera/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull();
  });

  it("leaves the camera shown when a hide and its undo both fail", async () => {
    const { server, open } = gated({
      "POST /api/transfer/cameras/c1/hide": () => reply(503, { error: "Immich could not be reached" }),
      "POST /api/transfer/cameras/c1/show": () => reply(503, { error: "Immich could not be reached" }),
    });
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    open();
    await waitFor(() => expect(server.sent("POST /api/transfer/cameras/c1/show")).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByRole("alert")).toHaveTextContent("Immich could not be reached");
    expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    expect(screen.queryByText("Example DemoPhone 1 is hidden.")).toBeNull();
    expect(screen.queryByRole("button", { name: /hidden camera/ })).toBeNull();
  });

  it("undoes a hide", async () => {
    let hidden = false;
    const server = show({
      "GET /api/transfer/cameras": () => (hidden ? withHidden : ready),
      "POST /api/transfer/cameras/c1/hide": () => { hidden = true; return { hidden: true }; },
      "POST /api/transfer/cameras/c1/show": () => { hidden = false; return { hidden: false }; },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
    expect(await screen.findByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    expect(server.sent("POST /api/transfer/cameras/c1/show")).toHaveLength(1);
    expect(screen.queryByText("Example DemoPhone 1 is hidden.")).toBeNull();
  });

  it("lists hidden cameras behind a link with a way to show each again", async () => {
    let hidden = true;
    const server = show({ "GET /api/transfer/cameras": () => (hidden ? withHidden : ready), "POST /api/transfer/cameras/c1/show": () => { hidden = false; return { hidden: false }; } });
    const link = await screen.findByRole("button", { name: "1 hidden camera" });
    expect(screen.queryByRole("region", { name: "Hidden cameras" })).toBeNull();
    await userEvent.click(link);
    const list = screen.getByRole("region", { name: "Hidden cameras" });
    expect(list).toHaveTextContent("Example DemoPhone 1");
    expect(list).toHaveTextContent("3 photos");
    await userEvent.click(within(list).getByRole("button", { name: "Show Example DemoPhone 1" }));
    expect(await screen.findByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    expect(server.sent("POST /api/transfer/cameras/c1/show")).toHaveLength(1);
  });

  it("shows no hidden link when nothing is hidden", async () => {
    show();
    await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    expect(screen.queryByRole("button", { name: /hidden camera/ })).toBeNull();
  });

  it("says when hiding fails and keeps the list", async () => {
    show({ "POST /api/transfer/cameras/c1/hide": () => reply(503, { error: "Immich could not be reached" }) });
    await userEvent.click(await screen.findByRole("button", { name: "Hide Example DemoPhone 1" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    expect(screen.queryByText("Example DemoPhone 1 is hidden.")).toBeNull();
  });
});

describe("the preview of a camera", () => {
  async function open(extra: Record<string, unknown> = {}) {
    const server = show(extra);
    await userEvent.click(await screen.findByRole("button", { name: /^Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    return server;
  }

  it("shows the photos newest first with their file names and no tick boxes", async () => {
    await open();
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
    expect(screen.getAllByRole("listitem").map((item) => item.textContent?.trim())).toEqual(["IMG_4103.JPG", "IMG_4102.JPG", "IMG_4101.JPG"]);
    expect(screen.getByText("All 3 photos")).toBeInTheDocument();
  });

  it("says it shows 24 of N and that it is only a preview", async () => {
    const preview: TransferPhotos = { ...grid, camera: { ...grid.camera, count: 1234 }, photos: Array.from({ length: 24 }, (_, n) => ({ id: ID(n + 1), name: `IMG_${n}.JPG`, taken: "2016-03-05T10:30:00Z" })), total: 1234 };
    await open({ "GET /api/transfer/cameras/c1/photos": preview });
    expect(screen.getByText("Showing 24 of 1234 photos")).toBeInTheDocument();
    expect(screen.getByText(/only a preview/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Move all 1234 photos" })).toBeDisabled();
  });

  it("still offers the move when a camera has photos but no preview could be picked", async () => {
    const dateless = { ...ready, cameras: [{ ...ready.cameras[0], first: "", last: "", samples: [] }] };
    show({ "GET /api/transfer/cameras": dateless, "GET /api/transfer/cameras/c1/photos": { ...grid, camera: { ...grid.camera, first: "", last: "" }, photos: [], total: 12 } });
    const card = await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    expect(card).not.toHaveTextContent("Invalid");
    await userEvent.click(card);
    expect(await screen.findByText("12 photos, with no preview to show")).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    expect(screen.getByRole("button", { name: "Move all 12 photos" })).toBeEnabled();
  });

  it("says a count is an estimate when photos shared with the person may be in it", async () => {
    const shared = { ...ready, cameras: [{ ...ready.cameras[0], count: 90000, estimate: true }] };
    show({ "GET /api/transfer/cameras": shared, "GET /api/transfer/cameras/c1/photos": { ...grid, camera: { ...grid.camera, count: 90000, estimate: true }, total: 90000, photos: grid.photos } });
    const card = await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    expect(card).toHaveTextContent("about 90000 photos");
    await userEvent.click(card);
    expect(await screen.findByText("Showing 3 of about 90000 photos")).toBeInTheDocument();
    expect(screen.getByText(/may include photos that are shared with you/)).toBeInTheDocument();
  });

  it("says on the grid when its days are UTC", async () => {
    show({ "GET /api/transfer/cameras/c1/photos": { ...grid, camera: { ...grid.camera, approximate: true } } });
    await userEvent.click(await screen.findByRole("button", { name: /^Example DemoPhone 1/ }));
    expect(await screen.findByText(/because Immich has no time zone/)).toBeInTheDocument();
  });

  it("says what a transfer will do once a person is chosen, and the confirm button is disabled with its reason", async () => {
    await open();
    expect(screen.getByText("All 3 photos from Example DemoPhone 1 would move to the person you choose, leave your library and be kept in your Immich trash.")).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    expect(screen.getByText("All 3 photos from Example DemoPhone 1 would move to Sam Example, leave your library and be kept in your Immich trash.")).toBeInTheDocument();
    expect(screen.getByText("Albums, stacks, faces and favourites are not carried over.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Move all 3 photos" })).toBeEnabled();
  });

  it("keeps the move button off, with the reason, until a person is chosen", async () => {
    await open();
    const confirm = screen.getByRole("button", { name: "Move all 3 photos" });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription("Choose who receives them to continue.");
  });

  it("asks again with the dates when they change and names them in the summary", async () => {
    const server = await open();
    const narrower: TransferPhotos = { ...grid, photos: grid.photos.slice(0, 2), total: 2 };
    const again = serve({ "GET /api/transfer/cameras/c1/photos?from=2016-04-01": narrower });
    vi.stubGlobal("fetch", again.mock);
    await userEvent.type(screen.getByLabelText("From"), "2016-04-01");
    await waitFor(() => expect(screen.getByText("All 2 photos")).toBeInTheDocument());
    expect(screen.getByText(/All 2 photos from Example DemoPhone 1 from 1 Apr 2016 would move/)).toBeInTheDocument();
    expect(server.sent("GET /api/transfer/cameras/c1/photos")).toHaveLength(1);
  });

  it("says so when the dates leave no photos", async () => {
    await open();
    const none = serve({ "GET /api/transfer/cameras/c1/photos?to=2000-01-01": { ...grid, photos: [], total: 0 } });
    vi.stubGlobal("fetch", none.mock);
    await userEvent.type(screen.getByLabelText("To"), "2000-01-01");
    expect(await screen.findByText("No photos from this camera fall in those dates.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Move all 0 photos" })).toBeDisabled();
  });

  it("keeps the date inputs when a range cannot be counted, so the dates can be narrowed", async () => {
    await open();
    const wide = "that camera has too many photos to count one date range here; narrow the dates or move without dates";
    const refused = serve({ "GET /api/transfer/cameras/c1/photos?from=2000-01-01": () => reply(409, { error: wide }), "GET /api/transfer/cameras/c1/photos?from=2000-01-01&to=2000-01-02": grid });
    vi.stubGlobal("fetch", refused.mock);
    await userEvent.type(screen.getByLabelText("From"), "2000-01-01");
    expect(await screen.findByRole("alert")).toHaveTextContent("too many photos");
    await userEvent.type(screen.getByLabelText("To"), "2000-01-02");
    await screen.findByRole("list", { name: "Photos" });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says there is no one to move photos to when no one else has a key", async () => {
    show({ "GET /api/transfer/cameras/c1/photos": { ...grid, recipients: [] } });
    await userEvent.click(await screen.findByRole("button", { name: /^Example DemoPhone 1/ }));
    expect(await screen.findByText(/No one else has an Immich key saved yet/)).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("shows a failed grid with a way to try again and goes back to the cameras", async () => {
    let attempts = 0;
    show({ "GET /api/transfer/cameras/c1/photos": () => (++attempts === 1 ? reply(503, { error: "Immich could not be reached" }) : grid) });
    await userEvent.click(await screen.findByRole("button", { name: /^Example DemoPhone 1/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    expect(await screen.findByRole("button", { name: /^Unknown camera/ })).toBeInTheDocument();
    expect(within(document.body).queryByRole("list", { name: "Photos" })).toBeNull();
  });
});

const counts = (over: Partial<TransferSummary["counts"]> = {}): TransferSummary["counts"] => ({ planned: 0, verified: 0, trash_requested: 0, trashed: 0, refused: 0, held: 0, total: 3, ...over });
const summary = (over: Partial<TransferSummary> = {}): TransferSummary => ({ id: 7, recipient: "Sam Example", state: "active", started: 1_800_000_000, counts: counts({ planned: 3 }), ...over });
const detail = (state: TransferSummary["state"], failures: TransferDetail["failures"], over: Partial<TransferSummary["counts"]> = {}, recipient = "Sam Example"): TransferDetail => ({
  transfer: summary({ state, recipient, counts: counts(over) }),
  failures,
});
const failure = (reason: string, count = 1, waiting = false): TransferDetail["failures"][number] => ({ reason, count, waiting });

const moved = (over: Partial<TransferCameraMoveView> = {}): TransferCameraMoveView => ({ id: 4, state: "done", found: 3, reason: null, code: null, transfer: summary(), ...over });

describe("moving a whole camera", () => {
  async function ready(routes: Record<string, unknown> = {}) {
    const server = show({ "POST /api/transfer/cameras/c1/move": moved({ state: "resolving", transfer: null, found: 0 }), "GET /api/transfer/moves/4": moved(),
      "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }), ...routes });
    await userEvent.click(await screen.findByRole("button", { name: /^Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    return server;
  }

  async function confirm() {
    await userEvent.click(screen.getByRole("button", { name: "Move all 3 photos" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Move all 3 photos" }));
  }

  it("asks again in a dialog that says what happens, and sends nothing until it is confirmed", async () => {
    const server = await ready();
    await userEvent.click(screen.getByRole("button", { name: "Move all 3 photos" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Move all 3 photos to Sam Example?")).toBeInTheDocument();
    expect(within(dialog).getAllByText("All 3 photos from Example DemoPhone 1 move to Sam Example, leave your library and are kept in your Immich trash.").length).toBeGreaterThan(0);
    expect(within(dialog).getByText(/copies each photo into their library and checks the copy first/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Darkroom never empties it/)).toBeInTheDocument();
    expect(server.sent("POST /api/transfer/cameras/c1/move")).toHaveLength(0);
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(server.sent("POST /api/transfer/cameras/c1/move")).toHaveLength(0);
  });

  it("sends the receiver and the dates, never photo ids, then finds the photos and shows the progress page", async () => {
    const server = await ready();
    await confirm();
    expect(await screen.findByRole("region", { name: "Progress" })).toHaveTextContent("Moving to Sam Example");
    expect(server.sent("POST /api/transfer/cameras/c1/move")[0].body).toEqual({ recipient: 2, since: "", until: "" });
    expect(screen.getByRole("progressbar", { name: "Photos moved" })).toBeInTheDocument();
  });

  it("sends the chosen dates", async () => {
    const server = await ready();
    const again = serve({ "GET /api/transfer/cameras/c1/photos?from=2016-04-01": grid, "GET /api/transfer/cameras/c1/photos?from=2016-04-01&to=2016-05-01": grid, "POST /api/transfer/cameras/c1/move": moved(), "GET /api/transfer/moves/4": moved(),
      "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }) });
    vi.stubGlobal("fetch", again.mock);
    await userEvent.type(screen.getByLabelText("From"), "2016-04-01");
    await userEvent.type(await screen.findByLabelText("To"), "2016-05-01");
    await waitFor(() => expect(again.sent("GET /api/transfer/cameras/c1/photos?from=2016-04-01&to=2016-05-01").length).toBeGreaterThan(0));
    await confirm();
    await screen.findByRole("region", { name: "Progress" });
    expect(again.sent("POST /api/transfer/cameras/c1/move")[0].body).toEqual({ recipient: 2, since: "2016-04-01", until: "2016-05-01" });
    expect(server.sent("POST /api/transfer/cameras/c1/move")).toHaveLength(0);
  });

  it("says it is still finding the photos, with how many so far, before copying starts", async () => {
    await ready({ "GET /api/transfer/moves/4": moved({ state: "resolving", found: 500, transfer: summary() }) });
    await confirm();
    const finding = await screen.findByRole("region", { name: "Finding photos" });
    expect(finding).toHaveTextContent("Finding this camera's photos. Copying starts once they are all found.");
    expect(finding).toHaveTextContent("500 photos found so far.");
    expect(await screen.findByRole("region", { name: "Progress" })).toBeInTheDocument();
  });

  it("shows why the listing is waiting, when it is", async () => {
    await ready({ "GET /api/transfer/moves/4": moved({ state: "resolving", found: 500, transfer: summary(), reason: "Waiting, will try again: Immich could not be reached" }) });
    await confirm();
    expect(await screen.findByRole("region", { name: "Finding photos" })).toHaveTextContent("Waiting, will try again: Immich could not be reached");
  });

  it("shows the prompt, and moves nothing, when the key is not an administrator's", async () => {
    const message = "Darkroom can move a photo to Immich's trash only when the person's Immich user is an administrator: make the person's Immich user an administrator, or move these photos in Immich itself";
    await ready({ "GET /api/transfer/moves/4": moved({ state: "failed", transfer: null, found: 0, reason: message, code: "not_admin" }) });
    await confirm();
    const prompt = await screen.findByRole("region", { name: "The move stopped" });
    expect(prompt).toHaveTextContent("Your Immich key can't move photos yet");
    expect(prompt).toHaveTextContent(message);
    expect(prompt).toHaveTextContent("Nothing was moved. Your photos are all still in your library.");
    expect(screen.queryByRole("region", { name: "Progress" })).toBeNull();
  });

  it("says why a move stopped and keeps what was already planned in view", async () => {
    await ready({ "GET /api/transfer/moves/4": moved({ state: "failed", reason: "Immich answered 500" }) });
    await confirm();
    expect(await screen.findByRole("region", { name: "The move stopped" })).toHaveTextContent("Immich answered 500");
    expect(await screen.findByRole("region", { name: "Progress" })).toBeInTheDocument();
  });

  it("shows another refusal in the dialog and keeps the page as it was", async () => {
    await ready({ "POST /api/transfer/cameras/c1/move": () => reply(409, { error: "choose a person who has an Immich key saved in Darkroom", code: "refused" }) });
    await confirm();
    expect(await screen.findByText("choose a person who has an Immich key saved in Darkroom")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Progress" })).toBeNull();
  });

  it("says nothing new was started when every photo was already planned or moved", async () => {
    await ready({ "GET /api/transfer/moves/4": moved({ transfer: null, found: 3 }) });
    await confirm();
    expect(await screen.findByText("Nothing new to move: those photos are already being moved or were moved.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    expect(await screen.findByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
  });
});

describe("moves that were not finished", () => {
  const listing = (over: Partial<TransferCameraMoves["moves"][number]> = {}) => ({ id: 4, state: "resolving" as const, found: 500, reason: null, recipient: "Sam Example", transfer: null, ...over });

  it("finds a move that is still listing after a reload and reopens its page", async () => {
    show({ "GET /api/transfer/moves": { moves: [listing()] }, "GET /api/transfer/moves/4": moved({ state: "resolving", found: 500, transfer: summary() }),
      "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }) });
    const recentList = await screen.findByRole("region", { name: "Recent moves" });
    const card = within(recentList).getByRole("button", { name: /500 photos to Sam Example/ });
    expect(card).toHaveTextContent("Finding photos");
    await userEvent.click(card);
    expect(await screen.findByRole("region", { name: "Finding photos" })).toHaveTextContent("500 photos found so far.");
    expect(await screen.findByRole("region", { name: "Progress" })).toBeInTheDocument();
  });

  it("shows exactly one card for a move that has planned a page: the camera move, not also its transfer", async () => {
    show({ "GET /api/transfer/moves": { moves: [listing({ transfer: 7 })] }, "GET /api/transfer/transfers": { transfers: [summary({ id: 7 }), summary({ id: 6, recipient: "Kit Example", state: "finished", counts: counts({ trashed: 3 }) })] } });
    const recentList = await screen.findByRole("region", { name: "Recent moves" });
    expect(within(recentList).getAllByRole("button")).toHaveLength(2);
    expect(within(recentList).getByRole("button", { name: /500 photos to Sam Example/ })).toBeInTheDocument();
    expect(within(recentList).getByRole("button", { name: /3 photos to Kit Example/ })).toBeInTheDocument();
  });

  it("shows a move waiting before its first page, with why", async () => {
    show({ "GET /api/transfer/moves": { moves: [listing({ found: 0, reason: "Waiting, will try again: Immich could not be reached" })] },
      "GET /api/transfer/moves/4": moved({ state: "resolving", found: 0, transfer: null, reason: "Waiting, will try again: Immich could not be reached" }) });
    const card = await screen.findByRole("button", { name: /0 photos to Sam Example/ });
    expect(card).toHaveTextContent("Waiting, will try again: Immich could not be reached");
    await userEvent.click(card);
    expect(await screen.findByRole("region", { name: "Finding photos" })).toHaveTextContent("Waiting, will try again: Immich could not be reached");
  });

  it("shows a move that failed after planning some pages, with its reason, and what was planned", async () => {
    show({ "GET /api/transfer/moves": { moves: [listing({ state: "failed", reason: "Immich answered 502" })] },
      "GET /api/transfer/moves/4": moved({ state: "failed", reason: "Immich answered 502" }), "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }) });
    const card = await screen.findByRole("button", { name: /500 photos to Sam Example/ });
    expect(card).toHaveTextContent("The move stopped: Immich answered 502");
    await userEvent.click(card);
    expect(await screen.findByRole("region", { name: "The move stopped" })).toHaveTextContent("Immich answered 502");
    expect(await screen.findByRole("region", { name: "Progress" })).toBeInTheDocument();
  });

  it("says when the unfinished moves cannot be loaded and offers to try again", async () => {
    let attempts = 0;
    show({ "GET /api/transfer/moves": () => (++attempts === 1 ? reply(503, { error: "Darkroom could not read its moves" }) : { moves: [] }) });
    expect(await screen.findByRole("alert")).toHaveTextContent("could not read its moves");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });
});

describe("recent moves and the progress page", () => {
  const recent: TransferList = { transfers: [summary({ id: 7, counts: counts({ trashed: 2, refused: 1 }) }), summary({ id: 6, recipient: "Kit Example", state: "finished", counts: counts({ trashed: 3 }) })] };

  it("lists recent moves on the camera list and opens one", async () => {
    show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/7": detail("active", [], { trashed: 2, refused: 1 }) });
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
    expect(screen.getByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
    await userEvent.click(within(list).getByRole("button", { name: "Try again" }));
    const again = await screen.findByRole("region", { name: "Recent moves" });
    expect(await within(again).findByRole("button", { name: /3 photos to Sam Example/ })).toBeInTheDocument();
    expect(within(again).queryByRole("alert")).toBeNull();
  });

  it("still lists recent moves, and opens one, when the cameras cannot load", async () => {
    show({ "GET /api/transfer/cameras": reply(503, { error: "Immich could not be reached" }), "GET /api/transfer/transfers": recent,
      "GET /api/transfer/transfers/7": detail("active", [], { trashed: 2, refused: 1 }) });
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
    await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    expect(await within(await screen.findByRole("region", { name: "Recent moves" })).findByRole("alert")).toHaveTextContent("does not know which person");
  });

  it("refreshes the cameras when it returns from a move, so moved photos and emptied cameras go", async () => {
    let moved = false;
    const afterMove: TransferCameras = { ...ready, cameras: [ready.cameras[1]] };
    const server = show({
      "GET /api/transfer/cameras": () => (moved ? afterMove : ready),
      "GET /api/transfer/transfers": recent,
      "POST /api/transfer/cameras/c1/move": () => { moved = true; return { id: 4, state: "done", found: 3, reason: null, code: null, transfer: summary() }; },
      "GET /api/transfer/moves/4": { id: 4, state: "done", found: 3, reason: null, code: null, transfer: summary() },
      "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }),
    });
    await userEvent.click(await screen.findByRole("button", { name: /^Example DemoPhone 1/ }));
    await screen.findByRole("list", { name: "Photos" });
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Receiving person" }), "Sam Example");
    await userEvent.click(screen.getByRole("button", { name: "Move all 3 photos" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Move all 3 photos" }));
    await screen.findByRole("region", { name: "Progress" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Example DemoPhone 1/ })).toBeNull());
    expect(screen.getByRole("button", { name: /^Unknown camera/ })).toBeInTheDocument();
    expect(server.sent("GET /api/transfer/cameras").length).toBeGreaterThan(1);
  });

  it("shows no recent moves section when there are none", async () => {
    show({ "GET /api/transfer/transfers": { transfers: [] } });
    await screen.findByRole("button", { name: /^Example DemoPhone 1/ });
    expect(screen.queryByRole("region", { name: "Recent moves" })).toBeNull();
  });

  it("shows counts and one line per reason, and no photo at all", async () => {
    show({
      "GET /api/transfer/transfers": recent,
      "GET /api/transfer/transfers/7": detail("active", [
        failure("the photo's date changed in Immich after it was copied, so nothing was moved out of the library", 2),
        failure("a Pixel still holds a copy that is checked against this photo in Immich", 1, true),
      ], { trashed: 2, trash_requested: 1, verified: 1, planned: 1, refused: 2, held: 1, total: 7 }),
    });
    await userEvent.click(await screen.findByRole("button", { name: /3 photos to Sam Example/ }));
    const progress = await screen.findByRole("region", { name: "Progress" });
    expect(within(progress).getByText("2 photos failed: the photo's date changed in Immich after it was copied, so nothing was moved out of the library")).toBeInTheDocument();
    expect(within(progress).getByText("1 photo waiting: a Pixel still holds a copy that is checked against this photo in Immich")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Photos in this move" })).toBeNull();
    expect(document.querySelectorAll("img")).toHaveLength(0);
    expect(screen.getByRole("progressbar", { name: "Photos moved" })).toHaveAttribute("aria-valuenow", "57");
    expect(screen.getByText("A photo that failed stays in your library. Pick it again to try again.")).toBeInTheDocument();
  });

  it("lists no reasons when nothing failed or waits", async () => {
    show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }) });
    await userEvent.click(await screen.findByRole("button", { name: /3 photos to Sam Example/ }));
    const progress = await screen.findByRole("region", { name: "Progress" });
    expect(within(progress).queryByRole("list")).toBeNull();
  });

  it("says a finished move finished and stops asking for news", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/6": detail("finished", [], { trashed: 3 }, "Kit Example") });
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
      const server = show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/7": detail("active", [], { planned: 3 }) });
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
    show({ "GET /api/transfer/transfers": recent, "GET /api/transfer/transfers/7": () => (++attempts === 1 ? reply(503, { error: "Immich could not be reached" }) : detail("active", [], { planned: 3 })) });
    await userEvent.click(await screen.findByRole("button", { name: /3 photos to Sam Example/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Immich could not be reached");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByRole("region", { name: "Progress" });
    await userEvent.click(screen.getByRole("button", { name: "All cameras" }));
    expect(await screen.findByRole("button", { name: /^Example DemoPhone 1/ })).toBeInTheDocument();
  });
});
