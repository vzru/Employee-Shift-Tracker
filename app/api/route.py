"""
ApiRoute: what every endpoint's answer goes through on its way out.
"""

from __future__ import annotations

import json
from typing import Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from .. import security
from . import idempotency, pay
from .access import ADMIN, CASH_PATH, under
from .auth import needs
from .errors import ApiError


class ApiRoute(APIRoute):
    """Turns an ApiError into its answer, leaves pay out unless the admin is
    signed in (never on /cash, whose amounts aren't pay), and stores the
    answer to a request sent with an Idempotency-Key."""

    def get_route_handler(self) -> Callable:
        run = super().get_route_handler()
        pay_fields = pay.names(self.response_model)

        async def handle(request: Request) -> Response:
            try:
                response = await run(request)
            except idempotency.Replay as replay:
                return replay.response
            except ApiError as exc:
                response = exc.response()
            if (isinstance(response, JSONResponse) and response.body
                    and getattr(request.state, "role", None) != security.ADMIN
                    and not under(request.scope["path"], CASH_PATH)):
                response.body = response.render(pay.hide(json.loads(response.body), pay_fields))
                response.headers["content-length"] = str(len(response.body))
            await idempotency.keep(request, response)
            return response

        return handle


def api_router(*permissions: str, prefix: str = "") -> APIRouter:
    """A router for devices with (any one of) ``permissions``: ``admin``
    unless said otherwise, as in the gate."""
    return APIRouter(prefix=prefix, route_class=ApiRoute,
                     dependencies=[Depends(needs(*(permissions or (ADMIN,))))])


def open_router() -> APIRouter:
    """A router for every approved device."""
    return APIRouter(route_class=ApiRoute, dependencies=[Depends(needs())])
