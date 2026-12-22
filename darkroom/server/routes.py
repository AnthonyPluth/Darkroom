from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from darkroom.server import assistant_http, auth, viewer, wizard
from darkroom.server.api import accounts, assistants, browser, browser_internal, demo, exceptions, exports, holds, immich_controls, imports, logs, parity, people, pixels, retention, review, settings, status, transfer
from darkroom.server.api import wizard as setup
from darkroom.server.common import Request, Response

AUTH_KINDS = ("session", "session-page", "assistant", "worker", "setup", "setup-claim", "public")
SETUP_KINDS = ("setup", "setup-claim")


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    handler: Callable[[Request], Response]
    auth: str


ROUTES: tuple[Route, ...] = (
    Route("GET", "/healthz", status.healthz, "public"),
    Route("GET", "/auth/login", auth.login, "public"),
    Route("GET", "/auth/callback", wizard.callback, "public"),
    Route("POST", "/auth/logout", auth.logout, "session"),
    Route("GET", "/auth/signed-out", auth.signed_out, "public"),
    Route("GET", "/api/me", auth.me, "session"),
    Route("GET", "/api/status", status.status, "session"),
    Route("GET", "/api/version", status.version, "session"),
    Route("GET", "/api/retention", retention.release_waiting, "session"),
    Route("GET", "/api/events", status.recent_events, "session"),
    Route("POST", "/api/demo/syncthing", demo.syncthing_state, "session"),
    Route("POST", "/api/demo/immich", demo.immich_state, "session"),
    Route("POST", "/api/demo/transfers", demo.transfers_state, "session"),
    Route("POST", "/api/demo/parity", demo.parity_state, "session"),
    Route("POST", "/api/demo/backfill", demo.backfill_state, "session"),
    Route("GET", "/api/people", people.list_people, "session"),
    Route("POST", "/api/people", people.create_person, "session"),
    Route("PATCH", "/api/people/{id}", people.update_person, "session"),
    Route("DELETE", "/api/people/{id}", people.delete_person, "session"),
    Route("GET", "/api/immich/people", immich_controls.list_controls, "session"),
    Route("POST", "/api/people/{id}/managed-backfill", immich_controls.set_managed_backfill, "session"),
    Route("GET", "/api/settings", settings.settings_view, "session"),
    Route("POST", "/api/settings", settings.change_settings, "session"),
    Route("GET", "/api/logs", logs.recent_logs, "session"),
    Route("GET", "/api/assistants", assistants.list_assistants, "session"),
    Route("DELETE", "/api/assistants/{id}", assistants.disconnect, "session"),
    Route("GET", "/api/accounts", accounts.list_accounts, "session"),
    Route("POST", "/api/accounts", accounts.create_account, "session"),
    Route("PATCH", "/api/accounts/{id}", accounts.update_account, "session"),
    Route("DELETE", "/api/accounts/{id}", accounts.delete_account, "session"),
    Route("POST", "/api/accounts/{id}/connect", accounts.connect, "session"),
    Route("POST", "/api/accounts/{id}/sign-in", accounts.sign_in, "session"),
    Route("POST", "/api/accounts/{id}/schedule", accounts.create_schedule, "session"),
    Route("POST", "/api/accounts/{id}/schedule/checked", accounts.schedule_checked, "session"),
    Route("POST", "/api/accounts/{id}/schedule/renew", accounts.renew_schedule, "session"),
    Route("GET", "/api/pixels", pixels.list_pixels, "session"),
    Route("POST", "/api/pixels", pixels.create_pixel, "session"),
    Route("PATCH", "/api/pixels/{id}", pixels.update_pixel, "session"),
    Route("DELETE", "/api/pixels/{id}", pixels.delete_pixel, "session"),
    Route("POST", "/api/pixels/{id}/pair", pixels.pair_pixel, "session"),
    Route("POST", "/api/pixels/{id}/release-folder", pixels.release_folder, "session"),
    Route("GET", "/api/pairing/device", pixels.own_device, "session"),
    Route("GET", "/api/pairing/waiting", pixels.waiting_devices, "session"),
    Route("GET", "/api/browser/jobs", browser.list_jobs, "session"),
    Route("POST", "/api/browser/jobs", browser.enqueue, "session"),
    Route("GET", "/api/browser/view", browser.view, "session"),
    Route("GET", "/api/browser/failures/{id}/screenshot.png", browser.screenshot, "session"),
    Route("GET", "/api/browser/failures/{id}/page.html", browser.page_snapshot, "session"),
    Route("GET", "/viewer/{path*}", viewer.relay, "session"),
    Route("GET", "/api/exports", exports.list_exports, "session"),
    Route("POST", "/api/exports/check-now", exports.check_now, "session"),
    Route("GET", "/api/exports/{id}", exports.export_one, "session"),
    Route("POST", "/api/exports/{id}/import", imports.request, "session"),
    Route("POST", "/api/exports/{id}/retry-download", exports.retry_download, "session"),
    Route("GET", "/api/imports", imports.list_imports, "session"),
    Route("GET", "/api/imports/tick", imports.tick, "session"),
    Route("GET", "/api/imports/{id}", imports.import_one, "session"),
    Route("GET", "/api/review", review.list_reviews, "session"),
    Route("GET", "/api/review/{id}", review.review_one, "session"),
    Route("GET", "/api/review/{id}/thumb/{side}", review.thumb, "session"),
    Route("POST", "/api/review/{id}/resolve", review.resolve, "session"),
    Route("POST", "/api/review/{id}/undo", review.undo, "session"),
    Route("GET", "/api/holds", holds.list_holds, "session"),
    Route("POST", "/api/holds/{id}/resolve", holds.resolve_hold, "session"),
    Route("POST", "/api/holds/{id}/undo", holds.undo_hold, "session"),
    Route("GET", "/api/exceptions", exceptions.list_exceptions, "session"),
    Route("POST", "/api/exceptions/run-all", exceptions.run_all, "session"),
    Route("GET", "/api/exceptions/runs/{id}", exceptions.run_one, "session"),
    Route("GET", "/api/exceptions/{kind}/{id}", exceptions.exception_one, "session"),
    Route("POST", "/api/exceptions/{kind}/{id}/run", exceptions.run_exception, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/leave-out", exceptions.leave_out, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/undo", exceptions.undo_leave_out, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/send-as-is", exceptions.send_as_is, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/capture-time", exceptions.capture_time, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/safe-name", exceptions.safe_name, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/companion", exceptions.companion, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/split", exceptions.split, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/half-alone", exceptions.half_alone, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/accept-parts", exceptions.accept_parts, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/new-live-photo", exceptions.new_live, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/new-copy", exceptions.send_new, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/send-to-immich", exceptions.send_to_immich, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/source-account", exceptions.source_account, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/off-pixels", exceptions.off_pixels, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/retry-pixels", exceptions.retry_pixels, "session"),
    Route("POST", "/api/exceptions/backfill/{id}/send-alone", exceptions.send_alone, "session"),
    Route("GET", "/api/exceptions/{kind}/{id}/thumb", exceptions.exception_thumb, "session"),
    Route("GET", "/api/parity", parity.report, "session"),
    Route("GET", "/api/transfer/cameras", transfer.list_cameras, "session"),
    Route("GET", "/api/transfer/cameras/{camera}/photos", transfer.camera_photos, "session"),
    Route("POST", "/api/transfer/cameras/{camera}/hide", transfer.hide_camera, "session"),
    Route("POST", "/api/transfer/cameras/{camera}/show", transfer.show_camera, "session"),
    Route("POST", "/api/transfer/cameras/{camera}/move", transfer.start_camera_move, "session"),
    Route("GET", "/api/transfer/moves", transfer.camera_moves, "session"),
    Route("GET", "/api/transfer/moves/{move}", transfer.camera_move_one, "session"),
    Route("GET", "/api/transfer/photos/{asset}/thumb", transfer.photo_thumb, "session"),
    Route("GET", "/api/transfer/transfers", transfer.list_transfers, "session"),
    Route("POST", "/api/transfer/transfers", transfer.start_transfer, "session"),
    Route("GET", "/api/transfer/transfers/{transfer}", transfer.transfer_one, "session"),
    Route("GET", "/api/decisions", review.list_decisions, "session"),
    Route("POST", "/api/decisions/{id}/reverse", review.reverse, "session"),
    Route("GET", "/api/media", review.list_media, "session"),
    Route("POST", "/api/media/{id}/reassign", review.reassign, "session"),
    Route("GET", "/.well-known/oauth-protected-resource", assistant_http.protected_resource, "public"),
    Route("GET", "/.well-known/oauth-protected-resource/mcp", assistant_http.protected_resource_of_mcp, "public"),
    Route("GET", "/.well-known/oauth-authorization-server", assistant_http.authorization_server, "public"),
    Route("POST", "/oauth/register", assistant_http.register, "public"),
    Route("POST", "/oauth/token", assistant_http.token, "public"),
    Route("POST", "/oauth/revoke", assistant_http.revoke, "public"),
    Route("GET", "/oauth/authorize", assistant_http.authorize_page, "session-page"),
    Route("POST", "/oauth/authorize", assistant_http.authorize_answer, "session-page"),
    Route("POST", "/mcp", assistant_http.rpc, "assistant"),
    Route("GET", "/mcp", assistant_http.rpc_stream, "assistant"),
    Route("GET", "/api/setup", setup.setup_state, "setup"),
    Route("POST", "/api/setup/claim", setup.claim_setup, "setup-claim"),
    Route("POST", "/api/setup/address", setup.set_address, "setup"),
    Route("POST", "/api/setup/immich", setup.set_immich, "setup"),
    Route("POST", "/api/setup/alerts", setup.set_alerts, "setup"),
    Route("POST", "/api/setup/sign-in", setup.propose_sign_in, "setup"),
    Route("POST", "/api/setup/sign-in/test", setup.test_sign_in, "setup"),
    Route("POST", "/api/setup/finish", setup.finish_setup, "setup"),
    Route("POST", "/internal/browser/started", browser_internal.started, "worker"),
    Route("POST", "/internal/browser/jobs/claim", browser_internal.claim, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/heartbeat", browser_internal.heartbeat, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/opened", browser_internal.opened, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/progress", browser_internal.progress, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/waiting", browser_internal.waiting, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/on-screen", browser_internal.on_screen, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/password", browser_internal.password, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/password-outcome", browser_internal.password_outcome, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/done", browser_internal.done, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/failed", browser_internal.failed, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/download", browser_internal.download_plan, "worker"),
    Route("POST", "/internal/browser/jobs/{id}/parts/{number}", browser_internal.part, "worker"),
)


def segments_match(pattern: str, path: str) -> dict[str, str] | None:
    wanted, given = pattern.split("/"), path.split("/")
    if wanted[-1].startswith("{") and wanted[-1].endswith("*}") and len(given) >= len(wanted):
        given = [*given[:len(wanted) - 1], "/".join(given[len(wanted) - 1:])]
        wanted = [*wanted[:-1], wanted[-1][:-2] + "}"]
    if len(wanted) != len(given):
        return None
    params: dict[str, str] = {}
    for expected, actual in zip(wanted, given, strict=True):
        if expected.startswith("{") and expected.endswith("}"):
            if not actual:
                return None
            params[expected[1:-1]] = actual
        elif expected != actual:
            return None
    return params


def match(method: str, path: str) -> tuple[Route, dict[str, str]] | None:
    for route in ROUTES:
        if route.method != method:
            continue
        params = segments_match(route.path, path)
        if params is not None:
            return route, params
    return None


def find(method: str, path: str) -> Route | None:
    found = match(method, path)
    return found[0] if found else None
