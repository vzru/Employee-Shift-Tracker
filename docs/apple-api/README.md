# The Shift Tracker API, for the iPad and Mac app

The main PC runs the Employee Shift Tracker and keeps all the data. This is
the guide to its JSON API, everything under `/api/v1`. The exact shapes are in
[openapi.json](openapi.json); the rules both sides work to are in
[CONTRACT.md](CONTRACT.md); what's built so far is in [PROGRESS.md](PROGRESS.md).

The server listens for other devices on one HTTPS port (8765 unless the admin
changed it), and only while **Admin > Settings > Other PCs** is on.

## Setting a device up

1. **Find the PC.** Finding it by Bonjour comes with step 3. Typing its
   address (`https://<name or number>:8765`) always works.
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
  `changes` (step 3) from a `URLSession` with no cookie storage, so a late
  answer can't bring the sign-in back.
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
plain English to show as it is. Act on `code`, never on `message`.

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
