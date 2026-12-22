from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.orm import Session

from darkroom.config import Settings
from darkroom.domain import browser_jobs, downloads, renewal
from darkroom.storage.models import BrowserJob


def settle(opened: Session, settings: Settings, lost: Sequence[BrowserJob], now: float) -> Sequence[BrowserJob]:
    downloads.leases_expired(opened, lost, now)
    renewal.jobs_failed(opened, settings, lost, now)
    return lost


def leases_expired(opened: Session, settings: Settings, now: float) -> Sequence[BrowserJob]:
    return settle(opened, settings, browser_jobs.expire_leases(opened, settings, now), now)


def worker_started(opened: Session, settings: Settings, now: float) -> Sequence[BrowserJob]:
    return settle(opened, settings, browser_jobs.worker_started(opened, settings, now), now)
