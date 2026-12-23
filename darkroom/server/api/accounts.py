from __future__ import annotations

from typing import Annotated

from darkroom import validate
from darkroom.domain import accounts, browser_jobs, dedupe, google_password, renewal
from darkroom.server import contract
from darkroom.server.common import Request, Response, engine_of, error_response, json_response, now, path_id
from darkroom.storage import db, secretbox
from darkroom.storage.paths import Photos, ProfileNotRemoved, browser_state

MAX_BODY = 16 * 1024
NO_ACCOUNT = "no such Google account"
NO_PERSON = "no such person"
MAX_PASSWORD = 200
NO_SECRET = "Darkroom has no DARKROOM_SECRET_KEY, so it cannot keep a Google password"


def password_of(body: dict[str, object]) -> str | None:
    return None if body.get("google_password") is None else validate.exact_text(body, "google_password", limit=MAX_PASSWORD)


def member_of(request: Request) -> str:
    if request.user is None:
        raise RuntimeError("this route needs a signed-in member")
    return request.user.sub


def shown(request: Request, account_id: int) -> dict[str, object]:
    with db.session(engine_of(request)) as opened:
        return accounts.as_dicts(opened, request.settings, [accounts.get(opened, account_id)])[0]


def list_accounts(request: Request) -> Annotated[Response, contract.Accounts]:
    google_password.forget_ended(engine_of(request), request.settings, now())
    with db.session(engine_of(request)) as opened:
        listed = accounts.as_dicts(opened, request.settings, accounts.listing(opened))
    return json_response({"accounts": listed})


def create_account(request: Annotated[Request, contract.AccountCreateBody]) -> Annotated[Response, contract.AccountReply]:
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        email = validate.email(body, "email")
        person_id = validate.whole_number(body, "default_person_id", minimum=1)
        password = password_of(body)
        half = None if password is None else google_password.share_half_to_save(engine_of(request), request.settings)
        with db.session(engine_of(request), writing=True) as opened:
            account = accounts.create(opened, email, person_id, now())
            if password is not None and half is not None:
                google_password.save(opened, request.settings, half, account.id, password, member_of(request), now())
        reply = shown(request, account.id)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    except accounts.NoSuchPerson:
        return error_response(NO_PERSON, 404)
    except (accounts.EmailTaken, google_password.ShareNotReady) as error:
        return error_response(str(error), 409)
    except secretbox.Unreadable:
        return error_response(NO_SECRET, 503)
    return json_response({"account": reply}, 201)


def update_account(request: Annotated[Request, contract.AccountPatchBody]) -> Annotated[Response, contract.AccountReply]:
    account_id = path_id(request)
    if account_id is None:
        return error_response(NO_ACCOUNT, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        email = validate.email(body, "email") if validate.present(body, "email") else None
        person_id = validate.whole_number(body, "default_person_id", minimum=1) if validate.present(body, "default_person_id") else None
        password = password_of(body)
        half = None if password is None else google_password.share_half_to_save(engine_of(request), request.settings)
        with db.session(engine_of(request)) as opened:
            accounts.lock(opened, account_id)
            before = accounts.served_people(opened, account_id)
            account = accounts.update(opened, account_id, email, person_id, now())
            dedupe.confirm_newly_served(opened, account.id, before)
            if password is not None and half is not None:
                google_password.save(opened, request.settings, half, account.id, password, member_of(request), now())
            elif validate.present(body, "google_password"):
                google_password.forget(opened, account.id, now())
        reply = shown(request, account.id)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    except accounts.NoSuchAccount:
        return error_response(NO_ACCOUNT, 404)
    except accounts.NoSuchPerson:
        return error_response(NO_PERSON, 404)
    except browser_jobs.Busy as error:
        return error_response(str(error), 503)
    except (accounts.EmailTaken, accounts.StillConfirming, accounts.JobOpen, google_password.ShareNotReady) as error:
        return error_response(str(error), 409)
    except secretbox.Unreadable:
        return error_response(NO_SECRET, 503)
    return json_response({"account": reply})


def delete_account(request: Request) -> Annotated[Response, contract.Ok]:
    account_id = path_id(request)
    if account_id is None:
        return error_response(NO_ACCOUNT, 404)
    try:
        with db.session(engine_of(request)) as opened:
            accounts.delete(opened, Photos(request.settings.photos_root), account_id, now(), browser_state(request.settings.photos_root, request.settings.browser_root))
    except accounts.NoSuchAccount:
        return error_response(NO_ACCOUNT, 404)
    except accounts.InUse as error:
        return error_response(str(error), 409)
    except accounts.Busy as error:
        return error_response(str(error), 503)
    except ProfileNotRemoved as error:
        return error_response(f"{error}, so the account was not deleted", 500)
    return json_response({"ok": True})


def start_job(request: Request, kind: str) -> Response:
    account_id = path_id(request)
    if account_id is None:
        return error_response(NO_ACCOUNT, 404)
    try:
        with db.session(engine_of(request)) as opened:
            reply = browser_jobs.as_dict(browser_jobs.enqueue_once(opened, account_id, kind, now()), request.settings)
    except browser_jobs.UnknownAccount:
        return error_response(NO_ACCOUNT, 404)
    except browser_jobs.AlreadyOpen as error:
        return error_response(str(error), 409)
    return json_response({"job": reply}, 201)


def schedule_checked(request: Annotated[Request, contract.ScheduleCheckedBody]) -> Annotated[Response, contract.BrowserJobReply]:
    account_id = path_id(request)
    if account_id is None:
        return error_response(NO_ACCOUNT, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY) if request.body else {}
        found = validate.boolean(body, "found", required=False)
        with db.session(engine_of(request), writing=True) as opened:
            reply = browser_jobs.as_dict(renewal.checked(opened, request.settings, account_id, found, now()), request.settings)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    except browser_jobs.UnknownAccount:
        return error_response(NO_ACCOUNT, 404)
    except (browser_jobs.NothingToCheck, browser_jobs.NotExtended) as error:
        return error_response(str(error), 409)
    return json_response({"job": reply})


def renew_schedule(request: Request) -> Annotated[Response, contract.BrowserJobReply]:
    account_id = path_id(request)
    if account_id is None:
        return error_response(NO_ACCOUNT, 404)
    try:
        with db.session(engine_of(request)) as opened:
            reply = browser_jobs.as_dict(renewal.renew_now(opened, request.settings, account_id, now()), request.settings)
    except browser_jobs.UnknownAccount:
        return error_response(NO_ACCOUNT, 404)
    except (browser_jobs.AlreadyOpen, renewal.NoSchedule, renewal.NeedsSignIn, renewal.NotDue) as error:
        return error_response(str(error), 409)
    return json_response({"job": reply}, 201)


def connect(request: Request) -> Annotated[Response, contract.BrowserJobReply]:
    return start_job(request, "connect")


def sign_in(request: Request) -> Annotated[Response, contract.SignInReply]:
    account_id = path_id(request)
    if account_id is None:
        return error_response(NO_ACCOUNT, 404)
    try:
        with db.session(engine_of(request)) as opened:
            job, queued = browser_jobs.start_sign_in(opened, account_id, now())
            reply = None if job is None else browser_jobs.as_dict(job, request.settings)
    except browser_jobs.UnknownAccount:
        return error_response(NO_ACCOUNT, 404)
    except browser_jobs.Busy as error:
        return error_response(str(error), 503)
    return json_response({"job": reply}, 201 if queued else 200)


def create_schedule(request: Request) -> Annotated[Response, contract.BrowserJobReply]:
    return start_job(request, "schedule")
