"""
The JSON API for the Apple app (iPad and Mac), everything under /api/v1.

The contract is docs/apple-api/CONTRACT.md, and the guide for the app's
developer docs/apple-api/README.md. The parts:

* access.py       which paths are the API's, and what a device may reach
* errors.py       the error envelope every refusal uses
* bodies.py       reading a request's body, capped, before the write lock
* auth.py         the device and sign-in checks routes depend on
* route.py        ApiRoute: what every endpoint's answer goes through
* pay.py          leaves pay out for anyone but the admin
* edits.py        versions (428/409) and PATCH merging
* idempotency.py  the Idempotency-Key header
* schemas.py      shared model types (date-times with an offset)
* admin.py        what the admin endpoints share
* device.py, signin.py, reference.py, changes.py, kiosk.py, home.py,
  employees.py, shifts.py, schedule.py, templates.py, needs.py, open_hours.py,
  availability.py, attendance.py, payroll.py, settings.py, cash.py
                  the endpoints (schedule_schemas.py and cash_schemas.py: shapes)
* router.py       puts the endpoint modules together, for main.py

The gate every request passes first is app/routes/network.py, for the web
pages and the API alike. This package holds no business rules: those stay in
the domain modules, shared with the web pages.
"""
