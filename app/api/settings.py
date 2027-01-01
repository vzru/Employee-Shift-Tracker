"""
The Settings page, for the admin: what it saves (app/settings_rules.py), and
the admin and manager passwords.

Attendance thresholds and open hours have pages and endpoints of their own.
What devices may do, backups and restoring stay at the main PC.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Request
from pydantic import RootModel, SecretStr, SkipValidation

from .. import audit, repo, security, settings_rules, storage, versions
from ..models import (
    AutoClockoutSettings, BreakSettings, ClockSafetySettings, HolidayPaySettings, MinWageSettings,
    OvertimeSettings, PayWeekSettings, Settings,
)
from . import edits
from .admin import refused, rules
from .auth import Admin
from .errors import ApiError, invalid
from .route import api_router
from .schemas import ApiModel

router = api_router(prefix="/admin/settings")


class SettingsForm(ApiModel):
    business_name: str
    break_rules: BreakSettings
    # ``week_start_weekday``: Monday is 0, Sunday 6. Changing it needs ``confirm``.
    overtime: OvertimeSettings
    pay_week: PayWeekSettings
    min_wage: MinWageSettings
    auto_clockout: AutoClockoutSettings
    clock_safety: ClockSafetySettings
    holiday_pay: HolidayPaySettings
    # Departments, each with its role titles.
    role_catalog: dict[str, list[str]]


class SettingsAnswer(SettingsForm):
    version: str
    # Whether managers can sign in.
    manager_enabled: bool


class SettingsChanges(SettingsForm):
    """The version, and the fields that change. Lists and ``role_catalog`` are
    replaced whole."""
    model_config = edits.only_required("version")
    version: str
    # Go ahead with a new ``overtime.week_start_weekday``.
    confirm: bool = False


class SettingsPatch(RootModel):
    # Merged into the settings before they're checked (see edits.patched), so
    # only the schema says what's in it.
    root: Annotated[SettingsChanges, SkipValidation]


def _answer(settings: Settings) -> SettingsAnswer:
    part = settings_rules.page_part(settings)
    return SettingsAnswer(**part, version=versions.of(part),
                          manager_enabled=security.is_manager_configured())


@router.get("", operation_id="admin_settings", responses=refused("admin_only"))
def read(role: Admin) -> SettingsAnswer:
    return _answer(repo.load_settings())


# --- Changing them ------------------------------------------------------------------

def _paths(sent: dict, at: str = "") -> list[str]:
    """Each field sent, as "overtime.enabled"."""
    out: list[str] = []
    for key, value in sent.items():
        inside = isinstance(value, dict) and key != "role_catalog"
        out += _paths(value, f"{at}{key}.") if inside else [at + key]
    return out


def _merged(before: SettingsForm, sent: dict) -> SettingsForm:
    """The settings with what was sent, or why not in the page's own words."""
    times = sent.get("auto_clockout")
    schedule = times.get("schedule") if isinstance(times, dict) else None
    if isinstance(schedule, list) and len(schedule) != 7:
        raise invalid({"auto_clockout.schedule":
                       'Send 7 times, Monday first, with "" for a day without one.'})
    try:
        return edits.patched(SettingsForm, before, sent)
    except ApiError as exc:
        if exc.code != "validation_failed":
            raise
        page = {"pay_week.start_time": settings_rules.BAD_TIME,
                "auto_clockout.schedule": settings_rules.BAD_TIME,
                "min_wage": settings_rules.BAD_MIN_WAGE}
        raise invalid({name: next((text for at, text in page.items() if name.startswith(at)), why)
                       for name, why in exc.fields.items()}) from None


def _checked(form: SettingsForm, current: Settings, sent: list[str]) -> Settings:
    """What to save, if every field that was sent is allowed."""
    name = settings_rules.business_name(form.business_name)
    catalog = settings_rules.role_catalog(form.role_catalog)
    new = Settings(**{**current.model_dump(), **form.model_dump()})
    if "business_name" in sent:
        new.business_name = name.values
    if "role_catalog" in sent:
        new.role_catalog = catalog.values
    # On a copy: the page brings some values into range, the API says so.
    ranges = settings_rules.in_range(new.model_copy(deep=True))
    wrong = {path: why for path, why in (name.wrong | catalog.wrong | ranges.wrong).items()
             if any(path == s or path.startswith(s + ".") for s in sent)}
    if wrong:
        raise invalid(wrong)
    return new


@router.patch("", operation_id="admin_settings_update",
              responses=refused("fields", "admin_only", "stale", "confirm", "version"))
def change(body: SettingsPatch, role: Admin) -> SettingsAnswer:
    """Change the fields sent. A new ``overtime.week_start_weekday`` is refused
    until it's sent with ``confirm``, as weeks already saved stop showing."""
    sent, version = edits.raw(body)
    confirmed = sent.pop("confirm", False) is True
    with storage.locked():
        current = repo.load_settings()
        edits.check_version(version, versions.of(settings_rules.page_part(current)),
                            "The settings", lambda: _answer(current).model_dump(mode="json"))
        form = _merged(SettingsForm(**settings_rules.page_part(current)), sent)
        names = _paths(sent)
        new = _checked(form, current, names)
        weekday = new.overtime.week_start_weekday
        if weekday != current.overtime.week_start_weekday and not confirmed:
            text, hidden = settings_rules.week_start_warning(weekday)
            raise ApiError(409, "confirm_required", text, field="overtime.week_start_weekday",
                           details={"hidden_weeks": hidden})
        if new != current:
            repo.save_settings(new)
            audit.log("settings_saved", "admin", fields=names)
    return _answer(new)


# --- Passwords ----------------------------------------------------------------------

class AdminPassword(ApiModel):
    current_password: SecretStr
    new_password: SecretStr


class ManagerPassword(ApiModel):
    new_password: SecretStr


class PasswordResult(ApiModel):
    manager_enabled: bool


class PasswordAction(ApiModel):
    result: PasswordResult
    message: str
    view: SettingsAnswer


def _done(message: str) -> PasswordAction:
    view = _answer(repo.load_settings())
    return PasswordAction(result=PasswordResult(manager_enabled=view.manager_enabled),
                          message=message, view=view)


@router.post("/admin-password", operation_id="admin_settings_admin_password",
             responses=refused("validation", "admin_only"))
def admin_password(body: AdminPassword, request: Request, role: Admin) -> PasswordAction:
    """Change the admin password. It signs the admin out everywhere but here.
    The app asks for the new one twice and compares them itself."""
    with rules():
        security.change_admin_password(body.current_password.get_secret_value(),
                                       body.new_password.get_secret_value())
    audit.log("admin_password_changed", "admin")
    security.login_session(request.session, security.ADMIN, request.state.device.id)
    return _done("Password changed")


@router.post("/manager-password", operation_id="admin_settings_manager_password",
             responses=refused("validation", "admin_only"))
def manager_password(body: ManagerPassword, role: Admin) -> PasswordAction:
    """Turn manager sign-in on, or change its password, which signs every
    manager out."""
    with rules():
        message = security.change_manager_password(body.new_password.get_secret_value())
    return _done(message)


@router.post("/manager-password/turn-off", operation_id="admin_settings_manager_password_off",
             responses=refused("admin_only"))
def manager_password_off(role: Admin) -> PasswordAction:
    """Turn manager sign-in off, which signs every manager out."""
    return _done(security.turn_off_manager())
