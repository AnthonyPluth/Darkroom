export type Page = { path: string; label: string };

export const PAGES: readonly Page[] = [
  { path: "/", label: "Status" },
  { path: "/people", label: "People" },
  { path: "/exports", label: "Exports" },
  { path: "/imports", label: "Imports" },
  { path: "/exceptions", label: "Exceptions" },
  { path: "/browser", label: "Browser" },
  { path: "/transfer", label: "Move photos" },
];

export const UNLISTED: readonly Page[] = [
  { path: "/immich-check", label: "Immich check" },
];

export const SETUP_PATH = "/setup";

export function onSetupPage(path: string): boolean {
  return path.replace(/\/+$/, "") === SETUP_PATH;
}

export const MOVED: Readonly<Record<string, string>> = { "/review": "/exceptions?type=possible_duplicate" };

function trimmed(path: string): string {
  return path.length > 1 ? path.replace(/\/+$/, "") : path;
}

export function pageFor(path: string): Page | null {
  const bare = path.split(/[?#]/)[0];
  const target = (movedTo(bare) ?? bare).split(/[?#]/)[0];
  return [...PAGES, ...UNLISTED].find((page) => page.path === trimmed(target)) ?? null;
}

export function movedTo(path: string): string | null {
  return Object.hasOwn(MOVED, trimmed(path)) ? MOVED[trimmed(path)] : null;
}

class Router {
  path = $state(location.pathname);
  search = $state(location.search);

  constructor() {
    this.sync();
  }

  go(target: string): void {
    const url = new URL(target, location.href);
    const next = movedTo(url.pathname) ?? `${url.pathname}${url.search}${url.hash}`;
    if (next === `${location.pathname}${location.search}${location.hash}`) return;
    history.pushState(null, "", next);
    this.sync();
  }

  sync(): void {
    const moved = movedTo(location.pathname);
    if (moved !== null) history.replaceState(null, "", moved);
    this.path = location.pathname;
    this.search = location.search;
  }
}

export const router = new Router();

export function watchHistory(): () => void {
  const sync = () => router.sync();
  window.addEventListener("popstate", sync);
  return () => window.removeEventListener("popstate", sync);
}

export function followLink(event: MouseEvent, path: string): void {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  router.go(path);
}
