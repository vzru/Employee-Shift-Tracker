# Add an API for the Apple app (iPad + Mac)

You are working in the Employee Shift Tracker repo: FastAPI + Jinja2 + Alpine.js, shipped as one Windows `.exe` that `build.ps1` builds with PyInstaller. The main PC runs it, keeps all the data, and serves the existing web pages to itself and to approved "Other PCs" over HTTPS.

A separate, native SwiftUI app for **iPad and Mac** (iPadOS 17+, macOS 14+) is being built in another repo. It will talk to this server over the shop's LAN and reuses none of this repo's code or pages. Your job is to give it a proper JSON API, plus the server changes it needs, **without changing how the existing web pages behave**.

**What is fixed and what you design.** Sections 1–5, the conventions in section 3, and the error codes are a contract: the Apple app is being written against them now. Section 6 names every admin feature that must be covered, and section 7 fixes the Cash rules. You design the paths and shapes for sections 6 and 7 (apart from the few they name), following the naming rules in section 3, and write them down before you code them (see "Order of work"). If the code makes something in the contract impossible or clearly wrong, ask the user before changing it, and record every change under "Deviations" in `docs/apple-api/README.md`.

This spec is the file `docs/apple-api/CONTRACT.md`, so every session works from the same text. If it isn't in the repo, stop and ask the user to add it. Never retype or edit it.

## Ground rules

- **The web stays the same.** The web UI, its URLs, forms, messages and behaviour stay as they are, except for the few web additions this prompt asks for: the device permissions on the Other PCs page, the review list on the admin home, and the SHA-256 fingerprint. **Don't edit any existing test.** The whole existing suite must pass unchanged; if it can't, stop and ask the user. On Linux, five tests fail before any change and don't count: the three in `tests/test_singleton.py` (they need Windows, so they fail on macOS too), `tests/test_network.py::TestStartup::test_https_settings_load` and `tests/test_tls.py::TestRealTls::test_old_tls_versions_refused` (both check the lowest TLS version, which that Linux Python sets differently).
- **Where the code goes.** Put the API in a new package, `app/api/`, imported normally from `app/main.py`, and put every endpoint under `/api/v1/`. Use no `importlib` or string imports, so PyInstaller finds everything.
- **Build from the existing domain code** (`app/payroll.py`, `app/schedule.py`, `app/hours.py`, `app/repo.py`, `app/cash.py`, `app/staffing.py`, `app/availability.py`, `app/attendance.py`, `app/employment.py`, `app/schedule_changes.py`, `app/shift_import.py`, ...). Never copy business logic into the API layer. Many rules don't live in the domain modules but in the **web route handlers**, in templates or in JS. Examples:
  - publish refused while `wp.blocking_count > 0`;
  - `shift_save`'s validation, repeat and series logic;
  - `_moved_break`, `_keep_rates`, `_employment_details`;
  - `rename_role` on an employee edit;
  - the holiday eligibility merge;
  - `_entered_times`;
  - `date_save`'s holiday-name rule;
  - the Settings clamps (`admin.py:1116-1170`);
  - the employee checks (`admin.py:331-347`, `372-375`);
  - the schedule shift checks (`routes/schedule.py:208-263`);
  - the budget checks (`routes/schedule_setup.py:197-214`);
  - the availability, time-off and attendance-threshold bounds;
  - the home page's warnings (`admin.py:175-243`);
  - the default break (`static/js/schedule.js:223-228`; `schedule.default_break_minutes` already has the same rule);
  - the kiosk dialog's checks (`dashboard.html:196-198`, `282-287`, `335-364`);
  - the limits that exist only in the web forms' HTML (`min`, `max`, `maxlength`, the `<select>` options).

  Two side effects also live only in the route handlers, and calling the domain code directly would skip them: `cash_backup.backup_quietly("finalize")` once a count or shift change count becomes final (`routes/cash.py:397-398`, `571-572`), and `schedule.snapshot` before a series edit and before a delete of more than one shift (`routes/schedule.py:299-300`, `382-383`), which "restore the previous draft" needs.

  Move each such rule into one shared Python function, call it from both the web route and the API, and keep the web's behaviour and messages the same. Where the web silently clamps a value, the shared function returns the clamped value plus a list of the fields that were out of range: the web keeps using the clamped value, and the API refuses with 400 and `fields`.

  Where a limit exists only in the form's HTML, the server stores whatever it is sent today. The shared function reports those fields too: the web keeps storing them as it does now, and the API refuses with 400 and `fields`. For Settings, the limits, clamped or not, are:
  - `overtime.week_start_weekday` and `pay_week.weekday`: 0 to 6;
  - `overtime.multiplier` and `holiday_pay.premium_multiplier`: at least 1;
  - `overtime.weekly_threshold`, `break_rules.duration_minutes`, `break_rules.trigger_hours` and the minimum-wage rates: at least 0;
  - `auto_clockout.threshold_hours`: at least 1 (0 would close every open shift at the next sweep);
  - `auto_clockout.after_close_minutes`: 0 to 600;
  - `clock_safety.buffer_minutes`: 0 to 60.

  The API checks only the fields that were sent.
- **Data files stay backwards compatible.** New fields are optional with defaults, old files load unchanged, and `app/datainfo.py` (the data README) documents every new field and file. New data files go in `data/api/`.
- **New dependencies.** Pin them in `requirements.txt`. If a package loads modules dynamically, add `collect_submodules("<pkg>")` to `hiddenimports` in `EmployeeShiftTracker.spec`. Add any new runtime files to `datas`. The tests import `httpx`, which `requirements.txt` doesn't list, so a fresh venv can't run them: before anything else, pin `httpx==0.29.0` there, under "Build-time / dev only".
- **Run the tests in the project venv**, not the global Python:
  - Windows: `.\.venv\Scripts\python.exe -m pytest`. If the venv is missing, create it with `py -3.12 -m venv .venv`, then `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.
  - macOS or Linux: `python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/python -m pytest`.
  - If no Python 3.11 or newer is available, stop and ask the user before writing any code.
- **Test the API as a real iPad would use it.** Follow `tests/conftest.py`: an isolated data folder via `paths.app_base_dir`, and `new_client(host)` for a non-loopback client. To approve that client, turn Other PCs on (`network.set_access(True, network.DEFAULT_PORT)`), request a code, then approve it, as `tests/test_network.py:39-62` does. A loopback client counts as the main PC and skips every device check, so it isn't a real test.
- **Git.** Work on a new branch, `apple-api`. Run the full suite before every commit. Don't push or merge without asking the user.

## 1. Devices

The HTTPS LAN listener, the CA in `app/tls.py` and the approval flow (`app/network.py`, `app/routes/network.py`) stay. Add the following.

### 1.1 The gate answers `/api/` in JSON

For any path under `/api/`, every gate refusal uses the error envelope (section 3). It is never HTML, plain text or a redirect:

| Status | Code | When |
|---|---|---|
| 400 | `bad_host` | |
| 400 | `bad_path` | |
| 400 | `https_required` | |
| 400 | `bad_device_key` | |
| 403 | `cross_site` | |
| 403 | `network_off` | Other PCs is turned off. This includes `/api/v1/info`. |
| 403 | `device_not_approved` | No key, an unknown key, or a removed device. `details.pending` is the same as for `/device/me`. |
| 403 | `main_pc_only` | |
| 403 | `device_not_allowed` | `details.permission` is `"admin"` or `"cash"`. |

Under `/api/` only, also use the envelope for 404 `not_found`, 405 `method_not_allowed`, 422 `invalid_request` (with `fields`) and unhandled errors (500 `server_error`, with a message only). Web paths keep today's responses.

The gate checks in this order: today's refusals, loopback pass-through, HTTPS, device lookup, main-PC-only, then permissions. That order keeps the 'Main PC only' page that `tests/test_routes_passes.py:240-243` expects.

The app treats `device_not_approved` on any call as "this device was removed", and goes back to onboarding.

### 1.2 Device key in a header

The gate also accepts `Authorization: Device <key>`, on every path, besides the `est_pc` cookie.
- The key is minted by the device: 32 random bytes, base64url with no padding (43 characters, `^[A-Za-z0-9_-]{43}$`). Anything else gets 400 `bad_device_key`. It is checked against `ApprovedPC.key_hash` exactly like the cookie value.
- If the header is present, it is the only identity. An unknown header key counts as unapproved, even when a valid cookie is also sent.
- The gate resolves the device once and stores it on `request.state.device`. `network.touch`, `/device/status` and every other route read it from there, never from `request.cookies`.
- Re-send the `est_pc` cookie only when the identity came from the cookie. Today `_route` reads `request.cookies[network.COOKIE]` after `touch()` (`routes/network.py:172-173`), which raises KeyError on a header-only request. Test it: make `last_seen` older than the touch interval, then send a header-only request.
- Never write the key or the Authorization header to `audit.log`, the console, error `details` or the idempotency store.

### 1.3 Per-device permissions

Add `permissions: Optional[DevicePermissions] = None` to `ApprovedPC` (`app/network.py:63-69`), where `DevicePermissions` is `{admin: bool, cash: bool}`. Clocking in and out, the staff schedule and the reference data are always allowed.
- `None` means a device approved before this change, and reads as `{admin: true, cash: false}`. That is what approved PCs can do today.
- `network.approve(code, name, ...)` takes a new optional `permissions` argument. `None` keeps today's behaviour, so existing tests pass unchanged.
- **Only the web approve form** defaults to Kiosk:
  - The Other PCs page (`/admin/settings/network`) offers **Kiosk** (clock in/out and staff schedule only) or **Full** (manager/admin sign-in allowed), defaulting to Kiosk, plus a **Cash** checkbox, defaulting to off.
  - Its handler treats a missing or unknown choice as Kiosk with Cash off.
- **Changing permissions later.** Each approved device's row lets the admin change both later, without re-approving, through `POST /admin/settings/network/permissions`.
  - That route sits under `MAIN_PC_ONLY` and checks `on_main_pc(request)` as well.
  - It logs `network_pc_permissions_changed` with the old and new values.
  - There is no API for approving, removing or changing devices.
- **Next to the Cash box,** say: "Without Full, this device can count cash, but only a manager or admin who signs in on it can reopen sheets or see summaries and history."
- **The permissions are an allowlist, enforced in the gate and again in each API router's dependency.** A device without `admin` may reach only:
  - `GET /api/v1/info`, `/api/v1/device/*`, `GET /api/v1/time`, `GET /api/v1/reference`;
  - `/api/v1/kiosk/*`, `GET /api/v1/changes`;
  - `GET /api/v1/auth/session`, `POST /api/v1/auth/logout`;
  - `/api/v1/cash/*` and `POST /api/v1/auth/login`, but only when it has `cash`.

  Every other `/api/v1` path, including ones added later, gets 403 `device_not_allowed`. On the web, a device without `admin` gets a 403 page on `/admin` and everything under it: "This device is set up for clocking in and out only."

  Match with the existing `path == p or path.startswith(p + "/")` rule (`routes/network.py:66-67`).
- **Sessions are bound to their device.** At sign-in, store the device id (or `"main"`) in the session. A session presented by another device counts as signed out.
  - Store it as `session["device"]`, through a new optional argument: `login_session(session, role, device=None)`. Both the web sign-in and the API sign-in pass it, and `logout_session` removes it.
  - Check it in the API's auth dependency, and for the web in the gate, using `request.state.device`. A session with no device in it counts only on the main PC.
  - `security.session_role`, `use_session`, `deps.require_admin` and `require_staff` must keep working when given only a session; `tests/test_misc.py:52-80` and `tests/test_session_timeout.py:143-175` rely on that.
  - On a device with `cash` but not `admin`, a session counts on `/api/v1/cash/*`, `GET /api/v1/auth/session` and `POST /api/v1/auth/logout`, and nowhere else. There, `auth/session` returns the signed-in role and `expires_in_seconds`. `/api/v1/admin/*` stays 403 `device_not_allowed`.
  - On a device with neither, sign-in gets 403 `device_not_allowed`.
  - Test it: a Kiosk+Cash device signs in as a manager, reopens a final count, and still gets 403 on `/api/v1/admin/employees`.
- The web Cash pages (`/cash`, `/admin/settings/cash`), everything for **Passes**, and network settings **stay main-PC-only**, as today. Only the API opens Cash, and only to devices with `cash`.

### 1.4 JSON onboarding

Today the gate lets an unapproved device make only GET and HEAD requests to `SETUP_PATHS` (plus `SETUP_STATIC`), and only while Other PCs is on (`routes/network.py:147-164`). Add exactly the three endpoints below to that allowance, and nothing more.

- **`GET /api/v1/info`** needs no device key. It returns `{api_version: 1, app_version, ca_sha256}`.
  - Read the CA with `tls.ca_cert()` and never mint one here. If there is none, return `ca_sha256: null`.
- **`POST /api/v1/device/requests`** needs `Authorization: Device <key>`. The body is `{name: str, platform: "ipad"|"mac"}`, and it returns 201 `{code, expires_at}`.
  - Calling it again with the same key returns the same live code.
  - A key that is already approved gets 409 `already_approved` and creates nothing. The app treats that as success: it calls `GET /api/v1/device/me` and carries on. `network.approve()` also refuses a code whose `key_hash` already belongs to an approved device; the page then says "That device is already approved".
  - `AccessRequest` gains optional `name`, `platform` and `source: "web"|"api"`. Each IP may have one live API request and one live web request. A new API request from that IP replaces its older API request, never its web one, and the other way round. So Safari opening `/device` on the iPad doesn't replace the app's code.
  - Limits:
    - At most 5 of these requests per IP per 10 minutes; after that, 429 `too_many_requests`.
    - When 20 codes are already waiting, this endpoint answers 429 `too_many_requests` and adds nothing. Make the check inside `network.ask`'s `storage.locked()`, through new keyword arguments, e.g. `ask(key, ip, source="api", refuse_when_full=True)`. Called the old way, `ask` keeps dropping the oldest (`network.py:185`), because `tests/test_network.py:221-224` calls it 25 times and expects 20 kept. The web `/device` page is unchanged.
    - The existing 24 h lifetime stays.
  - This endpoint doesn't take the global write lock; `network.ask` already uses `storage.locked()`.
- **The suggested name is untrusted.**
  - Strip Unicode categories Cc and Cf (which covers U+202A–U+202E and U+2066–U+2069), collapse whitespace, cap it at 40 characters, and refuse an empty result.
  - On the Other PCs page, pre-fill it in the approve form's name box. Show it with the platform and IP, labelled "Name the device suggests".
  - Output it only with plain `{{ }}`, in text or in a `value` attribute. Never put it in `onsubmit`, `x-data` or any other JS or Alpine attribute. That includes the Remove `confirm()` (`admin_network.html:145-146`).
  - Test it with a request named `'); alert(1); //<b>` plus U+202E: it must render escaped, and approving it must store the cleaned name.
- **`GET /api/v1/device/me`** needs the device key.
  - Approved: `{approved: true, id, name, permissions}`.
  - Not approved: 403 `device_not_approved`, with `details: {pending: {code, expires_at} | null}`.
- **Fingerprints.** Today only the Other PCs page shows a fingerprint: the SHA-1 thumbprint that Windows shows. Keep it, since a test checks it.
  - Add the SHA-256 of the CA certificate's DER bytes, upper-case hex in groups of 8 separated by spaces, through a new `tls.sha256_fingerprint(cert)`.
  - Show it on the Other PCs page. `/api/v1/info` returns the same string as `ca_sha256`.
- **Finding the PC.** While the LAN listener runs, advertise the Bonjour service `_shifttracker._tcp` on the LAN port.
  - Advertise:
    - instance name `Shift Tracker on <hostname>`;
    - host `<hostname, lower-case>.local.`, but only when the current CA permits that name (`tls._permits`), so the leaf carries it. After the PC is renamed it doesn't, and then advertise the addresses only;
    - private IPv4 addresses only;
    - TXT records `api=1` and `ca=<first 16 hex digits of the SHA-256>`.
  - Use `zeroconf`, pinned, through its `AsyncZeroconf` class. The ordinary `Zeroconf.register_service`, called inside the running event loop, blocks for about 10 seconds and then fails with `EventLoopBlocked`. Confirm that the built `.exe` really advertises.
  - Start it inside `main._serve`'s `serve_all()`, next to the sweep timer, when `network.running.lan` is true, and stop it when the servers stop. That way `tests/test_network.py:371-440`, which replace `_serve`, never start real mDNS. If it fails, print a note and carry on.
  - Add `network.mdns_firewall_command()` (UDP 5353 inbound, private profile, local subnet) and show it next to the TCP rule. Leave `firewall_command` unchanged, since `tests/test_network.py:528-529` checks it.
  - Typing the PC's address in the app stays possible, as a fallback.

### 1.5 What the Apple app does about certificates

This goes in the README. Some of it is behaviour you must not break.
1. The server sends only its own (leaf) certificate, which uvicorn loads from `server.pem`. The app fetches the CA from `GET /device/certificate` (DER) and `/api/v1/info`, sending no device key.
2. The app computes the SHA-256 of the DER it received, shows it grouped like the main PC's page, and asks the user to compare it with the **main PC's Other PCs page**. It never compares against anything fetched over the same connection: `ca_sha256` from `/api/v1/info` only helps it notice a changed CA later.
3. After the user confirms, the app pins that CA as the only anchor (`SecTrustSetAnchorCertificates` + `SecTrustSetAnchorCertificatesOnly`, with `SecPolicyCreateSSL(true, host)`). **Only then** does it mint the device key and send `POST /api/v1/device/requests`. It never sends the key on a connection that failed validation. It keeps the key in the Keychain, `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`, not synchronizable.
4. Pin the CA, never the leaf. The leaf is remade at start-up whenever the PC's names or addresses change, and its IPs are the ones the PC had at start-up.
5. The CA's Name Constraints allow only the DNS names the PC had when the CA was made (hostname, `hostname.local`, FQDN), and 10/8, 172.16/12 and 192.168/16. A renamed PC validates only by IP, and IPv6 never does.
6. The CA is remade within 60 days of its end, or if `data/https` is lost; it isn't in the backup. A trust failure where it used to work means "pair again": the app has the user confirm the new CA as in steps 2 and 3, and keeps its device key, which is still approved.
7. The app needs `NSLocalNetworkUsageDescription`, `NSBonjourServices` = `[_shifttracker._tcp]`, and `NSAppTransportSecurity` with `NSAllowsLocalNetworking` = true. From iOS 17 and macOS 14, App Transport Security refuses plain IP addresses by default. If connections by IP address are still refused with that key, add `10.0.0.0/8`, `172.16.0.0/12` and `192.168.0.0/16` under `NSExceptionDomains`.
8. The app connects by the advertised `.local` name when the Bonjour record has one, and otherwise by the resolved private IPv4 address. It keeps one host for a whole sign-in, because the session cookie is host-only.
9. **Prove this on a real iPad first.** Apple's pages don't say whether App Transport Security accepts a CA that only the app has pinned, so test it before building on it. Today's `.exe` is enough: turn on Other PCs, fetch `/device/certificate`, pin it as in step 3, then read `GET /device/status` on a connection that trusts only that CA. Do it by the PC's `.local` name and by its IP address.

## 2. User sign-in

Sign-in is for devices with `admin`, plus devices with `cash` for the Cash endpoints only.

- **`POST /api/v1/auth/login`**, body `{role: "admin"|"manager", password}`. It returns `{role, idle_timeout_seconds}` and sets the same signed `session` cookie as the web sign-in, with the device id added.
  - The 30-minute idle timeout, and the sign-out when a password changes, work the same.
  - Errors:
    - 401 `wrong_password`;
    - 429 `too_many_attempts`, with `details.retry_after_seconds`, from the existing limiter;
    - 409 `admin_not_set_up` before the first admin password exists;
    - 409 `manager_disabled` when manager sign-in is off.
- **`POST /api/v1/auth/logout`** returns 204.
- **`GET /api/v1/auth/session`** returns `{role: "admin"|"manager"|null, expires_in_seconds}`.
- **Only the signed-in user's own actions keep a sign-in alive.** This matches the web, where clocking in and out and the open Cash pages never keep anyone signed in (`security.py:40-47`).
  - **These move the idle clock**, through `security.use_session`: endpoints that need a sign-in, meaning `/api/v1/admin/*`, the Cash endpoints under "Sign-in needed", and saving the Cash settings.
  - **Every other endpoint never moves it**, whether it reads or writes. It reads the role with `security.session_role`. That covers:
    - `/api/v1/kiosk/*`, punches, batch and undo included;
    - the Cash endpoints that need no sign-in;
    - `info`, `device/*`, `time`, `reference`, `auth/session` and `changes`.
  - **Background reads.** On the endpoints that need a sign-in, a `GET` sent with the header `X-Background: 1` also uses `session_role`. The README tells the app to send it on every request the user didn't directly cause: refreshes after a change-feed event, timers, prefetching.
  - **Tests.**
    - Sign in, then make 31 minutes of `X-Background: 1` reads of the week view. The next read gets 401 `signed_out`.
    - On a Kiosk+Cash device, sign in as a manager, then save a count every minute for 31 minutes. The next reopen gets 401.
    - On a Full device, punch every minute for 31 minutes. The next `GET /api/v1/admin/home` gets 401.
- **Signing out sticks.** The pinned Starlette (0.41.3) sends the session cookie again on every response while a session exists. A request still running during a sign-out, above all a held `GET /api/v1/changes`, would bring the old cookie back and sign the user in again.
  - Under `/api/`, only `auth/login`, `auth/logout` and requests that move the idle clock may send the `session` cookie. Every other response drops it, in a small ASGI middleware added outside `SessionMiddleware`. Web responses don't change.
  - The README tells the app to send `changes` from a `URLSession` with no cookie storage, and to cancel its running requests when the user signs out.
  - Test it: sign in, hold a `changes` request, sign out, and let the request finish. The next `GET /api/v1/auth/session` still says signed out.
- **Refusals.** A signed-out request gets 401 `signed_out`, and a manager on an admin-only endpoint gets 403 `admin_only`. **No `/api/` response is ever a 303.**
- Setting the first admin password stays web-only, on the main PC.

## 3. Conventions for every `/api/v1` endpoint

- **Naming**
  - JSON keys are snake_case, and ids are strings.
  - Collections are plural nouns, e.g. `/api/v1/admin/employees` and `/api/v1/admin/employees/{id}`.
  - Reads are `GET`. Creates are `POST` to the collection and return 201 with the full record.
  - Updates are `PATCH /{id}` with `version` in the body. Deletes are `DELETE /{id}` with the version in `If-Match`, with or without double quotes.
  - Other actions are `POST` to a verb sub-path, e.g. `/api/v1/admin/shifts/{id}/void` or `/api/v1/admin/schedule/weeks/{week_start}/publish`.
  - Give every route an explicit `operation_id`, e.g. `admin_employees_list`.
- **Identifying things**
  - Weeks are addressed by `week_start` (`YYYY-MM-DD`). A `?week=` query accepts any date in the week.
  - Every week- or month-scoped response includes `week_start`, `week_end`, `prev`, `next` and `this_week`, or the month equivalents.
  - Recorded shifts name their role by `role_id`. Scheduled shifts, needs and templates name it by `{department, role_title}`; the web sends that as `"Dept||Title"`.
- **Money.** Payroll and pay amounts are JSON numbers in dollars. **Cash keeps the shapes the Cash pages use today.**
  - In every Cash `form` (float, count, shift change count, Cash settings), an amount is a string of typed dollars (`"12.50"`, or `""` for 0), and a count is a string of whole pieces, exactly as `cash.float_form`, `cash.count_form`, `cash.shift_form` and `cash.settings_form` build them.
  - `view`, `cash.home_cards`, the summary and history give amounts as display text, as the web shows them (`"$1,234.50"`).
  - A JSON number where a Cash amount is expected gets a per-field error, "Send amounts as text, like 12.50", because `cash_calc.parse_money` reads `1250` as $1,250.00 and crashes on `12.5`.
  - Any Cash amount the API adds on its own is integer cents.
  - The README lists, for each Cash field, which form it takes.
- **Requests**
  - Request bodies are JSON (`Content-Type: application/json`, otherwise 415 `unsupported_media_type`). The only exceptions are the CSV import upload (multipart) and CSV downloads.
  - Every response sends `Cache-Control: no-store`.
  - A request with an empty body needs no `Content-Type`; 415 applies only when a body is sent.
  - For POST, PUT, PATCH and DELETE, the whole body is read first, with a size cap and a 10 s read timeout (408 `request_timeout`), and only then is the global write lock taken. Over the cap the answer is 413 `body_too_large`, with `details.limit_bytes`. The caps are:
    - 4 KB for `device/requests` and `auth/login`;
    - 5 MB for the CSV upload, the web's own limit (`shift_import.MAX_UPLOAD_BYTES`), refused with the web's message "That file is too large (5 MB max)";
    - 256 KB for everything else.
- **Times**
  - Date-times are ISO-8601 **with an offset**. One without an offset gets 422 `offset_required`.
  - The server **converts** any offset it receives, including `Z`, to the main PC's local wall time and `fold`. Do it with a new helper in `app/timeutil.py` built on `timeutil.utc_offset`, not `datetime.astimezone()`: the DST tests patch `utc_offset` (the `toronto` fixture), and Windows has no `tzset`. The helper finds the local wall time L, and its fold, for which `L - utc_offset(L)` equals the instant in UTC.
  - Today's `parse_iso` drops offsets without converting them (`timeutil.py:99-104`), so the API never uses it on raw input, and never passes the result through `closest_to`.
  - Responses give date-times in the PC's local time with its offset at that instant, e.g. `2026-12-25T15:00:00-05:00`. That matters for the repeated DST hour.
  - Compare punch and shift times as real instants (`timeutil.elapsed` or UTC), never as naive datetimes or stored strings, because Python ignores `fold` when comparing naive datetimes.
  - Dates are `YYYY-MM-DD` and times of day `HH:MM`.
  - Date-times are whole seconds. Responses never contain fractions of a second, which Swift's standard ISO-8601 decoding can reject, and the server drops any fraction it receives.
- **Errors** always use this envelope: `{"error": {"code": "snake_case", "message": "Plain English the app can show", "field": "optional", "fields": {"name": "message"}, "details": {}}}`.
  - Status codes: 400 for bad input and validation (`fields` holds per-field messages), 401, 403, 404, 405, 408, 409, 413, 415, 422, 428 and 429.
  - Use the same wording as the web's `?err=` messages where one exists.
  - FastAPI's 422 is reshaped to keep only each field's `loc` and message. Drop pydantic's `input` and `ctx`, which can echo a password back.
  - Every code goes in the README's table, with whether the app should retry it.
- **Action results.** Every action endpoint returns `{result: {...}, message: "same text as the web's ok= message", view: <refreshed view>}`. `result` holds the counts and lists from the domain's report:
  - AutofillReport: `assigned`, `left_open`, `needs_added`;
  - BreakReport: `placed`, `short`;
  - FillReport: `created`, `weeks`, `skipped_weeks`;
  - bulk: `done`, `skipped`;
  - needs fill: `added`;
  - release: `count`;
  - employee update and set-active: `schedule_problem_count`, `moved_to_renamed_role`;
  - import add-missing: `created`, `roles_added`, `skipped_names`.

  Creates and updates return the record with its new `version`.
- **Versions**
  - Every editable record has an opaque `version`. Every update and delete must send it. If it's missing: 428 `version_required`. If it doesn't match: 409 `version_conflict` with `details.current`, the record as it is now, with pay removed for non-admins.
  - **HMAC versions.** Switch `versions.of` (`app/versions.py`) to an HMAC. Keep the 16-hex-character output.
    - Derive the key once: `hmac.new(secret, b"versions-v1", sha256).digest()`, from `data/secret.json`, loaded lazily and cached per data-folder path. `versions.of` never creates a file.
    - If there is no secret file, use a random key per process. `create_app` always makes the secret first, so the running app always has one, and the tests still compute versions through `versions.of`.
    - Why: today a version is a plain SHA-256 that covers pay, so a manager could test guesses of hidden rates against it.
    - `versions.of` also feeds the kiosk board's state and the Jinja `version` filter. Both keep working. A web form open during the upgrade gets one conflict.
  - **Week version.** A week's version is `versions.of({"shifts": w.shifts, "published_shifts": w.published_shifts, "published_at": w.published_at})` of that week's `schedule.json`. Attendance absences, history and undo data never cause a conflict.
    - A shift update uses the shift's own `version`. A shift create sends no version.
    - Delete, move, bulk, autofill and its undo, breaks plan, publish, unpublish, restore and needs fill use the version of the week they act on.
    - Move-to and swap send `versions: {week_start: version}` for every week they read.
    - Copy forward sends the source week's version.
    - Template apply and rotation send no version for their target weeks; the existing `mode` (skip/add/replace) decides what happens there.
    - "This and later" series edits check only the edited shift's version.
    - So a scheduled shift's `DELETE` sends, in `If-Match`, the version of the week the shift is filed in, not the shift's own version, and its `week_key` in the query (`?week_key=YYYY-MM-DD`). A delete of "this and following" checks only that week.

    Every response that changes the schedule returns `weeks: [{week_start, version}]` for each week it touched.
  - **Settings version.** The Settings resource is the nested `Settings` model minus `open_hours` and `scheduling`, which are their own resources with their own versions, as on the web. Its version is `versions.of(_settings_page_part(settings))`.
- **Updates are PATCH-style.** Only the fields sent change. The server merges them into the stored record, runs the shared validation functions from the ground rules, then the pydantic models. Today's form handlers rebuild whole records from form defaults; for example, `POST /admin/settings` turns off any checkbox it isn't sent and empties the role catalog without `role_catalog_json`. The API must not.
  - Objects merge key by key, recursively: `{"overtime": {"enabled": true}}` changes only that one setting.
  - Lists and maps are replaced whole when sent: `roles`, `role_catalog`, `auto_clockout.schedule`, staffing `counts`.
  - **A missing rate never becomes $0.** In an employee's `roles`, a role whose `id` the employee already has, sent without `hourly_rate`, keeps its saved rate, whether the admin or a manager sends it. A new role without a rate gets 0, as on the web. (`_parse_roles` reads a missing rate as 0, and `_keep_rates` runs only for managers.)
  - `null` sets a nullable field to null; it never deletes a key.
  - Unknown keys get 400 `unknown_field`. The shared merge refuses them before pydantic runs, so they never become a 422.
  - Test it: a PATCH of Settings with one field leaves every other field unchanged, and a PATCH of `clock_safety.buffer_minutes` to 600, or of `auto_clockout.threshold_hours` to 0, is refused with 400. A PATCH of `roles` without rates, as the admin and as a manager, leaves the saved rates as they were.
- **Pay and personal data are fail-closed.**
  - **The rule.** Unless the request comes from a signed-in **admin**, the response leaves out every pay field. That covers managers, every kiosk and Cash endpoint, and any caller with no sign-in. Decide from the role the API's own auth dependency returns for this request, passed in explicitly, never from `audit.signed_in_as` (whose default is `"admin"`).
  - **What counts as pay:**
    - `hourly_rate` on roles, shifts and candidates;
    - wages;
    - payroll dollar totals;
    - vacation pay and `vacation_pay_percent`;
    - holiday pay dollars;
    - schedule labour cost and `full_cost`;
    - labour budgets and `employer_cost_percent`;
    - minimum-wage rates, and the `below_min_wage` and `no_rate` lists;
    - reminders with `pay=True` (`employment.py:65`);
    - payroll's `student_over_hours_weeks` and `excess_hours_weeks`;
    - every warning, note, flag or issue string that quotes a dollar amount or a rate, or says "No pay rate entered".

    Cash sheet amounts are **not** pay and are never stripped.
  - **How.** Build non-admin responses through the existing paths: `WeekPlan.hide_pay()` and `_quotes_pay` (`schedule.py:857-878`), `payroll.row_to_dict(show_pay=False)`, `payroll.build_summary(show_pay=False)`, the employee blanking (`admin.py:257-263`), the reminders filter and the candidates rate pop (`routes/schedule.py:176-178`). Then pass the result through one shared helper as a second net.
    - Mark pay fields on the response models with `Field(json_schema_extra={"x-pay": True})`, make them optional in OpenAPI, and leave the key out entirely when it's hidden.
    - `WeekPlan` keeps full `Employee` objects, with rates and vacation %, in `PlannedShift.employee` and `EmployeeRow.employee` even after `hide_pay()`, so never dump those.
  - **Writes.** A manager write that includes `hourly_rate`, `vacation_pay_percent` or `student` gets 403 `admin_only` with `field`. Managers can read `student`.
  - **Not on Cash.** The shared second-net helper never runs on `/api/v1/cash/*` responses: Cash amounts aren't pay.
  - **Test.** Call every `GET` as a manager (from a Full+Cash device) **and** as a Kiosk device with no sign-in. Add the responses to a punch, a batch, an undo and a version conflict. Assert that no `x-pay` key appears anywhere, and that no string containing `$` appears outside `/api/v1/cash/*`.
- **Idempotency**, for creates and actions that aren't safe to repeat.
  - **Which endpoints:** employee add, recorded shift add, import add-missing and confirm, scheduled shift create, move-to with duplicate, bulk copy, autofill, copy, template save, apply and rotation, needs fill, time-off create, season create, staffing slot and minimum create, and attendance add-worked. Each accepts an `Idempotency-Key` header (a UUID).
  - **Scope.** The store is `data/api/idempotency.json`, keyed by device id (or `"main"`), signed-in role (or `"none"`), method, path and key, together with a SHA-256 of the body, parsed and written back with sorted keys: Swift doesn't promise to encode the same body with its keys in the same order twice. A key used by another device or role is a different entry, so a manager never receives an admin's stored response.
  - **Where.** Do the lookup in the route's dependencies, after the gate, the permission check and the sign-in check, never in a middleware.
  - **Replays.** The same scope and body replays the stored response, with header `Idempotent-Replayed: true`. The same key with a different body gets 422 `idempotency_key_reused`, so after a `version_conflict` the app tries again with a new key.
  - **What is stored.** Only 2xx, and the action's own 400, 404 and 409; never 401, 403, 428, 429 or 5xx, and never request headers. Entries older than 24 h are pruned on each write.
  - **Punches** don't take this header: their `punch_id` is their key (section 5).
- **Shifts and storage weeks.**
  - Shift records include `week_key`, the start date of the storage week whose file holds them, and the client sends it back on updates and deletes (in the body, or in the query on a `DELETE`). A wrong `week_key` gets 404 `not_found`, never a write to a stray week folder.
  - Recorded shifts stay in their week file when edited, as today (`repo.update_shift`). Only scheduled shifts move between week files (`schedule.replace_shift`), and the response then carries the new `week_key`.
- **Audit.** Every API write is logged through `audit.log` as today.
  - The actor is `admin` or `manager`, resolved through `audit.signed_in_as`. The API's auth dependencies must set it, and must be `async def`, as in `deps.py:70-98`. Without a sign-in, the actor is `kiosk`.
  - The device name goes under `pc`, from `audit.from_pc`.
  - Add an `audit.via` ContextVar, set by a dependency on the `/api/v1` router, so every entry gets `"via": "api"`, including those that domain code writes itself. That dependency must be `async def` too: a plain `def` one runs in a worker thread, and its ContextVar change is lost (`deps.py:70-72`). Test that an API punch's entry, and a sweep entry written during an API request, both carry `"via": "api"`.

## 4. Change feed and the auto clock-out timer

### 4.1 Change feed

`GET /api/v1/changes?epoch=<e>&since=<seq>&wait=<0-25>` returns `{epoch, seq, areas: [...]}`. `areas` lists what changed after `since`, and the app sends back the `epoch` it got with that `seq`.
- **Answers**
  - The first call sends neither `epoch` nor `since`, and gets the current `seq` and `epoch`. The app makes it before it loads anything else, so it can't miss a change in between.
  - If `since` is sent and `epoch` is missing or isn't the current one (the server restarted, or a Cash restore started a new epoch), or `since` is ahead of the current `seq` or older than the last 1000 entries, it answers at once with `{epoch, seq, reset: true}`, and the app reloads everything. Such a request is never held.
  - Otherwise it answers at once if anything changed or if `wait=0`, and holds the request up to `wait` seconds if not.
- **Who.** Any approved device may call it.
- **Bumps.** Areas are bumped in `storage.write_json`, by file. Map file paths to areas in one place:

  | File | Areas |
  |---|---|
  | `employees.json` | `employees`, `reference`, `board` |
  | `admin.json` | `settings`, `reference`, `board` |
  | the holidays file | `holidays` |
  | `<year>/week-<d>/shifts.json` | `shifts:<d>`, `board` |
  | `<year>/week-<d>/adjustments.json` | `shifts:<d>` |
  | `<year>/week-<d>/schedule.json` | `schedule:<d>`, `board` |
  | `schedule_templates.json` | `templates` |
  | `business_hours.json` | `schedule_setup`, `board` |
  | staffing, availability and time-off files | `schedule_setup` |
  | a Cash day file | `cash:<business date>` |
  | Cash settings and names | `cash_settings` |
  | `data/api/review.json` | `review` |

  The README also says which screens reload on which areas. For example, the kiosk schedule reloads on `schedule:<d>`, `employees` (it shows names), `settings` and `schedule_setup`.
- **No bumps** come from `network.json`, `data/api/idempotency.json`, `data/api/punches.json`, `audit.log`, `data/https/` or backups.
- **Writes that bypass `write_json`.**
  - `cash._write_day` deletes a day file that has become empty, with `unlink` (`cash.py:131-136`), so bump `cash:<date>` there too.
  - A Cash backup restore (`cash_backup.restore_bytes`) swaps the folder, so after one, start a new `epoch`, which makes every app reload.
- **Threads.** Bumps happen in worker threads, so keep the counter and its log behind a `threading.Lock`. Make the endpoint an `async def` that checks the counter every 0.5 s with `await asyncio.sleep` (or is woken via `loop.call_soon_threadsafe`). It never touches storage while it waits, and never takes the write lock. At most 2 held requests per device; extras are answered at once. After an early answer with nothing new in it, the app waits 2 seconds before calling again, so it never spins.
- **The clock.** Changes caused only by the clock (midnight, a new pay week) don't appear in the feed. The app refreshes the board every minute and on those boundaries itself. Say so in the README.

### 4.2 Background auto clock-out

Today it runs only when certain pages load (`repo.sweep_and_open_shifts`, `repo.py:345`). Run it on a timer as well, so shifts close on time even when no browser has the board open.
- Start it as an asyncio task inside `main._serve`'s `serve_all()`, the loop both uvicorn servers share. Not as a thread: a thread can't take the asyncio write lock.
- Each tick runs `async with routes.network._one_save_at_a_time(): await asyncio.to_thread(repo.sweep_and_open_shifts)`. The first tick runs at start-up, then one every 60 s.
- Catch and print every exception, so the task never dies, and cancel it on shutdown.
- Put one tick in a function tests can await directly, e.g. `app/autoclose.py: async def sweep_tick()`.
- Update the "no background timer" notes in `models.py:276-279` and `repo.py:359`.

### 4.3 Locking for punches and sweeps

Today, board `GET`s sweep outside the write lock: every open web board polls `/kiosk/state` every 15 s, and `GET /admin`, `/admin/shifts`, attendance and the new kiosk board all sweep. `repo.clock_out` doesn't re-check that the shift is still open. Fix this:
- Add a module-level `threading.RLock` for sweeping. `repo.sweep_and_open_shifts` holds it around its reads and writes. Always take it before `storage.locked()`, never inside it.
- Each punch, single or batched, does its find-decide-write inside one short `with storage.locked():`, and its writes re-check under that lock that the shift is still in the state it read.
- The batch handler is a plain `def`, so it runs in a worker thread, and it holds the sweep lock from start to end. That is what makes "no auto clock-out runs between them" true; board GETs just wait.
- Never hold `storage.locked()` across a whole batch or across an `await`. The gate takes it on the event-loop thread for every LAN request, and it is per thread.
- Each punch request runs the sweep first, as of server now; a batch runs it once, at the start.

## 5. Kiosk API (any approved device, no user sign-in)

### 5.1 Reads

- **`GET /api/v1/time`** returns `{now, utc_offset_minutes, time_zone, today, cash_business_date}`.
  - `today` is the PC's calendar date, used for the kiosk's today and the schedule.
  - `cash_business_date` is `cash.business_today()`: before the Cash day cutoff (default 06:00), it is still yesterday.
  - `time_zone` is an IANA name only if one can be found without a new dependency, and null otherwise. The app never relies on it; it uses the offsets.
  - The app uses this endpoint to correct its own clock.
- **`GET /api/v1/reference`** returns, with no pay: `{business_name, week_start_weekday, pay_week: {weekday, start_time}, break_rule: {enabled, trigger_hours, minutes}, role_options: [{department, role_title}], department_colors: {name: index}, open_hours_set, admin_configured, manager_enabled}`. Devices with `cash` also get `cash_day_cutoff`.
- **`GET /api/v1/kiosk/board`.** Split `_board` (`kiosk.py:90-182`) into a data function, which this endpoint and the web board's formatter both use. Return raw values (ISO date-times with offset, hours as numbers), never `_board`'s display strings. The shape:
  - `departments: [{name, color_index, cards: [...]}]`, with one card per employee and role, exactly as `_board` builds them today. Each card has:
    - `employee_id`, `role_id`, `display_name` (always `Employee.short_name`), `role_title`, `department`;
    - `clocked_in`, `blocked` (a shift for another role is open), `since` (the open shift's clock-in on the `clocked_in` card, otherwise null);
    - `open_shift`: on the `clocked_in` card, the open shift in the shift shape below plus `scheduled_close`; null on every other card;
    - `scheduled_today: [{start, end, break_start, break_end}]`: today's published shifts for this card's role;
    - `week_shifts`: the employee's shifts this pay week, in any role, oldest first, each in the shift shape below with its own hours, plus `started_earlier` (true for an open shift that began before the pay week). **No weekly totals**: the web kiosk deliberately leaves them out (`kiosk.py:7-12`).
    - `upcoming_shifts: [{department, role_title, start, end, break_start, break_end}]`: the employee's published shifts for the next 7 days, in any role.

    `break_start` and `break_end` are null when no break is placed (`schedule.break_window`).
  - The fallback card for an open shift whose role was later removed from the employee, so they can still clock out. `open_shift` therefore carries `role_title` and `department`, plus `scheduled_close` (`repo.scheduled_close`, or null), so the app can explain an auto clock-out.
  - `dialog_rules`. Move the dialog's hard-coded checks into one Python function with named constants, and return the API's own limits: `max_future_seconds: 120`, `max_past_days: 7`, `short_shift_hours: 3`, `long_shift_hours: 24`, `past_warning_hours: 24`, `long_running_hours: 12`.
  - `clock_safety: {enabled, buffer_minutes}`.
  - `version`.

  The README lists each dialog check with its exact wording and threshold as the API applies it. The web's "more than 24 hours ahead" error and its 5-minute-ahead warning become one error for the app: more than 2 minutes ahead.
- **Kiosk responses use their own response models and never dump a model.** `Role` and `Shift` carry `hourly_rate`, and `Employee` carries personal data.
  - An employee is `{id, display_name}`.
  - A role is `{id, title, department}`.
  - A shift is `{id, week_key, employee_id, role_id, role_title, department, clock_in, clock_out, hours, auto_clocked_out}`.
  - Never phone, email, birth date, emergency contact, hire or end date, student flag or vacation %.
- **`GET /api/v1/kiosk/schedule?week=`** returns what `/schedule` shows: `{week_start, week_end, prev, next, this_week, published: bool, removed_count, departments, people: [{id, name}], days: [{date, open_hours_label, special_name, shifts: [{employee_id, name, open: bool, department, role_title, start, end, break_start, break_end, note, badge: "New"|"Changed"|null}]}]}`. `name` is `Employee.short_name` (the preferred name or first name, plus last initial), as `/schedule` shows it (`kiosk.py:240`), and empty for an open shift.

### 5.2 `POST /api/v1/kiosk/punches`

The body is `{punch_id: uuid, employee_id, action: "in"|"out", time, role_id (required for "in"), recorded_offline: bool}`.

**Explicit, never a toggle.** The web `/clock` toggle and its clock-safety behaviour (a second tap undoes or reopens) don't apply here; undo is its own endpoint (5.4).

**Bounds**, measured against server now when the punch arrives:
- A time up to 2 minutes ahead is recorded at server now.
- More than 2 minutes ahead: 400 `time_in_future`.
- More than 7 days back: 400 `too_old`.

**Overlap.** Shifts are half-open, `[clock_in, clock_out)`, and an open shift spans `[clock_in, ∞)`. An `"in"` exactly at another shift's clock-out is allowed; that's a role change.
- Check against the employee's non-voided shifts in **every week `repo._recent_week_keys` covers**, comparing real instants. A punch is at most 7 days old, and an edited recorded shift stays in its original week file, so a narrower window misses some.
- A lone `"in"`, with no `"out"` after it, counts as open, so any shift of theirs that starts after it is an overlap. (A batched pair is checked as a closed span; see 5.3.)
- Check on the `"out"` too: closing a shift may not make it cover another recorded shift.
- Test: with Sunday-start weeks, an offline `"in"` at Saturday 22:00 sent on Monday, after the employee worked Sunday 10:00–18:00 on the main PC, gets 409 `overlaps_shift`.

**An `"in"`.** Checks run in this order:
1. The employee exists: 404 `employee_not_found`.
2. They're active: 409 `employee_inactive`.
3. `role_id` was sent (400 `role_required`) and is one of their current roles (409 `role_not_held`).
4. The bounds.
5. No open shift exists now: 409 `already_clocked_in`, with the open shift.
6. No overlap: 409 `overlaps_shift`.

Then create the shift through `repo.clock_in`, with a new `opened_at` parameter instead of copying the code:
- With `recorded_offline: true`, `opened_at` is the **punch time**. So a closing time that passed after the punch still closes the shift at that closing time, as it would have on time.
- Otherwise `opened_at` is server now. This keeps the web's rule that a backdated tap isn't closed at a closing time already past (`models.py:135-140`).
- With `recorded_offline: true`, if the scheduled close after the punch time (`repo.scheduled_close` of the new shift) is already at or before server now, write the shift already closed at that close, with `auto_clocked_out = true`, in the same update. Answer `closed_at_closing_time` with the shift as stored. Otherwise the shift stays open.
- A late `"in"` with no `"out"` that is already past the auto clock-out threshold is closed by the sweep at server now, as today, and flagged `auto_clocked_out`; payroll already flags those. The threshold can't be replayed. Say so in the README.

**An `"out"`.** It closes the employee's non-voided shift whose span contains the punch time, whoever recorded the clock-in: the web kiosk, an admin or another device. Search every week `repo._recent_week_keys` covers. `role_id` is ignored, and inactive employees are processed normally. Because the sweep runs first (4.3), any open shift whose scheduled close has passed is already closed by the time the punch is looked at. Then:
- **Open:** close it at the punch time, and return `clocked_out`.
- **Auto-closed, with its `clock_out` after the punch time.** This is a late correction, when the shift isn't `edited` or `voided`, the punch isn't after its scheduled close, and the punch is within `threshold_hours` of `clock_in` (when the threshold is on). Then:
  - set `clock_out` to the punch time and recompute the hours;
  - set `auto_clocked_out = false`, leaving `edited` false;
  - audit it as "clock-out sent late from <device>";
  - return `clocked_out`.

  If any of those conditions fails, change nothing and return 409 `needs_review`.
- **Closed at closing time.** No shift contains the punch time, but the employee's latest non-voided shift before it was closed by the auto clock-out at its scheduled close: `auto_clocked_out` is set, `edited` isn't, and `clock_out` equals `repo.scheduled_close` of that shift. If the punch is at or after that clock-out, at most 6 hours after it (`LATE_OUT_HOURS`), and before the employee's next shift starts, change nothing and return 200 `closed_at_closing_time` with that shift. This is the usual answer to a tap-out after closing. It isn't a refusal, and it doesn't go on the review list. A punch more than 6 hours after that clock-out is more likely a missed clock-in, so it goes on to the rules below.
- **Already closed by a real clock-out:** 409 `already_clocked_out`. This covers a punch inside that shift. It also covers one at most 1 hour after its clock-out (`REPEAT_OUT_HOURS`), when no shift contains the punch and that shift is the employee's latest non-voided one before it. This is usually the same person tapping on two devices.
- **None of the above**
  - If the employee has an open shift that began after the punch time: 400 `out_before_in`.
  - Otherwise: 409 `not_clocked_in`.
- Overlaps get 409 `overlaps_shift`.

**The response** is `{result: "clocked_in"|"clocked_out"|"closed_at_closing_time"|"undone", duplicate: bool, shift, message}`. `undone` appears only when an undone punch is sent again (5.4). The message reads like "Sam clocked in at 3:02 pm". A punch that creates a shift answers 201; every other success answers 200.

**Storing punch ids**, so a punch can't be applied twice:
- New optional Shift fields, `in_punch_id` and `out_punch_id`, are written in the same `update_json` that applies the punch.
- Also keep `data/api/punches.json`: `{punch_id: {received_at, device_id, employee_id, action, time, recorded_offline, status, code, result, message, shift_id, week_key, wrote, late_correction}}`.
  - `wrote` is the `clock_in` or `clock_out` the punch actually stored, which can differ from `time`: for example, a time up to 2 minutes ahead is stored as now. Undo compares the shift with it.
  - `late_correction` is true for an `"out"` that corrected an auto clock-out.
  - A single punch writes this file after the shift, inside the same `storage.locked()`. Prune it after 30 days.
- **Punch ids are global.** The file is keyed by `punch_id` alone and records the device that sent it. A `punch_id` found on a shift or in the file is never applied again.
  - Sent again with the same employee, action and time (compared as an instant, to the second), it replays its stored answer with `duplicate: true` and the shift as it is now, whichever device sends it. A device that was removed and paired again can therefore resend its queue safely.
  - Sent with anything different, it gets 409 `punch_id_reused`.
  - Only undo checks the device.

**Final and retryable answers.**
- **Final, stored under the `punch_id` and replayed:** successes, plus `already_clocked_in`, `already_clocked_out`, `not_clocked_in`, `needs_review`, `too_old`, `time_in_future`, `overlaps_shift`, `employee_inactive`, `employee_not_found`, `role_not_held`, `role_required` and `out_before_in`.
- **Final but not stored:** `punch_id_reused`, `invalid_request` and `offset_required`. The app drops such a punch from its queue and keeps it on a local "not sent" list the device shows. It never retries it.
- **Retried:** 401, 403, 429, 5xx and network failures aren't stored, and the app retries them. For a whole batch, `too_many_punches`, 408 and 413 mean "split the batch and resend".
- The README lists every punch code and what the app does with it.

**Nothing offline is lost.** Every punch answered `needs_review`, and every `recorded_offline` punch refused with a stored final code, goes on the review list (5.5). So does an offline pair longer than the auto clock-out limit (5.3). A duplicate never adds a second item.

**Audit.** Every API punch records `recorded_offline`, the punch time, the time it was received, and the device.

### 5.3 `POST /api/v1/kiosk/punches/batch`

This is for punches saved while offline.
- **The body** is `{punches: [...]}`, at most 100 items; more gets 400 `too_many_punches`. The app sends its queue oldest first, in batches of at most 50, and never splits an employee's `"in"` from the `"out"` after it. The README tells the app to send queued punches only through the batch.
- **Each item is checked on its own.** A bad item gets its own error, never a 422 for the whole batch.
- **An unexpected failure stays with its employee.** The item gets `status: 500` with `server_error`. That employee's later punches in the batch aren't tried and get the same, so an "out" is never applied without its "in". Everyone else's punches carry on. The app keeps the failed punches queued, and never lets one employee's hold back another's.
- **Repeats first.** A punch already on a shift or in `punches.json` gets its replay (5.2) and is set aside before anything is sorted or paired. This is the everyday case of a clock-in whose reply was lost: the batch holds that "in" again plus a new "out", and the "out" must close the shift the server already has.
- **Order.** The server sorts the remaining punches by UTC instant. For one employee at the same instant, an `"out"` goes before an `"in"`. Otherwise the original order is kept (a stable sort).
- **Pairs.** After sorting, an employee's `"in"` whose very next punch from that employee is an `"out"` is applied as one closed shift, `[in, out)`. The span ends at the shift's scheduled close instead, if that comes first.
  - Run checks 1–4 on the `"in"`.
  - Then run `already_clocked_in` and the overlap check against that closed span, not with the `"in"` treated as open. A shift that starts at or after the end of the span doesn't refuse it, even if it's still open. An open shift that began before the end of the span does (`already_clocked_in`), and so does a closed shift that overlaps the span (`overlaps_shift`).
  - The closing-time rule still applies: if the out is after the shift's scheduled close, the shift closes there, with `auto_clocked_out`, and the `"out"` answers `closed_at_closing_time`. If the out is more than 6 hours after that close, the `"in"` is stored and answered as a lone offline `"in"`, and the `"out"` is then handled on its own under 5.2.
  - Write it in one `update_json`, with `opened_at` set to the in time and both `in_punch_id` and `out_punch_id`, as `repo.add_shift` does, but without its open-shift refusal.
  - Each of the two punches still gets its own result.
  - If the `"in"` is refused, the `"out"` is then handled on its own under 5.2. It may close a shift that is already open, as it should.
  - If the auto clock-out limit is on and the stored shift is longer than `threshold_hours`, it keeps its real times and also goes on the review list as `long_offline_pair`. Online, it would have been closed automatically and flagged.
  - A lone `"in"` or `"out"` follows the rules in 5.2.
- **No sweep in between.** The batch runs under the sweep lock (4.3), so a pair from more than 24 h ago becomes one closed shift with the real times.
- **Keep it short.** A batch holds the global write lock and the sweep lock for its whole run, so every save and every sweeping GET on every PC waits for it. It writes `punches.json` and `review.json` once, after its last punch. Each applied punch is already recorded on its shift by `in_punch_id` and `out_punch_id`, and a refused one changed nothing, so a crash mid-batch is safe to resend. Audit stays one entry per punch.
- **The answer** is 200 `{results: [{punch_id, status, duplicate, result?, shift?, message?, error?}]}`, in the original order. `status` is the HTTP status the single endpoint would have answered, and `error` is the inner object of the error envelope.
- **Repeats.** If the same `punch_id` appears twice in one batch, it is processed once, and the second copy gets `duplicate: true`.

### 5.4 `POST /api/v1/kiosk/punches/{punch_id}/undo`

This is for a mistaken tap.
- **The window** is measured as the web measures it: from the punch's time to server now (`timeutil.elapsed`), within `clock_safety.buffer_minutes`. With clock safety turned off, the answer is 409 `undo_off`, as the web has no undo then either.
- **The shift must be unchanged**: its `clock_in` and `clock_out` still match the punch's `wrote`, and it isn't voided or edited. Compare those fields, not a stored version.
- **The answer** is 200 `{result: "undone", shift: <the shift, or null if it was deleted>, message}`.
- **Undoing an `"in"`** deletes the shift, as the web does, audited as `clock_in_cancelled`.
- **Undoing an `"out"`** reopens the shift (`clock_out_undone`). It is refused if the employee has another open shift or any shift starting after that clock-out, or if the out was a late correction of an auto clock-out.
- **Refusals.** Each is 409 `undo_unavailable` with `details.reason` (`too_late`, `shift_changed`, `other_shift`, `late_correction`). An unknown punch gets 404 `punch_not_found`. Only the device that sent the punch can undo it (403 `not_your_punch`).
- **Repeats.** Undo is idempotent: a repeat returns the first answer. An undone punch stays in `punches.json` with status `undone`. Sent again, it is never applied: it answers 200 with `result: "undone"`, `duplicate: true` and the shift as it is now, or null.

### 5.5 The review list

- **Where.** `data/api/review.json`, documented in datainfo. Each item is `{id, kind: "late_out_after_edit"|"offline_punch_refused"|"long_offline_pair", punch_id, employee_id, shift_id?, week_key?, action, time, device, code, created}`.
  `late_out_after_edit` is used for every `needs_review` answer. A `long_offline_pair` item carries the `"out"` punch's id, action and time, the stored shift, and `code: "long_offline_pair"`.
- **Where it shows.** On the web admin home (`/admin`, as a new warning box in `admin_home.html`), and in `GET /api/v1/admin/home` as `review`.
- **Dismissing.** Each item can be dismissed by a manager or the admin: `POST /api/v1/admin/review/{id}/dismiss` in the app, and a form post to `/admin/review/dismiss` on the web. Both are audited.
- **Fixing.** Dismissing changes no shift; the admin fixes shifts on the Shifts page.
- **Ageing.** Items older than 60 days drop off, and changes bump `review`.

## 6. Admin API (device with `admin`, signed-in manager or admin)

Cover **every feature of the web admin**. The web routes are the checklist, and every one must have a JSON equivalent, with managers allowed exactly what they're allowed today. Admin-only stays admin-only:
- Settings and passwords;
- CSV import;
- the payroll CSV;
- labour budgets and employer cost;
- saving the Cash settings, which lives in the Cash API (section 7).

Before you write the step-4 code, put the full method + path list for steps 4–8, with one line per endpoint, in `docs/apple-api/ENDPOINTS.md`. Commit it and tell the user, because the Apple app can start its admin screens from it.

- **Home** (`GET /admin`). The warnings, reminders and counts that page computes, moved into one helper both pages use, plus `review`.
- **Employees** (`/admin/employees*`)
  - List, get, create, PATCH, and set active. Setting someone inactive can also release their future draft shifts, as `POST /admin/schedule/employee/release` does.
  - Every field from `app/models.py`, employment details included (`app/employment.py`).
  - List and get also return:
    - `service_label`;
    - `reminders` (the pay ones admin-only);
    - `min_wage_today` (admin only);
    - `schedule_problems`: the future scheduled shifts that no longer work for that employee, and why (`schedule_changes.employee_problems`).
  - A PATCH that renames a role's department or title calls `schedule_changes.rename_role`, as the web does.
  - Pay fields stay admin-only (`_keep_rates`, `admin.py:324-328`).
- **Recorded shifts** (`/admin/shifts*`)
  - One week: the per-employee summary and every shift, voided ones included, with breaks and flags.
  - Add a past shift.
  - Edit a shift: clock-in and clock-out, setting it back to still open, and the break override.
  - Void and restore.
- **CSV shift import**, admin only.
  - Upload (multipart) and preview: returns a token, the rows, and the missing employees and roles.
  - Add the missing ones.
  - Confirm.
  - Use the existing token flow in `app/shift_import.py` (in memory, 1 h, at most 5). Note in the README that a restart loses a token.
- **Payroll** (`/admin/payroll*`)
  - **The preview, by employee, pay week and role, with flags and ESA warnings.** It also returns `period_label`, `alignment_note`, the holidays in the period, `pay_week_text`, `has_schedule` and `scheduled_total`. Each employee gets `scheduled_hours` and `hours_variance`. Totals are `regular_hours`, `overtime_hours`, `open_shifts` and `auto_closed`; the admin also gets `total_pay`, `holiday_total` and `vacation_pay`. Managers get hours only.
  - **The period quick picks.**
  - **The CSV export**, admin only, as the same bytes the web sends.
  - **The data behind the printable summary**, from `payroll.build_summary`. The app lays it out and prints it itself.
- **Holiday pay** (`/admin/holiday*`)
  - The holiday picks.
  - For a date: `holiday_name`, `policy_enabled`, `window_label`, the rows, the totals, the ineligible employee ids with their version, and `around`. For each employee, `around` gives their last scheduled shift before the holiday and the first after it, each marked worked or not (`attendance.around_holiday`).
  - Saving eligibility takes `{holiday, ineligible: [ids], version}`. Managers can save it, as today.
- **Schedule editing** (`app/routes/schedule.py`)
  - **The week:** `status`, `version`, `week_start` and `week_end`, `changed_count`, `removed_count`.
    - `totals`: hours and overtime hours; cost, full cost and `budget_lines` for the admin only.
    - `blocking_count`, `warning_count`, `issues: [{level, where, text}]`, `needed_total`, `missing_total`, `unplanned_breaks`.
    - `departments`, with colour index.
    - `rows: [{employee_id, name, department, departments, hours, overtime_hours, warnings, shift_ids_by_day}]`.
    - `open_shift_ids`.
    - `days: [{date, open_label, open, close, holiday, hours, open_count, shift_count, window_start, window_end, coverage[], needed[], needs: [{role, count, filled, missing}], gaps[]}]`.
    - `shifts: [{id, week_key, version, series, employee_id, name, department, role_title, start, end, break_minutes, break_start, paid_hours, overtime_hours, holiday_hours, note, changed, blocking[], warnings[], notes[]}]`.

    Much of this comes from dataclass `@property` values that `asdict()` drops, so build it on purpose.
  - **The day timeline** uses the same day shape, with the ±1 h padding.
  - **The month** returns its weeks plus `month_hours` and `month_open`, and `month_cost` for the admin.
  - **The overview** returns 8 week summaries plus pending time off, `published_conflicts`, and the late and no-show counts.
  - **Shift work:**
    - candidates, "who can work it", best first;
    - create and update, including several days at once, repeating weekly, and series edits ("this one", "this and later");
    - move (change times), move-to (another day or person, optionally duplicating), swap, and delete (one or following);
    - bulk actions.
  - **Week actions:** publish (refused while there are blocking conflicts, as on the web), unpublish, autofill and its undo, plan breaks, copy forward, restore the previous draft, fill needs.
  - **Other features:** release an employee, history (the published versions and the changes between them), the print data, and templates (list, get, save from a week, update, delete, apply, rotation).
  - **The default break** moves out of JS: when a create omits `break_minutes`, the server applies the web UI's default.
  - **Times.** The app has its own time typing, so the API accepts only canonical times. Rounding to 15 minutes is the client's job, but the server still enforces whatever it enforces today.
- **Schedule setup** (`app/routes/schedule_setup.py`, `app/routes/attendance.py`)
  - **Staffing needs**: slots and hourly minimums, the weekday previews (`staffing.preview`) and the role options. A need's start and end are each `{kind: "time"|"open"|"close", time: "HH:MM" (time only), offset_minutes: -720..720 (open and close only)}`, mapped to and from the stored strings (`"16:00"`, `"open"`, `"close+30"`). `counts` is 7 integers, Monday first, whatever the week start.
  - **Labour budgets and employer cost**, admin only.
  - **Open hours**: the regular week, seasons, holiday and special dates, and the calendar data for a year or a month.
  - **Availability**, with target and max hours.
  - **Time off**: create, update, delete, and set status.
  - **Attendance**: the week data, add-worked (idempotent), use-scheduled-end, absences, and the thresholds.
- **Settings**, admin only
  - Everything on `/admin/settings`, as GET and PATCH (section 3 says what the resource covers). The GET also returns `manager_enabled`.
  - Changing the admin password, and setting, changing or turning off the manager password.
  - **Changing the week start.** Changing `overtime.week_start_weekday` (the web form's `ot_week_start_weekday`) misaligns the existing week folders: see `repo.find_misaligned_week_folders`, and `tools/rebucket_weeks.py` for the fix, as `admin_home.html:63` and README.md:532 say. The mention of `migrate_weeks.py` in `repo.py:295` is out of date. Return 409 `confirm_required` unless the request sends `confirm: true`, and describe the effect in `message`.

## 7. Cash API (device with `cash`)

Follow the rules the Cash pages follow on the main PC today (`app/routes/cash.py`).

The rules below are fixed. Of the paths, only `GET /api/v1/cash/days/{date}` and `PATCH /api/v1/cash/settings` are. Design the others, with their request and response shapes, in `ENDPOINTS.md` before step 4, because the Apple app needs them written down. Keep the names the Cash pages use today: `date`, `drawer`, `id`, `form`, `rev`, `new_date` and `reason` in requests; `rev`, `errors`, `view`, `status`, `saved_at` and `float_text` in responses.

- **Without sign-in:**
  - **Reads:**
    - `GET /api/v1/cash/days/{date}`: the home cards (`cash.home_cards`), `business_today` and the drawer tabs with their statuses.
    - For a drawer, the float sheet and the count sheet. Each is the saved sheet, or else the blank one the web page would build, with its snapshot, form, view, `rev`, steps, log, name suggestions and terminal limits. When `keep_records` is off, it's the calculator sheet.
    - A shift change count.
    - The count's print data: view, lines, tender items and log.
  - **Writes:**
    - the float: save and move;
    - the count: calculate, save, finalize and move;
    - shift change counts: new, save, finalize and delete.
- **Sign-in needed** (401 `signed_out` without one, never a redirect): reopening a final count or a signed-off shift change count, the daily summary, history, and the history CSV.
- **The cash settings** (drawers, tenders, categories, denominations, `keep_records`) can be read with the `cash` permission. Reading them is a deliberate relaxation, since today's settings page needs the admin. Note it in the README.
  - Saving them is `PATCH /api/v1/cash/settings`, with the same version rules as other resources. It needs a signed-in admin on a device with `cash`; a manager gets 403 `admin_only`.
  - It isn't under `/api/v1/admin/`, so a Full device without `cash` can't reach it.
- **Saves keep today's shape.**
  - Unreadable input gets 200 with per-field `errors` and `view`.
  - A stale `rev` gets 409 `version_conflict`, and a write to a final sheet gets 409 `sheet_final`.
  - When `keep_records` is off, the record endpoints return 409 `records_off`, and only calculate works.
  - Keep the autosave semantics: the whole form is sent each time, and the server returns its computed `view`. The cash `rev` is the cash sheets' version.
  - Finalizing a count or a shift change count also makes the Cash backup the web makes (see the ground rules).
- **Cash backups** (export to a folder, download, restore, back up now) stay main-PC-only, with no API.

## 8. Schema and docs

- **Models.** Every `/api/v1` endpoint gets pydantic request and response models, so FastAPI's OpenAPI schema is complete.
- **The schema file.** Keep `/docs` and `/openapi.json` turned off in the shipped app.
  - Add `tools/export_api_schema.py`. It points `paths.app_base_dir` at a temporary folder **before** importing `app.main`, because importing it runs `create_app()`, which writes `data/` and `secret.json`.
  - It calls `app.openapi()`, keeps only the `/api/v1` paths and the schemas they use, and writes `docs/apple-api/openapi.json` with `sort_keys=True`, `indent=2` and `\n` newlines.
  - Add a test, using the `data_dir` fixture, that fails if the committed file is out of date. It compares parsed JSON, not bytes, so a CRLF checkout passes.
  - Regenerate the file in every step. After the suite runs, the repo has no new files under `data/`.
- **`docs/apple-api/README.md`**, the guide for the Apple developer:
  - onboarding, certificates (1.5) and Bonjour;
  - devices and permissions;
  - sign-in and `X-Background`;
  - the time format;
  - the error table, with which codes to retry;
  - versions and PATCH;
  - idempotency;
  - punches: the offline batch, late outs, undo and the review list;
  - the dialog checks;
  - the change-feed area table;
  - pay privacy;
  - the Cash rules;
  - a short `curl` example per area;
  - "Deviations".
- **`docs/apple-api/PROGRESS.md`**: what's done, what's next, and open questions. Update it in every commit.
- **The main README** gets a section for the user, in plain words, step by step:
  - rebuilding and installing the `.exe`;
  - turning on Other PCs;
  - the firewall rules, TCP and the new UDP 5353;
  - approving the shop iPad as **Kiosk** and a Mac as **Full** (plus **Cash** if wanted);
  - changing a device's permissions later.

## Order of work

1. **Foundations**
   - Pin `httpx`, and run the existing suite before changing anything else.
   - The `app/api/` package, the error envelope and the JSON gate.
   - The device header, permissions and the Other PCs page changes.
   - Onboarding, `info`, `time`, `reference` and sign-in.
   - The shared helpers every endpoint uses: the pay filter, the version check (428/409), the PATCH merge, `Idempotency-Key`, and the `via: api` audit context.
   - HMAC versions.
   - The schema export and its test.
2. **The kiosk**: board, staff schedule, punches, batch, undo, the review list, the sweep lock and the background timer.
3. **The change feed** and Bonjour. **Tell the user**, because the Apple app can test the kiosk against it.
4. Write `ENDPOINTS.md` for steps 4–8, with the Cash shapes (section 7), and tell the user. Then: employees, recorded shifts, CSV import, settings and passwords, and home.
5. Schedule editing and templates.
6. Schedule setup and attendance.
7. Payroll and holiday pay.
8. Cash.
9. The final docs and README section, and a full test run. If this machine isn't Windows, ask the user to run the suite and build the `.exe` on Windows too.

Each step ends with the full test run, a regenerated `openapi.json`, that step's README section, an updated `PROGRESS.md` and a commit. Do one step per session, then stop and report; a new session continues from `CONTRACT.md` and `PROGRESS.md`. If your context runs low partway through a step, commit what passes, write in `PROGRESS.md` where you stopped, and report.

## Tests you must add, at a minimum

- **The gate:** every refusal on `/api/` is JSON, with the codes in 1.1. The web keeps today's responses. A header-only device works after an IP change and after the touch interval.
- **Onboarding:**
  - request, approve, then `me`;
  - an `already_approved` key; a removed device gets `device_not_approved`;
  - a Safari `/device` visit doesn't replace the app's code;
  - the per-IP limits and the 20-code cap;
  - the name-sanitizing case.
- **Permissions:**
  - the allowlist, for Kiosk, Kiosk+Cash, Full and Full+Cash;
  - web `/admin` blocked for Kiosk;
  - web `/cash` and `/passes` still main-PC-only;
  - a permission change takes effect on the next request;
  - a session from another device counts as signed out.
- **Sign-in:** `signed_out`, `admin_only`, 429 with `retry_after_seconds`, and `admin_not_set_up`. `changes` and `X-Background` don't extend a session. Signing out while a `changes` request is held leaves the user signed out (run both at once with `httpx.ASGITransport`, as `tests/test_multi_pc_edits.py:72` does).
- **Times:** `Z` and other offsets are converted, the repeated DST hour gets the right fold (with the `toronto` fixture), and a missing offset gets 422. Fractions of a second are dropped, and never sent.
- **Punches:**
  - punch_id replay and reuse;
  - explicit actions;
  - every error code in 5.2;
  - a late `"out"` correcting an auto clock-out; `needs_review` when the shift was edited;
  - a shift closed by `sweep_tick()` at closing time, then an offline `"out"` within 6 hours after it, gets 200 `closed_at_closing_time` and creates no review item;
  - an offline `"in"` at 22:00 that arrives at 02:00, with a 01:00 scheduled close, is stored closed at 01:00 and answered `closed_at_closing_time`;
  - a queued Monday 09:00 `"in"` and 17:00 `"out"`, sent on Tuesday while the employee has been clocked in on the main PC since 09:00, make one closed Monday shift and leave Tuesday's open;
  - the Saturday-22:00 overlap case in 5.2;
  - a removed and re-paired device resending its queue gets only `duplicate: true` answers;
  - an `"in"` exactly at another shift's clock-out is allowed;
  - an `"out"` that would cover another shift is refused;
  - an inactive employee's `"out"` still closes the shift;
  - an `"in"` the server already has, sent again in a batch with a new `"out"`: the `"in"` answers `duplicate: true`, the `"out"` closes that same shift, and there is one shift;
  - an `"out"` 15 seconds after a real clock-out gets `already_clocked_out`; one 2 hours after gets `not_clocked_in`;
  - a shift auto-closed on Monday night, then an offline `"out"` on Thursday with no `"in"`, gets `not_clocked_in` and reaches the review list;
  - an offline pair inside a shift that is open on the main PC: the `"in"` gets `already_clocked_in`, and the `"out"` closes the open shift;
  - an offline pair with an `"out"` days after the scheduled close: the shift is stored closed at that close, and the `"out"` gets `not_clocked_in`;
  - an offline pair longer than `threshold_hours`, with no closing times set, keeps its real times and reaches the review list;
  - an unexpected error on one employee's punch gives 500 for it and for that employee's later punches, and everyone else's are applied;
  - an undone punch sent again answers `undone` and changes nothing;
  - a batch whose `"in"` and `"out"` are older than the threshold makes one shift with the real times, even while a board GET is sweeping;
  - one bad item in a batch doesn't stop the rest;
  - undo inside and outside the window, with clock safety off, after a role change, and from the wrong device;
  - refused offline punches reach the review list.
- **The timer:** one `sweep_tick()` closes a shift that's due.
- **Versions and PATCH:** 428 and 409 on every editable resource; a stale week version gets 409 on a week operation; the Settings PATCH case; every Settings limit in the ground rules; `roles` sent without rates, as the admin and as a manager. A series edit through the API can be undone with "restore the previous draft".
- **Pay privacy:** the walk as a manager and as a Kiosk device with no sign-in, including POST and 409 bodies; manager writes with pay fields refused.
- **Idempotency:** a replay, also with the body's keys in another order; a different body; another device or role making a separate entry.
- **The change feed:** areas per file, `reset`, a long-poll woken by a write, and no bump from `network.json`.
- **Cash:**
  - counting with no sign-in on a Cash device;
  - reopen, summary and history need sign-in;
  - `records_off`, `sheet_final` and `rev` conflicts;
  - Kiosk+Cash sign-in, with admin still blocked;
  - finalizing through the API makes a Cash backup.
- **The schema:** the OpenAPI file is up to date.
- **The existing suite** passes, with no test file edited.

## When you finish

Report to the user:
1. what was built,
2. every deviation from this contract and why,
3. anything left out,
4. how to build and install the new `.exe` on the main PC and set up the firewall.

Don't push until the user says so. Once it's pushed, the Apple app's repo takes `docs/apple-api/` as its contract.
