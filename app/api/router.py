"""Every /api/v1 endpoint, in one router for main.py."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from . import (
    attendance, availability, cash, changes, device, employees, home, kiosk, needs, open_hours,
    payroll, reference, schedule, settings, shifts, signin, templates,
)
from .access import V1
from .auth import begin
from .errors import ErrorEnvelope

# "default" also keeps FastAPI from documenting its own 422 shape.
router = APIRouter(prefix=V1, dependencies=[Depends(begin)],
                   responses={"default": {"model": ErrorEnvelope,
                                          "description": "Refused: the error envelope."}})
router.include_router(device.router)
router.include_router(signin.router)
router.include_router(reference.router)
router.include_router(changes.router)
router.include_router(kiosk.router)
router.include_router(home.router)
router.include_router(employees.router)
router.include_router(shifts.router)
router.include_router(schedule.router)
router.include_router(templates.router)
router.include_router(needs.router)
router.include_router(open_hours.router)
router.include_router(availability.router)
router.include_router(attendance.router)
router.include_router(payroll.router)
router.include_router(settings.router)
router.include_router(cash.router)
