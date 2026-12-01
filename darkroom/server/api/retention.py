from __future__ import annotations

from typing import Annotated

from darkroom.domain import retention_gate, review, transfer_library
from darkroom.server import contract
from darkroom.server.api.review import who
from darkroom.server.common import Request, Response, engine_of, error_response, json_response
from darkroom.storage import db


def reason_rows(counts: tuple[tuple[str, int], ...]) -> list[dict[str, object]]:
    return [{"reason": reason, "count": count} for reason, count in counts]


def release_waiting(request: Request) -> Annotated[Response, contract.Retention]:
    with db.session(engine_of(request)) as opened:
        person_id = review.person_of_session(opened, *who(request))
        if person_id is None:
            return error_response(transfer_library.NO_PERSON, 409)
        report = retention_gate.waiting_report(opened, person_id)
    return json_response({"totals": reason_rows(retention_gate.report_totals(report)),
                          "exports": [{"id": item.export_id, "created_at": item.created_at, "reasons": reason_rows(item.counts)} for item in report]})
