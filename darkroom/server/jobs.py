from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from darkroom import config, monitoring, oidc
from darkroom.config import Settings
from darkroom.domain import alert_push, alerts, backfill, browser_jobs, downloads, enrich_gate, events, exports, immich_reconcile, immich_watch, index, managed_enrich, managed_switch, managed_switch_command, pixel_check, pixel_folder, renewal, retention_gate, run_requests, share_check, syncthing_version, third_copies, transfer_camera_move, transfer_engine, transfer_library, transport, transport_status
from darkroom.domain.ingest import cleanup, finish_export, heartbeat, part_free, part_ingest, run, run_now, tick_steps
from darkroom.providers import immich, resend, syncthing
from darkroom.providers.push_note import Pusher
from darkroom.server.job_names import CAMERA_MOVE_JOB, IMPORT_JOB, PIXEL_TEND_JOB, RUN_NOW_JOB, SYNCTHING_RECONCILE_JOB, TRANSFER_JOB
from darkroom.storage import db, stored_settings
from darkroom.storage.models import Person
from darkroom.storage.paths import Photos

Job = Callable[[float], None]
Describe = Callable[[], dict[str, int | str | bool]]
SCHEDULER_POLL_SECONDS = 2.0
STILL_RUNNING_SECONDS = 600.0
SLOW_JOB_SECONDS = 5.0
BUSY_RETRY_SECONDS = 60.0


@dataclass
class Registered:
    name: str
    run: Job
    interval: float | None
    hour: int | None
    next_due: float
    own_thread: bool = False
    worker: threading.Thread | None = None
    started: float | None = None
    noted: float | None = None
    describe: Describe | None = None
    reported: bool = False
    finished: float | None = None
    wake_pending: bool = False
    woken_run: bool = False


@dataclass
class AskedBackfill:
    lock: threading.Lock = field(default_factory=threading.Lock)
    waiting: set[int] = field(default_factory=set)
    running: set[int] = field(default_factory=set)
    requests: set[int] = field(default_factory=set)

    def add(self, people: Collection[int], requests: Collection[int] = ()) -> None:
        with self.lock:
            self.waiting |= set(people)
            self.requests |= set(requests)

    def take(self) -> set[int]:
        with self.lock:
            taken, self.waiting = self.waiting, set()
            self.running |= taken
            return taken

    def done(self, people: Collection[int]) -> None:
        with self.lock:
            self.running -= set(people)

    def covers(self, person_id: int) -> bool:
        with self.lock:
            return person_id in self.waiting or person_id in self.running


class Scheduler:
    def __init__(self, zone: str = "UTC") -> None:
        self.zone = ZoneInfo(zone)
        self.jobs: dict[str, Registered] = {}
        self.stopping = threading.Event()
        self.waking = threading.Event()
        self.timing = threading.Lock()
        self.placed_copies = pixel_check.PlacedCopyCheck()
        self.share: share_check.ShareCheck | None = None
        self.syncthing: syncthing_version.Gate | None = None
        self.transport = transport.Transport()
        self.asked_backfill = AskedBackfill()

    def every(self, name: str, interval: float, run: Job, first_after: float = 0.0, now: float = 0.0, own_thread: bool = False,
              describe: Describe | None = None) -> None:
        self.jobs[name] = Registered(name, run, interval, None, now + first_after, own_thread, describe=describe)

    def daily_at(self, name: str, hour: int, run: Job, now: float = 0.0) -> None:
        self.jobs[name] = Registered(name, run, None, hour, self.next_daily(hour, now))

    def next_daily(self, hour: int, now: float) -> float:
        local = datetime.fromtimestamp(now, self.zone)
        target = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        if target.timestamp() <= now:
            target += timedelta(days=1)
        return target.timestamp()

    def guarded(self, job: Registered, now: float) -> None:
        began = time.monotonic()
        ended = False
        try:
            with db.lock_holder(f"job {job.name}"):
                job.run(now)
            ended = True
        except OperationalError as error:
            if not db.is_busy(error):
                monitoring.log("job failed", job=job.name, error=type(error).__name__)
                return
            monitoring.log("job postponed: the database was busy", job=job.name)
            if job.interval is not None:
                with self.timing:
                    job.next_due = min(job.next_due, now + time.monotonic() - began + BUSY_RETRY_SECONDS)
        except Exception as error:
            monitoring.log("job failed", job=job.name, error=type(error).__name__)
        finally:
            spent = time.monotonic() - began
            if ended:
                job.finished = now + spent
            self.report(job, spent)

    def report(self, job: Registered, seconds: float) -> None:
        first = not job.reported
        job.reported = True
        if first or seconds >= SLOW_JOB_SECONDS:
            monitoring.log("job finished", job=job.name, seconds=round(seconds))

    def run_due(self, now: float) -> list[str]:
        ran = []
        for job in self.jobs.values():
            with self.timing:
                scheduled = now >= job.next_due
                if not scheduled and not job.wake_pending:
                    continue
                if job.worker is not None and job.worker.is_alive():
                    self.still_running(job, now)
                    continue
                job.started, job.noted = now, None
                job.woken_run, job.wake_pending = not scheduled, False
                if scheduled:
                    job.next_due = now + job.interval if job.interval is not None else self.next_daily(job.hour or 0, now)
            job.worker = threading.Thread(target=self.guarded, args=(job, now), name=f"job-{job.name}", daemon=True)
            job.worker.start()
            ran.append(job.name)
        return ran

    def wait(self, timeout: float = 30.0) -> None:
        for job in list(self.jobs.values()):
            worker = job.worker
            if worker is not None:
                worker.join(timeout)

    def still_running(self, job: Registered, now: float) -> None:
        if job.started is None or now - job.started < STILL_RUNNING_SECONDS:
            return
        if job.noted is not None and now - job.noted < STILL_RUNNING_SECONDS:
            return
        job.noted = now
        monitoring.log("job still running", job=job.name, seconds=round(now - job.started), **(job.describe() if job.describe is not None else {}))

    def import_tick(self) -> dict[str, object]:
        job = self.jobs.get(IMPORT_JOB)
        if job is None:
            return {"running": False, "finished_at": None}
        return {"running": job.worker is not None and job.worker.is_alive(), "finished_at": job.finished}

    def snapshot(self) -> list[dict[str, object]]:
        with self.timing:
            return [{"name": job.name, "interval": job.interval, "hour": job.hour, "next_due": job.next_due, "started": job.started, "finished": job.finished,
                     "running": job.worker is not None and job.worker.is_alive(), "wake_pending": job.wake_pending, "zone": self.zone.key}
                    for job in self.jobs.values()]

    def run_one(self, name: str, now: float) -> None:
        self.jobs[name].run(now)

    def wake(self, name: str) -> None:
        job = self.jobs.get(name)
        if job is not None:
            with self.timing:
                job.wake_pending = True
        self.waking.set()

    def backfill_now(self, people: Collection[int], requests: Collection[int] = ()) -> None:
        if not people:
            return
        self.asked_backfill.add(people, requests)
        self.wake(RECONCILE_JOB)

    def batch_asked(self, person_id: int) -> bool:
        return self.asked_backfill.covers(person_id)

    def soon(self, name: str, at: float) -> None:
        job = self.jobs.get(name)
        if job is not None and job.interval is not None:
            with self.timing:
                job.next_due = min(job.next_due, at)

    def running(self, name: str) -> bool:
        job = self.jobs.get(name)
        return job is not None and job.worker is not None and job.worker.is_alive()

    def ran_woken(self, name: str) -> bool:
        job = self.jobs.get(name)
        return job is not None and job.woken_run

    def loop(self, clock: Callable[[], float], poll: float = SCHEDULER_POLL_SECONDS) -> None:
        while not self.stopping.is_set():
            self.waking.wait(poll)
            self.waking.clear()
            if self.stopping.is_set():
                return
            self.run_due(clock())

    def start(self, clock: Callable[[], float], poll: float = SCHEDULER_POLL_SECONDS) -> threading.Thread:
        thread = threading.Thread(target=self.loop, args=(clock, poll), daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self.stopping.set()
        self.waking.set()


ALERT_TICK_SECONDS = 600.0
PUSH_TICK_SECONDS = 60.0
INDEX_SECONDS = 3600.0
INDEX_FIRST_AFTER_SECONDS = 120.0
SESSION_RECHECK_SECONDS = 3600.0
BROWSER_LEASE_TICK_SECONDS = 60.0
IMPORT_TICK_SECONDS = 60.0
IMPORT_WATCH_SECONDS = 60.0
EXPORT_CHECK_TICK_SECONDS = 600.0
EXPIRY_WATCH_SECONDS = 3600.0
CLEANUP_HOUR = 4
THIRD_COPIES_JOB = "third_copies"
THIRD_COPY_SECONDS = 3600.0
THIRD_COPY_AGAIN_SECONDS = 60.0
PIXEL_TEND_SECONDS = 3600.0
RECONCILE_JOB = "immich.reconcile"
ENRICH_JOB = "enrichment"
ENRICH_SECONDS = 300.0
ENRICH_FIRST_AFTER_SECONDS = 120.0
IMMICH_RECONCILE_SECONDS = 3600.0
IMMICH_CHECK_SECONDS = 60.0
RECONCILE_AGAIN_SECONDS = 60.0
TRANSFER_TICK_SECONDS = 60.0
TRANSFER_BUSY_SECONDS = 5.0
CAMERA_MOVE_TICK_SECONDS = 60.0
CAMERA_MOVE_BUSY_SECONDS = 2.0
SCHEDULE_WATCH_HOUR = 5
SYNCTHING_RECHECK_SECONDS = 60.0
SYNCTHING_RECONCILE_SECONDS = 60.0
RUN_NOW_SECONDS = SCHEDULER_POLL_SECONDS


def pixel_readers(settings: Settings) -> pixel_folder.Readers:
    passes: dict[int, immich.AccessPass] = {}

    def reader(person: Person) -> immich.ManagedReader:
        try:
            key = immich_reconcile.person_key(settings, person)
        except immich_reconcile.NotReady:
            raise immich.ImmichFailed("this person has no Immich user and key") from None
        return immich.ManagedReader(immich.Client.at(settings), key, person.immich_user_id or "", access="read_or_import",
                                    passes=passes.setdefault(person.id, immich.AccessPass()))
    return reader


def tend_checks_placed_copies(scheduler: Scheduler) -> bool:
    return PIXEL_TEND_JOB in scheduler.jobs and isinstance(scheduler.placed_copies, pixel_check.PlacedCopyCheck)


def recheck_sessions(settings: Settings, engine: Engine, at: float) -> oidc.RecheckSummary:
    summary = oidc.RecheckSummary()
    try:
        with db.session(engine) as opened:
            summary = oidc.recheck_due(opened, settings, at, summary)
    finally:
        if summary.notable():
            with db.session(engine) as opened:
                events.record(opened, at, "sessions_rechecked", "sessions", summary.detail())
    monitoring.log("sessions rechecked", checked=summary.checked, kept=summary.kept, ended=summary.ended, capped=summary.capped, unreachable=summary.unreachable,
                   postponed=summary.postponed)
    return summary


def sweep_enrichment_keys(settings: Settings, engine: Engine, at: float) -> int:
    with db.session(engine) as opened:
        ended = enrich_gate.sweep_keys(opened, settings, at)
    if ended:
        monitoring.log("enrichment keys ended", ended=ended)
    return ended


def plan_enrichment(settings: Settings, engine: Engine, at: float) -> managed_enrich.Report:
    try:
        client: immich.Client | None = immich.Client.at(settings)
    except immich.NotConfigured:
        client = None
    with db.session(engine) as opened:
        report = managed_enrich.run(opened, settings, at, client)
    if report.notable():
        monitoring.log("enrichment ran", planned=report.planned, linked=report.linked, nothing_to_fill=report.nothing_to_fill, refused=report.refused,
                       cancelled=report.cancelled, unreachable=report.unreachable, sent=report.sent, verified=report.verified, failed=report.failed,
                       abandoned=report.abandoned, unknown=report.unknown, recovered=report.recovered, handed_back=report.handed_back, paused=report.paused)
    return report


def push_alerts(settings: Settings, engine: Engine, pusher: Pusher | None, at: float) -> int:
    with db.session(engine) as opened:
        pushed = alert_push.deliver_due(opened, settings, pusher, at)
    if pushed:
        monitoring.log("alert pushes sent", count=pushed)
    return pushed


def pusher_of(settings: Settings) -> Pusher | None:
    if settings.demo:
        return None
    if config.ignored_alert_variables():
        monitoring.log("NTFY_* is set and ignored; alerts are emailed, so set RESEND_API_KEY, ALERT_EMAIL_FROM and ALERT_EMAIL_TO", level="warning")
    found = resend.of(settings)
    if found is None and config.resend_configured(settings):
        monitoring.log("Resend is set up but unusable, so alerts stay on the Status page; run check-config", problems=len(config.resend_problems(settings) + resend.problems(settings)))
    return found


def syncthing_client(settings: Settings) -> syncthing.Client | None:
    try:
        return syncthing.Client.on_socket(str(config.SYNCTHING_SOCKET), settings.syncthing_key) if settings.syncthing_key else None
    except syncthing.SyncthingFailed:
        return None


def check_syncthing(settings: Settings, engine: Engine, at: float, previous: syncthing_version.Gate | None = None) -> syncthing_version.Gate:
    with db.session(engine, writing=True) as opened:
        return syncthing_version.at_startup(opened, syncthing_client(settings), at, previous)


def transport_client(scheduler: Scheduler, settings: Settings) -> syncthing.Client | None:
    if scheduler.syncthing is None or not scheduler.syncthing.on:
        return None
    return syncthing_client(settings)


def share_problem(scheduler: Scheduler, opened: Session) -> str | None:
    return share_check.MOVED if scheduler.share is None else scheduler.share.transport_problem(opened)


def reconcile_transport(scheduler: Scheduler, settings: Settings, opened: Session, photos: Photos, at: float, force: bool) -> transport.Outcome | None:
    client = transport_client(scheduler, settings)
    if client is None:
        return None
    problem = share_problem(scheduler, opened)
    if problem is not None:
        scheduler.placed_copies = pixel_check.PlacedCopyCheck(not_before=at)
    placed_copies = scheduler.placed_copies
    return scheduler.transport.tick(opened, client, photos, lambda pixel_id: placed_copies.held(opened, pixel_id), problem, at, force,
                                    proven=lambda pixel_id: not placed_copies.checking(pixel_id))


def scan_changed(scheduler: Scheduler, settings: Settings, changed: set[int]) -> None:
    if not changed:
        return
    client = transport_client(scheduler, settings)
    if client is not None:
        scheduler.transport.scan(client, changed)


def wake_for_unchecked_pixels(scheduler: Scheduler, opened: Session) -> None:
    placed_copies = scheduler.placed_copies
    if placed_copies.ran and not scheduler.running(PIXEL_TEND_JOB) and placed_copies.unproven(opened):
        scheduler.wake(PIXEL_TEND_JOB)
    opened.commit()


def pause_transport(scheduler: Scheduler, settings: Settings, opened: Session, reason: str, at: float) -> None:
    client = transport_client(scheduler, settings)
    if client is not None:
        scheduler.transport.pause(opened, client, reason, at)


def review_transport(settings: Settings, engine: Engine, at: float) -> None:
    current = stored_settings.effective(settings, engine).settings
    with db.session(engine, writing=True) as opened:
        transport_status.review(opened, current, at)


def gate_syncthing(scheduler: Scheduler, settings: Settings, engine: Engine, now: float) -> Scheduler:
    if settings.demo:
        return scheduler
    scheduler.syncthing = check_syncthing(settings, engine, now)
    photos = Photos(settings.photos_root)

    def reconcile(at: float, force: bool) -> None:
        with db.session(engine) as opened:
            reconcile_transport(scheduler, settings, opened, photos, at, force)
            wake_for_unchecked_pixels(scheduler, opened)

    def recheck_syncthing(at: float) -> None:
        if scheduler.syncthing is not None and not scheduler.syncthing.on:
            scheduler.syncthing = check_syncthing(settings, engine, at, scheduler.syncthing)
            reconcile(at, True)
            review_transport(settings, engine, at)

    scheduler.guarded(Registered(SYNCTHING_RECONCILE_JOB, lambda at: reconcile(at, True), None, None, now), now)
    scheduler.guarded(Registered("syncthing.alerts", lambda at: review_transport(settings, engine, at), None, None, now), now)
    scheduler.every("syncthing.gate", SYNCTHING_RECHECK_SECONDS, recheck_syncthing, first_after=SYNCTHING_RECHECK_SECONDS, now=now)
    scheduler.every(SYNCTHING_RECONCILE_JOB, SYNCTHING_RECONCILE_SECONDS, lambda at: reconcile(at, False), first_after=SYNCTHING_RECONCILE_SECONDS, now=now,
                    own_thread=True)
    return scheduler


def for_serving(settings: Settings, engine: Engine, now: float) -> Scheduler:
    return gate_syncthing(build(settings, engine, now), settings, engine, now)


def pusher_key(settings: Settings) -> tuple[object, ...]:
    return settings.demo, settings.resend_api_key, settings.alert_email_from, settings.alert_email_to, settings.secret_key


def build(settings: Settings, engine: Engine, now: float = 0.0, pusher: Pusher | None = None) -> Scheduler:
    scheduler = Scheduler(settings.timezone)
    share_photos = Photos(settings.photos_root)
    share = scheduler.share = share_check.ShareCheck.at_startup(share_photos.root)
    pushers: dict[tuple[object, ...], Pusher | None] = {}

    def live() -> Settings:
        return stored_settings.effective(settings, engine).settings

    def pusher_for(current: Settings) -> Pusher | None:
        if pusher is not None:
            return pusher
        key = pusher_key(current)
        if key not in pushers:
            pushers.clear()
            pushers[key] = pusher_of(current)
        return pushers[key]

    pusher_for(live())

    def tick_alerts(at: float) -> None:
        current = live()
        with db.session(engine, writing=True) as opened:
            transport_status.review(opened, current, at)
            downloads.watch_expiry(opened, current, at)
            renewal.reword_ended(opened, current, at)
            alerts.tick(opened, current, at)

    def tick_sessions(at: float) -> None:
        current = live()
        try:
            recheck_sessions(current, engine, at)
        finally:
            sweep_enrichment_keys(current, engine, at)

    def index_originals(at: float) -> None:
        photos = Photos(settings.photos_root)
        with db.session(engine) as opened:
            for person in opened.query(Person).order_by(Person.id).all():
                index.index_person(opened, photos, person, at)
                opened.commit()

    scheduler.every("alerts.tick", ALERT_TICK_SECONDS, tick_alerts, now=now)
    scheduler.every("index", INDEX_SECONDS, index_originals, first_after=INDEX_FIRST_AFTER_SECONDS, now=now)
    def expire_browser_leases(at: float) -> None:
        current = live()
        with db.session(engine, writing=True) as opened:
            expired = browser_jobs.expire_leases(opened, current, at)
            downloads.leases_expired(opened, expired, at)
            renewal.jobs_failed(opened, current, expired, at)
        if expired:
            monitoring.log("browser jobs lost their lease", count=len(expired))

    def check_exports(at: float) -> None:
        try:
            with db.session(engine) as opened:
                queued = exports.check_due(opened, at, scheduler.zone)
        except browser_jobs.Busy:
            monitoring.log("export status checks postponed: the database was busy")
            return
        if queued:
            monitoring.log("export status checks queued", count=queued)

    def watch_expiry(at: float) -> None:
        current = live()
        with db.session(engine, writing=True) as opened:
            opened_now = downloads.watch_expiry(opened, current, at)
        if opened_now:
            monitoring.log("export expiry alerts opened", count=opened_now)

    def watch_schedules(at: float) -> None:
        current = live()
        with db.session(engine) as opened:
            queued = renewal.watch_schedules(opened, current, at)
        if queued:
            monitoring.log("schedule renewals queued", count=queued)

    beat = heartbeat.Heartbeat()
    stalls = heartbeat.StallWatch()
    finish_rest = tick_steps.Rest()

    def run_imports(at: float) -> None:
        current = live()
        with db.session(engine) as opened:
            waiting, queued = len(run.waiting_exports(opened)), len(part_ingest.queued_parts(opened))
            opened.commit()
            with beat.ticking(waiting=waiting, parts=queued):
                managed_switch_command.enable_waiting(opened, current, at)
                switching = managed_switch.pausing(opened)
                if switching:
                    beat.step("managed switch")
                for person in switching:
                    slug = person.slug
                    try:
                        managed_switch.advance(opened, current, person, at)
                    except Exception as error:
                        opened.rollback()
                        monitoring.log("managed switch not advanced this tick", person=slug, error=type(error).__name__)
                beat.step("whole exports", **({"exports": waiting} if waiting else {}))
                run.run_waiting(opened, current, at)
                beat.step("freeing zips")
                try:
                    freed = part_free.free_ready(opened, current, at)
                except Exception as error:
                    opened.rollback()
                    monitoring.log("zip freeing skipped this tick", error=type(error).__name__)
                    freed = part_free.FreeReport()
                beat.step("part ingest", **({"parts": queued} if queued else {}))

                def finish_between_parts() -> None:
                    try:
                        finish_export.finish_exports(opened, current, at)
                    except Exception as error:
                        opened.rollback()
                        monitoring.log("finishing between parts skipped", error=type(error).__name__)

                part_ingest.run_queued(opened, current, at, beat=beat, between=finish_between_parts)
                beat.step("finishing exports")
                finish_export.finish_ready(opened, current, at, beat=lambda name: beat.step(f"finishing exports: {name}"), rest=finish_rest)
        if freed.parts or freed.held or freed.holds or freed.failed:
            monitoring.log("zips freed", parts=freed.parts, held=freed.held, holds=freed.holds, kept=freed.kept, failed=freed.failed, bytes=freed.bytes)

    run_now_rest = finish_rest.beside()
    run_now_left: dict[int, run_now.Finish] = {}
    recovered = threading.Event()

    def run_now_requests(at: float) -> None:
        if recovered.is_set() and not run_now_left:
            with db.session(engine) as opened:
                if run_requests.next_queued(opened) is None:
                    return
        current = live()
        with db.session(engine) as opened:
            if not recovered.is_set():
                left = run_requests.recover(opened, at)
                recovered.set()
                if left:
                    monitoring.log("run now requests left running were marked failed", count=left)
            try:
                client: immich.Client | None = immich.Client.at(current)
            except immich.NotConfigured:
                client = None
            run_now.Runner(current, run_now_rest, tools=run.Tools(), stopping=scheduler.stopping.is_set, share_problem=share.problem, client=client,
                          left=run_now_left, batch_asked=scheduler.batch_asked, deferred=scheduler.asked_backfill.requests).drain(opened)

    def watch_imports(at: float) -> None:
        current = live()
        with db.session(engine) as opened:
            stalls.review(opened, current, beat, at)

    def clean_inbox(at: float) -> None:
        close_legacy_backup_alerts(at)
        with db.session(engine) as opened:
            report = cleanup.clean(opened, Photos(settings.photos_root), at, live())
        monitoring.log("inbox cleaned", staging=report.staging, parts=report.parts, holds=report.holds, kept=report.kept, refused=report.refused, failed=report.failed)

    def close_legacy_backup_alerts(at: float) -> None:
        try:
            with db.session(engine, writing=True) as opened:
                closed = retention_gate.close_legacy_alerts(opened, at)
        except Exception as error:
            monitoring.log("backup alerts not closed this tick", error=type(error).__name__)
            return
        if closed:
            monitoring.log("backup alerts closed", closed=closed)

    def share_stopped(opened: Session, at: float) -> bool:
        validated = share.passed is not None
        refused = share.refusal(opened, at)
        if refused is not None:
            scheduler.placed_copies = pixel_check.PlacedCopyCheck(not_before=at)
            pause_transport(scheduler, settings, opened, refused, at)
            monitoring.log("pixel folders not tended: the share check failed", reason=refused)
            return True
        if share.rebound and validated:
            scheduler.placed_copies = pixel_check.PlacedCopyCheck(not_before=at)
        return False

    def tend_pixels(at: float) -> None:
        tend(at)
        review_transport(settings, engine, at)

    def tend(at: float) -> None:
        began = time.monotonic()
        current = live()
        photos, readers = share_photos, pixel_readers(current)
        with db.session(engine) as opened:
            if share_stopped(opened, at):
                return
            if scheduler.placed_copies.due(opened, photos, at):
                placed_copies = scheduler.placed_copies
                checked = placed_copies.run(opened, photos, at)
                monitoring.log("placed copies checked", checked=checked.checked, of=checked.total, hashed=checked.hashed, intact=checked.intact,
                               requeued=checked.requeued, adopted=checked.adopted, unaccounted=sum(checked.unaccounted.values()),
                               held=len(placed_copies.held_pixels(opened)), checking=len(placed_copies.unproven(opened)), stopped=checked.stopped)
                if checked.stopped:
                    scheduler.soon(PIXEL_TEND_JOB, at + time.monotonic() - began + BUSY_RETRY_SECONDS)
            if share_stopped(opened, at):
                return
            if share.rebound:
                monitoring.log("pixel folders not tended: the share was bound again during the check; tending at the next cycle")
                return
            reconcile_transport(scheduler, settings, opened, photos, at, force=True)
            proven = frozenset(scheduler.placed_copies.proven_pixels(opened))
            tended = pixel_folder.tend(opened, photos, current.pixel_folder_cap_gb * pixel_folder.GIGABYTE, at, readers, proven)
            pixel_folder.alert_held(opened, current, at)
            held = len(scheduler.placed_copies.held_pixels(opened))
        scan_changed(scheduler, settings, tended.changed)
        monitoring.log("pixel folders tended", placed=tended.placed, pruned=tended.pruned, skipped=tended.skipped, deferred=tended.deferred,
                       failed=tended.failed, refused=tended.refused, held=held)
        if tended.restamped or tended.unstamped or tended.restamp_left:
            monitoring.log("pixel copies given their capture time", restamped=tended.restamped, refused=tended.unstamped, left=tended.restamp_left)
        if tended.blocked:
            monitoring.log("pixel copies held for their Immich source", held=tended.blocked)

    reconciling = heartbeat.Doing()

    def reconcile_immich(at: float) -> None:
        asked = scheduler.asked_backfill.take()
        try:
            reconcile_steps(at, asked)
        finally:
            scheduler.asked_backfill.done(asked)
            reconciling.step(None)

    def reconcile_steps(at: float, asked: set[int]) -> None:
        current = live()
        try:
            client = immich.Client.at(current)
        except immich.NotConfigured:
            return
        woken = scheduler.ran_woken(RECONCILE_JOB)
        with changes.lock:
            people, changes.people = set(changes.people), set()
        with db.session(engine) as opened:
            reconciling.step("reconcile")
            done = immich_reconcile.reconcile_all(opened, current, at, client, immich_reconcile.PixelFolderQueue(), people=people if woken else None,
                                                  fresh_only=woken)
            if any(report.queued for report in done.values()):
                scheduler.wake(PIXEL_TEND_JOB)
            refused = share.problem(opened)
            backfilled = backfill.Summary()
            if refused is None and (asked or not woken):
                reconciling.step("backfill")
                backfilled = backfill.run_all(opened, current, share_photos, at, client,
                                              drain=backfill.Drain(scheduler.stopping.is_set, lambda: share.problem(opened) is None), doing=reconciling.step,
                                              people=asked if woken else None)
        if backfilled.queued:
            scheduler.wake(PIXEL_TEND_JOB)
        if backfilled.mapped:
            scheduler.wake(THIRD_COPIES_JOB)
        if backfilled.unfinished or any(report.sweep_unfinished for report in done.values()):
            scheduler.soon(RECONCILE_JOB, at + RECONCILE_AGAIN_SECONDS)
        if refused is not None:
            monitoring.log("Immich backfill not run: the share check failed", reason=refused)
        monitoring.log("immich reconcile finished", people=len(done), stored=sum(report.stored for report in done.values()), backfilled=backfilled.mapped,
                       woken=woken)

    def plan_enrichments(at: float) -> None:
        plan_enrichment(live(), engine, at)

    watch = immich_watch.Watch()
    changes = immich_watch.Changes()

    def check_immich(at: float) -> None:
        if scheduler.running(RECONCILE_JOB):
            return
        current = live()
        try:
            client = immich.Client.at(current)
        except immich.NotConfigured:
            return
        with db.session(engine) as opened:
            changed = watch.look(opened, current, client, at)
        if changed:
            with changes.lock:
                changes.people |= changed
            scheduler.wake(RECONCILE_JOB)

    def remove_third_copies(at: float) -> None:
        current = live()
        if current.demo:
            return
        with db.session(engine) as opened:
            refused = share.problem(opened)
            if refused is not None:
                monitoring.log("third copies not removed: the share check failed", reason=refused)
                return
            report = third_copies.run_all(opened, current, share_photos, at)
        if report.removed and report.refused["not_checked"]:
            scheduler.soon(THIRD_COPIES_JOB, at + THIRD_COPY_AGAIN_SECONDS)
        monitoring.log("third copies removed", removed=report.removed, gone=report.gone, resumed=report.resumed, failed=report.failed, refused=sum(report.refused.values()))

    def tick_transfers(at: float) -> None:
        transfer_library.drop_expired_listings()
        current = live()
        try:
            client = immich.Client.at(current)
        except immich.NotConfigured:
            return
        with db.session(engine) as opened:
            if transfer_engine.any_active(opened):
                scheduler.soon(TRANSFER_JOB, at + TRANSFER_BUSY_SECONDS)
            transfer_engine.run_all(opened, current, at, client, stopping=scheduler.stopping.is_set)

    def tick_camera_moves(at: float) -> None:
        current = live()
        if current.demo:
            return
        try:
            client: immich.Client | None = immich.Client.at(current)
        except immich.NotConfigured:
            client = None
        with db.session(engine) as opened:
            worked = transfer_camera_move.run_all(opened, current, at, client, transfer_camera_move.TICK_BUDGET_SECONDS)
        if worked:
            scheduler.soon(CAMERA_MOVE_JOB, at + CAMERA_MOVE_BUSY_SECONDS)
            scheduler.soon(TRANSFER_JOB, at + TRANSFER_BUSY_SECONDS)

    def send_pushes(at: float) -> None:
        current = live()
        push_alerts(current, engine, pusher_for(current), at)

    scheduler.every("alerts.push", PUSH_TICK_SECONDS, send_pushes, now=now, own_thread=True)
    scheduler.every("sessions.recheck", SESSION_RECHECK_SECONDS, tick_sessions, now=now)
    scheduler.every("browser.leases", BROWSER_LEASE_TICK_SECONDS, expire_browser_leases, now=now)
    scheduler.every(IMPORT_JOB, IMPORT_TICK_SECONDS, run_imports, now=now, own_thread=True, describe=beat.fields)
    scheduler.every(RUN_NOW_JOB, RUN_NOW_SECONDS, run_now_requests, now=now, own_thread=True)
    scheduler.every("imports.watch", IMPORT_WATCH_SECONDS, watch_imports, first_after=IMPORT_WATCH_SECONDS, now=now)
    scheduler.every("exports.check", EXPORT_CHECK_TICK_SECONDS, check_exports, now=now)
    scheduler.every("exports.expiry", EXPIRY_WATCH_SECONDS, watch_expiry, now=now)
    scheduler.daily_at("schedules.watch", SCHEDULE_WATCH_HOUR, watch_schedules, now=now)
    scheduler.daily_at("cleanup", CLEANUP_HOUR, clean_inbox, now=now)
    scheduler.every(THIRD_COPIES_JOB, THIRD_COPY_SECONDS, remove_third_copies, first_after=THIRD_COPY_AGAIN_SECONDS, now=now, own_thread=True)
    scheduler.every(RECONCILE_JOB, IMMICH_RECONCILE_SECONDS, reconcile_immich, now=now, own_thread=True, describe=reconciling.fields)
    scheduler.every(ENRICH_JOB, ENRICH_SECONDS, plan_enrichments, first_after=ENRICH_FIRST_AFTER_SECONDS, now=now, own_thread=True)
    scheduler.every("immich.check", IMMICH_CHECK_SECONDS, check_immich, first_after=IMMICH_CHECK_SECONDS, now=now)
    scheduler.every(TRANSFER_JOB, TRANSFER_TICK_SECONDS, tick_transfers, now=now, own_thread=True)
    scheduler.every(CAMERA_MOVE_JOB, CAMERA_MOVE_TICK_SECONDS, tick_camera_moves, now=now, own_thread=True)
    if not settings.demo:
        scheduler.every(PIXEL_TEND_JOB, PIXEL_TEND_SECONDS, tend_pixels, now=now, own_thread=True)
    return scheduler
