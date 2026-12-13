// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { exceptionDetailOf, followLink, MANAGE_PATH, movedTo, navCurrent, onSetupPage, pageFor, PAGES, router, SETUP_PAGES, underSetup, watchHistory } from "./nav.svelte";

afterEach(() => { history.replaceState(null, "", "/"); router.sync(); });

const click = (init: MouseEventInit = {}) => new MouseEvent("click", { button: 0, cancelable: true, ...init });

describe("pages", () => {
  it("are the main three, Status first, then Setup", () => {
    expect(PAGES.map((p) => p.label)).toEqual(["Status", "Exceptions", "Exports", "Setup"]);
    expect(PAGES.map((p) => p.path)).toEqual(["/", "/exceptions", "/exports", MANAGE_PATH]);
    expect(MANAGE_PATH).toBe("/manage");
  });
  it("put People and devices, Imports, Move photos, Browser, Immich check, Settings and Logs under Setup, each with its page's intro", () => {
    expect(SETUP_PAGES.map((p) => [p.path, p.label])).toEqual([
      ["/people", "People and devices"], ["/imports", "Imports"], ["/transfer", "Move photos"], ["/browser", "Browser"], ["/immich-check", "Immich check"], ["/settings", "Settings"], ["/logs", "Logs"],
    ]);
    expect(SETUP_PAGES.map((p) => p.intro)).toEqual([
      "Who the family is, and which Google accounts and Pixels serve them.",
      "What each export added to the library, and what needs a look.",
      "Pick a camera in your Immich library, take a look at some of its photos, then choose who all of its photos go to.",
      "A browser running inside Darkroom, used to sign in to Google.",
      "Compares the photos Darkroom recorded as sent to Immich with what Immich holds right now.",
      "Turn third-copy removal on or off, choose which alerts Darkroom sends, and set its limits.",
      "What Darkroom's own processes wrote down, newest first, to see why something is or isn't happening.",
    ]);
    expect(PAGES.some((p) => SETUP_PAGES.some((s) => s.path === p.path))).toBe(false);
  });
  it("open every old address at its own page", () => {
    for (const [path, label] of [["/people", "People and devices"], ["/imports", "Imports"], ["/transfer", "Move photos"], ["/browser", "Browser"], ["/immich-check", "Immich check"], ["/settings", "Settings"], ["/logs", "Logs"], ["/review", "Exceptions"]]) {
      expect(pageFor(path)?.label, path).toBe(label);
      expect(pageFor(`${path}/`)?.label, `${path}/`).toBe(label);
    }
    expect(pageFor("/manage")?.label).toBe("Setup");
  });
  it("open a photo's detail under Exceptions, at /exceptions/<kind>/<id>", () => {
    expect(exceptionDetailOf("/exceptions/hold/7")).toEqual({ kind: "hold", id: 7 });
    expect(exceptionDetailOf("/exceptions/backfill/12/")).toEqual({ kind: "backfill", id: 12 });
    for (const path of ["/exceptions", "/exceptions/hold", "/exceptions/hold/x", "/exceptions/hold/7/thumb", "/exceptions/Hold/7", "/exports/hold/7"]) {
      expect(exceptionDetailOf(path), path).toBeNull();
    }
    expect(pageFor("/exceptions/hold/7")?.label).toBe("Exceptions");
    expect(navCurrent(pageFor("/exceptions/hold/7"))).toBe("/exceptions");
    expect(pageFor("/exceptions/hold/7/thumb")).toBeNull();
  });
  it("mark Setup current on a setup page and the page itself elsewhere", () => {
    for (const page of SETUP_PAGES) {
      expect(underSetup(pageFor(page.path))).toBe(true);
      expect(navCurrent(pageFor(page.path))).toBe(MANAGE_PATH);
    }
    for (const page of PAGES) {
      expect(underSetup(pageFor(page.path))).toBe(false);
      expect(navCurrent(pageFor(page.path))).toBe(page.path);
    }
    expect(navCurrent(pageFor("/review"))).toBe("/exceptions");
    expect(navCurrent(pageFor("/nowhere"))).toBeNull();
    expect(underSetup(null)).toBe(false);
  });
  it("leave /setup to the first-run wizard, apart from the Setup page at /manage", () => {
    expect(onSetupPage("/setup")).toBe(true);
    expect(onSetupPage("/setup/")).toBe(true);
    expect(onSetupPage("/manage")).toBe(false);
    expect(pageFor("/setup")).toBeNull();
  });
  it("no longer know the removed Same-shot photos page", () => {
    expect(pageFor("/same-shot")).toBeNull();
  });
  it("are found by path, with or without a trailing slash", () => {
    expect(pageFor("/")?.label).toBe("Status");
    expect(pageFor("/exports/")?.label).toBe("Exports");
    expect(pageFor("/nowhere")).toBeNull();
  });
});

describe("Review's old address", () => {
  it("opens Exceptions on Needs you filtered to possible duplicates", () => {
    expect(movedTo("/review")).toBe("/exceptions?type=possible_duplicate");
    expect(movedTo("/review/")).toBe("/exceptions?type=possible_duplicate");
    expect(movedTo("/people")).toBeNull();
    expect(pageFor("/review")?.label).toBe("Exceptions");
    expect(pageFor("/exceptions?state=on_it")?.label).toBe("Exceptions");
    router.go("/review");
    expect(`${location.pathname}${location.search}`).toBe("/exceptions?type=possible_duplicate");
    expect(router.search).toBe("?type=possible_duplicate");
    history.replaceState(null, "", "/review");
    router.sync();
    expect(router.path).toBe("/exceptions");
  });
});

describe("the router", () => {
  it("keeps the address's query", () => {
    router.go("/exceptions?state=on_it");
    expect(router.path).toBe("/exceptions");
    expect(router.search).toBe("?state=on_it");
  });

  it("follows a plain click without reloading the page", () => {
    const event = click();
    followLink(event, "/exports");
    expect(event.defaultPrevented).toBe(true);
    expect(router.path).toBe("/exports");
    expect(location.pathname).toBe("/exports");
  });

  it("leaves a modified or already handled click to the browser", () => {
    for (const init of [{ metaKey: true }, { ctrlKey: true }, { shiftKey: true }, { altKey: true }, { button: 1 }]) {
      const event = click(init);
      followLink(event, "/review");
      expect(event.defaultPrevented).toBe(false);
    }
    const handled = click();
    handled.preventDefault();
    followLink(handled, "/review");
    expect(router.path).toBe("/");
  });

  it("doesn't push the page it is already on", () => {
    const before = history.length;
    router.go("/");
    expect(history.length).toBe(before);
  });

  it("follows the back button", () => {
    const stop = watchHistory();
    history.pushState(null, "", "/imports");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(router.path).toBe("/imports");
    stop();
    history.pushState(null, "", "/browser");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(router.path).toBe("/imports");
  });
});
