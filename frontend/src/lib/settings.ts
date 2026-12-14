import type { NumberSetting, SettingsBody, SettingsView } from "./api-types";

export const SETTINGS_INTRO = "Choose which alerts Darkroom sends, and set its limits.";

export type NumberName = "import_stall_minutes" | "pixel_folder_cap_gb";

export const NUMBER_LABELS: Readonly<Record<NumberName, string>> = {
  import_stall_minutes: "Minutes before an import counts as stalled",
  pixel_folder_cap_gb: "Pixel folder limit, in GB",
};

export function bounds(setting: NumberSetting): string {
  const range = setting.most === null ? `at least ${setting.least}` : `from ${setting.least} to ${setting.most}`;
  return `${range}; the default is ${setting.default}`;
}

export function numberProblem(name: NumberName, setting: NumberSetting, value: unknown): string | null {
  const ok = typeof value === "number" && Number.isInteger(value) && value >= setting.least && (setting.most === null || value <= setting.most);
  return ok ? null : `${NUMBER_LABELS[name]} must be a whole number ${setting.most === null ? `of at least ${setting.least}` : `from ${setting.least} to ${setting.most}`}.`;
}

export function alertsOffAfter(view: SettingsView, kind: string, on: boolean): NonNullable<SettingsBody["alerts_off"]> {
  return view.alerts.filter((alert) => (alert.kind === kind ? !on : !alert.on)).map((alert) => alert.kind);
}
