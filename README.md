# Employee Shift Tracker

A small, self-contained shift / hours tracker for a single small business in
Ontario, Canada. It runs as **one Windows `.exe`** (no Python, Node, or other
runtime needed on the machine that runs it — only a web browser). On launch it
starts a local web server and opens your default browser to a kiosk where
employees clock in and out by tapping their name. An admin panel handles
employees, pay rates, shift corrections, Ontario payroll settings, and CSV
payroll export.

> **Disclaimer:** the payroll calculations are **configurable estimates to help
> with bookkeeping, not legal or payroll advice.** Always verify against the
> current [Ontario Employment Standards Act](https://www.ontario.ca/document/your-guide-employment-standards-act-0).

---

## Features

- **Kiosk (no login):** dashboard is sectioned by department; each employee gets
  one tappable card per role they hold (a cashier who's also a bartender gets a
  card in both Bowling and Restaurant). Cards stay in name order; clocked-in
  cards turn green. A live clock and a "Find your name" search sit on top.
  Tap a card → confirm dialog with an **editable** date+time (defaults to the
  exact time the dialog opened) → clock in or out.
- **Roles per employee:** one employee can hold several roles, each with its
  own department and hourly rate. Each shift snapshots which role was worked so
  a later rate change never rewrites past pay.
- **Human-readable storage:** plain JSON under `/data`, usable without the app.
  Employee names live **only** in `employees.json`; shift files store IDs only.
- **Atomic, serialized writes** (temp file + `os.replace` under a lock) so
  simultaneous clock-ins can't corrupt a file.
- **Admin panel (password-protected, bcrypt):** manage employees, roles &
  rates, view and correct shifts, flag open (no clock-out) shifts.
- **Manager login (hours only):** the admin turns on one shared manager
  password in Settings. Managers sign in on the same login page (choose
  *Manager*) and can use Employees, Schedule, Shifts, Payroll hours and Holiday
  hours, but never see pay rates, wages, labour costs or budgets, and can't
  open Settings, import shifts or download the payroll CSV. Rates are stripped
  on the server, not just hidden. Roles a manager adds have no rate until the
  admin sets one (the admin home page lists them). Changing or turning off the
  manager password signs managers out straight away.
- **Employment details** (Employees > Edit > Employment details, all
  optional): hire date, last day, date of birth, phone, email, emergency
  contact, and whether they signed an agreement to work over 48 hours a week.
  The list shows length of service. The Employees page and the admin home list
  reminders: 5 years of service with vacation pay still under 6%, a student
  who turned 18, and a last day coming up or passed (final pay is due within 7
  days or on the next pay day). No shift can be scheduled or assigned after
  someone's last day; ones already there show as conflicts.
- **Salaried employees** (Employees > Salaried employees): people who don't
  clock in are paid a fixed number of hours every pay week, per position, from
  the pay week you choose until you stop them. Payroll adds them as regular
  hours for each pay week that starts in the period; the print summary and the
  CSV list them in a section of their own. Changes never touch the weeks before
  them. A new pay rate applies from the current pay week (one entered for the
  first time also fills in the weeks before). They have no kiosk card for that
  position. If they also have shifts in the same week, payroll flags it in case
  the hours are counted twice. A public holiday is covered by their fixed hours,
  so they get no holiday pay on top.
- **Soft deletes (nothing is lost):** employees are *deactivated* (hidden from
  the kiosk, kept for history) rather than deleted; shifts are *voided* (kept
  on disk, excluded from payroll, restorable) rather than removed. Both are
  audit-logged and reversible.
- **Automatic clock-out (configurable):** a shift left open past a threshold
  (default 24h) is closed automatically (the app checks every minute while it's
  running), and flagged on the Shifts page so the real end time can be
  corrected. Shifts whose times or break were changed by hand are flagged
  there too ("edited").
- **Breaks without clocking out:** someone clocked in taps their name on the
  kiosk, then "Take a break", and picks 15 to 90 minutes in steps of 15. The
  card shows when they're back; the break ends by itself, with nothing to tap.
  Until they clock out it can be changed or removed the same way, and a
  forgotten one added. Breaks are unpaid: payroll, the Shifts page and
  Attendance take them off the shift's hours, in place of the automatic break
  deduction.
- **Ontario payroll settings (all editable):** unpaid break deduction, weekly
  overtime (>44h at 1.5×), and minimum wage.
- **Minimum wage history** (Settings): general and student rates, each with the
  date it takes effect. Every shift is checked against the rate in effect on
  the day it was worked, so a new rate never re-flags older shifts. Ontario's
  Oct 1, 2025 and Oct 1, 2026 rates are built in; add new ones as announced.
- **Student minimum wage:** tick "Student (under 18)" on an employee to check
  their shifts against the student rate. A student paid at the student rate
  who works over 28 hours in a pay week is flagged (the general rate applies
  during the school year).
- **Vacation pay accrual:** per-employee percent (ESA minimum 4%, 6% after
  5 years — set per employee), shown as its own column in payroll.
- **Public holiday pay calculator:** the ESA formula (regular wages in the 4
  work weeks before the week with the holiday, + vacation pay, ÷ 20) for any
  chosen holiday date. Eligibility is left to the operator.
- **Compliance flags in payroll:** auto-closed shifts ("verify times"), shifts
  under 3 hours (ESA three-hour rule may apply), open shifts excluded, shifts
  paid below the minimum wage on their date, and ESA rest rules: under 8 hours
  off between shifts (when the two total over 13 hours), no 11 hours off in a
  row in a day (days run from the pay-week start time), no 24 hours off in a
  pay week (nor 48 over two weeks), and over 48 hours in a pay week for
  someone without a signed excess-hours agreement. Flagged in the preview, the
  CSV and the printable summary; nothing is changed automatically. The 48-hour
  check also warns on the schedule and in "who can work it".
- **CSV payroll export** for any period, down to the minute (e.g. Saturday
  6:00 AM to Saturday 6:00 AM), with quick picks for this / last pay week.
  Hours are split into regular, overtime and holiday, per employee and again
  per position (each position keeps its own pay rate). The payroll page shows
  the same breakdown under anyone who worked more than one position.
- **Business name** (Settings): shown in the page header, the payroll summary
  and the printed schedule. Saved in the local data, not in the code.
- **Pay week** (Settings): the weekday and time each pay week starts. Payroll
  periods, the weekly overtime threshold, holiday-pay windows and the kiosk's
  "this week" all use it; a shift counts in the week of its clock-in.
- **Scheduled automatic clock-out** (Settings): a closing time per day (times
  before noon mean after midnight). Shifts still open are closed at exactly
  that time and flagged for review; the hours-based safety net remains.
- **Open hours** (Admin > Schedule > Open hours): a regular week, **seasons**
  that replace it between two dates (e.g. summer hours), and per-date settings
  for Ontario's **public holidays** and the business's own **special dates**
  (Christmas Eve, events): normal hours, closed, or custom hours, and which
  weekday's staffing to use ("staff Family Day like a Saturday"). Shown on a
  calendar. Kept separate from the automatic clock-out time; they lay out the
  schedule and staffing needs and don't affect clocking or payroll. Each day
  has a **Closed** box and **Copy to…** other days (all, Mon–Fri, Sat–Sun); a
  season can start from the regular week, and a date's Custom hours start from
  its normal hours.
- **Quick time entry**: every schedule time field takes a typed time (`4`,
  `4:30p`, `1630`, `noon`) or one picked from a list, rounded to 15 minutes. An
  end time's list starts after the start and shows the length ("10:00 PM ·
  6h"), and a bare `11` after a 4 PM start means 11 PM. Arrow keys step 15
  minutes. Actual clock-in/out times aren't rounded.
- **Staffing needs** (Admin > Schedule > Staffing needs): the standard shifts
  and how many people each needs on each weekday, with times that can follow
  opening or closing ("6p to closing + 30m") so season and holiday hours move
  them; plus **hourly minimums** per role (a check only). The week, day and
  month views show how many places are filled, the day timeline shows people
  needed against people on shift, and one click adds open shifts for every
  unfilled place, ready to assign.
- **Availability & time off** (Admin > Schedule > Availability): each person's
  usual availability per weekday (any time, not available, or between set
  times), the most hours they want a week, and their time off (whole or part
  days; approved, pending or denied), all entered by an admin. A shift during
  approved time off blocks publishing; pending time off, shifts outside
  someone's availability and weeks over their max are warnings. Copy forward,
  copying a week on the month view, templates, paste and copy a day leave a
  shift open rather than assign someone on approved time off.
- **"Who can work it"**: the shift dialog lists everyone who holds the role,
  best first: those free, with the fewest warnings (outside availability,
  overtime, student 28h, max hours, rest rules), then the fewest hours that
  week, then the lowest rate. One click picks them.
- **Quick fill** (shift dialog, week and day views): a row of one-click picks
  that fill in the role, start, end and break, so adding a shift is: click
  the day, click a pick, save. It offers that day's standard shifts from
  Staffing needs ("Server 4p–11p", with "2 needed" on those not yet
  covered, which come first), and for a person only roles they hold. For a
  person it also offers their own recent shifts: "Same as last Fri" (the same
  weekday a week before) and their "Last shift" in the 4 weeks before, with
  its break. A standard shift gets the automatic break from the break rule;
  one that starts after midnight ("Cook 1a–2a (after midnight)") moves the
  date to that morning. The picks follow the date and person chosen;
  clicking one never saves.
- **Auto-fill** (week view): assigns the week's open shifts, earliest first,
  to the top of each one's "who can work it" list, optionally creating open
  shifts for unfilled staffing needs first. By default it only assigns someone
  with no warnings and leaves the rest open for you; it can be told to accept
  warnings. It's a draft (nothing is published) and **Undo auto-fill** makes
  those shifts open again.
- **Break times** (Plan breaks, on the week and day views): picks when each
  scheduled break is taken, in quarter hours, not in the first or last hour of
  the shift and with at most 5 hours worked before it. Breaks in the same role
  are staggered so the hourly minimums stay met, and go in the quietest part
  of the shift. If a role only has one person on, their break leaves it short
  whatever time it goes; Plan breaks lists those so you can add someone or
  shorten the minimum. The staffing check counts people on break as off the
  floor and names them. A break time can also be set in the shift dialog; it
  moves with the shift, is kept by templates and copy forward, shows on the day
  timeline and the printed schedule, and staff see it on the kiosk. "Keep
  times already set" only fills in the missing ones, and Undo takes a run back.
- **Weekly labour budgets** (Staffing needs page): a budget per department,
  compared with the estimated full labour cost (wages, plus vacation pay, plus
  an employer-costs % for CPP/EI/EHT); the week view warns when over and the
  month and overview pages flag those weeks. Shifts under three hours are
  costed as three (ESA three-hour rule).
- **Overview** (Schedule > Overview): the next 8 weeks at a glance (status,
  hours, labour cost, unfilled needs, open shifts, problems), plus what needs
  attention now: next week unpublished, this week's no-shows, pending time off,
  and published shifts that no longer work.
- **Coming up: next 7 days** (admin home page, for admins and managers): the
  gaps in the draft schedule for today and the 6 days after, so they're
  noticed before the day without opening the schedule. Only days with a gap
  are listed, each linking to its timeline: open shifts ("2 × Server
  4p–11p"), conflicts (a shift whose person is on approved time off,
  inactive or double-booked: the red marks on the week view), staffing needs
  nobody is scheduled for ("Cashier 5p–12a, 1 more needed"; a need already
  given an open shift is listed once, as the open shift) and hourly minimums
  not met, as the week and day views report them. Two kinds of minimum are
  left out so the real gaps stand out: one that only breaks take a role
  below (enough people are on shift; one quiet line under the days says on
  how many days that happens), and one the same day's unfilled needs or open
  shifts of that role already fill (as many places as it's short, all
  through it). Today leaves out what has already ended. Below that it says
  whether staff can see this week (when it isn't
  published, or has changes not published) and next week (always:
  published, not published, changes not published, or no shifts yet). With
  no gaps it says every shift is covered, or that nothing is scheduled yet.
  No pay is shown.
- **Editing the week faster**: drag a shift to another day or person (hold Ctrl
  to copy), drop it on someone else's shift to swap the people (with Ctrl
  held, or on the same person's shift, it's copied or moved to that day
  instead), or Shift-click to select several and make them open, assign them,
  move them a day, **duplicate** them (to the next day, the day before or next
  week), or delete them; a bulk action that changes nothing (shifts already
  open, or already that person's) says so. Tick the box in a day's header to
  select all that day's shifts (only what the department filter shows, which
  stays chosen while the page reloads after a change, or with F5), or click a person's name, or
  "Unassigned", to select all their shifts that week. A new shift can be added
  on several days of the week at once, and an existing one **duplicated** from
  its dialog (warning if the copy would double-book the same person).
- **Copy, cut and paste** (week, day and month views): copy or cut the
  selected shifts (or a whole day, with **Copy day** on the day timeline or
  **Copy** on a day of the month view), then point at any day, in this week
  or another, and click **Paste** (or **Paste here** on a day's timeline).
  The first shift lands on that day and the rest keep their days apart
  (Mon–Fri pasted on a Wednesday lands Wed–Sun, into next week), with the
  same times, role, break and note. Pasted on a person's row,
  shifts that were one person's (or open) become theirs; several people's
  keep their own people; on the Unassigned row they're open. Cut moves them.
  What's copied stays until cleared, even on other pages, so a copy can be
  pasted many times. Each paste is one Undo.
- **Copy a day to other days** (**Copy…** under each day on the week view,
  **Copy day to…** on the day timeline, or **Copy to…** on a day of the month
  view): tick days of that week, optionally the same days for up to 12 more
  weeks, keep the people or copy them as open shifts, and choose whether a
  day that already has shifts gets these alongside, is replaced, or is left
  alone. With a department chosen on the
  week view, only that department's shifts are copied or replaced.
- **Building ahead on the month view**: drag a day onto another day to copy
  its shifts there, or a week (its cell in the Week column) onto another week
  to copy the whole week, each shift on the same weekday and time. It asks
  first ("Copy Fri Nov 13 (12 shifts) to Sat Nov 21?"): keep the same
  people or copy them as open shifts, and whether a day (or week) that
  already has shifts gets these alongside, is replaced, or is left alone (as
  in Copy day to… and Copy forward). **Copy to…** beside a week copies it
  into several weeks at once: tick any of the other weeks shown and the 8
  weeks after it (those that already have shifts are marked). Pointing at a
  day (or tabbing to it) shows **Copy**, **Paste** and **Copy to…**; clicking
  the day still opens its timeline. Each copy is one Undo, and Undo and Redo
  are on the month view too.
- **Copies keep only people who can work them**: copy forward, copying a
  week on the month view, templates, paste and copy a day leave a shift open
  (and say how many) when its person can't take it: inactive, not employed
  that day, not in the role, already on shift then, or on approved time off.
- **Undo and Redo** (week, day and month views): every change to the draft
  can be undone, one at a time: adding, editing, moving, copying, swapping
  or deleting shifts, bulk actions, pasting, copying a day or a week, copy
  forward, templates and rotations, auto-fill, planned breaks, open shifts
  for staffing needs, and an employee's shifts made open. (A role renamed
  on the Employees page takes that person's shifts with it. Undo names that
  change but won't take it back on its own, since the shifts would go back
  to a role the person no longer holds: change the role back on the
  Employees page and the shifts follow.) Undo keeps the
  last 30 changes to each week, and the last 80 changes in all (the oldest
  go first), so a busy week doesn't push out another week's changes.
  Pointing at the button shows what it will undo ("Undo (Ctrl+Z): Moved
  Ana's Fri shift"), and who made it when that wasn't you on this PC ("(made
  by the manager on the Front desk PC)"): Undo takes back a week's newest
  change, whoever made it. A change that reached into other weeks is undone
  in all of them at once, and Redo puts it back.
  It's safe with several PCs editing: if a week was changed since (on another
  PC or page), Undo says which week and leaves everything as it is rather
  than throw that change away. Undo only changes the draft; publish again to
  show the result on the kiosk.
- **Keyboard shortcuts** (week, day and month views; press **?** for the
  list, or click "Keyboard shortcuts" under the roster, timeline or month).
  They wait while you're typing in a box, except Ctrl+Enter and Esc:
  - **←** / **→** previous or next week (or day), **T** this week (or today),
    **W** from a day back to its week
  - **N** add a shift on the day you point at (in that person's row, or open
    on Unassigned or in the row of someone inactive; pointing at nothing,
    today, or the week's first day when today isn't in it); on a day's
    timeline, on that day
  - **Ctrl+C** / **Ctrl+X** copy or cut the selected shifts (week view),
    **Ctrl+V** paste them on the day you point at; on a day's timeline Ctrl+C
    copies the whole day and Ctrl+V pastes there
  - **Ctrl+Z** undo, **Ctrl+Y** (or Ctrl+Shift+Z) redo
  - **Ctrl+A** select every shift showing, **Delete** delete the selected
    shifts (week view; it asks first, and Undo puts them back)
  - **Ctrl+Enter** save the shift you're adding or editing, **Esc** close a
    dialog or clear the selection
  - on the month view: **←** / **→** previous or next month, **T** this
    month, **Ctrl+C** copy the day you point at (or tabbed to), **Ctrl+V**
    paste on it with the people kept, and Ctrl+Z, Ctrl+Y, Esc and ? as above
    (no Ctrl+Enter: the month view has no shift dialog)
- **Templates** (Schedule > Templates): edit a template's shifts directly, and
  apply a **rotation** of 2–4 templates in turn (Week A / Week B).
- **History and printing**: each week keeps its last 10 published versions,
  with what changed between them (Schedule > Week > History); **Print** gives
  a one-page landscape schedule to post.
- **Checks that follow changes**: shifts on a date marked Closed (or well
  outside the open hours) are flagged; deactivating someone or renaming their
  role is reflected on the schedule (renamed roles carry over; shifts that no
  longer work are listed on the Employees page with a "make them open" button);
  and the admin home page lists published shifts that no longer work (approved
  time off, closed day, inactive employee).
- **Absences**: a no-show can be marked **Sick** or **Excused** on the
  Attendance page; it then isn't counted as a no-show, and the Holiday pay page
  shows it as a possible reasonable cause.
- **Target hours** per employee (Availability page): people under their target
  are preferred by "who can work it" and auto-fill.
- **Kiosk**: the staff schedule has **Find me** (highlight one person's
  shifts) and marks shifts **New** or **Changed** since the previous published
  version; the clock-in dialog lists the person's shifts for the next 7 days.
- **Auto clock-out following open hours** (Settings): optionally close open
  shifts at each day's closing time from Open hours plus a margin, so a short
  holiday or season closes earlier.
- **Attendance** (Admin > Schedule > Attendance, admins only, never the kiosk):
  each scheduled shift (as published) beside the shift actually clocked:
  on time, late, left early, stayed late, no-show, or unscheduled, with
  per-person totals of scheduled vs worked hours. A no-show can be recorded as
  worked at its scheduled times (a forgotten clock-in), and an auto-closed
  shift can take its scheduled end, each only when you click it. The late and
  no-show thresholds (default 5 and 30 minutes) are set on that page. The
  admin home page lists anyone scheduled who hasn't clocked in.
- **Schedule in payroll and holiday pay**: the payroll preview adds a
  "Scheduled hrs" column with the difference from hours worked (preview only;
  the CSV is unchanged), and the Holiday pay page shows each person's last
  scheduled day before and first after the holiday and whether they worked it,
  for the "last and first" eligibility rule. You still decide eligibility.
- **Shift scheduling** (Admin > Schedule): plan shifts weeks ahead, separate
  from the worked shifts payroll pays from. The **week view** lists employees
  by department with each day's shifts as chips (with a mini bar placing the
  shift in the day's hours), weekly hours, overtime, and per-day coverage. Click
  a day for its **timeline**: drag a shift to move it, or drag its ends to
  change the times. The **month view** shows each day's hours and open shifts
  and each week's status, and days and weeks can be copied from it (see
  "Building ahead on the month view"). Shifts can be **open** (no one
  assigned yet), can **repeat weekly**, and a week can be **copied forward**
  or saved as a **template** and applied to later weeks, every week or every
  2nd/3rd/4th week for rotations, either keeping the employees or as open
  shifts. Conflicts (a
  double-booked employee, an inactive one, or a role they don't hold) block
  publishing; Ontario ESA warnings (overtime, student 28h, rest periods,
  three-hour rule, minimum wage) and estimated wages are shown before
  the week is worked. **Publishing** a week shows it on the kiosk's
  **Schedule** page (first name + last initial and times, never pay); later
  edits stay private until published again. Each kiosk card also shows that
  role's scheduled time today. The schedule never clocks anyone in or out.
- **Public holiday policy** (Settings, on by default): Ontario's 9 holidays are
  built in. Payroll gives every eligible employee (full- or part-time) public
  holiday pay — (4 weeks' regular wages + vacation pay) / 20 — in the period
  containing the holiday, and pays hours worked on the holiday at 1.5x on top,
  outside the overtime count. Untick ineligible staff ("last and first" rule)
  on the Holiday pay page. A $0 rate is treated as "not entered yet", not as
  below minimum wage.
- **Kiosk shift list**: the clock in/out window shows that employee's shifts
  so far this pay week (each shift only — no totals or pay).
- **CSV shift import** (Shifts → Import CSV): re-load shifts from a payroll
  CSV this app exported. Employees are matched by name; any shift overlapping
  one already recorded (or voided) is skipped as a duplicate, so re-uploading
  is safe. Shows a preview; nothing is saved until you confirm. Pay rate,
  role, break deduction, and auto-clock-out flag are carried over as exported.
- **Printable one-page payroll summary** (Payroll → Print summary) for the
  records: totals, each employee's shift hours by position and day of the week
  (one row per position and pay week) with regular, holiday and overtime hours
  in their own columns, per-department pay, items to review, and sign-off
  lines. Prints portrait or landscape and scales itself to fit a single Letter
  page; if that would take less than half size, it uses more pages instead. A
  shift split by clocking out for a break (up to 90 minutes) is shown as one
  total. A shift on a public holiday has its holiday part under it ("7.50 H").
  When the period has public holiday (stat) pay, it's listed on a page of its
  own after the hours: stat hours by employee and position for each holiday,
  with the dollars for the admin once pay rates are entered.
- **Local-only admin password reset** — no network backdoor.
- **Automatic daily backups:** while the app is running, a dated copy of the
  entire `/data` folder is written once per calendar day to BOTH
  `%TEMP%\EmployeeShiftTrackerBackups\` and
  `%LOCALAPPDATA%\EmployeeShiftTracker\backups\` (the latter survives Windows
  temp cleanup). The newest 14 snapshots are kept per location. (They leave
  out `data/cash-backups/`, which the Cash tab manages itself.)
- **Cash tab:** closing count sheets and float sheets for the cash drawers
  (see [Cash tab](#cash-tab-count-sheets-and-floats) below).
- **Passes tab (membership passes, the "Family Bowl Pass"):** a register of
  monthly family passes. **Passes** in the top bar opens it in a new browser
  tab, on the main PC only (like Cash). Each pass gets a number (`FBP-0012`)
  printed on a slip for the family; up to two adults are registered. Anyone
  at the PC, without a login, can find a pass by its number, an adult's name
  or phone (the whole number or its last 7 digits; any part of it only for
  the manager or admin), see it (names, status, the month's dates, visits
  left, visit history; never the phone, email or postal code), record a
  visit, record a late Intercard receipt for the bonus arcade credits, and
  print the slip.
  Hard rules can't be overridden (cancelled, no paid month today, the
  month's visits used, one visit a day, too many bowlers); a visit on
  another day, after the last start time or on a holiday or school break can
  be allowed anyway with a typed reason, which is kept. The **manager or
  admin password** is needed to sell a pass, renew, edit a family's details,
  cancel (with refunds) or reinstate, void a visit, and for the Expiring
  soon list (with contact details for reminder calls), the pilot report and
  the CSV exports. The price, days, last start time, household cap,
  holidays and school breaks are the admin's (Admin > Settings > Pass
  settings). Payment is taken in the POS: the app records the price, HST,
  total and POS receipt number, and **never stores card numbers** (there is
  a slot for an automatic-billing provider later, which would keep only its
  own reference). Pass data is in `data/passes/` and is in the daily backup.
- **Other PCs on the network** (off by default): other PCs on the business's
  own network can use the kiosk and the admin/manager pages in a browser
  over HTTPS, while the main PC keeps all the data. Each PC is approved once
  by the admin at the main PC
  (see [Other PCs on the network](#other-pcs-on-the-network) below).
- **An iPad and Mac app** can connect the same way: clocking in and out, the
  staff schedule, and the admin and Cash screens if you allow them
  (see [The iPad and Mac app](#the-ipad-and-mac-app) below).

---

## Cash tab: count sheets and floats

Replaces the paper float sheet and closing count sheet for the cash drawers
(seeded as Bowling, Bar 1 and Bar 2 with a $300.00 float; change them in
Admin > Settings > Cash settings). Canadian money, no pennies.

**Cash** in the top bar opens in a new browser tab, so the clock in / out
page stays open in the first tab while a drawer is counted.

**Calculator only, for now.** Cash settings has a **Keep records** switch,
off to start. While it's off, **Cash** opens straight to a count calculator:
pick the drawer, type the count, line items, the POS grand total and what was
paid without cash, and the over/short works itself out as you type, with the
expected and counted cash under it. Below that the summary shows what each is
made of: the float, every POS, each payment type (Interac with what came off
it), safe drops and payouts by kind, and the bills, coins and rolls. The
**Drawer total** is the counted cash and everything paid without cash
together; without the float it should match the POS total.
**+ Add POS** adds another grand total for
a drawer that ran on more than one (up to 10); they're added together. The
grand total is the only POS figure, so there's one over/short, for cash and
non-cash together: it doesn't say which payment type is off. There's no bank
deposit or change fund, since all the cash is collected and a new float is made
up each time. **Deposits for today** are the envelopes of parties that are
here today, each marked *Cash in* (its cash is counted with the drawer) or
*Missing* (the envelope is empty, with a note, so less cash is expected).
**Deposits for another day** and **Gift certificates sold** aren't in the POS
total. They take only the ones paid by Interac, which come off the Interac
total; cash stays in its envelope and isn't counted. Nothing is saved: leaving or reloading
the page, or switching drawers, clears it (the page asks first), and no
backups are made. One thing outside the app: Edge's
own form history ("Save and fill basic info") keeps values typed into web
pages, ignoring the page's autocomplete settings, when the page is reloaded,
left with Back or the window is closed. Links in the calculator empty the
fields first so Edge keeps nothing, but for the rest turn it off on the till
PC: Edge Settings > Profiles > Personal info > Save and fill basic info (or
the AutofillAddressEnabled policy). Anything it already kept goes with Clear
browsing data > Autofill form data. Float sheets, shift change counts,
Counted by and finalizing, the daily summary, history and backups are hidden
until Keep records is turned on; everything below describes the Cash tab
with it on.

**Who can use what.** Anyone at the PC can open **Cash** in the top bar, build
floats, count drawers, do shift change counts, finalize a count and print it:
no login, no blind counting. The **daily summary**, **history** (and its CSV), **reopening** a
final sheet and **backups** ask for the manager or admin password, then come
back to the page. **Cash settings** are the admin's.

**A night's close.**
1. *Overview* shows the business date (closing after midnight counts as the
   day before until the cutoff, default 06:00) and a card per drawer:
   tonight's and tomorrow's float, the count status, cash over/short and the
   grand total variance.
2. *Build float* (for the next business date): quantities of bills, coins and
   rolls, with line totals and the difference from the drawer's default float.
   "Load default mix" fills in the drawer's usual mix.
3. *Count drawer*: the float (filled in from that date's float sheet, else the
   default; type over it if it was different), the cash count, line items
   (drops to the safe, tip payouts, paid-outs, change added from the safe), the
   POS figures, and the actual non-cash amounts: Interac (debit and credit
   together) as each card terminal's batch total, added up and checked against
   the one POS Interac figure (Bowling starts with two terminals, each bar
   one; set them per drawer in Cash settings, and **+ Add terminal** on the
   sheet adds another for that count); cheques customers paid with, gift
   certificates and booking deposits one row each (see *Gift certificates and
   booking deposits* below). The cash line items sit under the cash
   count. On busy nights Bowling can have a second cashier on the same
   drawer: **+ Add cashier** adds a quantity column and a float (the
   drawer's default, change it if it was different) for them, up to three
   cashiers. Their cash and float are added to the first cashier's, against
   one set of POS figures and one over/short ("2nd cashier" in Cash
   settings turns this on per drawer). The summary updates as you type: expected cash, cash
   over/short, each payment type's over/short, the POS check, the grand total,
   a mis-tender warning (a sale rung under the wrong payment type), the bank
   deposit (the cash plus the cheques, which go in the bag with it) and what
   goes back to the change fund.
4. *Finalize* (needs "Counted by") locks the sheet. *Reopen* asks for a reason,
   and every change after that is listed in the sheet's edit log with the time,
   the old and new values and the reason.
5. *Daily summary* puts every drawer side by side with totals and the night's
   **total bank deposit** in large type, for the deposit bag. Drawers still in
   draft, or not counted, are flagged.

**Gift certificates and booking deposits.** Each has two lists, because money
in and money used count differently against the POS total:

| List | In the POS total? | What the sheet does |
|---|---|---|
| Gift certificates used | Yes, the sale is | Counts as a payment, like a cheque |
| Gift certificates sold | No | The same as deposits for another day, below |
| Deposits for today (booking deposits paid on an earlier day) | Yes, the party's full price | Counts as a payment. **Cash in**: the envelope's cash goes in the drawer and is counted, so it's added to the starting cash. **Missing**: the envelope is empty, however the deposit was paid, so that much less cash is expected |
| Deposits for another day (booking deposits taken today) | No | **Cash**: sealed in an envelope and not counted, so nothing changes. **Interac**: in today's batch totals, so it comes off them |

The two that aren't payments today are under *Also taken today*, outside the
non-cash total. "Counts as" in Cash settings sets which kind a payment type is.
Settings saved before these lists existed get them when they're next read;
sheets already saved keep the math they were made with.

**Shift change counts.** When the drawer changes hands during the day (once or
twice), use **+ Shift change count** on the count page or the drawer's card.
The person handing over counts the drawer, enters that shift's line items and
the POS cash total so far (from a POS report that doesn't close the day), and
sees that shift's over/short. They sign it off as *Counted by*; the person
taking over checks the count and signs as *Verified by*, and the two names have
to be different. The drawer carries on as it is: the next shift starts with
the cash counted at the handover. The closing count still covers the whole day
(its float comes from the first shift change count, and the shift changes'
line items are included), and its summary shows the over/short shift by shift;
the shifts add up to the whole day's figure. Shift change counts are signed
off in order, and all of them before the closing count can be finalized. A
draft that was started by mistake can be deleted; a signed-off one can only be
reopened (with a reason, like a count sheet). The daily summary, the printout
and History list them too.

Everything saves as you type ("Saved at 1:32 AM" in the corner). A field that
can't be read (like `12.345`) is marked in red and keeps its last good value.
Enter moves to the next field. If the same sheet is open in two windows, the
older one is told to reload instead of overwriting the newer one.

**The math** is in `app/cash_calc.py`, in integer cents (no floating-point
dollars), and the pages show only what it works out. Its formulas are at the
top of that file and the worked examples are in `tests/test_cash_calc.py`.
Each sheet keeps a copy of the settings it was made with, so changing a
setting (a drawer's float, a payment type, the tolerance) never changes a
saved sheet.

**Backups (Cash > Backups).** The cash data is zipped into
`data/cash-backups/` when the app starts, after each count sheet is finalized
or shift change count is signed off, and when the app is closed. The newest 90 are kept, and one that would be the
same as the newest is skipped. **Export backup** saves a zip to a USB stick
(found drives are listed) or any folder, or downloads it; the Overview page
highlights the last export once it's more than a week old. **Restore** takes
one of the automatic backups or an exported zip, asks you to type RESTORE,
backs up the current cash data first, then replaces it. A restore only ever
touches the Cash tab's data: shifts, employees and schedules are left alone.

**Offline.** Everything is served by the app on this PC (Alpine.js and the
stylesheet are bundled). The Cash pages also send a Content-Security-Policy
that stops the browser loading anything from, or sending anything to, any
other address.

---

## Other PCs on the network

The PC that runs the exe is the **main PC**: it runs the server and keeps
all the data in `/data`. Other PCs on the same network just open the Shift
Tracker in a web browser; nothing is installed on them, and nothing is
stored on them except a cookie that says they were approved. Don't put
`/data` on a shared folder and run a copy of the exe on each PC instead:
each copy would have its own write lock, and two clock-ins at once could
lose one.

Off by default. While it's off, the server listens on this PC only
(127.0.0.1) and nothing else on the network can reach it. When it's on, the
main PC itself still uses plain `http://127.0.0.1` (that never leaves the
PC), and other PCs connect over HTTPS on a second, fixed port.

**Turning it on (at the main PC):**

1. Admin > Settings > **Other PCs on the network**: tick *Let other PCs on
   this network use the Shift Tracker* and save. The port stays 8765 unless
   another program uses it.
2. Close the Shift Tracker window and start it again. From now on it
   listens on the network at that port, over HTTPS, and the console window
   lists the addresses other PCs can use, as does the settings page.
3. Windows asks whether to let the app through the firewall: tick **Private
   networks** and click **Allow** (needs a Windows administrator account).
   The PC's network must be set to Private, not Public. If the question was
   missed, the settings page shows a `netsh` command to run once as
   administrator.
4. On the other PC, open `https://<main PC's name>:8765/` (or its number
   address; it has to start with `https://`) and bookmark it. The other PC
   must be on the same network as the main PC. The first time, the browser
   warns that the connection isn't private: that's expected until step 5.
5. Install the main PC's certificate on that PC, once. The setup page has a
   download link and the steps: open the file, *Install Certificate*,
   *Current User*, store *Trusted Root Certification Authorities*. Windows
   then shows a thumbprint: it must match the one on the main PC's settings
   page. Restart the browser; the warning is gone. (Or copy the certificate
   from the main PC's settings page onto a USB stick.) Antivirus that scans
   secure connections (Norton does) may still warn: install the certificate
   for *Local Machine* instead (needs a Windows administrator), or leave the
   main PC's address out of its HTTPS scanning.
6. The setup page shows a short code. At the main PC, Settings > Other PCs >
   Waiting for approval: check the code matches and the other PC shows no
   connection warning, name the PC, pick what it can use (below) and approve
   it. PCs can't be approved from the PC itself. The PC is remembered from
   then on.

**What other PCs can use** is picked when a PC is approved, and can be changed
later in its row under Approved PCs, without approving it again:

- **Kiosk** (the default): clock in/out and the staff schedule only.
- **Full**: the admin and manager pages too, with the same passwords as on the
  main PC. PCs approved before this choice existed are Full.
- **Cash** is for the iPad and Mac app only: it lets the device count cash.

**The Cash and Passes tabs and the network settings open on the main PC
only**, and the Cash and Passes links are left out on other PCs.

The iPad and Mac app uses the same connection, and is set up a little
differently: see [The iPad and Mac app](#the-ipad-and-mac-app).

**Good to know:**

- **The main PC has to be on** with the Shift Tracker running; set it never to
  sleep while the business is open. If the PC's name doesn't open on the
  other PC, use the number address, and have the router give the main PC a
  reserved address so it never changes.
- **Use the same address every time** on a PC. Approval is kept in that
  browser's cookies for that address, so a different address, a different
  browser, or clearing browsing data means approving it again. Remove the old
  entry under Approved PCs.
- **Removing a PC** (Settings > Other PCs) signs it out on its next click.
  Turning the setting off blocks every other PC straight away (the app stops
  listening on the network at its next start).
- **HTTPS:** the main PC makes its own certificate authority the first time
  this is turned on (`data/https/`). It can only vouch for the main PC's own
  name and private network addresses, so even a copy of its key couldn't
  pose as any website. Passwords, pages and the approval cookie (Secure,
  HttpOnly) are encrypted on the network, and another PC asking over plain
  http is refused. The daily backup leaves `data/https/` out (private keys);
  if it's lost, a new certificate is made and every other PC installs it
  again.
- **Approval is by a secret, not by address:** a PC is recognised by the
  random key in its cookie, which the encrypted connection keeps from being
  copied off the network. The address shown under Approved PCs is only for
  reference; another device taking that address gets nothing.
- **Staff-only network:** even with HTTPS, keep the main PC off any network
  customers can join (a separate guest Wi-Fi is fine).
- **Wrong passwords:** another PC gets 5 wrong passwords (admin or manager)
  in 5 minutes, then has to wait; all other PCs together get
  20. The main PC has no limit. Wrong passwords typed on other PCs are
  written to the audit log (`wrong_password`, with the address).
- **Changing the admin password** signs out every other admin session, on
  any PC. A sign-in also works only on the PC it was made on.
- **Idle sign-out:** a manager or admin is signed out after 30 minutes
  without opening a page that needs the sign-in. The kiosk board's
  background checks, clocking in and out, and the open Cash and Passes pages
  don't count, so a sign-in left on the main PC ends on its own even with
  the kiosk open.
- **Requests no page of the app sends are refused**, on the main PC too:
  any address but this PC's name or a number address (which stops a web
  page from pointing its own name at this PC), a backslash in the address,
  and a form or data post sent by another website. Pages also can't be shown
  inside another site's frame. A PC that isn't approved can only look at the
  setup page (and download the certificate); it can't send anything.
- **A PC that stalls can't hold up the others:** what a page sends has to
  arrive whole within 10 seconds, before its turn to save, and can be 256 KB
  (5 MB for a CSV import) with up to 2,000 fields. Otherwise that page says
  nothing was saved. Restoring a Cash backup, on the main PC only, isn't
  limited this way.
- **The kiosk uses the main PC's clock**, so another PC's wrong clock doesn't
  change the time a shift is recorded at.
- **Editing on two PCs at once:** saves are made one at a time, so two at
  the same moment both count. If someone changes (or removes) an employee,
  shift, setting or other record after you opened it, your save is refused
  rather than undoing their change: the page says so and shows the latest
  version to make your change on. On the schedule this goes for deleting,
  dragging and the bulk actions on selected shifts too. Adding something new
  (a copy included) is never refused.
  The schedule's Undo follows the same rule: it won't undo a change once
  that week has been changed again since.
- **The kiosk keeps itself up to date:** a kiosk page left open checks the
  main PC every 15 seconds and reloads when the board has changed (someone
  clocked in at another PC, a schedule was published), but only when nobody
  has touched it for 30 seconds and no clock dialog or name search is open.
- **Audit log:** anything done on another PC is logged with `"pc"`, the name
  it was approved under.

---

## The iPad and Mac app

The app talks to the main PC over the business's own network. The main PC still
keeps all the data, so it has to be on with the Shift Tracker running.

**1. Put the new version on the main PC.**

1. On the PC with this project, run `.\build.ps1`
   (see [Build the Windows `.exe`](#build-the-windows-exe)). It makes
   `dist\EmployeeShiftTracker.exe`.
2. At the main PC, close the Shift Tracker's window.
3. Copy the `data` folder and the old `EmployeeShiftTracker.exe` somewhere safe.
   The copy holds private staff and pay details.
4. Copy the new `EmployeeShiftTracker.exe` over the old one. Copy only that
   file, never a `data` folder.
5. Start it. To go back, close it and put the old exe back.

**2. Turn on Other PCs.** Follow steps 1 to 3 under
[Turning it on](#other-pcs-on-the-network). If other PCs already connect, it's on.

**3. Let the app through the firewall.** There are two rules, and Admin >
Settings > Other PCs shows both, ready to copy. Run each one once, in a Command
Prompt opened with *Run as administrator*:

- **The connection itself (TCP, port 8765).** Skip it if you clicked *Allow*
  when Windows asked, or if other PCs already connect.

  ```
  netsh advfirewall firewall add rule name="Employee Shift Tracker" dir=in action=allow protocol=TCP localport=8765 profile=private remoteip=localsubnet
  ```

- **Finding the main PC by itself (UDP, port 5353).** Without it, type the main
  PC's address in the app instead.

  ```
  netsh advfirewall firewall add rule name="Employee Shift Tracker (Bonjour)" dir=in action=allow protocol=UDP localport=5353 profile=private remoteip=localsubnet
  ```

**4. Approve each iPad and Mac, once.**

1. Open the app on the same network as the main PC, and choose the main PC.
2. The app shows a long fingerprint. Check that it's exactly the same as the
   longer one (SHA-256) on the main PC's Other PCs page. If it isn't, stop:
   something else on the network is answering.
3. The app then shows a short code. At the main PC, Admin > Settings > Other PCs >
   *Waiting for approval*: find the same code, name the device, and pick what it
   can use:

   | Device | Pick |
   |---|---|
   | The shop's iPad, for clocking in and out | **Kiosk** |
   | A manager's or the owner's Mac | **Full** |
   | Any of them, if it also counts cash | and tick **Cash** |

4. Click *Approve*. The app carries on by itself.

**5. Change or remove a device later.** On the same page, under *Approved PCs*,
each device has its own row. Change what it can use and save: it counts from the
device's next tap, with no new approval. *Remove* stops a lost or sold device
straight away.

**Good to know:**

- **Full still needs the password.** Managers see hours and never pay, as on
  the web. **Cash without Full** lets a device count, but reopening a sheet, the
  summary and the history need a manager or the admin to sign in on it.
- **Without a connection, clock-ins and clock-outs are kept on the iPad** and sent
  when it's back. Ones that don't fit what's recorded show up on the admin home,
  to fix on the Shifts page.
- **These stay on the main PC only:** the Passes tab, the Other PCs settings, the
  Cash backups, and setting the first admin password.
- If the app stops trusting the main PC after its `data\https` folder was lost or
  the PC was replaced, compare the fingerprint again, as in step 4.
- The app's own developer works from [docs/apple-api](docs/apple-api/README.md).

---

## Data layout (`/data`, created next to the exe)

```
data/
├─ README.md            # written on first run; documents the schema
├─ employees.json       # [{ id, first_name, last_name, active, roles: [{id, title, department, hourly_rate}], fixed_hours: [...] }]  <- names ONLY here
├─ admin.json           # { password_hash, manager_password_hash (bcrypt), settings {...} }
├─ secret.json          # per-machine session-cookie signing key
├─ network.json         # other PCs: on/off, port, approved PCs (key hashes only), codes waiting
├─ api/                 # the iPad and Mac app's API: answers kept so a repeated request isn't done twice, and clock-ins/outs to check
├─ https/               # other PCs' HTTPS: this PC's certificate authority and server certificate (private keys; not backed up)
├─ audit.log            # hidden append-only audit trail (JSON Lines); not shown in the app
├─ <YYYY>/week-<YYYY-MM-DD>/   # work week keyed by its start date (configurable, default Sunday)
│  ├─ shifts.json        # [{ id, employee_id, clock_in, clock_out, role_id, role_title, department, hourly_rate, hours, auto_clocked_out, opened_at, in_punch_id, out_punch_id, edited, voided }]
│  ├─ adjustments.json   # optional per-shift break overrides { shift_id: {minutes} }
│  └─ schedule.json      # optional planned shifts { published_at, shifts: [...], published_shifts: [...] | null }
├─ cash/                 # the Cash tab, money in cents (cash/README.md documents it)
│  ├─ settings.json      # drawers, payment types, line-item categories, denominations, tolerance, cutoff
│  ├─ names.json         # names typed on earlier sheets (suggestions)
│  └─ <YYYY>/<YYYY-MM-DD>.json   # one business date: { floats: {drawer: sheet}, counts: {drawer: sheet} }
├─ passes/               # the Passes tab, money in cents (the README.md above documents it)
│  ├─ settings.json      # price, HST rate, visits a month, bowlers, pass days, last start, cap, exclusions
│  └─ passes.json        # every pass sold: adults, paid months (the billing records), visits; next pass number
└─ cash-backups/         # cash-<date>-<time>-<why>.zip (newest 90) and last-export.json
```

`schedule_templates.json` (in `data/`) holds saved week templates,
`schedule_undo.json` the schedule's Undo and Redo lists (safe to delete),
`business_hours.json` the seasons and holiday/special-date hours,
`staffing.json` the staffing needs, `availability.json` each person's usual
availability and `time_off.json` their time off.

If you change Settings > "Week starts on" after data exists, re-file the week
folders (shifts, breaks and schedules) with
`.venv\Scripts\python.exe tools\rebucket_weeks.py "path\to\data" --apply`
(app closed; run without `--apply` first for a dry run). This also clears the
schedule's Undo and Redo, whose changes are filed by the old weeks.

`/data` is **git-ignored** — real employee names and hours are never pushed.

---

## Develop on this PC

Requires **Python 3.11+**, and (for styling changes) the standalone Tailwind CLI
in `tools/` (already downloaded; git-ignored).

```powershell
# 1. Create the venv and install deps
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. (Only if you change templates/CSS) rebuild the stylesheet
.\tools\build_css.ps1

# 3. Run in development (starts server + opens browser)
.\.venv\Scripts\python.exe main.py
```

The dev server writes `/data` in the repo root (git-ignored). First visit to
`/admin` prompts you to set the admin password.

Run the tests (they use a temporary data folder, never `/data`):

```powershell
.\.venv\Scripts\python.exe -m pytest
```

### Reset the admin password (dev)

```powershell
.\.venv\Scripts\python.exe reset_admin.py
```

---

## Build the Windows `.exe`

```powershell
.\build.ps1
```

This rebuilds the CSS and runs PyInstaller (one-file). The result is:

```
dist\EmployeeShiftTracker.exe
```

Only that file is replaced: `dist\data` and `dist\demo` are left as they are.
If the app is running from `dist`, close it first; the build stops without
changing anything until you do.

### Test the exe

1. Copy **just that one file** somewhere (e.g. a fresh folder or the target PC).
2. Double-click it. A console window shows the local URL; your default browser
   opens automatically. If the preferred port is busy it picks another.
3. A `data\` folder appears **next to the exe** — that's your live payroll data.
   Back it up by copying that folder.
4. Closing the console window stops the server.

### Reset the admin password (on the packaged app / target PC)

Open a terminal (PowerShell) in the folder with the exe and run:

```powershell
.\EmployeeShiftTracker.exe --reset-admin
```

This works **only** from a local terminal — there is no network/URL reset path.
A forgotten manager password is simply set again by the admin in Settings.

---

## Tech

FastAPI + uvicorn · Jinja2 templates · Tailwind CSS (standalone CLI, no Node) ·
Alpine.js (vendored, offline) · bcrypt via passlib · packaged with PyInstaller.

## Notes on the payroll math

- **Overtime is weekly**, on a configurable work-week (default Sunday start):
  hours over the weekly threshold (default 44) are paid at the multiplier
  (default 1.5×). For accurate overtime, pick export ranges aligned to whole
  work weeks. Genuine managers/supervisors may be **exempt** from overtime.
- **Break deduction** subtracts the configured minutes (default 30) only when a
  shift exceeds the trigger hours (default 5, matching the ESA meal-break
  trigger). Breaks taken on the kiosk are deducted as recorded instead, at any
  length of shift, with this off or on. A per-shift override on the Shifts page
  handles exceptions and wins over both — an
  unpaid break is only lawful if the employee actually took it and was free of
  duties.
- **Open shifts** (no clock-out) are flagged and **excluded** from totals.
- **A corrected shift counts where its clock-in is now**, even in another week
  than it was recorded in. If it was also entered again in its right week (same
  person, same times), it's counted once. The Shifts page lists it under the
  week it was recorded in.
- **Salaried employees' fixed hours** are never overtime themselves, but come
  first in their pay week, so shifts on top of them count toward the weekly
  threshold. Whoever leaves partway through a week is paid the whole week:
  to pay only part of it, stop them from that week and add a shift for those days.
- **Vacation pay** accrues at each employee's configured percent of gross
  wages (regular + overtime) and is reported separately from wages — it is
  not added into "Total wages".
- **Daylight saving follows the PC's clock.** Times are shown and stored as
  the wall clock read, and hours are the real time worked using Windows'
  time zone setting: a 9 PM–3 AM shift counts 7 hours on the November
  fall-back night and 5 on the March spring-forward night (pay, overtime,
  rest periods and the schedule alike). In the hour that happens twice in
  November, the kiosk records which one it was; on the Shifts page those
  times say "before" or "after clocks went back".
