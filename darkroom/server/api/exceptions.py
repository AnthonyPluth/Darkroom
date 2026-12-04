from __future__ import annotations

from typing import Annotated

from darkroom.domain import exceptions
from darkroom.server import contract
from darkroom.server.common import Request, Response, engine_of, error_response, json_response, now, path_id
from darkroom.storage import db

NO_EXCEPTION = "no such exception"


def exception_one(request: Request) -> Annotated[Response, contract.ExceptionDetail]:
    wanted, kind = path_id(request), request.params.get("kind", "")
    if wanted is None or kind not in exceptions.KINDS:
        return error_response(NO_EXCEPTION, 404)
    try:
        with db.session(engine_of(request)) as opened:
            reply = exceptions.detail(opened, kind, wanted, now())
    except exceptions.NoSuchException:
        return error_response(NO_EXCEPTION, 404)
    return json_response(reply)
