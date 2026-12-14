from __future__ import annotations

from typing import Annotated, cast

from sqlalchemy.orm import Session

from darkroom import config, validate
from darkroom.domain import alerts, app_settings, review
from darkroom.server import contract
from darkroom.server.common import Request, Response, engine_of, error_response, json_response, now
from darkroom.storage import db

MAX_BODY = 4 * 1024
NOTHING = "send at least one setting to change"


def number_view(shown: dict[str, app_settings.Shown], name: str) -> contract.NumberSetting:
    tunable = app_settings.BY_NAME[name]
    return {"value": cast(int, shown[name].value), "default": cast(int, config.default_of(tunable)), "least": tunable.least, "most": tunable.most}


def switch_view(shown: dict[str, app_settings.Shown], name: str) -> contract.SwitchSetting:
    return {"on": bool(shown[name].value), "default": bool(config.default_of(app_settings.BY_NAME[name]))}


def view_of(shown: dict[str, app_settings.Shown]) -> contract.SettingsView:
    off = cast(tuple[str, ...], shown["alerts_off"].value)
    return {
        "third_copy_removal": switch_view(shown, "third_copy_removal"),
        "third_copy_min_age_days": number_view(shown, "third_copy_min_age_days"),
        "third_copy_per_run": number_view(shown, "third_copy_per_run"),
        "import_stall_minutes": number_view(shown, "import_stall_minutes"),
        "pixel_folder_cap_gb": number_view(shown, "pixel_folder_cap_gb"),
        "alerts": [{"kind": cast(contract.SwitchableAlert, kind), "title": alerts.TITLES[kind], "on": kind not in off} for kind in config.SWITCHABLE_ALERTS],
        "assistants_act": switch_view(shown, "assistants_act"),
    }


def wanted_value(tunable: config.Tunable, value: object) -> config.TunableValue:
    if tunable.kind == "switch":
        if not isinstance(value, bool):
            raise validate.Invalid(f"{tunable.name} must be true or false")
        return value
    if tunable.kind == "kinds":
        if not isinstance(value, list) or not all(isinstance(kind, str) and kind in config.SWITCHABLE_ALERTS for kind in value) or len(set(value)) != len(value):
            raise validate.Invalid(f"{tunable.name} must list each alert kind at most once, from {', '.join(config.SWITCHABLE_ALERTS)}")
        return config.switched_off(tuple(value))
    if isinstance(value, bool) or not isinstance(value, int) or not config.in_bounds(tunable, value):
        raise validate.Invalid(f"{tunable.name} must be {config.tunable_rule(tunable)}")
    return value


def wanted_values(body: dict[str, object]) -> dict[str, config.TunableValue]:
    unknown = sorted(name for name in body if name not in app_settings.BY_NAME)
    if unknown:
        raise validate.Invalid(f"{unknown[0]} is not a setting on the Settings page")
    if not body:
        raise validate.Invalid(NOTHING)
    return {tunable.name: wanted_value(tunable, body[tunable.name]) for tunable in config.TUNABLES if tunable.name in body}


def acting_person(opened: Session, request: Request) -> int | None:
    return None if request.user is None else review.person_of_session(opened, request.user.sub, request.user.email)


def settings_view(request: Request) -> Annotated[Response, contract.SettingsView]:
    with db.session(engine_of(request)) as opened:
        return json_response(view_of(app_settings.read(opened)))


def change_settings(request: Annotated[Request, contract.SettingsBody]) -> Annotated[Response, contract.SettingsView]:
    try:
        wanted = wanted_values(validate.json_object(request.body, limit=MAX_BODY))
    except validate.Invalid as error:
        return error_response(str(error), 400)
    with db.session(engine_of(request), writing=True) as opened:
        app_settings.change(opened, wanted, acting_person(opened, request), now())
        shown = app_settings.read(opened)
    return json_response(view_of(shown))
