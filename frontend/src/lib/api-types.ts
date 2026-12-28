export interface AccountCreateBody {
  email: string;
  default_person_id: number;
  google_password?: string;
}

export interface AccountPatchBody {
  email?: string;
  default_person_id?: number;
  google_password?: string | null;
}

export interface AccountReply {
  account: AccountView;
}

export interface AccountState {
  id: number;
  email: string;
  session_state: string;
  session_checked: number | null;
  schedule_end: number | null;
}

export interface AccountView {
  id: number;
  email: string;
  default_person_id: number;
  session_state: string;
  session_checked: number | null;
  schedule_created: number | null;
  schedule_end: number | null;
  renew_from: number | null;
  served_people: number[];
  google_password: "none" | "saved" | "refused" | "unreadable";
  created: number;
}

export interface Accounts {
  accounts: AccountView[];
}

export interface AlertSetting {
  kind: "syncthing_down" | "syncthing_settings_failed" | "syncthing_version" | "share_check_failed" | "pixel_held";
  title: string;
  on: boolean;
}

export interface AlertView {
  id: number;
  kind: string;
  subject: string;
  message: string;
  link: string | null;
  opened: number;
}

export interface AssistantConnection {
  id: number;
  client: string | null;
  who: string;
  created: number;
  last_used: number | null;
}

export interface Assistants {
  url: string | null;
  reason: string | null;
  connections: AssistantConnection[];
}

export interface BrowserJobReply {
  job: BrowserJobView;
}

export interface BrowserJobView {
  id: number;
  account_id: number;
  kind: string;
  status: string;
  created: number;
  started: number | null;
  heartbeat: number | null;
  finished: number | null;
  browser_opened: number | null;
  message: string;
  needs_check: boolean;
  checked: string | null;
  has_capture: boolean;
  capture_files: string[];
}

export interface BrowserJobs {
  jobs: BrowserJobView[];
}

export interface BrowserView {
  vnc_url: string | null;
  worker_last_seen: number | null;
  on_screen_job: number | null;
}

export interface CheckNowReply {
  jobs: BrowserJobView[];
  skipped: number;
}

export interface ClaimBody {
  worker?: string;
  lane?: "any" | "interactive";
  wait?: number;
}

export interface DecisionReply {
  decision: DecisionView;
}

export interface DecisionView {
  id: number;
  export_id: number;
  account_id: number;
  name: string | null;
  path: string | null;
  person_id: number | null;
  tier: number;
  reason: string;
  decided_by: string;
  decided_at: number;
  reversed_at: number | null;
  matched_item_id: number | null;
  takeout_item_id: number | null;
  review_status: string | null;
}

export interface Decisions {
  decisions: DecisionView[];
  total: number;
  page: number;
  page_size: number;
}

export interface DemoBackfillBody {
  state: "changed" | "live" | "account";
}

export interface DemoImmichBody {
  person: string;
  state: "not_ready" | "pausing" | "on";
}

export interface DemoParityBody {
  state: "disagreements" | "stopped" | "no_key";
}

export interface DemoSyncthingBody {
  state: "running" | "down" | "share_check_failed" | "pixel_not_connected" | "pixel_not_accepted" | "pixel_accepted";
}

export interface DemoTransfersBody {
  state: "seeded" | "moves_unreadable";
}

export interface DoneBody {
  result?: Record<string, unknown>;
}

export interface DownloadPartPlan {
  number: number;
  bytes: number | null;
  status: string;
  filename: string | null;
  downloads_used: number;
  attempts: number;
  max_downloads: number;
  max_attempts: number;
  sign_in_prompts: number;
}

export interface DownloadPlan {
  export_id: number;
  google_id: string;
  person: string;
  folder: string;
  part_count: number;
  parts: DownloadPartPlan[];
}

export type DownloadPlanBody = Record<string, never>;

export interface EnqueueBody {
  account_id: number;
  kind: string;
}

export interface EnrichmentGap {
  differs: string[];
  recorded_at: number;
  filled_at: number | null;
}

export interface EventView {
  id: number;
  time: number;
  type: string;
  subject: string;
  detail: string | null;
}

export interface Events {
  events: EventView[];
}

export interface ExceptionAccount {
  id: number;
  email: string;
}

export interface ExceptionAccountBody {
  account_id: number;
}

export interface ExceptionBackfill {
  outcome: "mapped" | "exception" | "covered" | "declined" | "owner_declined";
  reason: string | null;
  checked_at: number;
  listed: boolean;
  decisions: ExceptionBackfillDecision[];
  companions: ExceptionCompanion[];
  accounts: ExceptionAccount[];
}

export interface ExceptionBackfillDecision {
  id: number;
  action: "leave_out" | "send_as_is" | "capture_time" | "safe_name" | "companion" | "split" | "half_alone" | "accept_parts" | "new_live" | "send_new" | "send_to_immich" | "source_account" | "off_pixels" | "retry_pixels" | "send_alone";
  prior_reason: string;
  decided_by: number | null;
  decided_at: number;
  undone_at: number | null;
  undone_by: number | null;
  sha1: string | null;
  prior_sha1: string | null;
  offset_minutes: number | null;
  taken_local: string | null;
  upload_name: string | null;
  companion_id: number | null;
  companion: string | null;
  account_id: number | null;
  account: string | null;
}

export interface ExceptionCaptureTimeBody {
  offset_minutes: number;
  taken_local: string;
}

export interface ExceptionCompanion {
  id: number;
  name: string;
}

export interface ExceptionCompanionBody {
  companion_id: number;
}

export interface ExceptionCounts {
  state: Record<string, number>;
  type: Record<string, number>;
  person: Record<string, number>;
  source: Record<string, number>;
}

export interface ExceptionDecided {
  exception: ExceptionDetail;
}

export interface ExceptionDecision {
  id: number;
  receipt_id: number;
  hold: "unknown_offset" | "no_instant" | "unwritable" | "not_enriched" | "not_settled" | "unusable";
  action: "offset" | "use_google" | "capture_time" | "drop_description" | "accept" | "record_offset" | "recheck" | "skip";
  offset_minutes: number | null;
  taken_local: string | null;
  state: "recorded" | "applied" | "undone" | "superseded";
  result: string | null;
  decided_by_person_id: number | null;
  decided_at: number;
  applied_at: number | null;
  undone_at: number | null;
  can_undo: boolean;
  made_by: "person" | "darkroom" | "unknown";
}

export interface ExceptionDetail {
  kind: "hold" | "review" | "backfill" | "pixel" | "part_entry";
  id: number;
  type: string;
  state: "needs_you" | "on_it" | "finished";
  person_id: number | null;
  source: "import" | "kept" | "backfill" | "pixel";
  export_id: number | null;
  name: string | null;
  since: number;
  wrong: string;
  next: ExceptionNext | null;
  retried: boolean;
  actions: string[];
  last_run: ExceptionRun | null;
  runs: ExceptionRun[];
  hold?: ExceptionHold;
  backfill?: ExceptionBackfill;
  step: ExceptionStep;
  events: ExceptionEvent[];
}

export interface ExceptionEvent {
  id: number;
  time: number;
  type: string;
  detail: string | null;
}

export interface ExceptionHold {
  hold: "unknown_offset" | "no_instant" | "unwritable" | "not_enriched" | "not_settled" | "unusable" | "declined";
  facts: HoldFacts | null;
  receipt: ExceptionReceipt;
  decisions: ExceptionDecision[];
  enrichment_gap: EnrichmentGap | null;
  reads: ExceptionReads | null;
}

export interface ExceptionNext {
  step: string;
  sentence: string;
  due_at: number | null;
}

export interface ExceptionReads {
  done: number;
  of: number;
}

export interface ExceptionReceipt {
  id: number;
  state: "prepared" | "outcome_unknown" | "returned" | "bytes_verified" | "metadata_verified" | "committed";
  upload_outcome: "created" | "duplicate" | null;
  send_attempts: number;
  send_lease_until: number | null;
  bytes_verified_at: number | null;
  metadata_verified_at: number | null;
  committed_at: number | null;
  updated_at: number;
}

export interface ExceptionRow {
  kind: "hold" | "review" | "backfill" | "pixel" | "part_entry";
  id: number | null;
  type: string;
  state: "needs_you" | "on_it";
  person_id: number | null;
  source: "import" | "kept" | "backfill" | "pixel";
  export_id: number | null;
  name: string | null;
  since: number;
  wrong: string;
  next: ExceptionNext | null;
  retried: boolean;
  actions: string[];
  last_run: ExceptionRun | null;
  count: number;
  ids: number[];
}

export interface ExceptionRun {
  id: number;
  kind: "hold" | "backfill";
  item_id: number;
  state: "queued" | "running" | "done" | "failed";
  asked_by: number | null;
  asked_at: number;
  started_at: number | null;
  finished_at: number | null;
  step: string | null;
  outcome: "done" | "unchanged" | "failed" | "nothing" | null;
  result: string | null;
}

export interface ExceptionRunAllReply {
  ids: number[];
}

export interface ExceptionRunReply {
  run: ExceptionRun;
}

export interface ExceptionSent {
  exception: ExceptionDetail;
  run: ExceptionRun;
}

export interface ExceptionStep {
  last_step: string | null;
  outcome: "done" | "unchanged" | "failed" | "not_reached" | null;
  tries: number | null;
  last_try_at: number | null;
  next_try_at: number | null;
  tick_started_at: number | null;
  step_started_at: number | null;
}

export interface Exceptions {
  state: "needs_you" | "on_it";
  rows: ExceptionRow[];
  counts: ExceptionCounts;
  total: number;
  grouped: boolean;
  page: number;
  page_size: number;
}

export interface ExportPartDetail {
  number: number;
  filename: string | null;
  bytes: number | null;
  progress: number;
  downloads_used: number;
  attempts: number;
  status: string;
  ingest_state: string;
  entries: number;
  entries_done: number;
  held: number;
  held_waiting_sidecar: number;
  held_waiting_export: number;
  failed_items: number;
  kept_reason: "failed_item" | "missing" | "not_plain" | "empty" | "not_a_zip" | "damaged" | "symlink_entry" | "outside" | "file_and_folder" | "device_entry" | "unreadable_entry" | "name_too_long" | "duplicate_name" | "too_many_entries" | "too_large" | "zip_bomb" | "sidecars_too_big" | "size_lies" | "listing_differs" | "bytes_differ" | null;
  import_failure: ImportFailure | null;
  freed: boolean;
  bytes_freed: number;
}

export interface ExportPartView {
  number: number;
  status: string;
}

export interface ExportReply {
  export: ExportView;
}

export interface ExportSchedule {
  account_id: number;
  last_export_at: number | null;
  next_export_at: number | null;
}

export interface ExportSide {
  name: string | null;
  path: string | null;
  bytes: number | null;
  captured_utc: number | null;
  captured_local: string | null;
  offset_minutes: number | null;
  make: string | null;
  model: string | null;
  width: number | null;
  height: number | null;
  duration_ms: number | null;
  is_video: boolean;
  held: boolean;
}

export interface ExportView {
  id: number;
  account_id: number;
  kind: string;
  created_at: number | null;
  ready_at: number | null;
  expires_at: number | null;
  part_count: number | null;
  status: string;
  stage: string | null;
  parts: ExportPartDetail[];
  finishing: FinishingView | null;
  parts_ingested: number;
  held_waiting_sidecar: number;
  held_waiting_export: number;
  bytes_freed: number;
  retry_allowed: boolean;
  retry_refusal: string | null;
  import_retry_allowed: boolean;
  failed_items: number;
  item_retry_allowed: boolean;
}

export interface Exports {
  exports: ExportView[];
  schedules: ExportSchedule[];
}

export interface FailedBody {
  message: string;
  reason?: string;
  failure_dir?: string;
  files?: string[];
}

export interface FinishingView {
  phase: string;
  done: number | null;
  total: number | null;
}

export interface Health {
  ok: boolean;
  version: string;
}

export type HeartbeatBody = Record<string, never>;

export interface HoldCounts {
  hold: Record<string, number>;
  person: Record<string, number>;
  source: Record<string, number>;
}

export interface HoldFacts {
  wall_clock?: string | null;
  file_utc?: number | null;
  google_utc?: number | null;
  place_known?: boolean;
  description_length?: number | null;
  description_unwritable?: boolean;
  kind?: string;
  link?: string;
  differs?: string[];
  immich_taken?: string | null;
  immich_offset?: number | null;
  intended_taken?: string | null;
  intended_offset?: number | null;
}

export interface HoldReply {
  resolution: HoldResolution;
}

export interface HoldResolution {
  id: number;
  receipt_id: number;
  hold: "unknown_offset" | "no_instant" | "unwritable" | "not_enriched" | "not_settled" | "unusable";
  action: "offset" | "use_google" | "capture_time" | "drop_description" | "accept" | "record_offset" | "recheck" | "skip";
  offset_minutes: number | null;
  taken_local: string | null;
  state: "recorded" | "applied" | "undone" | "superseded";
  result: string | null;
  decided_by_person_id: number | null;
  decided_at: number;
  applied_at: number | null;
  undone_at: number | null;
  can_undo: boolean;
}

export interface HoldResolveBody {
  action: "offset" | "use_google" | "capture_time" | "drop_description" | "accept" | "record_offset" | "recheck" | "skip";
  offset_minutes?: number;
  taken_local?: string;
}

export interface HoldView {
  id: number;
  source: "import" | "kept" | "backfill";
  person_id: number;
  export_id: number | null;
  name: string | null;
  hold: "unknown_offset" | "no_instant" | "unwritable" | "not_enriched" | "not_settled" | "unusable";
  reason: string;
  facts: HoldFacts | null;
  actions: string[];
  bytes_verified_at: number | null;
  updated_at: number;
  resolution: HoldResolution | null;
}

export interface Holds {
  holds: HoldView[];
  total: number;
  counts: HoldCounts;
}

export interface ImmichBackfillView {
  on: boolean;
  mapped: number;
  already_in_immich: number;
  left: number;
  exceptions: ImmichException[];
  last_run: number | null;
}

export interface ImmichChanged {
  person: ImmichPersonView;
  notes: string[];
}

export interface ImmichControls {
  people: ImmichPersonView[];
}

export interface ImmichException {
  reason: string;
  text: string;
  count: number;
}

export interface ImmichPersonView {
  person_id: number;
  switch: ImmichSwitchView;
  backfill: ImmichBackfillView;
}

export interface ImmichSwitchView {
  state: "not_ready" | "pausing" | "on" | "unknown";
  since: number | null;
  key_saved: boolean;
  waiting: ImmichWaiting | null;
  side_effect: string | null;
  given_up: number[];
}

export interface ImmichWaiting {
  code: string | null;
  text: string;
  exports: number[];
}

export interface ImportFailure {
  code: "files" | "database" | "metadata" | "placing" | "memory" | "unexpected";
  error: string;
}

export interface ImportQueued {
  export_id: number;
  status: string;
  stage: string | null;
  per_part: boolean;
  parts_requeued: number;
  items_requeued: number;
  run_requeued: boolean;
}

export interface ImportReply {
  run: ImportView;
}

export interface ImportTick {
  running: boolean;
  finished_at: number | null;
}

export interface ImportView {
  id: number;
  export_id: number;
  account_id: number | null;
  export_kind: string | null;
  export_created_at: number | null;
  part_count: number | null;
  parts: ExportPartView[];
  started: number;
  finished: number | null;
  stage: string | null;
  status: string;
  added: number;
  skipped_t1: number;
  skipped_t2: number;
  skipped_t3: number;
  review: number;
  missing_gps: number;
  failed: number;
  sidecars_unreadable: number | null;
  sidecars_repaired: number | null;
  unmatched_by_person: Record<string, number>;
  not_imported: Record<string, number> | null;
  orphan_sidecars: number | null;
  unpaired_media: number | null;
  error: string | null;
  phase: string | null;
  phase_done: number | null;
  phase_total: number | null;
}

export interface Imports {
  imports: ImportView[];
}

export interface InProgressBackfill {
  kind: "backfill";
  id: number;
  name: string;
  done: number;
  left: number;
  exceptions: number;
}

export interface InProgressDownload {
  kind: "download";
  id: number;
  created_at: number | null;
  part: number;
  parts: number;
  bytes_done: number | null;
  bytes: number | null;
}

export interface InProgressFinding {
  kind: "finding";
  id: number;
  recipient: string;
  found: number;
  reason: string | null;
}

export interface InProgressHeld {
  kind: "held";
  released: number;
}

export interface InProgressImport {
  kind: "import";
  id: number;
  created_at: number | null;
  part: number | null;
  parts: number;
  photos_done: number | null;
  photos: number | null;
  finishing: FinishingView | null;
}

export interface InProgressTransfer {
  kind: "transfer";
  id: number;
  recipient: string;
  moved: number;
  failed: number;
  total: number;
}

export interface LibrarySide {
  name: string | null;
  path: string | null;
  bytes: number | null;
  captured_utc: number | null;
  captured_local: string | null;
  offset_minutes: number | null;
  make: string | null;
  model: string | null;
  width: number | null;
  height: number | null;
  duration_ms: number | null;
  is_video: boolean;
  item_id: number;
  person_id: number;
  source: string;
}

export interface LogLine {
  time: number;
  process: string;
  event: string;
  fields: Record<string, number | string | boolean>;
}

export interface Logs {
  lines: LogLine[];
  older: number | null;
}

export interface ManagedBackfillBody {
  on: boolean;
}

export interface Me {
  sub: string;
  email: string;
  name: string;
  groups: string[];
}

export interface MediaList {
  media: MediaView[];
  total: number;
  page: number;
  page_size: number;
}

export interface MediaReply {
  media: MediaView;
}

export interface MediaView {
  name: string | null;
  path: string | null;
  bytes: number | null;
  captured_utc: number | null;
  captured_local: string | null;
  offset_minutes: number | null;
  make: string | null;
  model: string | null;
  width: number | null;
  height: number | null;
  duration_ms: number | null;
  is_video: boolean;
  item_id: number;
  person_id: number;
  source: string;
  id: number;
  export_id: number | null;
  lat: number | null;
  lon: number | null;
}

export interface NumberSetting {
  value: number;
  default: number;
  least: number;
  most: number | null;
}

export interface Ok {
  ok: boolean;
}

export type OnScreenBody = Record<string, never>;

export interface OpenedBody {
  folders_ms: number;
  start_ms: number;
}

export interface OwnDevice {
  device_id: string;
}

export interface PairedPixel {
  connected: boolean;
  folder: "accepted" | "not_accepted" | "unknown";
  last_seen: number | null;
}

export interface ParityLine {
  code: string;
  text: string;
  count: number;
  link: ParityLink | null;
}

export interface ParityLink {
  path: string;
  label: string;
}

export interface ParityReport {
  ready: boolean;
  code: "no_person" | "no_key" | "refused" | null;
  reason: string | null;
  receipts: number;
  versions: number;
  compounds: number;
  backfill_on: boolean;
  imports_state: string;
  checked: number;
  at_parity: number;
  limit: number;
  capped: boolean;
  stopped: boolean;
  mismatch_total: number;
  mismatches: ParityLine[];
  exception_total: number;
  sections: ParitySection[];
  checked_at: number | null;
}

export interface ParitySection {
  group: string;
  title: string;
  count: number;
  lines: ParityLine[];
}

export interface PartBody {
  event: "space" | "attempt" | "progress" | "done" | "failed" | "clicked" | "prompted";
  bytes?: number;
  filename?: string;
  reason?: "corrupt" | "wrong_size" | "not_started" | "interrupted" | "bad_name" | "asked_to_verify";
  downloading?: number;
  since_click?: number;
  since_answer?: number;
  clicks?: number;
  google_downloads?: number | null;
}

export interface PartReply {
  allowed: boolean;
  gave_up: boolean;
  paused_for_space: boolean;
  part: DownloadPartPlan;
}

export type PasswordBody = Record<string, never>;

export interface PasswordOutcomeBody {
  saved: number;
  outcome: "accepted" | "refused";
}

export interface PasswordReply {
  password: string | null;
  saved: number | null;
}

export interface People {
  people: PersonView[];
}

export interface PersonChoice {
  id: number;
  name: string;
}

export interface PersonCreateBody {
  name: string;
  slug?: string;
  email?: string | null;
  immich_user_id?: string | null;
  immich_library_id?: string | null;
  immich_api_key?: string | null;
}

export interface PersonPatchBody {
  name?: string;
  email?: string | null;
  immich_user_id?: string | null;
  immich_library_id?: string | null;
  immich_api_key?: string | null;
}

export interface PersonReply {
  person: PersonView;
}

export interface PersonStatus {
  id: number;
  slug: string;
  name: string;
  indexed: number;
  with_gps: number;
  unknown_time: number;
  index_skipped: number;
  accounts: AccountState[];
  pixels: PixelState[];
  last_import: number | null;
  unmatched: number | null;
  alerts: AlertView[];
}

export interface PersonView {
  id: number;
  name: string;
  slug: string;
  email: string | null;
  immich_user_id: string | null;
  immich_library_id: string | null;
  has_immich_key: boolean;
  created: number;
}

export interface PixelCreateBody {
  name: string;
  google_account_id: number;
  syncthing_device_id?: string | null;
  people_ids?: number[];
}

export interface PixelPairBody {
  device_id: string;
  confirmed: boolean;
}

export interface PixelPatchBody {
  name?: string;
  google_account_id?: number;
  syncthing_device_id?: string | null;
  people_ids?: number[];
}

export interface PixelQueue {
  queued: number;
  placed: number;
  held: number;
  not_queueable: Record<string, number>;
}

export interface PixelReply {
  pixel: PixelView;
}

export interface PixelState {
  id: number;
  name: string;
  google_account_id: number;
  last_sync: number | null;
  syncthing: PixelSyncthing | null;
}

export interface PixelSyncthing {
  pixel_id: number;
  name: string;
  state: "not_syncing" | "not_paired" | "device_id_invalid" | "device_id_shared" | "folder_removed" | "folder_path_refused" | "checking" | "held" | "waiting" | "not_seen" | "sending" | "connected" | "not_connected";
  copies: number;
  files: number;
  days: number;
  completion: number | null;
  last_seen: number | null;
  others: string[];
  checking_since: number | null;
  checked_copies: number | null;
  copies_to_check: number | null;
}

export interface PixelView {
  id: number;
  name: string;
  syncthing_device_id: string | null;
  google_account_id: number;
  people_ids: number[];
  last_sync: number | null;
  created: number;
  queue?: PixelQueue;
}

export interface Pixels {
  pixels: PixelView[];
  syncthing: PixelSyncthing[];
}

export interface ProgressBody {
  message: string;
}

export interface ReassignBody {
  person_id: number;
}

export interface ReleaseFolderBody {
  confirmed: boolean;
}

export interface ResolveBody {
  action: "keep_both";
}

export interface Retention {
  totals: RetentionReason[];
  exports: RetentionExport[];
}

export interface RetentionExport {
  id: number;
  created_at: number | null;
  reasons: RetentionReason[];
}

export interface RetentionReason {
  reason: "import_not_finished" | "receipt_not_committed" | "keeper_not_managed" | "held_for_review" | "metadata_not_in_immich" | "release_pending" | "held_copy_needed";
  count: number;
}

export interface RetryDownloadReply {
  export: ExportView;
  retried: boolean;
}

export interface ReviewDetail {
  review: ReviewSummary;
  library: LibrarySide | null;
  export: ExportSide;
  phash_distance: number | null;
  served_people: PersonChoice[];
  default_person_id: number | null;
}

export interface ReviewReply {
  review: ReviewSummary;
}

export interface ReviewSummary {
  id: number;
  status: string;
  decision_id: number;
  export_id: number;
  account_id: number;
  tier: number;
  reason: string;
  decided_at: number;
  reversed: boolean;
  resolved_at: number | null;
  undo_until: number | null;
  kept_in_immich: boolean;
  name: string | null;
  library_name: string | null;
  person_id: number | null;
  kept_item_id: number | null;
  kept_person_id: number | null;
  decided_by_person_id: number | null;
}

export interface Reviews {
  reviews: ReviewSummary[];
  pending: number;
  before: number;
}

export interface ScheduleCheckedBody {
  found?: boolean;
}

export interface SettingsBody {
  import_stall_minutes?: number;
  pixel_folder_cap_gb?: number;
  alerts_off?: ("syncthing_down" | "syncthing_settings_failed" | "syncthing_version" | "share_check_failed" | "pixel_held")[];
  assistants_act?: boolean;
}

export interface SettingsView {
  import_stall_minutes: NumberSetting;
  pixel_folder_cap_gb: NumberSetting;
  alerts: AlertSetting[];
  assistants_act: SwitchSetting;
}

export interface SetupAddressBody {
  public_url: string;
}

export interface SetupAlertsBody {
  resend_api_key?: string;
  alert_email_from: string;
  alert_email_to: string;
}

export interface SetupImmichBody {
  immich_url: string;
}

export interface SetupProposal {
  oidc_issuer: string;
  oidc_client_id: string;
  has_client_secret: boolean;
  oidc_allowed_groups: string[];
  oidc_allowed_emails: string[];
}

export interface SetupSetting {
  variable: string;
  source: "environment" | "stored" | "default";
  set: boolean;
  value: string | null;
}

export interface SetupSignInBody {
  oidc_issuer: string;
  oidc_client_id: string;
  oidc_client_secret?: string;
  oidc_allowed_groups: string[];
  oidc_allowed_emails: string[];
}

export interface SetupState {
  settings: SetupSetting[];
  redirect_uri: string | null;
  proposal: SetupProposal | null;
  phase: "before_test" | "after_test";
  tested_email: string | null;
}

export interface SetupTestStart {
  location: string;
}

export interface SignInReply {
  job: BrowserJobView | null;
}

export interface StartedBody {
  worker?: string;
}

export interface Status {
  worker_last_seen: number | null;
  people: PersonStatus[];
  in_progress: (InProgressTransfer | InProgressFinding | InProgressImport | InProgressBackfill | InProgressHeld | InProgressDownload)[];
  alerts: AlertView[];
  syncthing: SyncthingCard;
}

export interface SwitchSetting {
  on: boolean;
  default: boolean;
}

export interface SyncthingCard {
  state: "starting" | "running" | "down" | "settings_failed" | "version" | "key" | "share_check_failed";
  reason: string | null;
  since: number | null;
  pixels: PixelSyncthing[];
}

export interface TransferCamera {
  id: string;
  label: string;
  count: number;
  samples: string[];
  first: string;
  last: string;
  approximate: boolean;
  estimate: boolean;
}

export interface TransferCameraMoveBody {
  recipient: number;
  since: string;
  until: string;
}

export interface TransferCameraMoveItem {
  id: number;
  state: "resolving" | "failed";
  found: number;
  reason: string | null;
  recipient: string;
  transfer: number | null;
}

export interface TransferCameraMoveView {
  id: number;
  state: "resolving" | "done" | "failed";
  found: number;
  reason: string | null;
  code: "not_admin" | null;
  transfer: TransferSummary | null;
}

export interface TransferCameraMoves {
  moves: TransferCameraMoveItem[];
}

export interface TransferCameraSummary {
  id: string;
  label: string;
  count: number;
  first: string;
  last: string;
  approximate: boolean;
  estimate: boolean;
}

export interface TransferCameras {
  ready: boolean;
  code: "no_person" | "no_key" | "no_immich" | null;
  reason: string | null;
  cameras: TransferCamera[];
  hidden: TransferHiddenCamera[];
  recipients: TransferRecipient[];
}

export interface TransferCounts {
  planned: number;
  verified: number;
  trash_requested: number;
  trashed: number;
  refused: number;
  held: number;
  total: number;
}

export interface TransferDetail {
  transfer: TransferSummary;
  failures: TransferFailure[];
}

export interface TransferFailure {
  reason: string;
  count: number;
  waiting: boolean;
}

export interface TransferHidden {
  hidden: boolean;
}

export interface TransferHiddenCamera {
  id: string;
  label: string;
  count: number;
}

export interface TransferList {
  transfers: TransferSummary[];
}

export interface TransferPhoto {
  id: string;
  name: string;
  taken: string;
}

export interface TransferPhotos {
  camera: TransferCameraSummary;
  photos: TransferPhoto[];
  total: number;
  recipients: TransferRecipient[];
}

export interface TransferRecipient {
  id: number;
  name: string;
}

export interface TransferStartBody {
  recipient: number;
  photos: string[];
}

export interface TransferStarted {
  transfer: TransferSummary | null;
  planned: number;
  reopened: number;
  refused: number;
  skipped: number;
}

export interface TransferSummary {
  id: number;
  recipient: string;
  state: "active" | "finished";
  started: number;
  counts: TransferCounts;
}

export interface Version {
  version: string;
  commit: string | null;
}

export interface WaitingBody {
  reason: string;
  left_because?: string;
}

export interface WaitingDevice {
  device_id: string;
  name: string;
}

export interface WaitingDevices {
  devices: WaitingDevice[];
  paired: PairedPixel | null;
}

export interface WorkerJob {
  id: number;
  kind: string;
  account: string;
  payload: Record<string, unknown>;
}

export interface WorkerReply {
  job: WorkerJob | null;
}

export interface Endpoints {
  "GET /healthz": { body: never; reply: Health };
  "GET /api/me": { body: never; reply: Me };
  "GET /api/status": { body: never; reply: Status };
  "GET /api/version": { body: never; reply: Version };
  "GET /api/retention": { body: never; reply: Retention };
  "GET /api/events": { body: never; reply: Events };
  "POST /api/demo/syncthing": { body: DemoSyncthingBody; reply: Ok };
  "POST /api/demo/immich": { body: DemoImmichBody; reply: Ok };
  "POST /api/demo/transfers": { body: DemoTransfersBody; reply: Ok };
  "POST /api/demo/parity": { body: DemoParityBody; reply: Ok };
  "POST /api/demo/backfill": { body: DemoBackfillBody; reply: Ok };
  "GET /api/people": { body: never; reply: People };
  "POST /api/people": { body: PersonCreateBody; reply: PersonReply };
  "PATCH /api/people/{id}": { body: PersonPatchBody; reply: PersonReply };
  "DELETE /api/people/{id}": { body: never; reply: Ok };
  "GET /api/immich/people": { body: never; reply: ImmichControls };
  "POST /api/people/{id}/managed-backfill": { body: ManagedBackfillBody; reply: ImmichChanged };
  "GET /api/settings": { body: never; reply: SettingsView };
  "POST /api/settings": { body: SettingsBody; reply: SettingsView };
  "GET /api/logs": { body: never; reply: Logs };
  "GET /api/assistants": { body: never; reply: Assistants };
  "DELETE /api/assistants/{id}": { body: never; reply: Ok };
  "GET /api/accounts": { body: never; reply: Accounts };
  "POST /api/accounts": { body: AccountCreateBody; reply: AccountReply };
  "PATCH /api/accounts/{id}": { body: AccountPatchBody; reply: AccountReply };
  "DELETE /api/accounts/{id}": { body: never; reply: Ok };
  "POST /api/accounts/{id}/connect": { body: never; reply: BrowserJobReply };
  "POST /api/accounts/{id}/sign-in": { body: never; reply: SignInReply };
  "POST /api/accounts/{id}/schedule": { body: never; reply: BrowserJobReply };
  "POST /api/accounts/{id}/schedule/checked": { body: ScheduleCheckedBody; reply: BrowserJobReply };
  "POST /api/accounts/{id}/schedule/renew": { body: never; reply: BrowserJobReply };
  "GET /api/pixels": { body: never; reply: Pixels };
  "POST /api/pixels": { body: PixelCreateBody; reply: PixelReply };
  "PATCH /api/pixels/{id}": { body: PixelPatchBody; reply: PixelReply };
  "DELETE /api/pixels/{id}": { body: never; reply: Ok };
  "POST /api/pixels/{id}/pair": { body: PixelPairBody; reply: PixelReply };
  "POST /api/pixels/{id}/release-folder": { body: ReleaseFolderBody; reply: Ok };
  "GET /api/pairing/device": { body: never; reply: OwnDevice };
  "GET /api/pairing/waiting": { body: never; reply: WaitingDevices };
  "GET /api/browser/jobs": { body: never; reply: BrowserJobs };
  "POST /api/browser/jobs": { body: EnqueueBody; reply: BrowserJobReply };
  "GET /api/browser/view": { body: never; reply: BrowserView };
  "GET /api/exports": { body: never; reply: Exports };
  "POST /api/exports/check-now": { body: never; reply: CheckNowReply };
  "GET /api/exports/{id}": { body: never; reply: ExportReply };
  "POST /api/exports/{id}/import": { body: never; reply: ImportQueued };
  "POST /api/exports/{id}/retry-download": { body: never; reply: RetryDownloadReply };
  "GET /api/imports": { body: never; reply: Imports };
  "GET /api/imports/tick": { body: never; reply: ImportTick };
  "GET /api/imports/{id}": { body: never; reply: ImportReply };
  "GET /api/review": { body: never; reply: Reviews };
  "GET /api/review/{id}": { body: never; reply: ReviewDetail };
  "POST /api/review/{id}/resolve": { body: ResolveBody; reply: ReviewReply };
  "POST /api/review/{id}/undo": { body: never; reply: ReviewReply };
  "GET /api/holds": { body: never; reply: Holds };
  "POST /api/holds/{id}/resolve": { body: HoldResolveBody; reply: HoldReply };
  "POST /api/holds/{id}/undo": { body: never; reply: HoldReply };
  "GET /api/exceptions": { body: never; reply: Exceptions };
  "POST /api/exceptions/run-all": { body: never; reply: ExceptionRunAllReply };
  "GET /api/exceptions/runs/{id}": { body: never; reply: ExceptionRunReply };
  "GET /api/exceptions/{kind}/{id}": { body: never; reply: ExceptionDetail };
  "POST /api/exceptions/{kind}/{id}/run": { body: never; reply: ExceptionRunReply };
  "POST /api/exceptions/backfill/{id}/leave-out": { body: never; reply: ExceptionDecided };
  "POST /api/exceptions/backfill/{id}/undo": { body: never; reply: ExceptionDecided };
  "POST /api/exceptions/backfill/{id}/send-as-is": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/capture-time": { body: ExceptionCaptureTimeBody; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/safe-name": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/companion": { body: ExceptionCompanionBody; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/split": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/half-alone": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/accept-parts": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/new-live-photo": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/new-copy": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/send-to-immich": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/source-account": { body: ExceptionAccountBody; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/off-pixels": { body: never; reply: ExceptionDecided };
  "POST /api/exceptions/backfill/{id}/retry-pixels": { body: never; reply: ExceptionSent };
  "POST /api/exceptions/backfill/{id}/send-alone": { body: never; reply: ExceptionSent };
  "GET /api/parity": { body: never; reply: ParityReport };
  "GET /api/transfer/cameras": { body: never; reply: TransferCameras };
  "GET /api/transfer/cameras/{camera}/photos": { body: never; reply: TransferPhotos };
  "POST /api/transfer/cameras/{camera}/hide": { body: never; reply: TransferHidden };
  "POST /api/transfer/cameras/{camera}/show": { body: never; reply: TransferHidden };
  "POST /api/transfer/cameras/{camera}/move": { body: TransferCameraMoveBody; reply: TransferCameraMoveView };
  "GET /api/transfer/moves": { body: never; reply: TransferCameraMoves };
  "GET /api/transfer/moves/{move}": { body: never; reply: TransferCameraMoveView };
  "GET /api/transfer/transfers": { body: never; reply: TransferList };
  "POST /api/transfer/transfers": { body: TransferStartBody; reply: TransferStarted };
  "GET /api/transfer/transfers/{transfer}": { body: never; reply: TransferDetail };
  "GET /api/decisions": { body: never; reply: Decisions };
  "POST /api/decisions/{id}/reverse": { body: never; reply: DecisionReply };
  "GET /api/media": { body: never; reply: MediaList };
  "POST /api/media/{id}/reassign": { body: ReassignBody; reply: MediaReply };
  "GET /api/setup": { body: never; reply: SetupState };
  "POST /api/setup/claim": { body: never; reply: SetupState };
  "POST /api/setup/address": { body: SetupAddressBody; reply: SetupState };
  "POST /api/setup/immich": { body: SetupImmichBody; reply: SetupState };
  "POST /api/setup/alerts": { body: SetupAlertsBody; reply: SetupState };
  "POST /api/setup/sign-in": { body: SetupSignInBody; reply: SetupState };
  "POST /api/setup/sign-in/test": { body: never; reply: SetupTestStart };
  "POST /api/setup/finish": { body: never; reply: Ok };
  "POST /internal/browser/started": { body: StartedBody; reply: WorkerReply };
  "POST /internal/browser/jobs/claim": { body: ClaimBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/heartbeat": { body: HeartbeatBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/opened": { body: OpenedBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/progress": { body: ProgressBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/waiting": { body: WaitingBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/on-screen": { body: OnScreenBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/password": { body: PasswordBody; reply: PasswordReply };
  "POST /internal/browser/jobs/{id}/password-outcome": { body: PasswordOutcomeBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/done": { body: DoneBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/failed": { body: FailedBody; reply: WorkerReply };
  "POST /internal/browser/jobs/{id}/download": { body: DownloadPlanBody; reply: DownloadPlan };
  "POST /internal/browser/jobs/{id}/parts/{number}": { body: PartBody; reply: PartReply };
}
