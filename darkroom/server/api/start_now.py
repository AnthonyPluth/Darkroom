from __future__ import annotations

from darkroom.server.common import Request


def woken(request: Request, *jobs: str) -> None:
    if request.wake is not None:
        for job in jobs:
            request.wake(job)
