"""
Shared web dependencies: the Jinja2 templates object and the admin/manager
auth guards.
Kept in its own module so route modules can import it without cycling through
main.py.
"""

from __future__ import annotations

from urllib.parse import quote_plus

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import audit, hours, network, paths, repo, security, versions

# Single templates instance, pointed at the bundled/dev templates directory.
templates = Jinja2Templates(directory=str(paths.templates_dir()))


def _json_default(obj):
    """
    Let Jinja's ``| tojson`` filter (used to hand server data to Alpine.js)
    serialize Pydantic models directly, e.g. ``{{ e.roles | tojson }}`` where
    ``e.roles`` is a ``list[Role]``, not a plain dict/list built by the route.
    """
    if isinstance(obj, BaseModel):
        return obj.model_dump()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


templates.env.policies["json.dumps_kwargs"] = {"default": _json_default}


def _open_hours_unset() -> bool:
    """For the schedule pages' "set your open hours" prompt."""
    return not hours.regular_week_set(repo.load_settings())


templates.env.globals["open_hours_unset"] = _open_hours_unset
# {{ record | version }}: what an edit form sends back (see app/versions.py).
templates.env.filters["version"] = versions.of


def _auth_context(request: Request) -> dict:
    """Every template gets who is signed in, and whether they may see pay
    (rates, wages, costs, budgets): the admin can, managers can't."""
    role = security.session_role(request.session)
    return {"staff_role": role, "show_pay": role == security.ADMIN}


def _business_context(request: Request) -> dict:
    """The business name from Settings, for headers and printouts ("" until set),
    and whether this is made-up demo data (the header and tab say so)."""
    return {"business_name": repo.load_settings().business_name.strip(),
            "demo": paths.is_demo()}


def _pc_context(request: Request) -> dict:
    """False on another PC on the network: pages leave out links to what
    opens on the main PC only (the Cash tab, network settings)."""
    return {"on_main_pc": network.is_local(request.client.host if request.client else "")}


templates.context_processors.append(_auth_context)
templates.context_processors.append(_business_context)
templates.context_processors.append(_pc_context)


# The auth dependencies are async so the audit actor they set (a ContextVar)
# is still set when the route runs; a sync dependency runs in a worker thread
# whose context changes are thrown away.

async def require_admin(request: Request) -> str:
    """
    FastAPI dependency: admin only (pay rates, payroll dollars, settings).
    Not signed in: redirect to the login page. A manager: back to the home
    page with a note.
    """
    role = security.use_session(request.session)
    if role is None:
        raise _RedirectException()
    if role != security.ADMIN:
        raise _RedirectException("/admin?err=" + quote_plus("That page is for the admin only."))
    audit.signed_in_as.set(role)
    return role


async def require_staff(request: Request) -> str:
    """
    FastAPI dependency: the admin or a manager. Returns which, so a page can
    leave out pay for managers (see show_pay above).
    """
    role = security.use_session(request.session)
    if role is None:
        raise _RedirectException()
    audit.signed_in_as.set(role)
    return role


def can_see_pay(role: str) -> bool:
    return role == security.ADMIN


class _RedirectException(Exception):
    """Signals that the caller should be redirected (to /admin/login unless
    another URL is given)."""

    def __init__(self, url: str = "/admin/login"):
        super().__init__(url)
        self.url = url


def redirect(url: str, status_code: int = 303) -> RedirectResponse:
    """Helper for POST-redirect-GET (303 keeps the redirect a GET)."""
    return RedirectResponse(url=url, status_code=status_code)
