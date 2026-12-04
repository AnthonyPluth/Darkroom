// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { followLink, movedTo, pageFor, PAGES, router, watchHistory } from "./nav.svelte";

afterEach(() => { history.replaceState(null, "", "/"); router.sync(); });

const click = (init: MouseEventInit = {}) => new MouseEvent("click", { button: 0, cancelable: true, ...init });

describe("pages", () => {
  it("are the shell's seven, Status first", () => {
    expect(PAGES.map((p) => p.label)).toEqual(["Status", "People", "Exports", "Imports", "Exceptions", "Browser", "Move photos"]);
  });
  it("lead to the Move photos page from the navigation", () => {
    expect(pageFor("/transfer")?.label).toBe("Move photos");
    expect(PAGES.some((p) => p.path === "/transfer")).toBe(true);
  });
  it("keep the Immich check out of the seven but find it by its address", () => {
    expect(PAGES.some((p) => p.path === "/immich-check")).toBe(false);
    expect(pageFor("/immich-check")?.label).toBe("Immich check");
    expect(pageFor("/immich-check/")?.label).toBe("Immich check");
  });
  it("no longer know the removed Same-shot photos page", () => {
    expect(pageFor("/same-shot")).toBeNull();
  });
  it("are found by path, with or without a trailing slash", () => {
    expect(pageFor("/")?.label).toBe("Status");
    expect(pageFor("/people/")?.label).toBe("People");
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
