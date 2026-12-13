import { LOGS_INTRO } from "./logs";
import { SUMMARY as IMMICH_CHECK_INTRO } from "./parity";
import { SETTINGS_INTRO } from "./settings";
import { INTRO as MOVE_PHOTOS_INTRO } from "./transfer";

export type Page = { path: string; label: string };
export type SetupPage = Page & { intro: string };

export const PAGES: readonly Page[] = [
  { path: "/", label: "Status" },
  { path: "/exceptions", label: "Exceptions" },
  { path: "/exports", label: "Exports" },
  { path: "/manage", label: "Setup" },
];

export const MANAGE_PATH = "/manage";

export const PEOPLE_INTRO = "Who the family is, and which Google accounts and Pixels serve them.";
export const IMPORTS_INTRO = "What each export added to the library, and what needs a look.";
export const BROWSER_INTRO = "A browser running inside Darkroom, used to sign in to Google.";

export const SETUP_PAGES: readonly SetupPage[] = [
  { path: "/people", label: "People and devices", intro: PEOPLE_INTRO },
  { path: "/imports", label: "Imports", intro: IMPORTS_INTRO },
  { path: "/transfer", label: "Move photos", intro: MOVE_PHOTOS_INTRO },
  { path: "/browser", label: "Browser", intro: BROWSER_INTRO },
  { path: "/immich-check", label: "Immich check", intro: IMMICH_CHECK_INTRO },
  { path: "/settings", label: "Settings", intro: SETTINGS_INTRO },
  { path: "/logs", label: "Logs", intro: LOGS_INTRO },
];

export function underSetup(page: Page | null): boolean {
  return page !== null && SETUP_PAGES.some((item) => item.path === page.path);
}

export function navCurrent(page: Page | null): string | null {
  if (page === null) return null;
  return underSetup(page) ? MANAGE_PATH : page.path;
}

export const SETUP_PATH = "/setup";

export function onSetupPage(path: string): boolean {
  return path.replace(/\/+$/, "") === SETUP_PATH;
}

export const MOVED: Readonly<Record<string, string>> = { "/review": "/exceptions?type=possible_duplicate" };

function trimmed(path: string): string {
  return path.length > 1 ? path.replace(/\/+$/, "") : path;
}

const EXCEPTION_DETAIL = /^\/exceptions\/([a-z_]+)\/(\d+)\/?$/;

export function exceptionDetailOf(path: string): { kind: string; id: number } | null {
  const found = EXCEPTION_DETAIL.exec(path.split(/[?#]/)[0]);
  return found ? { kind: found[1], id: Number(found[2]) } : null;
}

export function pageFor(path: string): Page | null {
  const bare = path.split(/[?#]/)[0];
  if (exceptionDetailOf(bare) !== null) return PAGES.find((page) => page.path === "/exceptions") ?? null;
  const target = (movedTo(bare) ?? bare).split(/[?#]/)[0];
  return [...PAGES, ...SETUP_PAGES].find((page) => page.path === trimmed(target)) ?? null;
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
