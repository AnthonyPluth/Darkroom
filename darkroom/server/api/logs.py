from __future__ import annotations

import math
import re
from typing import Annotated

from darkroom import monitoring, validate
from darkroom.server import contract
from darkroom.server.common import Request, Response, error_response, first_query, json_response
from darkroom.storage import kept_log

DEFAULT_LINES = 100
MAX_LINES = 500
LONGEST_FILTER = 200
UNREADABLE = "Darkroom couldn't read its logs folder, so no lines can be shown. Check that the data folder's logs folder, and every file in it, is one Darkroom can read."
INSTANT = re.compile(r"\d{1,12}(\.\d{1,9})?")


def limit_of(request: Request) -> int:
    raw = first_query(request, "limit")
    if raw is None or raw == "":
        return DEFAULT_LINES
    if not raw.isdigit() or len(raw) > 6 or not 1 <= int(raw) <= MAX_LINES:
        raise validate.Invalid(f"limit must be a whole number from 1 to {MAX_LINES}")
    return int(raw)


def before_of(request: Request) -> float | None:
    raw = first_query(request, "before")
    if raw is None or raw == "":
        return None
    if not INSTANT.fullmatch(raw) or not math.isfinite(float(raw)):
        raise validate.Invalid("before must be a time in seconds, as the last page's older gave it")
    return float(raw)


def filter_of(request: Request) -> str:
    raw = first_query(request, "q") or ""
    if len(raw) > LONGEST_FILTER:
        raise validate.Invalid(f"the filter is at most {LONGEST_FILTER} characters")
    return raw


def shown(value: int | float | str | bool) -> int | float | str | bool:
    return monitoring.scrub(value) if isinstance(value, str) else value


def line_view(line: kept_log.Line) -> contract.LogLine:
    return {"time": line.time, "process": line.process, "event": monitoring.scrub(line.event), "fields": {name: shown(value) for name, value in line.fields.items()}}


def recent_logs(request: Request) -> Annotated[Response, contract.Logs]:
    try:
        limit, before, matching = limit_of(request), before_of(request), filter_of(request)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    try:
        page = kept_log.recent(request.settings.data_dir, matching=matching, before=before, limit=limit)
    except kept_log.Unreadable as error:
        monitoring.log("logs folder not readable", error=str(error))
        return error_response(UNREADABLE, 500)
    reply: contract.Logs = {"lines": [line_view(line) for line in page.lines], "older": page.older}
    return json_response(reply)
