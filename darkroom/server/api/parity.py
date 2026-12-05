from __future__ import annotations

from typing import Annotated

from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import demo, managed_parity_command, managed_parity_view, review
from darkroom.providers import immich
from darkroom.server import contract
from darkroom.server.api.review import who
from darkroom.server.common import Request, Response, engine_of, error_response, json_response, now
from darkroom.storage import db
from darkroom.storage.models import Person

NO_PERSON = "Darkroom has no person for this sign-in, so there is nothing to compare"
NO_KEY = "You have no Immich user and key saved, so there is nothing to compare with Immich yet"
CACHE = managed_parity_view.Cache()


class Refused(Exception):
    def __init__(self, refusal: managed_parity_command.Refusal) -> None:
        super().__init__(refusal.text)
        self.refusal = refusal


def line_of(line: managed_parity_view.Line) -> contract.ParityLine:
    link: contract.ParityLink | None = None if line.link is None else {"path": line.link.path, "label": line.link.label}
    return {"code": line.code, "text": line.text, "count": line.count, "link": link}


def reply_of(view: managed_parity_view.View) -> contract.ParityReport:
    return {"ready": True, "code": None, "reason": None, "receipts": view.receipts, "versions": view.versions, "compounds": view.compounds,
            "backfill_on": view.backfill_on, "imports_state": view.imports_state, "checked": view.checked, "at_parity": view.at_parity, "limit": managed_parity_view.WEB_LIMIT,
            "capped": view.capped, "stopped": view.stopped, "mismatch_total": view.mismatch_total, "mismatches": [line_of(line) for line in view.mismatches],
            "exception_total": view.exception_total,
            "sections": [{"group": section.group, "title": section.title, "count": section.count, "lines": [line_of(line) for line in section.lines]}
                         for section in view.sections],
            "checked_at": view.checked_at}


def waiting(code: contract.ParityCode, reason: str) -> contract.ParityReport:
    return {"ready": False, "code": code, "reason": reason, "receipts": 0, "versions": 0, "compounds": 0, "backfill_on": False, "imports_state": "", "checked": 0,
            "at_parity": 0, "limit": managed_parity_view.WEB_LIMIT, "capped": False, "stopped": False, "mismatch_total": 0, "mismatches": [], "exception_total": 0,
            "sections": [], "checked_at": None}


def facts_of(request: Request, opened: Session, person: Person) -> managed_parity_command.Facts:
    if config.demo_allowed(request.settings):
        shown = demo.parity_facts(opened, person)
        if isinstance(shown, managed_parity_command.Refusal):
            raise Refused(shown)
        return shown
    reader = managed_parity_command.open_reader(request.settings, person)
    if isinstance(reader, managed_parity_command.Refusal):
        raise Refused(reader)
    return managed_parity_view.web_facts(opened, person, reader)


def report(request: Request) -> Annotated[Response, contract.ParityReport]:
    at = now()
    with db.session(engine_of(request)) as opened:
        person_id = review.person_of_session(opened, *who(request))
        person = None if person_id is None else opened.get(Person, person_id)
        if person is None:
            return json_response(waiting("no_person", NO_PERSON))

        def compute() -> managed_parity_view.View:
            return managed_parity_view.build(facts_of(request, opened, person), at, person.id, managed_parity_view.tabs_of(opened, person.id))

        try:
            view = compute() if config.demo_allowed(request.settings) else CACHE.get(managed_parity_view.key_of(person), at, compute)
        except Refused as refused:
            if isinstance(refused.refusal.failure, immich.Unavailable):
                return error_response(f"{refused.refusal.failure}; nothing was compared", 503)
            code: contract.ParityCode = "no_key" if refused.refusal.code == "no_key" else "refused"
            return json_response(waiting(code, NO_KEY if code == "no_key" else refused.refusal.text))
        opened.rollback()
    return json_response(reply_of(view))
