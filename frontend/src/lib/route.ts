import type { AlertView, ExceptionRow, PersonStatus } from "./api-types";
import { addressOf, typeLabel } from "./exceptions";
import { lasted } from "./format";
import { thousands } from "./inProgress";
import { signInPath } from "./remoteBrowser";
import { alertChip, needsSentence, pixelSyncthing } from "./view";

export type RouteName = "iphone" | "google";
export type StopState = "reached" | "stop" | "off";
export type Link = { path: string; label: string };
export type Hold = { key: string; route: RouteName | null; stop: string | null; count: number | null; reasons: string[]; reason: string; messages: string[]; action: Link | null; since: number | null };
export type Route = { name: RouteName; label: string; stops: { name: string; state: StopState }[]; reached: number };
export type PersonRoute = { routes: Route[]; holds: Hold[]; since: number | null };

export const STOPS: Record<RouteName, readonly string[]> = {
  iphone: ["iPhone", "Immich", "Pixel", "Google"],
  google: ["Google", "Takeout", "Darkroom", "Immich"],
};

const ROUTE_LABELS: Record<RouteName, string> = { iphone: "From the iPhone to Google Photos", google: "From Google Photos to Immich" };

const BROWSER: Link = { path: "/browser", label: "Open remote browser" };
const EXPORTS: Link = { path: "/exports", label: "Open Exports" };
const PEOPLE: Link = { path: "/people", label: "Open People" };

type Place = { route: RouteName; stop: string; action: Link };

const ALERT_PLACES: Record<string, Place> = {
  sign_in_needed: { route: "google", stop: "Takeout", action: BROWSER },
  wrong_account: { route: "google", stop: "Takeout", action: BROWSER },
  schedule_ending: { route: "google", stop: "Takeout", action: EXPORTS },
  schedule_renewal_failed: { route: "google", stop: "Takeout", action: EXPORTS },
  schedule_renewal_unconfirmed: { route: "google", stop: "Takeout", action: EXPORTS },
  export_expiring: { route: "google", stop: "Takeout", action: EXPORTS },
  originals_unmatched: { route: "iphone", stop: "Immich", action: PEOPLE },
  pixel_held: { route: "iphone", stop: "Pixel", action: PEOPLE },
  syncthing_down: { route: "iphone", stop: "Pixel", action: PEOPLE },
  syncthing_settings_failed: { route: "iphone", stop: "Pixel", action: PEOPLE },
  syncthing_version: { route: "iphone", stop: "Pixel", action: PEOPLE },
  share_check_failed: { route: "iphone", stop: "Pixel", action: PEOPLE },
};

const SOURCE_PLACES: Record<ExceptionRow["source"], { route: RouteName; stop: string }> = {
  pixel: { route: "iphone", stop: "Pixel" },
  import: { route: "google", stop: "Darkroom" },
  kept: { route: "google", stop: "Darkroom" },
  backfill: { route: "google", stop: "Darkroom" },
};

const SIGN_IN_ALERTS = ["sign_in_needed", "wrong_account"];

type Accounts = readonly Pick<PersonStatus["accounts"][number], "id" | "email">[];

function signInLink(accountId: number | undefined): Link {
  return accountId === undefined ? BROWSER : { ...BROWSER, path: signInPath(accountId) };
}

export function alertAction(alert: Pick<AlertView, "kind" | "subject">, accounts: Accounts): Link | null {
  return SIGN_IN_ALERTS.includes(alert.kind) ? signInLink(accounts.find((account) => account.email === alert.subject)?.id) : (ALERT_PLACES[alert.kind]?.action ?? null);
}

export function placeOf(kind: string): Place | null {
  return ALERT_PLACES[kind] ?? null;
}

export function routesOf(person: Pick<PersonStatus, "pixels" | "accounts">): RouteName[] {
  const found: RouteName[] = [];
  if (person.pixels.length > 0) found.push("iphone");
  if (person.accounts.length > 0) found.push("google");
  return found;
}

function alertHold(alert: AlertView, accounts: Accounts): Hold {
  const place = ALERT_PLACES[alert.kind] ?? null;
  return { key: `alert-${alert.id}`, route: place?.route ?? null, stop: place?.stop ?? null, count: null, reasons: [alertChip(alert.kind).label], reason: "", messages: alert.message ? [alert.message] : [], action: alertAction(alert, accounts), since: alert.opened };
}

function signInHolds(person: Pick<PersonStatus, "accounts" | "alerts">): Hold[] {
  if (person.alerts.some((alert) => SIGN_IN_ALERTS.includes(alert.kind))) return [];
  return person.accounts.filter((account) => account.session_state === "needs_sign_in").map((account) => ({
    key: `account-${account.id}`, route: "google", stop: "Takeout", count: null, reasons: [`${account.email}: ${alertChip("sign_in_needed").label}`], reason: "", messages: [], action: signInLink(account.id), since: account.session_checked,
  }));
}

function pixelHolds(person: Pick<PersonStatus, "pixels">, now: number): Hold[] {
  return person.pixels.flatMap((pixel) => {
    if (pixel.syncthing === null) return [];
    const shown = pixelSyncthing(pixel.syncthing, now);
    if (shown.tone === "ok") return [];
    return [{ key: `pixel-${pixel.id}`, route: "iphone" as const, stop: "Pixel", count: null, reasons: [`${pixel.name}: ${shown.label}`], reason: "", messages: [], action: PEOPLE, since: pixel.syncthing.last_seen ?? pixel.last_sync }];
  });
}

function typeLabels(rows: readonly ExceptionRow[]): string[] {
  const totals = new Map<string, number>();
  for (const row of rows) totals.set(row.type, (totals.get(row.type) ?? 0) + row.count);
  return [...totals.entries()].sort(([a, x], [b, y]) => y - x || typeLabel(a).localeCompare(typeLabel(b))).map(([type]) => typeLabel(type));
}

export const SHOWN_REASONS = 2;

export function reasonLine(reasons: readonly string[]): string {
  const unique = [...new Set(reasons)];
  const shown = unique.slice(0, SHOWN_REASONS).join(", ");
  const rest = unique.length - SHOWN_REASONS;
  return rest > 0 ? `${shown}, and ${rest} more` : shown;
}

function merged(holds: readonly Hold[]): Hold[] {
  const places = new Map<string, Hold[]>();
  for (const hold of holds) {
    const key = `${hold.route ?? "none"}|${hold.stop ?? "none"}`;
    places.set(key, [...(places.get(key) ?? []), hold]);
  }
  return [...places.entries()].map(([key, members]) => {
    const counted = members.filter((hold) => hold.count !== null);
    const ordered = [...counted, ...members.filter((hold) => hold.count === null)];
    const times = members.flatMap((hold) => (hold.since === null ? [] : [hold.since]));
    return {
      key, route: members[0].route, stop: members[0].stop, count: counted.length === 0 ? null : counted.reduce((total, hold) => total + (hold.count ?? 0), 0),
      reasons: ordered.flatMap((hold) => hold.reasons), reason: reasonLine(ordered.flatMap((hold) => hold.reasons)), messages: [...new Set(ordered.flatMap((hold) => hold.messages))], action: ordered[0].action,
      since: times.length === 0 ? null : Math.min(...times),
    };
  });
}

function exceptionHolds(person: Pick<PersonStatus, "id">, rows: readonly ExceptionRow[], present: readonly RouteName[]): Hold[] {
  const mine = rows.filter((row) => row.person_id === person.id && row.state === "needs_you");
  const places = new Map<string, ExceptionRow[]>();
  for (const row of mine) {
    const place = SOURCE_PLACES[row.source];
    const key = present.includes(place.route) ? `${place.route}|${place.stop}` : "elsewhere";
    places.set(key, [...(places.get(key) ?? []), row]);
  }
  const action = { path: addressOf({ state: "needs_you", type: null, person: String(person.id), source: null }), label: "Open Exceptions" };
  return [...places.entries()].map(([key, members]) => {
    const [route, stop] = key === "elsewhere" ? [null, null] : (key.split("|") as [RouteName, string]);
    return {
      key: `exceptions-${key}`, route, stop, count: members.reduce((total, row) => total + row.count, 0), reasons: typeLabels(members), reason: "", messages: [], action,
      since: Math.min(...members.map((row) => row.since)),
    };
  });
}

export function personRoute(person: PersonStatus, rows: readonly ExceptionRow[], now: number): PersonRoute {
  const present = routesOf(person);
  const holds = merged([...person.alerts.map((alert) => alertHold(alert, person.accounts)), ...signInHolds(person), ...pixelHolds(person, now), ...exceptionHolds(person, rows, present)]
    .map((hold) => (hold.route !== null && !present.includes(hold.route) ? { ...hold, route: null, stop: null } : hold)));
  const held = present.filter((name) => holds.some((hold) => hold.route === name));
  const routes = (held.length > 0 ? held : present).map((name) => routeOf(name, holds));
  const order = (hold: Hold) => (hold.route === null ? STOPS.iphone.length * 2 : present.indexOf(hold.route) * STOPS.iphone.length + STOPS[hold.route].indexOf(hold.stop ?? ""));
  const sorted = [...holds].sort((a, b) => order(a) - order(b));
  const times = holds.flatMap((hold) => (hold.since === null ? [] : [hold.since]));
  return { routes, holds: sorted, since: holds.length === 0 ? null : times.length === 0 ? now : Math.min(...times) };
}

function routeOf(name: RouteName, holds: readonly Hold[]): Route {
  const stopped = new Set(holds.filter((hold) => hold.route === name).map((hold) => hold.stop));
  const first = STOPS[name].findIndex((stop) => stopped.has(stop));
  const reached = first === -1 ? STOPS[name].length - 1 : first;
  return {
    name, label: ROUTE_LABELS[name], reached,
    stops: STOPS[name].map((stop, index) => ({ name: stop, state: stopped.has(stop) ? "stop" : index <= reached ? "reached" : "off" })),
  };
}

export function heldTag(since: number | null, now: number): string {
  return since === null ? "Clear" : `Held ${lasted(now - since)}`;
}

export function heldHeadline(held: number): string {
  return `${held === 1 ? "1 photo" : `${thousands(held)} photos`} ${held === 1 ? "is" : "are"} held`;
}

export function onTheirWay(count: number): string | null {
  if (count <= 0) return null;
  return count === 1 ? "1 more is on its way." : `${thousands(count)} more are on their way.`;
}

export function holdCount(hold: Pick<Hold, "count">): string | null {
  return hold.count === null ? null : thousands(hold.count);
}

export function bandSub(onIt: number, alerts: number, waiting: number): string {
  const needs = alerts === 0 && waiting > 0 ? null : needsSentence(alerts);
  return [onTheirWay(onIt), needs].filter((part) => part !== null).join(" ");
}
