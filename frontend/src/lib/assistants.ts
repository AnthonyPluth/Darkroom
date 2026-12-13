import type { AssistantConnection } from "./api-types";
import { ago } from "./format";

export const ASSISTANTS_INTRO =
  "Let an AI assistant such as Claude read Darkroom's logs, jobs, Pixels, Syncthing, Immich and exception counts so it can work out what's wrong. It reads counts and states only, never photos, file names, keys or tokens, and changes nothing.";

export const CONNECT_STEPS = "Add this address to your assistant as a custom connector, then approve it in Darkroom when it asks.";

export const NO_CONNECTIONS = "No assistant is connected.";

export function assistantName(connection: AssistantConnection): string {
  return connection.client?.trim() || "An assistant";
}

export function connectionLine(connection: AssistantConnection, now: number): string {
  const used = connection.last_used === null ? "not used yet" : `last used ${ago(connection.last_used, now)}`;
  return `Approved by ${connection.who} ${ago(connection.created, now)}, ${used}`;
}

export function disconnectMessage(connection: AssistantConnection): string {
  return `${assistantName(connection)} will no longer be able to read Darkroom's diagnostics. To use it again, connect it from the assistant and approve it again.`;
}
