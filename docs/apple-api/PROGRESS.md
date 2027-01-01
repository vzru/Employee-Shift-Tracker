# Progress

One step of the contract's "Order of work" per session, and Cash early (the app
has its Cash screens). The spec is
[CONTRACT.md](CONTRACT.md) (never edit it); start here and there.

| Step | | |
|---|---|---|
| 1 | Foundations | **Done** (2026-12-25) |
| 2 | The kiosk: board, staff schedule, punches, batch, undo, review list, sweep lock and timer | **Done** (2026-12-26) |
| 3 | The change feed and Bonjour | **Done** (2026-12-26). The app can test the kiosk now |
| 4 | [ENDPOINTS.md](ENDPOINTS.md); employees, shifts, CSV import, settings, home | The list is done (2027-01-01); the endpoints are next |
| 5 | Schedule editing and templates | Question 1 first |
| 6 | Schedule setup and attendance | |
| 7 | Payroll and holiday pay | |
| 8 | Cash | **Done** (2026-12-31), before steps 4 to 7, from the app developer's longer spec |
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
3. **Breaks on the kiosk.** Since 2026-12-28 the web kiosk has "Take a break"
   (`app/breaks.py`, `POST /break`, `Shift.breaks`), which the contract doesn't
   have: the app can't start a break, and its shapes don't show one. Payroll
   figures from the API do take breaks off. Suggested: `breaks` on the board's
   shifts and endpoints to add, change and remove one.
4. **Salaried employees (step 4).** Since 2026-12-28 an employee can have fixed
   weekly hours (`Employee.fixed_hours`, `app/salaried.py`), which the contract
   doesn't have. Payroll figures from the API include them, and the board leaves
   out the card for that position. Saving an employee through the API must do
   what the web form does: `salaried.follow_roles` after a role edit and
   `salaried.stop` when deactivating. Suggested: show them read-only at first.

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
- `GET /admin/home` has only `review`; step 4 adds the rest to `Home` in
  `app/api/home.py`.
- Tests: `tests/test_api_punches.py` has the fixtures `ipad` and `clock` and
  the helpers `make`, `later`, `send` and `batch`.

## What step 3 left ready

- `app/changes.py` counts saves and maps each data file to its areas.
  `storage.write_json` calls it, so new endpoints need nothing. A new data file
  needs a line there or in `NO_AREAS` in `tests/test_api_changes.py`, which
  fails until it has one. Anything that writes or removes a data file without
  `write_json` calls `changes.saved(file)` itself.
- `app/api/changes.py` is the endpoint. `schedule_undo.json` bumps nothing: it's
  saved after the week's `schedule.json`, so if step 5 shows whether there's
  something to undo, it needs an area of its own (ask the user: the contract's
  table has none).
- `app/bonjour.py` announces the service, started beside the timer. Tests never
  send anything: they replace `AsyncZeroconf`.
- Tests: `running()` in `tests/test_api_changes.py` serves the app on a real
  port, through `main._serve`.
- The README's area table names screens from steps 4 to 8 in words. Put in their
  paths as they're built.

## What step 8 left ready

- `app/cash_sheets.py` is what a whole Cash sheet shows and what each save
  answers, for the web pages and the API alike. `app/api/cash.py` only
  translates, and `app/api/cash_schemas.py` has the shapes.
- Each Cash endpoint lists its refusals in the schema with `_refused(...)`. That's
  worth doing for the other steps too; `TestTheSchema` in
  `tests/test_api_cash.py` checks them.
- A shared type whose schema comes from `WithJsonSchema` can't be used with
  different defaults: pydantic writes the default into the one dict. See `_Text`.
- `ENDPOINTS.md` in step 4 needn't cover Cash: it's in the README.
- Not built, as the spec leaves it out: a count's print data, which section 7 of
  the contract has. Ask the user in step 9.
- Tests: the fixture `ipad` and the helpers `at`, `saved`, `finalized` and
  `started` in `tests/test_api_cash.py`. `together` in
  `tests/test_api_cash_integrity.py` sends requests at the same moment.

## Things to know

- Line numbers in the contract are from before 2026-12-22 and have moved.
- `tests/test_session_timeout.py` fails when it's run on its own (it did
  before this work too): one test imports `tests.conftest` halfway, which
  moves the data folder. It passes in a full run.
- To run a built `.exe` as a test, put it in a folder of its own with a
  `data/DEMO.txt`: without that file it writes to this PC's real backup folders.
- The full pay walk (every GET, as a manager and as a kiosk) starts in
  `test_api_helpers.py::TestPayIsLeftOut`; add each step's endpoints to it.
