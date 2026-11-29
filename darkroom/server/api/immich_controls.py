from __future__ import annotations

from typing import Annotated

from sqlalchemy.orm import Session

from darkroom import validate
from darkroom.domain import managed_backfill_command, managed_switch_command, people
from darkroom.domain.managed_switch_command import Result
from darkroom.server import contract
from darkroom.server.common import Request, Response, engine_of, error_response, json_response, now, path_id
from darkroom.storage import db
from darkroom.storage.models import Person

MAX_BODY = 1024
NO_PERSON = "no such person"
OPTION_WITH_ON = "the skip-missing-GPS option goes with turning the backfill on"
NEEDS_CONFIRMATION = "Something already went to Immich for this person, so turning this off makes it stopped, not off; confirm that and ask again"


def switch_view(opened: Session, request: Request, person: Person) -> contract.ImmichSwitchView:
    found = managed_switch_command.facts(opened, request.settings, person)
    waiting: contract.ImmichWaiting | None = None
    if found.waiting is not None:
        waiting = {"code": found.waiting.code, "text": found.waiting.text, "exports": list(found.waiting.exports)}
    return {"state": found.state or "unknown", "since": found.since, "key_saved": found.key_saved,
            "waiting": waiting, "side_effect": found.side_effect, "given_up": list(found.given_up), "stops_when_off": found.stops_when_off}


def backfill_view(opened: Session, person: Person) -> contract.ImmichBackfillView:
    found = managed_backfill_command.progress(opened, person)
    return {"on": found.on, "skip_missing_gps": found.skip_gps, "mapped": found.mapped, "already_in_immich": found.duplicates, "left": found.left,
            "exceptions": [{"reason": reason, "text": text, "count": count} for reason, count, text in found.exceptions],
            "held": [{"kind": kind, "count": count} for kind, count in found.held], "last_run": found.last_run}


def person_view(opened: Session, request: Request, person: Person) -> contract.ImmichPersonView:
    return {"person_id": person.id, "switch": switch_view(opened, request, person), "backfill": backfill_view(opened, person)}


def refusal(person: Person, done: Result) -> Response:
    return error_response("\n".join(line.removeprefix(f"{person.slug}: ") for line in done.lines), 409)


def list_controls(request: Request) -> Annotated[Response, contract.ImmichControls]:
    with db.session(engine_of(request)) as opened:
        listed = [person_view(opened, request, person) for person in people.listing(opened)]
    return json_response({"people": listed})


def changed(request: Request, opened: Session, person: Person, done: Result, notes: frozenset[str]) -> Response:
    if not done.ok:
        return refusal(person, done)
    opened.refresh(person)
    return json_response({"person": person_view(opened, request, person), "notes": [line for line in done.lines if line in notes]})


def set_managed_imports(request: Annotated[Request, contract.ManagedImportsBody]) -> Annotated[Response, contract.ImmichChanged]:
    person_id = path_id(request)
    if person_id is None:
        return error_response(NO_PERSON, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        want_on = validate.boolean(body, "on")
        confirmed = validate.boolean(body, "confirmed", required=False)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    with db.session(engine_of(request)) as opened:
        person = opened.get(Person, person_id)
        if person is None:
            return error_response(NO_PERSON, 404)
        if want_on:
            done = managed_switch_command.turn_on(opened, request.settings, person, now())
        else:
            db.write_lock(opened)
            opened.refresh(person)
            if not confirmed and managed_switch_command.facts(opened, request.settings, person).stops_when_off:
                opened.rollback()
                return error_response(NEEDS_CONFIRMATION, 409)
            done = managed_switch_command.turn_off(opened, request.settings, person, now())
        return changed(request, opened, person, done, managed_switch_command.NOTES)


def set_managed_backfill(request: Annotated[Request, contract.ManagedBackfillBody]) -> Annotated[Response, contract.ImmichChanged]:
    person_id = path_id(request)
    if person_id is None:
        return error_response(NO_PERSON, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        want_on = validate.boolean(body, "on")
        skip_gps = validate.boolean(body, "skip_missing_gps", required=False) if validate.present(body, "skip_missing_gps") else None
        if skip_gps is not None and not want_on:
            return error_response(OPTION_WITH_ON, 400)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    with db.session(engine_of(request)) as opened:
        person = opened.get(Person, person_id)
        if person is None:
            return error_response(NO_PERSON, 404)
        if want_on:
            done = managed_backfill_command.turn_on(opened, request.settings, person, now(), skip_gps=skip_gps)
        else:
            done = managed_backfill_command.turn_off(opened, person, now())
        return changed(request, opened, person, done, managed_backfill_command.NOTES)
