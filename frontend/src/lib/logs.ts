import type { LogLine } from "./api-types";

export const LOGS_INTRO = "What Darkroom's own processes wrote down, newest first, to see why something is or isn't happening.";
export const TITLE = "Logs";
export const FILTER = "Filter";
export const FILTER_HINT = "Shows only lines whose event, process or fields contain this text, such as pixel or syncthing.";
export const REFRESH = "Refresh";
export const REFRESHING = "Refreshing...";
export const OLDER = "Load older lines";
export const LOADING_OLDER = "Loading...";
export const NOTHING = "Nothing has been logged yet.";
export const FAILED = "Couldn't load the logs";
export const PAGE_SIZE = 100;
export const TYPING_PAUSE_MS = 300;

export function logsAddress(filter: string, before: number | null = null): `/api/logs?${string}` {
  const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
  if (filter.trim()) query.set("q", filter.trim());
  if (before !== null) query.set("before", String(before));
  return `/api/logs?${query.toString()}`;
}

export function noneMatch(filter: string): string {
  return `No lines contain “${filter.trim()}”.`;
}

export function fieldsOf(line: LogLine): { name: string; value: string }[] {
  return Object.entries(line.fields).map(([name, value]) => ({ name, value: String(value) }));
}

const stamp = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

export function stampOf(time: number): string {
  return stamp.format(new Date(time * 1000));
}

export function lineKey(line: LogLine, index: number): string {
  return `${line.time}-${line.process}-${index}`;
}
