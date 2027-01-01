# The admin endpoints

Every method and path for the app's admin screens, steps 4 to 7 of
[CONTRACT.md](CONTRACT.md), so those screens can be started before the
endpoints exist.

- **Cash is built.** Its endpoints and shapes are in the
  [README](README.md#cash).
- **A step that says "built"** is in [openapi.json](openapi.json) with its full
  request and response shapes, and that's what counts if the two differ.
- **A step that isn't built yet** is a plan: paths and field names here are what
  will be built, unless building it shows a reason to change one. Changes are
  listed at the [end](#changes).

| Step | | |
|---|---|---|
| 4 | [Home](#home), [employees](#employees), [recorded shifts](#recorded-shifts), [CSV import](#csv-import), [settings](#settings) | Built |
| 5 | [The schedule](#the-schedule), [templates](#templates) | Built |
| 6 | [Staffing needs](#staffing-needs), [open hours](#open-hours), [availability and time off](#availability-and-time-off), [attendance](#attendance) | Built |
| 7 | [Payroll](#payroll), [holiday pay](#holiday-pay) | Planned |

## What they have in common

Paths are under `/api/v1/admin`, and all need a device with `admin` and someone
signed in.

- **Who.** *Staff* is a manager or the admin; *Admin* is the admin only (a
  manager gets 403 `admin_only`). Managers never get pay: those keys are
  missing (see [Pay](README.md#pay)).
- **Needs.**
  - *version*: the record's version, in the body.
  - *If-Match*: the version, in that header.
  - *week version*: the version of the schedule week it acts on.
  - *key*: takes an `Idempotency-Key`. Send one.
- **Answers.**
  - A `GET` gives the thing asked for.
  - A create gives 201 and the full record. An update gives the record with its
    new `version`.
  - Everything else, deletes included, gives 200 and `{result, message, view}`:
    the counts, the sentence to show, and the screen's data as it is now.
    Updating an employee does too, because it can move shifts; its `view` is the
    employee.
  - Whatever changes the schedule also gives `weeks: [{week_start, version}]`,
    for each week it touched.
- **Weeks.** `?week=` takes any date in the week, and leaving it out means this
  week. In a path, `{week_start}` is the week's first day. Answers about a week
  have `week_start`, `week_end`, `prev`, `next` and `this_week`.
- **Shifts** carry `week_key`, the week whose file holds them. Send it back with
  every change; a wrong one is 404 `not_found`.

## Home

Step 4.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/home` | Staff | | Counts, warnings, reminders, "Coming up", and the review list |
| POST | `/review/{item_id}/dismiss` | Staff | | Take an item off the review list. Its `view` is that list only |

## Employees

Step 4.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/employees` | Staff | | Everyone, inactive included, with their reminders and schedule problems |
| POST | `/employees` | Staff | key | Add someone |
| GET | `/employees/{id}` | Staff | | One of them |
| PATCH | `/employees/{id}` | Staff | version | Change the fields sent. A renamed role's future draft shifts follow it |
| POST | `/employees/{id}/set-active` | Staff | version | `{active, release_shifts}`: deactivate or reactivate. `release_shifts` also makes their future draft shifts open |
| POST | `/employees/{id}/release-shifts` | Staff | | Make their future draft shifts that no longer work for them open |
| POST | `/employees/{id}/fixed-hours` | Staff | version | `{role_id, hours, start}`: pay a salaried employee these hours every pay week from `start` on |
| POST | `/employees/{id}/fixed-hours/stop` | Staff | version | `{role_id, start}`: no more fixed hours from that pay week on |
| DELETE | `/employees/{id}/fixed-hours/{entry_id}` | Staff | If-Match | Take back one entry, as if it was never made. The version is the employee's |

Sending `hourly_rate`, `vacation_pay_percent` or `student` as a manager is 403
`admin_only` with `field`. There's no delete: employees are deactivated.

## Recorded shifts

Step 4. What was worked, not what's planned.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/shifts?week=` | Staff | | A week: totals for each employee, and every shift, voided ones included |
| POST | `/shifts` | Staff | key | `{employee_id, role_id, clock_in, clock_out}`: add a past shift |
| PATCH | `/shifts/{id}` | Staff | version | `{week_key, clock_in, clock_out, break_override_minutes}`. `clock_out: null` sets it back to still open; `break_override_minutes: null` goes back to the automatic break |
| POST | `/shifts/{id}/void` | Staff | version | `{week_key}`: leave it out of payroll, but keep it |
| POST | `/shifts/{id}/restore` | Staff | version | `{week_key}`: undo that |

## CSV import

Step 4.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| POST | `/shifts/import` | Admin | | The file, as multipart field `file`. Gives a `token`, every row with what would happen to it, and the employees and roles that are missing. Saves nothing |
| POST | `/shifts/import/add-missing` | Admin | key | `{token, employees: [{key, first_name, last_name}], roles: [key]}`. `view` is a new preview with a new token |
| POST | `/shifts/import/confirm` | Admin | key | `{token}`: save the new shifts |

A token works once, for an hour, and not after the main PC's program restarts.

## Settings

Step 4.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/settings` | Admin | | Everything on the Settings page, and `manager_enabled` |
| PATCH | `/settings` | Admin | version | Change the fields sent. A new `overtime.week_start_weekday` is 409 `confirm_required` until it's sent with `confirm: true` |
| POST | `/settings/admin-password` | Admin | | `{current_password, new_password}`. Signs the admin out everywhere else |
| POST | `/settings/manager-password` | Admin | | `{new_password}`: turn manager sign-in on, or change its password. Signs every manager out |
| POST | `/settings/manager-password/turn-off` | Admin | | Turn manager sign-in off |

Attendance thresholds and open hours have their own endpoints, as on the web.

## The schedule

Step 5. A role is named `{department, role_title}`.

Reading:

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/schedule/overview` | Staff | | The next 8 weeks, time off to approve, published conflicts, and who was late |
| GET | `/schedule/week?week=` | Staff | | A week: its version, shifts, rows, days, totals and issues |
| GET | `/schedule/day?date=` | Staff | | A day's timeline, in the week's day shape |
| GET | `/schedule/month?month=` | Staff | | A month (`YYYY-MM`) as its weeks |
| GET | `/schedule/candidates` | Staff | | Who can work a shift, best first: `?department=&role_title=&date=&start_time=&end_time=&break_minutes=&shift_id=` |
| GET | `/schedule/quick-shifts` | Staff | | The shift dialog's quick fill: `?date=&employee_id=&shift_id=` |
| GET | `/schedule/weeks/{week_start}/history` | Staff | | The published versions, and what changed between them |
| GET | `/schedule/weeks/{week_start}/print?version=` | Staff | | What the printed week shows: `published` or `draft` |

Shifts:

| | Path | Who | Needs | What |
|---|---|---|---|---|
| POST | `/schedule/shifts` | Staff | key | Add one, on up to 7 `dates`, and repeating weekly until `repeat_until`. Without `break_minutes` it gets the usual break |
| PATCH | `/schedule/shifts/{id}` | Staff | version | `{week_key, scope: "one" or "following", ...}` and the fields that change: the shift's own version |
| DELETE | `/schedule/shifts/{id}?week_key=&scope=` | Staff | If-Match | The week's version |
| POST | `/schedule/shifts/{id}/move` | Staff | week version | `{week_key, start, end}`: new times, as when dragged on the timeline |
| POST | `/schedule/shifts/{id}/move-to` | Staff | `versions`, key | `{week_key, date, employee_id, duplicate}`: another day or person. `employee_id: null` makes it open |
| POST | `/schedule/shifts/swap` | Staff | `versions` | `{week_key, shift_ids: [a, b]}`: swap the people on them |
| POST | `/schedule/weeks/{week_start}/bulk` | Staff | week version, key | `{shift_ids, action: "open", "assign", "delete", "move" or "copy", employee_id, days}` |

`versions` is `{"<week_start>": "<version>"}`, for the week the shift is in and the
one it goes to.

The week:

| | Path | Who | Needs | What |
|---|---|---|---|---|
| POST | `/schedule/weeks/{week_start}/publish` | Staff | week version | Refused while there are conflicts marked in red |
| POST | `/schedule/weeks/{week_start}/unpublish` | Staff | week version | Hide it from the kiosk; the draft is kept |
| POST | `/schedule/weeks/{week_start}/autofill` | Staff | week version, key | `{allow_warnings, include_needs}`: assign the open shifts |
| POST | `/schedule/weeks/{week_start}/autofill/undo` | Staff | week version | |
| POST | `/schedule/weeks/{week_start}/plan-breaks` | Staff | week version | `{date, keep_planned}` |
| POST | `/schedule/weeks/{week_start}/fill-needs` | Staff | week version, key | `{date}`: open shifts for what staffing needs are missing |
| POST | `/schedule/weeks/{week_start}/copy-forward` | Staff | week version, key | `{count, keep_employees, mode: "skip", "add" or "replace"}` |
| POST | `/schedule/weeks/{week_start}/copy-to` | Staff | week version, key | `{weeks, keep_employees, mode}`: into chosen weeks |
| POST | `/schedule/days/{date}/copy-to` | Staff | week version, key | `{dates, more_weeks, keep_employees, mode, department}`: a day onto other days, and the same days of up to 12 `more_weeks` |
| POST | `/schedule/paste` | Staff | key | `{items: [{week_key, shift_id}], mode: "copy" or "cut", date, assign: "keep", "open" or "employee", employee_id}` |
| POST | `/schedule/undo` | Staff | | `{weeks, entry_id}`: the weeks on the screen, and the `id` in its `undo` |
| POST | `/schedule/redo` | Staff | | The same, with its `redo` |

## Templates

Step 5.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/schedule/templates` | Staff | | The list |
| GET | `/schedule/templates/{id}` | Staff | | One, with its shifts |
| POST | `/schedule/templates` | Staff | key | `{name, week_start, keep_employees}`: save a week as a template |
| PATCH | `/schedule/templates/{id}` | Staff | version | `{name, shifts}` |
| DELETE | `/schedule/templates/{id}` | Staff | If-Match | |
| POST | `/schedule/templates/{id}/apply` | Staff | key | `{week_start, count, every, keep_employees, mode}` |
| POST | `/schedule/templates/apply-rotation` | Staff | key | `{template_ids, week_start, count, keep_employees, mode}`: in turn, one a week |

## Staffing needs

Step 6.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/schedule/needs` | Staff | | Standard shifts, hourly minimums, a preview of each weekday, and the roles. The admin also gets the labour budgets |
| POST | `/schedule/needs/slots` | Staff | key | Add a standard shift |
| PATCH | `/schedule/needs/slots/{id}` | Staff | version | |
| DELETE | `/schedule/needs/slots/{id}` | Staff | If-Match | |
| POST | `/schedule/needs/minimums` | Staff | key | Add an hourly minimum |
| PATCH | `/schedule/needs/minimums/{id}` | Staff | version | |
| DELETE | `/schedule/needs/minimums/{id}` | Staff | If-Match | |
| PATCH | `/schedule/needs/budgets` | Admin | version | `{budgets, employer_cost_percent}` |

## Open hours

Step 6.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/schedule/hours?month=&year=` | Staff | | The regular week, seasons, the year's holidays and special dates, and a calendar month (`YYYY-MM`) |
| PATCH | `/schedule/hours/regular` | Staff | version | `{days}`, 7 of them, Monday first |
| POST | `/schedule/hours/seasons` | Staff | key | Add a season |
| PATCH | `/schedule/hours/seasons/{id}` | Staff | version | |
| DELETE | `/schedule/hours/seasons/{id}?month=&year=` | Staff | If-Match | |
| PATCH | `/schedule/hours/dates/{date}` | Staff | version | Set a holiday's or special date's hours. A date with nothing set has a version too |
| DELETE | `/schedule/hours/dates/{date}?month=&year=` | Staff | If-Match | Back to its normal hours |

## Availability and time off

Step 6.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/schedule/availability` | Staff | | Everyone's usual week, with target and most hours |
| PATCH | `/schedule/availability/{employee_id}` | Staff | version | |
| GET | `/schedule/time-off?all=` | Staff | | The last 30 days on, or all of it |
| POST | `/schedule/time-off` | Staff | key | Add |
| PATCH | `/schedule/time-off/{id}` | Staff | version | |
| DELETE | `/schedule/time-off/{id}?all=` | Staff | If-Match | |
| POST | `/schedule/time-off/{id}/set-status?all=` | Staff | version | `{status: "approved", "pending" or "denied"}` |

## Attendance

Step 6.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/schedule/attendance?week=` | Staff | | Planned beside worked, each person's totals, and the thresholds |
| POST | `/schedule/attendance/{scheduled_shift_id}/add-worked` | Staff | key | `{week_key}`: they worked it but forgot to clock in |
| POST | `/schedule/attendance/{scheduled_shift_id}/absence` | Staff | | `{week_key, reason: "sick", "excused" or null, note}` |
| POST | `/shifts/{id}/use-scheduled-end?week=` | Staff | version | `{week_key, end}`: for a shift that was closed automatically |
| PATCH | `/schedule/attendance/settings` | Staff | version | The late, no-show and stayed-late minutes |

## Payroll

Step 7. Managers get hours only.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/payroll/periods` | Staff | | The quick picks: this pay week, last, and the last two |
| GET | `/payroll?start=&end=` | Staff | | The preview: by employee, pay week and role, with flags |
| GET | `/payroll/summary?start=&end=` | Staff | | What the printed summary shows |
| GET | `/payroll/export.csv?start=&end=` | Admin | | The same file the web gives |

`start` and `end` are date-times with their offset, and `end` is the first moment
not included. Write a `+` in an address as `%2B`.

## Holiday pay

Step 7.

| | Path | Who | Needs | What |
|---|---|---|---|---|
| GET | `/holiday` | Staff | | The holidays to pick from |
| GET | `/holiday/{date}` | Staff | | Each person's hours and eligibility for it, and their shifts around it. Dollars for the admin only |
| POST | `/holiday/eligibility` | Staff | version | `{holiday, ineligible: [employee ids]}` |

## Only on the web

First-time set-up, Other PCs, Passes and the Cash backups stay at
the main PC. So do the "type it again" boxes for passwords: the app compares
the two itself.

## Changes

- **Step 4** was built as listed, and the endpoints for fixed weekly hours are no
  longer a proposal. How each screen works is in the
  [README](README.md#the-admin-screens).
- **Step 5** was built as listed, with what was proposed: quick fill, copying a week
  into chosen weeks, copying a day, pasting, Undo and Redo. One change: pasting
  takes no `versions`.
- **Step 6** was built as listed. These also take what the screen is showing,
  for their `view`: deleting a season or a date (`?month=&year=`), deleting time off
  and setting its status (`?all=`), and `use-scheduled-end` (`?week=`).
