# Progress

One step of the contract's "Order of work" per session. The spec is
[CONTRACT.md](CONTRACT.md) (never edit it); start here and there.

| Step | | |
|---|---|---|
| 1 | Foundations | **Done** (2026-12-25) |
| 2 | The kiosk: board, staff schedule, punches, batch, undo, review list, sweep lock and timer | **Done** (2026-12-26) |
| 3 | The change feed and Bonjour | Next |
| 4 | ENDPOINTS.md; employees, shifts, CSV import, settings, home | |
| 5 | Schedule editing and templates | Question 1 first |
| 6 | Schedule setup and attendance | |
| 7 | Payroll and holiday pay | |
| 8 | Cash | |
| 9 | Final docs, README section, Windows build | |

## Open questions for the user

1. **Undo and Redo (step 5).** The contract asks for "restore the previous
   draft" and names `schedule.snapshot`. Both were replaced on 2026-12-22 by
   Undo and Redo (`app/schedule_undo.py`), which cover every schedule change.
   Suggested: the API gets undo and redo instead, and the contract's test
   becomes "a series edit through the API can be undone with Undo".
2. **Newer schedule tools (step 5).** Also added since the contract was
   written, so not named in its section 6: paste, copy a day, copy a week into
   chosen weeks (month view), quick fill, and the "Coming up" card on the admin
   home. Section 6 says every web feature needs an equivalent. Suggested: cover
   them.

## What step 1 left ready

- `app/api/`: see its `__init__.py` for what's where.
- New endpoints: `route.api_router(prefix=...)` (needs `admin` unless told
  otherwise) or `route.open_router()`, included in `router.py`, with an
  `operation_id`. Who is signed in: a `role: Staff` or `role: Admin`
  parameter from `auth.py`.
- Every answer goes through `ApiRoute`: pay is taken out unless the admin
  asked. Mark pay fields with `pay.MARK`, and add new names to `pay._ALWAYS`.
- Updates: `edits.check_version` and `edits.patched`. Creates:
  `dependencies=[Depends(idempotency.once)]`.
- Date-times in models: `schemas.LocalTime`.
- The CSV upload's path needs its own line in `bodies._LIMITS` (step 4).
- Tests: `tests/api_client.py` (`approved()`, `sign_in()`, `add_routes()`,
  `error()`).
- After any change to an endpoint: `tools/export_api_schema.py`.

## What step 2 left ready

- `app/punches.py` has the rules for punches and `app/review.py` the review
  list; `app/api/kiosk.py` only translates. `app/board.py` is the data behind
  the board and the staff schedule, for the web pages and the API alike.
- `repo.sweeping()` is the sweep lock. Take it before `storage.locked()`, never
  inside it.
- `timeutil.instant()` turns a local time into one that sorts and compares
  correctly on the night the clocks go back.
- `app/autoclose.py` is the timer, started in `main._serve`'s `serve_all()`.
  Bonjour (step 3) starts beside it.
- For step 3's areas: `punches.json` never bumps; `review.json` bumps `review`.
- `GET /admin/home` has only `review`; step 4 adds the rest to `Home` in
  `app/api/home.py`.
- Tests: `tests/test_api_punches.py` has the fixtures `ipad` and `clock` and
  the helpers `make`, `later`, `send` and `batch`.

## Things to know

- Line numbers in the contract are from before 2026-12-22 and have moved.
- `tests/test_session_timeout.py` fails when it's run on its own (it did
  before this work too): one test imports `tests.conftest` halfway, which
  moves the data folder. It passes in a full run.
- `network.mdns_firewall_command()` and its place on the Other PCs page come
  with Bonjour in step 3.
- Signing out while a request is held is tested with a stand-in endpoint; add
  the same test on `changes` in step 3.
- The full pay walk (every GET, as a manager and as a kiosk) starts in
  `test_api_helpers.py::TestPayIsLeftOut`; add each step's endpoints to it.
