import type { AssistantConnection } from "./api-types";
import { ago } from "./format";

export const ASSISTANTS_INTRO =
  "Let an AI assistant such as Claude read Darkroom's logs, jobs, Pixels, Syncthing, Immich and exception counts so it can work out what's wrong, and start jobs once you turn that on below. It reads counts and states only, never photos, file names, keys or tokens.";

export const ACT_TITLE = "Let assistants run jobs";

export const ACT_SENTENCE =
  "A connected assistant can then start Run all now, Check exports now, the Immich check, the Immich reconcile and the Pixel tend, as the member who approved it. It can never leave a photo out of Immich, delete anything or change a setting. Each job it starts is in the Logs.";

export const ACT_OFF = "Assistants can only read. They can never leave a photo out of Immich, delete anything or change a setting.";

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
  return `${assistantName(connection)} will no longer be able to read Darkroom's diagnostics or start jobs. To use it again, connect it from the assistant and approve it again.`;
}
