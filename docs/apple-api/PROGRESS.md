# Progress

Every step of the contract's "Order of work" is done. The spec is
[CONTRACT.md](CONTRACT.md) (never edit it). To change something, start with what the step
that built it left ready, below.

| Step | | |
|---|---|---|
| 1 | Foundations | **Done** (2026-12-25) |
| 2 | The kiosk: board, staff schedule, punches, batch, undo, review list, sweep lock and timer | **Done** (2026-12-26) |
| 3 | The change feed and Bonjour | **Done** (2026-12-26). The app can test the kiosk now |
| 4 | [ENDPOINTS.md](ENDPOINTS.md); employees, shifts, CSV import, settings, home | **Done** (2027-01-01) |
| 5 | Schedule editing and templates | **Done** (2027-01-01) |
| | "Take a break" on the kiosk (question 3) | **Done** (2027-01-01) |
| 6 | Schedule setup and attendance | **Done** (2027-01-01) |
| 7 | Payroll and holiday pay | **Done** (2027-01-01) |
| 8 | Cash | **Done** (2026-12-31), before steps 4 to 7, from the app developer's longer spec |
| 9 | Final docs, README section, Windows build | **Done** (2027-01-01) |

## Answered by the user

On 2027-01-01, all yes:

1. **Undo and Redo** in place of the contract's "restore the previous draft".
   Built in step 5.
2. **The newer schedule tools**: pasting, copying a day, copying a week into
   chosen weeks, and quick fill. Built in step 5.
3. **"Take a break" in the app's kiosk.** Since 2026-12-28 the web kiosk has it
   (`app/breaks.py`), and the contract doesn't. Built after step 5:
   `/kiosk/breaks`, in `app/api/kiosk.py`.

## Fixed on the way

- **A shift corrected into another week was missing from that week's payroll.** It stays in
  the week file it was recorded in, and payroll read only the files of the weeks in the
  period. Found in step 7, and fixed on 2027-01-01 once the user said yes, before step 9:
  `repo.shifts_of_weeks` finds them, for payroll, holiday pay, Attendance and the CSV
  import. One that was entered again in its right week counts once. The kiosk's list of
  someone's own week still reads only that week's files.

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
- Tests: `tests/test_api_punches.py` has the fixtures `ipad` and `clock` and
  the helpers `make`, `later`, `send` and `batch`.

## What step 3 left ready

- `app/changes.py` counts saves and maps each data file to its areas.
  `storage.write_json` calls it, so new endpoints need nothing. A new data file
  needs a line there or in `NO_AREAS` in `tests/test_api_changes.py`, which
  fails until it has one. Anything that writes or removes a data file without
  `write_json` calls `changes.saved(file)` itself.
- `app/api/changes.py` is the endpoint. `schedule_undo.json` is in no area itself:
  `app/schedule_undo.py` calls `changes.undo_changed(weeks)` (since step 5).
- `app/bonjour.py` announces the service, started beside the timer. Tests never
  send anything: they replace `AsyncZeroconf`.
- Tests: `running()` in `tests/test_api_changes.py` serves the app on a real
  port, through `main._serve`.

## What step 4 left ready

- The rules the web routes had are shared now: `app/employees.py`,
  `app/shift_records.py`, `app/settings_rules.py`, `app/home.py`, the steps at the
  end of `app/shift_import.py`, and the passwords in `app/security.py`. The web's
  routes and `app/api/` only translate. Do the same for the schedule's.
- A rule that refuses raises `checks.Invalid({field: why})`; the web shows the
  first reason, and `with rules():` (`app/api/admin.py`) makes it the API's 400.
  Where the web quietly corrects a value, the shared function returns
  `checks.Checked`: the web saves `values`, and the API refuses what's in `wrong`.
- `app/api/admin.py` has what the admin endpoints share: `Week`, `WeekSpan` and
  `span()`, `touched(weeks)` for the `weeks` of an answer, and `refused(...)` for
  the schema.
- PATCH: `edits.raw(body)` and `edits.only_required(...)`, as in
  `app/api/employees.py`.
- `schedule.week_version(week)` is a schedule week's version (step 5), and
  `schedule_undo`'s `rec.changed_weeks()` the weeks an action changed.
- The full pay walk is in `tests/test_api_admin_home.py::TestPay`. It finds new
  GETs by itself; add changes and their 409s to `test_changes_and_conflicts`.

## What step 5 left ready

- `app/schedule_actions.py` has every change to a schedule, with its rules, its
  Undo entry and its audit line, and `app/schedule_pages.py` what each screen
  shows. The web's routes and `app/api/schedule.py` only translate. An action
  gives a `Done`: what to say, and the weeks it changed.
- `checks.Gone` is a refusal for something that isn't there. `with rules():` makes
  it a 404.
- `app/api/schedule_schemas.py` has the shapes, and `changed(done, week, role)`, the
  answer to any change. Step 6's setup screens don't need it, but fixing a shift
  from Attendance might.
- Step 6's web routes are `app/routes/schedule_setup.py` and
  `app/routes/attendance.py`. Their rules are still in the routes: share them the
  same way.
- Tests: the fixtures `setup`, `manager`, `admin` and `web`, and the helpers `done`,
  `post`, `version` and `drafts`, in `tests/test_api_schedule.py`.
- A model's class name is its name in `openapi.json`. Two alike rename both, old
  one included, so a test checks for that.
- Left alone: the web's schedule pages show an error for an address with a year
  like 0001 or 9999. Nothing links to one, and nothing is saved.

## What step 6 left ready

- `app/schedule_setup.py` has the rules for staffing needs, budgets, open hours,
  availability and time off, and `app/attendance_actions.py` the fixes on Attendance.
  The web's routes and `app/api/needs.py`, `open_hours.py`, `availability.py` and
  `attendance.py` only translate.
- `together` in `tests/test_api_cash_integrity.py` also sends the sign-in, so it works
  for the admin's endpoints.
- Tests: the fixtures `setup`, `manager`, `admin` and `web` in `tests/test_api_setup.py`,
  and a past week with one of each problem in `tests/test_api_attendance.py`.

## What step 7 left ready

- `app/payroll_pages.py` is what Payroll and Holiday pay show, and the saving of who isn't
  eligible, for the web's routes and `app/api/payroll.py` alike. The sums stay in
  `app/payroll.py`.
- Tests: `tests/test_api_payroll.py`, whose fixture `setup` is a week with a public holiday
  and one of everything in it. `test_same_as_the_web` compares the preview with what the
  web page puts in its tables.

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
- A count's print data, which section 7 of the contract has, needs no endpoint: it's all
  in the count's own answer. The guide says where.
- Tests: the fixture `ipad` and the helpers `at`, `saved`, `finalized` and
  `started` in `tests/test_api_cash.py`. `together` in
  `tests/test_api_cash_integrity.py` sends requests at the same moment.

## What step 9 checked

- Every web admin route has its endpoint, except what stays on the main PC: Passes, the
  network settings, the Cash backups and the first admin password.
- `tests/test_api_docs.py` keeps the docs in step with the code: the schema file, the
  error codes, [ENDPOINTS.md](ENDPOINTS.md)'s list, the links, and the firewall commands.
- The `.exe`, built from a clean checkout with the same spec file, answered every `GET`
  with made-up data, asked on the same PC. The one built in step 3 was asked over the
  network port too, and found by Bonjour.

## Things to know

- Line numbers in the contract are from before 2026-12-22 and have moved.
- `tests/test_session_timeout.py` fails when it's run on its own (it did
  before this work too): one test imports `tests.conftest` halfway, which
  moves the data folder. It passes in a full run.
- To run a built `.exe` as a test, put it in a folder of its own with a
  `data/DEMO.txt`: without that file it writes to this PC's real backup folders.
