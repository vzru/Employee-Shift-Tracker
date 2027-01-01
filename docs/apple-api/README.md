# The Shift Tracker API, for the iPad and Mac app

The main PC runs the Employee Shift Tracker and keeps all the data. This is
the guide to its JSON API, everything under `/api/v1`. The exact shapes are in
[openapi.json](openapi.json); the rules both sides work to are in
[CONTRACT.md](CONTRACT.md), and where this differs is under
[Deviations](#deviations); the admin endpoints are listed in
[ENDPOINTS.md](ENDPOINTS.md). All of it is built. [PROGRESS.md](PROGRESS.md) is for
whoever changes the server.

The server listens for other devices on one HTTPS port (8765 unless the admin
changed it), and only while **Admin > Settings > Other PCs** is on.

## Setting a device up

1. **Find the PC** by [Bonjour](#finding-the-main-pc), or let the person type
   its address (`https://<name or number>:8765`), which always works.
2. **Fetch the certificate, sending no device key:** `GET /device/certificate`
   (DER). `GET /api/v1/info` answers too.
3. **Have the person compare fingerprints.** Compute the SHA-256 of the DER
   you received and show it as upper-case hex in groups of 8 with spaces. They
   compare it with the one on the **main PC's Other PCs page**. Never compare
   it with `ca_sha256` from `/info`: that came over the same connection, and
   only helps you notice later that the certificate was remade.
4. **Pin that CA** as the only anchor (`SecTrustSetAnchorCertificates` and
   `SecTrustSetAnchorCertificatesOnly`, with `SecPolicyCreateSSL(true, host)`).
5. **Only now make the device key:** 32 random bytes as base64url with no
   padding (43 characters). Keep it in the Keychain,
   `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`, not synchronizable.
   Never send it on a connection that failed validation.
6. **Ask for approval:** `POST /api/v1/device/requests` with
   `{"name", "platform": "ipad" | "mac"}`. Show the `code` (6 characters; the
   main PC shows it as `ABC 123`) until `expires_at`, 24 hours later. Asking
   again with the same key gives the same code.
7. **Wait for the admin** to approve it at the main PC: poll
   `GET /api/v1/device/me`. While it waits you get 403 `device_not_approved`
   with the code in `details.pending`.

`409 already_approved` from step 6 is a success: call `device/me` and carry on.
`device_not_approved` on **any** call later means the device was removed: go
back to step 6.

```sh
K="Authorization: Device $KEY"
curl --cacert ca.pem https://main-pc.local:8765/api/v1/info
curl --cacert ca.pem -H "$K" -H "Content-Type: application/json" \
     -d '{"name": "Front desk iPad", "platform": "ipad"}' \
     https://main-pc.local:8765/api/v1/device/requests
curl --cacert ca.pem -H "$K" https://main-pc.local:8765/api/v1/device/me
```

A new request from the same address replaces that address's older one. Limits:
5 requests in 10 minutes from one address, and none while 20 codes wait. Both answer 429 `too_many_requests`; the first gives
`details.retry_after_seconds`.

### Finding the main PC

While Other PCs is on, the main PC announces the Bonjour service
`_shifttracker._tcp`:

| | |
|---|---|
| Name | `Shift Tracker on MAIN-PC` |
| Host (SRV) | `main-pc.local.`, or see below |
| Port | The HTTPS port |
| Addresses | IPv4 on private networks only |
| TXT `api` | `1` |
| TXT `ca` | The first 16 hex digits of the CA's SHA-256: `ca_sha256` from `/info` without its spaces |

- **Connect by the host when it's one name and `.local`.** After the PC is
  renamed its certificate can't carry the new name, and then the host is the
  service's own name, ending in `._shifttracker._tcp.local.`: connect by the
  resolved IPv4 address instead.
- **Anyone on the network can announce anything.** `ca` is only for showing a
  known PC as known, or noticing that its CA was remade. It never replaces
  comparing the whole fingerprint in step 3.
- When the PC's window is just closed, it can go on being listed for over an
  hour. Judge whether it's there by connecting.
- If it isn't found: Local Network access is off for the app on the device, the
  main PC's firewall is blocking UDP 5353 (its Other PCs page has the command),
  or the Wi-Fi keeps devices from seeing each other. Offer typing the address.

### Certificates

- The server sends only its own (leaf) certificate, not the CA.
- **Pin the CA, never the leaf.** The leaf is remade at start-up whenever the
  PC's names or addresses change.
- The CA only vouches for the names the PC had when the CA was made (its
  name, `name.local`, its full name) and for 10/8, 172.16/12 and 192.168/16. A
  renamed PC validates only by its number address, and IPv6 never does.
- The CA is remade within 60 days of its end (it lasts 10 years), or if
  `data/https` is lost: it isn't in the backup. If trust fails where it used
  to work, pair again: steps 2 to 4 with the new CA. Keep the device key; it's
  still approved.
- The app needs `NSLocalNetworkUsageDescription`, `NSBonjourServices` =
  `[_shifttracker._tcp]`, and `NSAppTransportSecurity` with
  `NSAllowsLocalNetworking` = true. If connections by number address are still
  refused, add `10.0.0.0/8`, `172.16.0.0/12` and `192.168.0.0/16` under
  `NSExceptionDomains`.
- Connect by the PC's `.local` name when you have it, otherwise by its number
  address, and keep one host for a whole sign-in: the session cookie belongs
  to the host.
- **Prove this on a real iPad first.** Apple's pages don't say whether App
  Transport Security accepts a CA only the app has pinned. Any version of the
  server will do: pin `/device/certificate`, then read `GET /device/status` by
  the PC's `.local` name and by its number address.

## The device key

Send `Authorization: Device <key>` on every request. It's the only identity
when it's there: a cookie beside it is ignored. An `Authorization` header that
isn't exactly that gets 400 `bad_device_key`.

On the main PC itself, `http://127.0.0.1` needs no key and may do everything.
That's handy for trying a call, but it skips every device check.

## What a device may do

The admin sets this at the main PC, when approving and any time after. It
counts from the next request. `GET /api/v1/device/me` returns it.

| | `admin` | `cash` | Opens |
|---|---|---|---|
| Kiosk | no | no | clocking in and out, the staff schedule, reference data |
| Kiosk + Cash | no | yes | that, and `/api/v1/cash/*`; signing in counts there only |
| Full | yes | no | everything but cash, once someone signs in |
| Full + Cash | yes | yes | everything |

Anything else is 403 `device_not_allowed`, with `details.permission` naming
what's missing (`"admin"` or `"cash"`). There's no API for approving, removing
or changing devices.

## Signing in

`POST /api/v1/auth/login` with `{"role": "admin" | "manager", "password"}`
sets the `session` cookie. `GET /api/v1/auth/session` says who is signed in
(`role: null` for nobody) and for how much longer, without extending it.
`POST /api/v1/auth/logout` answers 204.

- A sign-in belongs to the device it was made on.
- It ends after 30 minutes without the signed-in person doing something, and
  when that password is changed.
- **Only endpoints that need the sign-in keep it alive.** Clocking in and
  out, cash counts and everything else open without one don't.
- **Send `X-Background: 1` on every GET the person didn't directly cause:** a
  refresh after a change-feed event, a timer, prefetching. Those don't keep
  the sign-in alive. Forgetting it leaves people signed in forever.
- When the user signs out, cancel the requests still running, and send
  `changes` from a `URLSession` with no cookie storage, so a late answer can't
  bring the sign-in back.
- 401 `signed_out`: ask for the password. 403 `admin_only`: a manager is
  signed in, and that's for the admin.

```sh
curl --cacert ca.pem -H "$K" -c jar -H "Content-Type: application/json" \
     -d '{"role": "manager", "password": "..."}' https://main-pc.local:8765/api/v1/auth/login
curl --cacert ca.pem -H "$K" -b jar https://main-pc.local:8765/api/v1/auth/session
```

## Requests and answers

- Bodies are JSON with `Content-Type: application/json`. An empty body needs
  no type.
- Most a body may be: 4 KB for `device/requests` and `auth/login`, 5 MB for the
  file of a [CSV import](#importing-a-csv) (the one that's multipart, not JSON),
  256 KB elsewhere. A body must arrive within 10 seconds.
- Every answer has `Cache-Control: no-store`.
- No address ends in a slash, and nothing under `/api/` ever redirects.

### Times

- A date-time is ISO-8601 in whole seconds, **always with an offset**:
  `2026-12-25T15:00:00-05:00`. Send any offset, `Z` included; the server
  converts it. Without one: 422 `offset_required`. Fractions of a second are
  dropped, and never sent.
- Answers use the main PC's local time with its offset at that instant, which
  tells the two 1:30s apart on the night the clocks go back.
- Dates are `YYYY-MM-DD`, times of day `HH:MM`, weekdays 0 (Monday) to 6.
- `GET /api/v1/time` is the main PC's clock: correct the device's by it.
  `today` is the calendar date; `cash_business_date` is still yesterday before
  the Cash day's cutoff. `time_zone` can be null; use the offsets.

## Errors

Every refusal is `{"error": {"code", "message"}}`, plus `field`, `fields`
(`{"name": "message"}`) and `details` when they say something. `message` is
plain English to show as it is. Act on `code`, never on `message`. The codes
for clocking in and out are under
[The kiosk](#what-the-app-does-with-each-code).

| Status | Code | When | Try again? |
|---|---|---|---|
| 400 | `bad_host` | The address used isn't the PC's name or a number address | No |
| 400 | `bad_path` | A backslash in the address | No |
| 400 | `https_required` | Asked over plain http | No |
| 400 | `bad_device_key` | The `Authorization` header isn't `Device` and a 43-character key, or it's missing from `device/requests` | No |
| 400 | `validation_failed` | A value was read but isn't allowed: see `fields` | Once changed |
| 400 | `unknown_field` | An update names a field that doesn't exist: see `fields` | No |
| 400 | `invalid_request` | [Cash](#cash): a date that isn't one (`field` names it), or something the sheet's rules don't allow: show `message` | No |
| 401 | `wrong_password` | | Once retyped |
| 401 | `signed_out` | Nobody is signed in on this device, or it timed out | After signing in |
| 403 | `cross_site` | Sent by another website | No |
| 403 | `network_off` | Other PCs is turned off at the main PC | Later |
| 403 | `device_not_approved` | No key, an unknown one, or a removed device. `details.pending` is `{code, expires_at}` or null | After approval |
| 403 | `main_pc_only` | Only the main PC does that | No |
| 403 | `device_not_allowed` | `details.permission` is `"admin"` or `"cash"` | After the admin changes it |
| 403 | `admin_only` | A manager is signed in | No |
| 404 | `not_found` | | No |
| 404 | `import_expired` | [CSV import](#importing-a-csv): the token was used, is over an hour old, or the main PC's program restarted | After uploading the file again |
| 405 | `method_not_allowed` | | No |
| 408 | `request_timeout` | The body didn't arrive within 10 seconds | Yes |
| 409 | `already_approved` | Asking for approval with an approved key: a success | No |
| 409 | `admin_not_set_up` | The first admin password hasn't been set at the main PC | Later |
| 409 | `manager_disabled` | Manager sign-in is turned off | Later |
| 409 | `version_conflict` | Someone changed it first. `details.current` is the record now (not for a cash sheet: read it again) | From the new version |
| 409 | `undo_unavailable` | [Undo and Redo](#undo-and-redo): something changed since. Undoing a punch uses it too: see [the kiosk](#undoing-a-tap) | After reading the screen again |
| 409 | `confirm_required` | [Settings](#settings-and-passwords): show `message`, and send it again with `confirm: true` if they want to go ahead | With `confirm` |
| 409 | `records_off` | Cash: nothing is saved while the Cash tab is only a calculator | After the admin turns on Keep records |
| 409 | `sheet_final` | Cash: the sheet is final, or the shift change is signed off | Once it's reopened |
| 413 | `body_too_large` | `details.limit_bytes` | Smaller |
| 415 | `unsupported_media_type` | | No |
| 422 | `invalid_request` | Something couldn't be read: see `fields` | No |
| 422 | `offset_required` | A date-time without its UTC offset | No |
| 422 | `idempotency_key_reused` | That key was sent with a different body | With a new key |
| 428 | `version_required` | An update or delete without the record's version. `details.weeks`: the schedule weeks whose versions are missing | With it |
| 429 | `too_many_attempts` | Wrong passwords. `details.retry_after_seconds` | After that |
| 429 | `too_many_requests` | Asking for approval | After `retry_after_seconds`, or later |
| 500 | `server_error` | Something broke on the main PC | Yes, a little later |

## Changing records

- Every editable record has an opaque `version`. An update is a `PATCH` with
  `version` in the body; a delete sends it in `If-Match`, with or without
  double quotes.
- **Send only the fields that change.** Objects merge key by key, all the way
  down: `{"overtime": {"enabled": true}}` changes one setting. Lists and maps
  are replaced whole. `null` empties a field that can be empty; it never
  removes one.
- On `version_conflict`, show the person `details.current` and let them make
  the change again on it.

### Requests that aren't safe to repeat

Creates and some actions take an `Idempotency-Key` header, a new UUID for each
thing the person does. If the answer is lost, send the same request with the
same key: you get the first answer back, with `Idempotent-Replayed: true`, and
it isn't done twice. Keys last 24 hours and belong to the device and the role
signed in. Successes and the action's own 400, 404 and 409 are kept, so after
a `version_conflict` use a new key.

## Pay

Only a signed-in admin gets pay: rates, wages, vacation pay and percent,
labour costs, budgets, minimum-wage rates, and any warning that quotes a
dollar amount or a rate. For everyone else those keys are **missing**, not
null or 0, so make them optional (they're marked `x-pay` in the schema). Such
a warning is left out of its list, and any other text with a dollar amount in
it comes as `""`. Cash amounts aren't pay and are never hidden.

## Reference data

`GET /api/v1/reference` has what screens are built from: the business name,
the week and pay week, the break rule, every department and role, each
department's colour index, and whether manager sign-in is on.
`cash_day_cutoff` is there only for a device with `cash`.

## Staying up to date

`GET /api/v1/changes` says which areas of the data changed, so the app reloads
only the screens that show them. Any approved device may call it, and it never
keeps anyone signed in.

```sh
curl --cacert ca.pem -H "$K" https://main-pc.local:8765/api/v1/changes
# {"epoch": "5f0c...", "seq": 41, "areas": []}
curl --cacert ca.pem -H "$K" \
     "https://main-pc.local:8765/api/v1/changes?epoch=5f0c...&since=41&wait=25"
# {"epoch": "5f0c...", "seq": 43, "areas": ["board", "shifts:2026-12-20"]}
```

1. **Call it with neither `epoch` nor `since` before loading anything else.**
   Keep the `epoch` and `seq` it gives. Called after loading, it can miss a
   change made in between.
2. Then keep calling it with the last `epoch` and `seq` (as `since`), and
   `wait=25`. It answers at once if something changed, and otherwise when
   something does, or after `wait` seconds with no areas. Give the request a
   timeout longer than that, like 40 seconds.
3. Reload what the areas name, with `X-Background: 1` on requests that need the
   sign-in, and call again with the new `seq`.
4. **`reset: true`** comes instead of `areas` when the server can't say what
   changed: it restarted, a cash backup was restored, or the app was away for
   more than 1000 saves. Reload everything, and carry on from the new `epoch`
   and `seq`.

- **Answered early with no areas? Wait 2 seconds before calling again.** A
  device can have 2 requests held at a time; more are answered at once, and so
  are held ones when the main PC's program is closing.
- After an error or no answer, wait a little longer each time, and call with the
  same `epoch` and `seq`.
- One thing a person does can come as two answers, a moment apart.
- An area only says that something in it may have changed. Reloading is always
  safe.

| Area | What was saved | Reload |
|---|---|---|
| `board` | Employees, settings, a shift, a schedule, or special hours | `/kiosk/board` |
| `reference` | Employees or settings | `/reference` |
| `employees` | An employee | `/admin/employees`, `/admin/home`; any other screen with their names or roles: the staff schedule, `/admin/shifts`, `/admin/schedule/...`, `/admin/payroll/...`, `/admin/holiday/{date}` |
| `settings` | Settings or a password | `/admin/settings`, `/admin/home`, `/admin/employees` (pay weeks and minimum wages), `/admin/shifts`; the staff schedule, `/admin/schedule/...` (the regular week and the attendance minutes are settings too); `/auth/session` while someone is signed in (a changed password signs people out); `/admin/payroll/...`, `/admin/holiday/{date}` |
| `shifts:<week_start>` | A recorded shift, or its break | `/admin/shifts` for that week, `/admin/home`; `/admin/schedule/attendance` for that week and the one after; `/admin/payroll`, its `summary` or `/admin/holiday/{date}` if it's open, whatever its dates: the weeks around count too |
| `schedule:<week_start>` | A planned shift, publishing, an absence, or what Undo offers on that week | `/admin/schedule/overview`, and `week`, `day` or `month` showing that week or one of the two on each side (rest and pay weeks run across); its `history` and `print`; `/admin/home`, `/admin/employees` (`schedule_problems`); the staff schedule and `/admin/schedule/attendance` for it; `/admin/payroll` or `/admin/holiday/{date}` if it's open |
| `schedule_setup` | Special hours, staffing needs, availability, or time off | `/admin/home`; the staff schedule; `/admin/schedule/...`, with `needs`, `hours`, `availability` and `time-off` |
| `templates` | Schedule templates | `/admin/schedule/templates` |
| `holidays` | Who gets holiday pay | `/admin/holiday/{date}`; `/admin/payroll` and its `summary` |
| `cash:<date>` | A cash sheet of that business date | `/cash/days/{date}`, the open sheets of that day, its `/summary`, and `/cash/history` |
| `cash_settings` | Cash settings, or a new name for the suggestions | `/cash/settings`; `/reference` and `/time` (the cutoff); `/cash/days/{date}`; `names` on an open sheet |
| `review` | The review list | `/admin/home` |

`<week_start>` is the week whose file holds it: a shift's `week_key`.

Not in the feed:

- **The clock.** Nothing is saved at midnight, or when a new pay week or cash
  day starts. Reload the board every minute and at those times yourself.
- **The device's own permissions, name, or removal.** Read `/device/me` when
  the app opens, and after a `device_not_allowed`.
- **Passes**, which the app doesn't have.

## The kiosk

Every approved device may use these, and none needs a sign-in or keeps one
alive.

### The board

`GET /api/v1/kiosk/board` has a card for each employee in each of their roles,
by department.

- On the card they're clocked in on, `clocked_in` is true and `since` and
  `open_shift` are set. Their other cards are `blocked`: to change roles they
  clock out, then in on the other card.
- `open_shift.scheduled_close` is when the shift will be closed automatically,
  or null. An hours limit can close it too; that time isn't sent.
- `week_shifts` is the pay week so far, in any role. **Show no total:** the web
  kiosk leaves it out on purpose. `started_earlier` marks an open shift from
  before this pay week.
- `pay_week_start` is the date the current pay week began, by the day and time
  the admin set: what `week_shifts` goes back to. Show it as "since ...". It
  isn't in the change feed (nothing is saved when a week starts).
- `scheduled_today` is for that card's role; `upcoming_shifts` is the next 7
  days in any role. Both are from the published schedule.
- Reload it when [the change feed](#staying-up-to-date) says `board`, and every
  minute. `version` changes whenever anything else in the answer does, so
  there's nothing to redraw while it's the same.

`GET /api/v1/kiosk/schedule?week=2026-12-27` is the published staff schedule
for the week holding that date, or this week without it. A week that isn't
published has `published: false` and no shifts. Department colours come from
`/reference`.

### Clocking in and out

`POST /api/v1/kiosk/punches`:

```sh
curl --cacert ca.pem -H "$K" -H "Content-Type: application/json" \
     -d '{"punch_id": "4b0c1f0e-6a55-4f0e-9d0e-2f1c8a7d3b11", "employee_id": "a1b2c3d4e5f6",
          "action": "in", "role_id": "0f1e2d3c4b5a", "time": "2026-12-25T15:02:00-05:00",
          "recorded_offline": false}' \
     https://main-pc.local:8765/api/v1/kiosk/punches
```

```json
{"result": "clocked_in", "duplicate": false, "shift": {"id": "...", "clock_out": null},
 "message": "Sam P. clocked in at 3:02 pm"}
```

- **Say `in` or `out`; it's never a toggle.** `role_id` is needed for `in` and
  ignored for `out`.
- **Make a new `punch_id` (a UUID) for each tap, and save the punch on the
  device before sending it.** If the answer is lost, send exactly the same
  thing again: it's done once, and answers the same with `duplicate: true` and
  the shift as it is now. Punches don't take an `Idempotency-Key`.
- `time` is when the person tapped, or the time they picked, corrected by
  `GET /time`. `recorded_offline` is true when the punch waited on the device
  because the main PC couldn't be reached.
- A clock-in answers 201 and every other success 200. Results:

| `result` | What happened |
|---|---|
| `clocked_in`, `clocked_out` | Done, at `shift.clock_in` or `shift.clock_out` |
| `closed_at_closing_time` | The shift ends at closing time. For a clock-out, it had been closed automatically by then: a success. For a late clock-in, closing time has passed since, so the shift is already closed |
| `undone` | A punch sent again after it was undone. Nothing was done |

`message` is ready to show. A refusal has the usual envelope, with the shift
that's in the way in `details.shift` when there is one, and
`details.duplicate: true` when it's an answer given before.

### What to check before sending

The dialog asks these, measured by the main PC's clock. The numbers are in the
board's `dialog_rules`. An error can't be sent; a warning can, once the person
confirms it.

| | When | Words |
|---|---|---|
| Error | A clock-out before `since` | Clock-out time cannot be before the clock-in time. |
| Error | More than `max_future_seconds` (2 minutes) ahead | That time is more than 2 minutes from now. Check the date and AM/PM. |
| Error | More than `max_past_days` (7) ago | That time is more than 7 days ago. Check the date, or ask a manager to add the shift. |
| Warning | A clock-out more than `long_shift_hours` (24) after `since` | This shift would be 25.5 hours long — more than 24 hours. |
| Warning | A clock-out less than `short_shift_hours` (3) after `since` | This shift would be only 2.5 hour(s) long. |
| Warning | More than `past_warning_hours` (24) ago | This time is more than 24 hours in the past — double check the date. |

- The server refuses the three errors too, and never sees the warnings.
- The web allows a time up to 24 hours ahead, with a warning from 5 minutes.
  Here the 2-minute error replaces both. Up to 2 minutes ahead is recorded as
  the main PC's now.
- The web board highlights a shift running for more than `long_running_hours`
  (12), as one someone may have forgotten.

### After being offline

Send saved punches **only** through `POST /api/v1/kiosk/punches/batch`,
`{"punches": [...]}`: oldest first, at most 50 at a time (the server takes
100), never splitting an employee's `in` from the `out` after it.

- The answer is 200 with `results` in the order sent: `punch_id`, `status` (what
  `/kiosk/punches` would have answered), `duplicate`, and either `result`,
  `shift` and `message`, or `error` with the inside of the error envelope. Read
  each one: a 200 doesn't mean they were all recorded.
- An `in` followed by that employee's `out` is recorded as one closed shift with
  its real times, however long ago (up to 7 days), even if they're clocked in
  now.
- **One employee's failure doesn't hold up another's.** An item with status 500
  wasn't done, and neither were that employee's later ones. Keep those and send
  them again; drop the rest.
- Send the queue before a new tap by the same person, so an `out` never
  arrives before its `in`.

### Automatic clock-outs

The main PC checks every minute, and closes a shift at closing time or after
too many hours, if those settings are on. So a late punch can find its shift
already closed:

- **An `out` from before the automatic one** replaces it with the real time, if
  the shift hasn't been edited since: `clocked_out`.
- **An `out` up to 6 hours after a shift was closed at closing time** changes
  nothing: `closed_at_closing_time`.
- **An `out` whose shift was edited since, or that's past the hours limit,**
  isn't recorded: `needs_review`.
- **A lone `in` from before a closing time that has passed** makes a shift that's
  already closed at that time.
- **The hours limit can't be replayed.** A lone late `in` that's already past it
  is closed by the next check, at that moment, and flagged like any other
  automatic clock-out. Someone has to correct when it ended.

### What the app does with each code

**Final** answers are kept, so sending the punch again gets the same one. Drop
it from the queue and show `message`. A **final** refusal of a punch with
`recorded_offline: true` is also put on the review list.

| Status | Code | When | What the app does |
|---|---|---|---|
| 400 | `role_required` | An `in` without `role_id` | Final |
| 400 | `time_in_future` | More than 2 minutes ahead | Final |
| 400 | `too_old` | More than 7 days ago, when it arrived | Final |
| 400 | `out_before_in` | They clocked in after that | Final |
| 404 | `employee_not_found` | | Final. Read the board again |
| 409 | `employee_inactive` | An `in` for someone who isn't active; their `out` still works | Final. Read the board again |
| 409 | `role_not_held` | They don't have that role any more | Final. Read the board again |
| 409 | `already_clocked_in` | `details.shift` is the open one | Final. Read the board again |
| 409 | `already_clocked_out` | Usually the same person on two devices | Final. Read the board again |
| 409 | `not_clocked_in` | No shift for this `out` | Final. Read the board again |
| 409 | `overlaps_shift` | It would run into another shift, in `details.shift` | Final |
| 409 | `needs_review` | See above. Always goes on the review list | Final. Say that a manager will check it |
| 409 | `punch_id_reused` | That id was sent with another employee, action or time | Not kept. Move it to a "not sent" list the device shows; never send it again |
| 400 | `too_many_punches` | More than 100 in a batch | Split the batch |

From the table under [Errors](#errors):

- `invalid_request` and `offset_required`: as `punch_id_reused`.
- 401, 403, 429, 5xx and no answer at all: keep the punch, and send it again
  later.
- 408 and 413 for a batch: split it.

### Breaks

Someone clocked in can take a break of a set length instead of clocking out and in
again. Nobody taps to come back: it's over when its time is up.

- **Offer it on the card they're clocked in on**, with the lengths in the board's
  `break_choices.minutes`, `default_minutes` picked, and the time now as the start.
  A forgotten break can be added with an earlier start.
- `breaks` on a shift has the ones taken, each with its `id`, `start`, `end` and
  `minutes`. Someone is on a break while the time is between the two. They're unpaid,
  so a closed shift's `hours` is without them.
- They can be changed or removed until the clock-out. After that, a manager fixes the
  shift on the [Shifts screen](#recorded-shifts).

```sh
curl --cacert ca.pem -H "$K" -H "Content-Type: application/json" \
     -d '{"break_id": "0d6f6c1e-52a4-4b0e-8f0b-6a1a2f9b7c33", "employee_id": "a1b2c3d4e5f6",
          "start": "2026-12-25T18:30:00-05:00", "minutes": 30}' \
     https://main-pc.local:8765/api/v1/kiosk/breaks
# {"result": "break_added", "duplicate": false, "break": {...}, "shift": {...},
#  "message": "Sam P. on break until 7:00 PM"}
```

- **Add**: `POST /kiosk/breaks`, 201. Make a new `break_id` (a UUID) for each, and send
  the same one again if the answer is lost: it's added once, and answers 200 with
  `duplicate: true`. It takes no `Idempotency-Key`.
- **Change**: `PATCH /kiosk/breaks/{id}` with `employee_id` and a new `start`, `minutes` or
  both. It takes no `version`.
- **Remove**: `DELETE /kiosk/breaks/{id}?employee_id=`, 200.
- **They need the main PC.** There's no batch for breaks, so don't offer them while the
  device is offline, or while the person's clock-in is still waiting to be sent.

| Status | Code | When | What the app does |
|---|---|---|---|
| 400 | `validation_failed` | `fields` has `minutes` (not one of the lengths) or `start` (before the clock-in, more than `max_future_seconds` ahead, or overlapping another break) | Show `message` |
| 404 | `employee_not_found` | | Read the board again |
| 404 | `not_found` | That break was removed since, or its shift ended and another began | Read the board again |
| 409 | `not_clocked_in` | They've clocked out, perhaps automatically | Read the board again |

### Undoing a tap

`POST /api/v1/kiosk/punches/{punch_id}/undo`, with no body, takes a punch back:
an `in` removes its shift (`shift: null`), an `out` opens it again. Offer it only
while `clock_safety.enabled` is true, for `buffer_minutes` after the punch's
`time`, on the device that sent it. Asking twice is safe.

```sh
curl --cacert ca.pem -H "$K" -X POST \
     https://main-pc.local:8765/api/v1/kiosk/punches/4b0c1f0e-6a55-4f0e-9d0e-2f1c8a7d3b11/undo
```

An undone punch stays undone: sent again, it answers `undone`. To clock in after
all, make a new punch.

| Status | Code | When | What the app does |
|---|---|---|---|
| 409 | `undo_off` | Clock safety is turned off | Stop offering it |
| 409 | `undo_unavailable` | `details.reason`: `too_late`, `shift_changed`, `other_shift` (they've clocked in again since) or `late_correction` (it replaced an automatic clock-out) | Show `message` |
| 404 | `punch_not_found` | No such punch, one from over 30 days ago, or one that never arrived | If it's still in the queue, delete it there |
| 403 | `not_your_punch` | Another device sent it | Show `message` |

### The review list

What a manager should look at: every `needs_review`, every offline punch that
was refused, and every offline pair longer than the automatic clock-out limit
(recorded, with its times). It's on the web admin home, and in
`GET /api/v1/admin/home` as `review`, for a signed-in manager or admin. Each item
has the employee's `name`, a ready sentence in `text`, and the `shift_id` and
`week_key` if there's a shift.

`POST /api/v1/admin/review/{id}/dismiss` takes one off and answers with the new
list in `view`. It changes no shift; those are fixed on the
[Shifts screen](#recorded-shifts). Items drop off by themselves after 60 days.

## The admin screens

These need a device with `admin` and someone signed in. Each method and path,
who may use it and what it needs, is in [ENDPOINTS.md](ENDPOINTS.md). Home,
employees, recorded shifts, the CSV import, settings, the schedule with its
templates and set-up screens, attendance, payroll and holiday pay: all of them are
built.

```sh
curl --cacert ca.pem -H "$K" -b jar https://main-pc.local:8765/api/v1/admin/employees
# {"employees": [{"id": "3f2a...", "version": "9c41...", "name": "Ana Ruiz", ...}], ...}
curl --cacert ca.pem -H "$K" -b jar -X PATCH -H 'Content-Type: application/json' \
     -d '{"version": "9c41...", "phone": "555-0100"}' \
     https://main-pc.local:8765/api/v1/admin/employees/3f2a...
# {"result": {...}, "message": "Employee updated", "view": {...}, "weeks": []}
```

- An action answers `{result, message, view}`: counts, the sentence to show, and
  the screen's data as it is now. Use `view` instead of asking again.
- `weeks` lists the schedule weeks an action changed, with their new versions.

### Home

`GET /admin/home` is the web's home page. Everything in `coming` ("Coming up")
is a ready sentence. `below_min_wage`, `no_rate` and `min_wage` are
[pay](#pay). Asking also closes forgotten shifts, as opening the web page does.

### Employees

- The list has everyone, inactive included. `display_name` adds the role when
  two people have the same name.
- **Roles are replaced whole.** Send every role they keep with its `id`, and a
  new one without. A role sent without `hourly_rate` keeps the rate it has; a new
  one gets 0 until the admin sets it.
- **As a manager, leave pay out**: `hourly_rate`, `vacation_pay_percent` and
  `student`. Sending one, even unchanged or null, is 403 `admin_only` with
  `field`. (Managers can read `student`.)
- `hire_date`, `end_date` and `birth_date` are `YYYY-MM-DD`, or null for none. A
  year before 1900 or after 2199 is refused as a typo.
- Giving a role another title or department takes their future draft shifts
  along: `moved_to_renamed_role` says how many.
- `schedule_problems` are the future draft shifts that no longer work for them,
  and why. `release-shifts` makes those open. `set-active` can do it in one go:
  `{"active": false, "release_shifts": true}`.
- **Salaried employees** have `fixed_hours`: hours paid every pay week without
  clocking in, in one of their roles, from a pay week until the next entry. `start`
  can be any date in the pay week; `pay_weeks.choices` has the ones on offer.
  *Stop* ends them from a pay week on. *Remove* takes an entry back as if it was
  never made, which changes the payroll of the weeks it covered: ask first.

### Recorded shifts

- `GET /admin/shifts?week=` has a week's shifts and each person's totals. Voided
  shifts are in the list but not in the totals.
- **Send `week_key` back with every change.** With another week it's 404
  `not_found`. A shift stays in its week even if its times are moved out of it.
  Payroll still counts it by its clock-in.
- `open` and not `working` is likely a forgotten clock-out. `working` means on
  shift right now: open for less than 12 hours.
- `break_minutes` is the unpaid break payroll takes off. `breaks` are the ones
  taken at the kiosk. `break_override_minutes` is one set by hand: 0 is no break,
  null the automatic one.
- `clock_out: null` sets a shift back to still open.
- A time sent with no seconds that's the same to the minute keeps the seconds it
  was clocked with. Sending a form back unchanged isn't an edit.
- A clock-out at the kiosk changes the shift's version, so an edit made before it
  is a `version_conflict`.

### Importing a CSV

For the admin, from this app's own payroll CSV:

1. `POST /admin/shifts/import` with the file as the multipart field `file`. It
   saves nothing, and answers with a `token`, and every row with its `status`:
   `new` will be added, `duplicate` is there already, `conflict` overlaps another
   row, `skipped` has no clock-out, `error` couldn't be used (`reason` says why).
2. If there are `missing_employees` or `missing_roles`, offer to add them:
   `add-missing`, with the names as corrected. Its `view` is a new preview with a
   **new token**.
3. `confirm` with the last token.

Check the file's size in the app first: over 5 MB it's 413 `body_too_large`, but the
main PC hangs up while it's still being sent, so that can look like a lost
connection.

A token works once, for an hour. The main PC keeps the last 5 in memory, so
restarting its program loses them: `import_expired` means upload the file again.

### Settings and passwords

- `PATCH /admin/settings` with only what changes, as for
  [any record](#changing-records). `role_catalog`, `min_wage.rates` and
  `auto_clockout.schedule` (7 times, Monday first, `""` for none) are replaced
  whole.
- A value outside its limits is refused. (The web page brings some into range.)
- **When weeks start** (`overtime.week_start_weekday`): changing it hides every
  week saved so far until the files are moved at the main PC. So it's 409
  `confirm_required` first. Show `message`, and send the same again with
  `confirm: true` only if they agree.
- Attendance thresholds and open hours aren't here. They're with
  [attendance](#attendance) and [open hours](#open-hours).
- **Passwords**: ask for a new one twice and compare them in the app; only one is
  sent. A new admin password signs the admin out on every other device, and any
  change to the manager password signs every manager out. These take no
  `Idempotency-Key`.

### The schedule

A week has a **draft**, which these endpoints change, and a **published** copy,
which the kiosk shows. Nothing reaches the kiosk until someone publishes.

```sh
curl --cacert ca.pem -H "$K" -b jar \
     "https://main-pc.local:8765/api/v1/admin/schedule/week?week=2026-11-10"
# {"week_start": "2026-11-08", "version": "5d0e...", "status": "draft", "shifts": [...], ...}
curl --cacert ca.pem -H "$K" -b jar -X PATCH -H 'Content-Type: application/json' \
     -d '{"week_key": "2026-11-08", "version": "a41c...", "note": "League night"}' \
     https://main-pc.local:8765/api/v1/admin/schedule/shifts/77b0...
# {"result": {"shift_ids": ["77b0..."], "week_key": "2026-11-08", "shift": {...}},
#  "message": "Shift updated", "view": {...}, "weeks": [{"week_start": "2026-11-08", "version": "e6f2..."}]}
```

**Reading**

- `overview`, `week`, `day` and `month` are the web's four screens. A month is
  every week with a day in it; its `month_hours`, `month_open` and `month_cost`
  count the month's own days only.
- Every shift is in `shifts`, once. `rows` (the people) and `open_shift_ids` name
  them by `id`.
- `blocking` on a shift stops the week being published. `warnings` are worth a
  look, and `notes` only inform. `issues` has the week's, in one list.
- `coverage` and `needed` have a number for each hour from `window_start` to
  `window_end`. A day's own screen has an hour more on each side than the same
  day in the week.
- `candidates` says who can work a shift, best first. Anyone with `blockers` can
  still be given it, but the week can't be published like that.
- `quick-shifts` is what fills in a new shift in one tap: the standard shifts
  still missing that day, and the person's recent ones.

**Versions**

- **Changing a shift** (`PATCH`) takes the shift's own `version`, so two people can
  edit different shifts of a week.
- **Everything else** takes the week's `version`: in the body, and for a delete in
  `If-Match`. On a `version_conflict`, `details.current` is the week now.
- **`move-to` and `swap`** take `versions`, `{"<week_start>": "<version>"}`: the
  week the shift is in, and for `move-to` also the one it goes to. One that's
  missing is 428 with `details.weeks`. Load that week first.
- **Adding, pasting, and applying a template** take none. What's there already
  stays, unless `mode` says to replace it. A paste takes the shifts as they are
  now, and with `"mode": "cut"` takes the originals out.

**Answers**

- Every change answers `{result, message, view, weeks}`. `view` is the week it was
  done on, just as `GET week` gives it. `weeks` are all the weeks it changed, with
  their new versions.
- For one shift, `result` has `shift_ids` (every shift added, changed or deleted),
  the `shift` as it is now, and its `week_key`, which changes when it moves to
  another week.
- Bulk actions, auto-fill, copying and pasting do what they can, and count the
  rest in `result`. `message` says it in words. Nothing to do is a 200 too, with
  an empty `weeks`; but a copy into chosen weeks or days, or a paste, that adds
  nothing is 400.

**Shifts**

- **Add** takes `dates`, up to 7, with `start_time` and `end_time` as `HH:MM`. An end
  at or before the start is the next morning. `repeat_until` repeats each of them
  every week up to that day, for up to 53 weeks. Leave out `break_minutes` for the
  usual break, and `employee_id` for an open shift.
- **Change** takes date-times, and only the fields sent. `"scope": "following"`
  changes the later ones of a weekly repeat too: new times move them all by as
  much. What isn't sent stays as it is on each, so send only what was changed, or
  the others get this one's person and note as well. If one of them can't be
  changed, none are, and the message names its date.
- New times without `break_start` move the break along. If it no longer fits, its
  time is cleared.
- `move` is for dragging on the timeline, and `move-to` for dragging to another day
  or person. Overlaps are allowed in a draft: they come back as `blocking`.
- Times are kept as they're sent. Round to 15 minutes in the app.

**The week**

- **Publish** is refused (400) while `blocking_count` isn't 0. **Unpublish** hides the
  week from the kiosk and keeps the draft.
- **Auto-fill** gives the open shifts to people who can work them, and says why for
  each one it left. `autofill_left` is how many shifts its own undo would open
  again.
- `mode` for a week that already has shifts: `skip` leaves it alone, `add` adds to
  it, and `replace` takes its draft shifts out first. Copying a day has the same,
  but adds unless told otherwise.

### Undo and Redo

Every change to a draft can be undone, for the last 30 on a week, whoever made it
and on whichever device. Publishing can't be; unpublish instead.

- `week`, `day`, `month` and every answer have `undo` and `redo`: null, or what the
  button would do now. Show `label`, with `whose` after it. When `ok` is false,
  turn the button off and show `why`.
- `POST /admin/schedule/undo` with `{"weeks": [...], "entry_id": "..."}`: the weeks on
  the screen, and the `id` it came with. If that isn't the newest change any more,
  it's 409 `undo_unavailable`, and nothing is undone. Load the screen again.
- One Undo takes back the whole action, in every week it changed.

### Week templates

- A template is a week without dates. `day` is 0 to 6 from the week's first day, and
  `break_after_minutes` is how long after the start the break begins.
- `POST /admin/schedule/templates` saves a week as one. `PATCH` changes its `name`, its
  `shifts` (replaced whole), or both. Someone who has left can stay on the shifts
  they're on already.
- `apply` lays it onto `count` weeks from `week_start`, or every second, third or
  fourth week with `every`. `apply-rotation` takes turns: A, B, A, B.
- With `keep_employees` false, every shift is made open. Otherwise, people who can't
  work one leave it open, and `opened` counts those.

### Staffing needs

What the schedule is checked against. Changing one shows on the schedule's screens
at once, and never changes a shift.

```sh
curl --cacert ca.pem -H "$K" -b jar -X POST -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: 4f1c...' \
     -d '{"department": "Restaurant", "role_title": "Cook", "counts": [1, 1, 1, 1, 2, 2, 1],
          "start": {"kind": "time", "time": "16:00"},
          "end": {"kind": "close", "offset_minutes": 30}}' \
     https://main-pc.local:8765/api/v1/admin/schedule/needs/slots
# {"id": "c07e...", "version": "18b2...", "time_label": "4p – Closing + 30m", "counts": [1, 1, ...], ...}
```

- **Standard shifts** (`slots`) are the shifts usually run. `fill-needs` and auto-fill
  make open shifts from the missing ones. **Hourly minimums** (`minimums`) only warn.
- `start` and `end` are a set `time`, or `offset_minutes` from the day's opening or
  closing: -720 to 720. What `kind` doesn't use is ignored when it's sent, and null
  when it's read.
- `counts` is people on each weekday, **Monday first** whatever day weeks start on,
  and so are all the lists of 7 below. `preview` starts on the week's first day
  instead: go by its `weekday`.
- A role nobody has any more can stay on a need. A new one has to be in `roles`.
- **`labour_budgets`** is there for the admin only. `budgets` is replaced whole: a
  department left out has no budget.

### Open hours

They lay out the schedule and its needs. Clocking in and pay don't use them.

- What a date's hours are: its own if it has any, or else the season it's in, or else
  the regular week. `hours_source` names the one that counts.
- In a day, both times null is closed, and a close at or before the open is the next
  morning.
- `days` is the calendar for `month`, in whole weeks. `dates` is the year's public
  holidays and special dates. Both have the date's `setting`, which is what to edit.
- **A date has a `version` with nothing set yet**, too. `PATCH` it to give it hours:
  `closed`, `custom` with both times, or `normal` with `staff_like` to staff it like
  another weekday. A holiday has its own name; any other date needs a `name`.
- A holiday put back to `normal` without `staff_like` has nothing saved any more
  (`saved: false`), as if it were deleted.
- The deletes take the `month` and `year` on the screen, so their `view` is that one.

### Availability and time off

- `availability` has everyone active with a role, whether anything is set or not.
  A day is `any`, `off`, or `between` two times.
- `target_hours` is what they'd like at least: `candidates` and auto-fill prefer
  people who are under it. Over `max_hours`, or `student_max_hours` for a student, the
  schedule warns.
- **Time off** covers whole days. `start_time` is when it starts on the first day, and
  `end_time` when they're back on the last.
- Approved time off blocks a shift, pending only warns, and denied does neither. What
  the app adds is approved unless it says otherwise.
- `GET time-off` leaves out what ended over 30 days ago. `?all=true` has it all. The
  delete and `set-status` take `all` too, for their `view`.

### Attendance

A week's planned shifts beside the ones worked. Staff never see it.

```sh
curl --cacert ca.pem -H "$K" -b jar \
     "https://main-pc.local:8765/api/v1/admin/schedule/attendance?week=2026-11-10"
# {"week_start": "2026-11-08", "summary": [...], "entries": [{"date": "2026-11-10",
#   "status": "no_show", "scheduled": {...}, "worked": null, "can_add_worked": true, ...}], ...}
```

- An entry has `scheduled`, `worked`, or both. It's compared with the published week,
  or with the draft if the week was never published.
- `status`: `on_time`, `late`, `unscheduled`, `no_show`, `sick` or `excused`; and for
  today and later `upcoming`, `due` (it has just started) and `not_in` (late, and not a
  no-show yet). `flags` has the rest in words.
- The four `can_` fields say which fixes to offer. Each answers with the week.
  - **`add-worked`** records a no-show at its planned times. It's refused once it
    isn't a no-show, so two people can't add it twice.
  - **`absence`** says why they weren't there, or clears it with `"reason": null`.
  - **`use-scheduled-end`** (at `/admin/shifts/{id}`) is for a shift that was closed
    automatically. Send `worked`'s `shift_id`, `week_key` and `version`, with
    `scheduled.end` as `end`, and the screen's week as `?week=`.
- Correct anything else with `PATCH /admin/shifts/{id}`, from `worked`.
- `thresholds` are the minutes for late, no-show and stayed late. Change them at
  `PATCH /admin/schedule/attendance/settings`; late has to be under no-show.
- **Statuses change with the clock**, and nothing is saved when they do. Reload the
  current week every few minutes.

### Payroll

Hours and pay for a period. Managers get the hours only.

```sh
curl --cacert ca.pem -H "$K" -b jar https://main-pc.local:8765/api/v1/admin/payroll/periods
# {"periods": [{"label": "This pay week", "start": "2026-12-27T06:00:00-05:00", "end": ...}, ...]}
curl --cacert ca.pem -H "$K" -b jar \
     "https://main-pc.local:8765/api/v1/admin/payroll?start=2026-12-20T06:00:00-05:00&end=2026-12-27T06:00:00-05:00"
# {"period_label": "Sun Dec 20, 2026 6:00 AM – ...", "employees": [...], "by_week": [...],
#  "by_role": [...], "totals": {...}, ...}
```

- **`start` and `end`** are date-times with their offset, and `end` is the first moment
  not included. Write a `+` in an address as `%2B`. An end at or before the start, or over
  10 years after it, is 400 `validation_failed`.
- A shift counts in the period it was clocked in to in. Overtime is worked out by pay
  week, so show `alignment_note` when it isn't null: the period splits one.
- Start with the second of `periods`, the last pay week, as the web does.
- The web's three tables are `employees`, `by_week` and `by_role`. For someone with
  several `positions` it shows a line for each under their own, as each can have its own
  rate.
- **Hours.** `total_hours` is regular, premium (worked on a public holiday) and overtime
  together. `fixed_hours` is the part of the regular hours that's a salaried employee's.
- **Pay**, for the admin. `holiday_total` is `premium_pay`, for hours worked on a public
  holiday, and `holiday_pay`, for the holiday itself. `total_pay` is all wages;
  `vacation_pay` comes on top.
- `rates` is empty when no rate was entered. Hours never depend on one.
- **Flags.** What needs a look is in the `_count` fields, `fixed_and_shifts`, and for the
  admin `student_over_hours_weeks` and `excess_hours_weeks`. `flagged_shifts` has the
  shifts behind them and why, each with its `week_key`, to open in
  [Recorded shifts](#recorded-shifts).
- Show `scheduled_hours` and `hours_variance` only if `has_schedule`.
- **`summary`** is what the web prints, for the app to lay out. A shift's `hours` are null
  while it's open. `salaried` and `stat_pay` are tables of their own, null when there's
  nothing in them, and `stat_pay` goes on a second page. For a manager it's called "Hours
  Summary".
- **`export.csv`** is the web's file, for the admin only, and its name is in
  `Content-Disposition`.

### Holiday pay

What everyone is owed for a public holiday, and who isn't eligible.

```sh
curl --cacert ca.pem -H "$K" -b jar https://main-pc.local:8765/api/v1/admin/holiday/2026-12-25
# {"holiday": "2026-12-25", "ineligible": [], "version": "48c5...", "holiday_name": "Christmas Day",
#  "window_label": "Nov 22, 2026 – Dec 19, 2026", "rows": [{"name": "Ana Ruiz", "eligible": true,
#  "regular_hours": 96.5, "holiday_hours": 4.83, "around": {...}, ...}], "totals": {...}, ...}
curl --cacert ca.pem -H "$K" -b jar -X POST -H 'Content-Type: application/json' \
     -d '{"holiday": "2026-12-25", "ineligible": ["3f2a..."], "version": "48c5..."}' \
     https://main-pc.local:8765/api/v1/admin/holiday/eligibility
```

- `GET /admin/holiday` has the holidays to pick from, last year's to next year's, in the
  order to show them. Any other date works too: then `holiday_name` is null.
- It's the regular hours, or wages with their vacation pay, of the four pay weeks before
  the one with the holiday, divided by 20. `totals` has only those who are eligible.
- **`around`** is for Ontario's "last and first" rule: whoever missed their last scheduled
  shift before the holiday, or the first after it, without a good reason isn't eligible.
  The app doesn't decide that; the person does.
- **Save everyone who isn't eligible**, in `ineligible`. Someone marked before who isn't in
  `rows` stays marked, whether they're sent or not.
- `in_salary` names the salaried, who aren't in `rows`: their fixed hours cover the
  holiday.
- With `policy_enabled` false, payroll doesn't add holiday pay. Hide the eligible boxes, as
  the web does.
- `worked_holidays` are other public holidays in those weeks. Those hours are left out
  already with the policy on. With it off they're counted, and have to be taken off by
  hand if they were paid at a premium.

## Cash

Every address here starts with `/api/v1/cash` and needs a device with `cash`.
A **sheet** is one drawer's count, float or shift change count for one
business date; `{date}` is `YYYY-MM-DD` and `{drawer}` a drawer's `id`.
**S** in the last column needs a manager or the admin signed in, **A** the
admin. The rest need no sign-in and don't keep one alive.

| | Address | Send | Answers | |
|---|---|---|---|---|
| `GET` | `/settings` | | The settings, with `version` | |
| `PATCH` | `/settings` | `version` and what changes | The settings | A |
| `GET` | `/days/{date}` | | The Cash home: a card for each drawer | |
| `GET` | `/days/{date}/drawers/{drawer}/count` | | The count sheet | |
| `POST` | `.../count/calculate` | `form` | A save's answer; nothing is saved | |
| `POST` | `.../count/save` | `rev`, `form` | A save's answer | |
| `POST` | `.../count/finalize` | `rev`, `form` | A save's answer | |
| `POST` | `.../count/reopen` | `reason` | `{"ok": true}` | S |
| `POST` | `.../count/move` | `new_date` | `date`, `drawer` | |
| `GET` | `/days/{date}/drawers/{drawer}/float` | | The float sheet | |
| `POST` | `.../float/save` | `rev`, `form` | `rev`, `errors`, `view`, `saved_at` | |
| `POST` | `.../float/move` | `new_date` | `date`, `drawer` | |
| `POST` | `/days/{date}/drawers/{drawer}/shifts` | Nothing | 201 and the shift change count | |
| `GET` | `.../shifts/{id}` | | The shift change count | |
| `POST` | `.../shifts/{id}/save` | `rev`, `form` | A save's answer | |
| `POST` | `.../shifts/{id}/finalize` | `rev`, `form` | A save's answer | |
| `POST` | `.../shifts/{id}/reopen` | `reason` | `{"ok": true}` | S |
| `DELETE` | `.../shifts/{id}` | | 204 | |
| `GET` | `/days/{date}/summary` | | Every drawer side by side | S |
| `GET` | `/history` | `start`, `end`, `drawer`, `kind` | The sheets in a range | S |
| `GET` | `/history.csv` | The same | The web's CSV file | S |

- The address says which sheet it is. A `date`, `drawer` or `id` in the body is
  ignored.
- The Cash backups have no endpoint: they're made, downloaded and restored at
  the main PC.
- 404 `not_found` is a drawer that isn't in the settings, or is inactive and has
  no such sheet that day, or a shift change count of another drawer or day.
  An inactive drawer's old sheets can still be opened and finished.
- `status_label` is ready to show: `Not counted`, `Draft`, `Reopened`, `Final`,
  or for a shift change count `Draft`, `Reopened`, `Signed off`.

### Money

**An amount is never a JSON number of dollars.** Which form a field takes:

| Where | Money | Counts of bills and coins |
|---|---|---|
| Every `form`: `float`, `pos_cash`, `pos_grand_total`, `more_pos`, a line item's or a tender item's `amount`, a tender's and a terminal's `pos`, `actual` and `tips` | Typed text in dollars: `"12.50"`, `""` for none | Text: `"7"`, `""` for none |
| `/settings`: `tolerance`, `mis_tender_threshold`, a drawer's `default_float`, a denomination's `value` | The same, but `"0.00"` for zero | `default_mix`: text |
| `float_text`, `limits.default_float` | Plain text: `"200.00"` | |
| `view`, `cards`, `mix_total`, history's results, the summary's `*_text`, `bank_deposit` and lists | Display text: `"$1,234.50"`, `"+$20.00"` | `mix`: text |
| `snapshot`; the summary's `cells` and `total` | **Whole cents:** `20000` | `default_mix`: numbers |
| `history.csv` | Plain dollars: `1234.50` | |

Don't work amounts out on the device. Send the form, and show the `view` that
comes back: that's the one place the rules are (what a payout does to the
expected cash, tips, deposits, a second cashier).

### Counting: saving as they type

```sh
curl --cacert ca.pem -H "$K" -H "Content-Type: application/json" \
     -d '{"rev": 1, "form": {"counts": {"b20": "7"}, "pos_cash": "850", "counted_by": "Jane D."}}' \
     https://main-pc.local:8765/api/v1/cash/days/2026-12-04/drawers/bar1/count/save
```

```json
{"rev": 2, "errors": {}, "view": {"summary": {"cash_variance": "-$910.00"}},
 "status": "draft", "saved_at": "10:42 PM", "float_text": "200.00"}
```

1. **`GET` the sheet.** One that was never saved comes blank, with `saved: false`
   and `rev: 0`. Reading it makes nothing.
2. **Send the whole `form` back every time**, as it came with what was typed put
   in. What's left out counts as empty. A new row's `id` is made on the device
   (letters, digits, `-` and `_`, up to 40), and has to stay the same.
3. **Send the last `rev` you were given**, and use the answer's for the next one.
   Send one save at a time: wait for the answer before the next.
4. **Show `errors`.** The answer is 200 even when a field couldn't be read. That
   field kept its last good value, and the rest was saved.

- The keys in `errors` name the field: `counts.b20`, `pos_cash`, `float`,
  `more_pos.0`, `cashier.c2.float`, `line.<id>.amount`, `tender.<id>.pos`,
  `tterm.<tender>.<terminal>.actual`, `titem.<tender>.<item>.amount`,
  `counted_by`. `_finalize` is about the whole sheet.
- A JSON number, `true` or `null` for an amount is never read: its error is
  `Send amounts as text, like 12.50`.
- **The float.** While nobody has typed over it, it follows the drawer's float
  sheet (or its default), and `float_text` in the answer is what to show. To
  type over it, send `"float_source": "entered"` with `float`; from then on
  `float_text` is missing. `"float_source": "auto"` goes back. When
  `view.float_locked` is true the float is on the day's first shift change count,
  and isn't typed on the closing count.
- `limits` is what the form can hold: cashiers, card terminals, and `max_pos`
  POS totals in the calculator.
- A tender item's `paid_by`: for `role: "used"` in the snapshot (deposits for
  today), empty when its cash is in and `"missing"` when it isn't; otherwise
  empty for cash, or the id of the card payment type it was paid with.

**When a save is refused:**

| Code | What the app does |
|---|---|
| `version_conflict` | Someone else saved it. Read the sheet again and show theirs, and let the person type theirs in again. Never send the old form with the new `rev` by itself |
| `sheet_final` | Read it again, and show it as final |
| `records_off` | Go back to the calculator |
| 404 `not_found` | Deleted or moved. Go back to the day |
| 422 `invalid_request` | A bug in the app: the form was in the wrong shape. Nothing was saved |

**If the answer was lost**, send the same request again. If the first one had got
through it's refused with `version_conflict` or `sheet_final`, never done twice:
read the sheet, and it's there. Cash requests take no `Idempotency-Key`.

After a save, the change feed names `cash:<date>` for your own device too. Read
the sheet again and compare `rev`: if it's the one you have, leave what's being
typed alone.

### Finalizing, reopening, moving

- **`finalize` saves the form and then makes the sheet final if it's complete.**
  Look at `status`: `"draft"` means it isn't, and `errors` says why. What was
  typed was saved all the same. A count needs `counted_by`, no unreadable field,
  and the day's shift change counts signed off.
- When it does become final, the main PC makes the Cash backup, as for the web.
- A final sheet can't be saved or moved. **`reopen`** needs a `reason`, and from
  then on every change is kept in the sheet's `log`.
- **`move`** is for a sheet counted under the wrong date. It's refused if that
  drawer has one there already, or for a count with shift change counts
  (`can_move` is false).

### Printing a count

The app lays it out itself, from the sheet's `GET`. The web prints:

- `drawer_name`, `status_label` and `finalized_at`;
- the cash by denomination: the counts in `form.counts` and each of `form.cashiers`, with
  the names and values in `snapshot.denominations`;
- the floats, totals, over/short and shift change counts, in `view`;
- the line items, which are `view.shift_items` and then `form.line_items`, with each
  category's name from `snapshot.categories`;
- each payment type's items or terminals, from `form.tenders` and `snapshot.tenders`;
- `log`, for who finalized and reopened it, and why.

### Shift change counts

- `POST .../shifts` starts the next one, timed now. **While one isn't signed off,
  that one comes back instead** (also with 201), so sending it twice is safe.
- `finalize` signs it off: it needs a time, and `counted_by` and `verified_by` to
  be two different people. They're signed off in order.
- `first` is the day's first, which has the float. The others start from what was
  counted at the one before, and never have `float_text`.
- `DELETE` is for one started by mistake. One that was ever signed off can't be
  deleted, not even after it's reopened: `can_delete` says so. It takes no
  `If-Match`. Sent again, it answers 404.
- A sheet's `steps` lists the drawer's counts of that day in order; `current` is
  the one shown, and `can_start` whether another may be started.

### Records off: the calculator

Until the admin turns on **Keep records** (`keep_records` in `/settings`), the
Cash tab only calculates, and nothing is kept:

- `GET .../count` is a blank calculator sheet from the current settings:
  `keep_records: false`, `steps: null`, no names, log or tab statuses. It never
  shows a saved sheet.
- `POST .../count/calculate` works it out. So do reading and changing the
  settings. **Everything else is 409 `records_off`.**
- **The calculator's `form` has different keys.** Only the POS grand totals are
  typed, so there's no `pos_cash`, and no `pos` in a tender; sent anyway, they're
  ignored without an error. `more_pos` holds the totals of any other POS.
  They're optional in the schema: make them optional in the app.
  `view.summary.steps` is the over/short step by step; on a kept sheet
  it's empty.
  `drawer_total` is the counted cash and everything paid without cash;
  `drawer_steps` go from there to `total_collected`, which should match
  `pos_grand_total`. The steps are empty on a kept sheet too.
- **`calculate` always works like the calculator**, with records on too: it takes
  only the POS grand totals. For a kept sheet, `save` is what gives its figures.

### Cash settings

Any device with `cash` can read these, since the screens need them. On the web
only the admin sees them. Changing them is the admin's, with `version` in the
body as for [any record](#changing-records):

- A list (`drawers`, `tenders`, `categories`, `denominations`) is replaced
  whole. Send each row with everything in it that can be edited: a missing field
  is refused, so a drawer's float can't turn into $0.00. A new row has no `id`.
- A saved row left out of a list isn't deleted: it's kept, with `active: false`.
- `saved` and `mix_total` are only for showing, and are ignored when sent.
- Sheets already saved keep the settings they were made with, in `snapshot`.

### Summary and history

- The summary's `columns` are the drawers, and each row in `sections` has a cell
  for each column: in cents in `cells` (null when that drawer isn't counted), and
  ready to show in `cells_text`. `sections`, `deposit_parts` and `warnings` are
  lists of pairs, not objects.
- History goes up to tomorrow unless told otherwise (a float is built the day
  before), and back 30 days from its end. Dates the wrong way round are swapped.
  `kind` is `count`, `shift` or `float`; anything else is every kind. The
  filters as used come back in the answer.
- Each row has exactly one of `result`, `shift_result` and `float_result`. To open
  a shift change count use its `id`; it's null on the others.

## Deviations

Where this differs from [CONTRACT.md](CONTRACT.md), and what it left open:

1. **Saved Undo fingerprints stay a plain SHA-256.** The contract makes every
   version an HMAC. The schedule's Undo list keeps fingerprints of whole weeks
   on disk, and with a keyed version every Undo saved before the update would
   be refused as "changed on another PC". Those fingerprints cover no pay and
   never leave the PC. Everything sent to a device or a page is keyed.
2. **`validation_failed`** is the code for a 400 with `fields`, which the
   contract asks for without naming one.
3. **An `Idempotency-Key` that isn't a UUID** gets 422 `invalid_request`.
4. **The web board's clock-out says the card showed them clocked in** (a hidden
   `clocked_in` field). The contract's timer can now close a shift while its
   card is still on the screen; without this, the tap to clock out would have
   been taken for a new clock-in. They're told about the automatic clock-out
   instead.
5. **A clock-in can be undone only while its shift is open.** The contract asks
   for an unchanged shift; removing one that has a clock-out too would lose it.
6. **`punches.json` also keeps the first answer to an undo**, to repeat it.
7. **`text` and `name` on review items**, so the app shows the same sentence as
   the web page.
8. **The settings page's note about the hours limit** said there was no
   background timer, so it was changed.
9. **`changes` with `epoch` but no `since`** answers `reset: true`: there's no
   telling what that app has seen.
10. **Held `changes` requests also end when the device hangs up or the main PC's
    program is closing.** Otherwise a request the app gave up on would take one
    of its two places, and closing the program could take 25 seconds.
11. **The Bonjour service is announced again when the main PC's addresses
    change,** checked every minute, so it's found after joining the network late
    or getting a new address.

For Cash, the app's developer sent a longer spec on 2026-12-31, when the app's
Cash screens were already written against it. Where it and the contract
differ, this follows the spec:

12. **Cash came before steps 4 to 7**, and its shapes are written down here and in
    `openapi.json`, not in an `ENDPOINTS.md`.
13. **A cash sheet's `version_conflict` has no `details.current`.** Its `rev` is a
    plain number, not an opaque version, and the sheet is read again.
14. **Deleting a shift change count needs no `If-Match`,** and neither do moving
    and reopening. What may be done is checked again under the lock.
15. **A Cash date that isn't one is 400 `invalid_request` with `field`,** not 422
    with `fields`. So is one before 2000 or after 2199.
16. **`/days/{date}` has no drawer tabs.** Its cards have each drawer's statuses,
    and every sheet has the `tabs`.
17. **No endpoint of its own for a count's print data.** The contract asks for it and the
    spec doesn't. The count's own answer has
    [everything on the web's printout](#printing-a-count).
18. **`pay_week_start` on the kiosk board** isn't in the contract.

And where the spec left something open, or the code had moved on:

19. **The calculator's `form` is the web's as it is now** (since 2026-12-31): POS
    grand totals only, as [above](#records-off-the-calculator). The spec was
    written for the one before it. `limits.max_pos` came with it.
20. **A body in the wrong shape is 422 `invalid_request` with `fields`,** as
    everywhere else: no `rev` or `form`, a list where an object belongs, a row
    without an `id`, or too many rows. The web reads some of those as empty,
    which would clear what was saved.
21. **A shift change count that's gone is 404** when it's saved, where the web says
    someone else changed it.
22. **The summary's `columns` have only what the page shows of each sheet:** who
    counted and who checked. The rest of a sheet has its own endpoint.
23. **History's rows have the shift change count's `id`** in place of the web page's
    address, and their results as display text.
24. **A move that fails halfway puts the other day back as it was,** for the web
    too. It wrote the new day first, so a full disk could leave the sheet on
    both days.

In step 4 (the admin screens):

25. **Endpoints for fixed weekly hours.** The contract is from before salaried
    employees, but asks for everything the web admin can do.
26. **Updating an employee answers like an action,** `{result, message, view,
    weeks}`, because it can move shifts. `result` also has `released`.
27. **`/admin/review/{id}/dismiss` answers with the review list only,** not all of
    the home screen.
28. **Settings saves and a new admin password are in the audit log** when they come
    from the app (the names of the fields, not their values). The web logs
    neither.
29. **A shift can't be added for someone inactive.** The web's form doesn't offer
    them.
30. **`paid_hours` is always there on a closed shift.** The web leaves it out when
    there's no break to take off.
31. **Uploading something that isn't a CSV file** is refused like a CSV without
    shifts, and so is an amount or a date that makes no sense, row by row. The web
    page used to stop with an error on some of them; it's fixed there too.
32. **A year before 1900 or after 2199 is refused** for the hire date, last day and
    date of birth, for the web too. One like 9999 used to be saved, and then the
    home and Employees pages couldn't load.

In step 5 (the schedule):

33. **Undo and Redo instead of "restore the previous draft",** which the web has no
    more. The contract's test is one of undoing a series edit.
34. **What the web has gained since the contract is there too:** pasting, copying a
    day, copying a week into chosen weeks, and quick fill.
35. **A change to a shift and its later repeats changes only the fields sent,** each
    keeping the rest of its own. The web's form sends every field, so there they
    all become the same.
36. **A move to another week needs that week's version as well.** So the app has to
    have loaded it.
37. **Adding, pasting and applying a template need no version.** They don't change
    what's there, unless the person chose to replace it or cut it. Undo takes any
    of them back.
38. **Some values the web brings into range are refused:** how many weeks, a note
    over 80 characters, a template's name over 60, a break with a time and no
    minutes, and a repeat of over 53 weeks.
39. **The `schedule:<week>` area also covers what Undo offers** on a week, which can
    change when the week itself doesn't.
40. **An open hour, a need and a print row have more in them** than the contract
    lists: where the hours come from, who fills a need, and the day's open shifts.
41. **Auto-fill doesn't tell a manager that someone's pay is why** they weren't given a
    shift: it says to ask the admin. The web is the same now.
42. **The web's template editor stopped with an error** on a shift that wasn't one.
    It's refused now.

And on the kiosk:

43. **Breaks.** The contract is from before the web kiosk's "Take a break". The app gets
    it too: `breaks` on every kiosk shift, `break_choices` on the board, and endpoints to
    add, change and remove one.
44. **A kiosk shift's `hours` is without its breaks,** as on the web kiosk. For a shift
    with none it's what it was.

In step 6 (setting up the schedule, and attendance):

45. **What a time's `kind` or a day's `mode` doesn't use is ignored,** rather than
    refused, and it's null when it's read.
46. **More values the web brings into range are refused:** over 50 people on a day, over
    720 minutes from opening or closing, and texts that are too long.
47. **A budget for a department that doesn't exist is refused.**
48. **Marking an absence takes no version.** It has one field, and the last one counts.
49. **Time off in a year before 1900 or after 2199 is refused,** for the web too. Ending
    it in 9999 used to be saved, and then the home and schedule pages couldn't load.
50. **A shift can be added as worked only while it's a no-show,** for the web too. From
    two PCs, or an old page, it could be recorded twice, and paid twice. An absence
    for a shift that's gone is refused as well.

In step 7 (payroll and holiday pay):

51. **A manager's summary names who worked over 48 hours with no agreement,** in
    `attention`, as the web's does. The contract counts `excess_hours_weeks` as pay, so
    that field is left out; the sentence is about hours.
52. **A manager gets `holiday_hours_with_vacation`,** as on the web. It's in hours, but
    someone could work the vacation percent out from it.
53. **A manager's `rules` don't quote the minimum wage.** The web's printed page does.
54. **`around` is in each of the holiday's `rows`,** as `last_before` and `first_after`.
55. **A flagged shift has its id and `week_key`,** the week it's filed in, which for a
    corrected shift can be another than its clock-in's.
56. **A year before 1900 or after 2199 is refused** for a period or a holiday, for the web
    too, and holidays here start in 2000. One like 9999 stopped the web's pages with an
    error. So is a period over 10 years, which kept the main PC busy for as long as it took.
57. **Payroll counts a shift corrected into another week,** for the web too, in the week its
    clock-in is in now. It used to be left out of that week. One that was also entered
    again in its right week, with the same person and times, counts once.
