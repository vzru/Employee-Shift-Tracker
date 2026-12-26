# The Shift Tracker API, for the iPad and Mac app

The main PC runs the Employee Shift Tracker and keeps all the data. This is
the guide to its JSON API, everything under `/api/v1`. The exact shapes are in
[openapi.json](openapi.json); the rules both sides work to are in
[CONTRACT.md](CONTRACT.md); what's built so far is in [PROGRESS.md](PROGRESS.md).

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
- Most a body may be: 4 KB for `device/requests` and `auth/login`, 256 KB
  elsewhere. A body must arrive within 10 seconds.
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
| 401 | `wrong_password` | | Once retyped |
| 401 | `signed_out` | Nobody is signed in on this device, or it timed out | After signing in |
| 403 | `cross_site` | Sent by another website | No |
| 403 | `network_off` | Other PCs is turned off at the main PC | Later |
| 403 | `device_not_approved` | No key, an unknown one, or a removed device. `details.pending` is `{code, expires_at}` or null | After approval |
| 403 | `main_pc_only` | Only the main PC does that | No |
| 403 | `device_not_allowed` | `details.permission` is `"admin"` or `"cash"` | After the admin changes it |
| 403 | `admin_only` | A manager is signed in | No |
| 404 | `not_found` | | No |
| 405 | `method_not_allowed` | | No |
| 408 | `request_timeout` | The body didn't arrive within 10 seconds | Yes |
| 409 | `already_approved` | Asking for approval with an approved key: a success | No |
| 409 | `admin_not_set_up` | The first admin password hasn't been set at the main PC | Later |
| 409 | `manager_disabled` | Manager sign-in is turned off | Later |
| 409 | `version_conflict` | Someone changed it first. `details.current` is the record now | From the new version |
| 413 | `body_too_large` | `details.limit_bytes` | Smaller |
| 415 | `unsupported_media_type` | | No |
| 422 | `invalid_request` | Something couldn't be read: see `fields` | No |
| 422 | `offset_required` | A date-time without its UTC offset | No |
| 422 | `idempotency_key_reused` | That key was sent with a different body | With a new key |
| 428 | `version_required` | An update or delete without the record's version | With it |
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
| `employees` | An employee | Employee lists; any screen with their names or roles: the staff schedule, `/admin/home`, schedule, shifts, payroll |
| `settings` | Settings or a password | Settings; the staff schedule; `/auth/session` while someone is signed in (a changed password signs people out); payroll |
| `shifts:<week_start>` | A recorded shift, or its break | That week's shifts and attendance; payroll with a day in it |
| `schedule:<week_start>` | A planned shift, publishing, or an absence | The staff schedule for that week; the schedule editor and attendance for it |
| `schedule_setup` | Special hours, staffing needs, availability, or time off | The staff schedule; the schedule editor; those setup screens |
| `templates` | Schedule templates | The template list |
| `holidays` | Who gets holiday pay | Holiday pay; payroll |
| `cash:<date>` | A cash sheet of that business date | That day's cash; the summary and history |
| `cash_settings` | Cash settings, or a new name for the suggestions | Cash settings; `/reference` and `/time` (the cutoff); an open day's drawers |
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
list in `view`. It changes no shift; those are fixed on the Shifts page. Items
drop off by themselves after 60 days. For now `/admin/home` has nothing else
(the rest comes with step 4).

```sh
curl --cacert ca.pem -H "$K" -b jar https://main-pc.local:8765/api/v1/admin/home
```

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
