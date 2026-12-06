import type { NumberSetting, SettingsBody, SettingsView } from "./api-types";

export const SETTINGS_INTRO = "Turn third-copy removal on or off, choose which alerts Darkroom sends, and set its limits.";

export const DRY_RUN = "python run.py third-copies dry-run";

export type NumberName = "third_copy_min_age_days" | "third_copy_per_run" | "import_stall_minutes" | "pixel_folder_cap_gb";

export const NUMBER_LABELS: Readonly<Record<NumberName, string>> = {
  third_copy_min_age_days: "Minimum age, in days",
  third_copy_per_run: "Most files removed a day",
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

export function removalSentence(view: SettingsView): string {
  const age = view.third_copy_min_age_days.value;
  const most = view.third_copy_per_run.value;
  return `Once a day, Darkroom will delete its own copy of a photo from a person's google-only/ and originals/immich/ folders when Immich and Google Photos both hold it, proved at least ${age} days ago, and at most ${most} files a day.`;
}

export const REMOVAL_KEPT = "Nothing in Immich, Google Photos, originals/legacy/ or on a phone is touched, and a file Darkroom cannot prove is kept.";
export const REMOVAL_DRY_RUN = `To see first exactly which files would go, run ${DRY_RUN}: it lists them and deletes nothing.`;
export const REMOVAL_OFF = "Off: Darkroom keeps its own copy of every photo.";
