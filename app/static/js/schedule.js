/*
 * Admin schedule pages (week roster, day timeline and month view): the
 * add/edit shift dialog (with duplicating a shift, adding it on several days
 * at once, and quick fill from the day's standard shifts or the person's
 * recent ones, asked of /admin/schedule/quick-shifts), and on the day
 * timeline, dragging bars to move or resize shifts. Also holds what the
 * page's Undo and Redo buttons would do (cfg.undo, cfg.redo).
 *
 * Selecting a whole day, a person's week or the open shifts (week view),
 * the clipboard (copy or cut shifts, then paste them on any day of any week;
 * kept in localStorage under CLIP_KEY so it survives changing pages) and the
 * "Copy day to..." dialog. Pasting posts /admin/schedule/paste and copying a
 * day /admin/schedule/copy-day (app/schedule_copy.py); both come back with
 * a message.
 *
 * Keyboard shortcuts (onKey, bound with @keydown.window on the page's x-data
 * root; the list behind ? is templates/_schedule_keys.html): arrows and T
 * (W on the day page) move around, N adds a shift, Ctrl+C / X / V copy, cut
 * and paste, Ctrl+Z / Ctrl+Y undo and redo, Ctrl+A and Delete select and
 * delete on the week view, Ctrl+Enter saves the shift dialog and Esc closes
 * or clears. They leave text boxes alone. cfg.page ("week", "day", "month")
 * decides what a few of them do; prevUrl, nextUrl, todayUrl and weekUrl are
 * where the moving-around keys go.
 *
 * The month view (cfg.page "month") has no shift dialog or roster: its day
 * cells copy a day to the clipboard (cfg.dayShifts: the draft shifts starting
 * on each day shown), paste on a day, open "Copy day to...", and can be
 * dragged onto another day (a question first, then /admin/schedule/copy-day).
 * Its weeks can be dragged onto another week, or copied into several with
 * "Copy to..." (cfg.weeks; /admin/schedule/copy-week).
 *
 * Loaded before Alpine (which is deferred), so x-data="scheduleEditor(...)"
 * can find it.
 */

// The schedule clipboard: {mode: "copy"|"cut", items: [{id, week}], summary, at}.
const CLIP_KEY = 'schedule.clipboard';
// Set while a cut is being pasted (to the clipboard's "at"): when the page
// comes back without an error, the cut is done and the clipboard is cleared.
const CUT_KEY = 'schedule.cutPending';
// After sending a form, repeats (a double click, a key pressed again) are
// ignored until the page changes. If it never does (the page was stopped
// while it loaded), forms and keys work again after this long.
const SUBMIT_WAIT_MS = 10000;
// A paste on the month view's day just copied, this soon after, is the copy
// clicked twice (a double click), not a paste.
const COPY_REPEAT_MS = 1500;
// Where the page was scrolled when a form was sent ({page, y, box, top, at}),
// so it comes back there with the message rather than at the top.
const SCROLL_KEY = 'schedule.scroll';
const SCROLL_KEEP_MS = 60000;
// The week view's department filter, kept for the page while it's reloaded
// after a change (or with F5): {page, dept}, in this tab only.
const DEPT_KEY = 'schedule.dept';
// A second click this soon after a click opened or closed a dialog, on the
// same spot (within CLICK_SLOP px), is the rest of a double click: it's
// ignored rather than land on the dialog's backdrop (closing it at once), on
// a choice in it, or on the day or link behind a dialog just closed.
const DOUBLE_CLICK_MS = 500;
const CLICK_SLOP = 8;
// What Tab can reach in a dialog (see trapTab).
const FOCUSABLE = 'a[href], button, input, select, textarea, [tabindex]:not([tabindex="-1"])';
// Ctrl+C or Ctrl+X on the week view with nothing selected (KEY: C or X).
const SELECT_FIRST = "Select shifts first: Shift-click them, tick a day's box or click a name, then press Ctrl+KEY.";
// The shift dialog's quick fill before (or without) an answer from the server.
const NO_QUICK = Object.freeze({ day: '', employee_id: '', slots: [], recent: [] });

function readClipboard() {
  try {
    const c = JSON.parse(localStorage.getItem(CLIP_KEY) || 'null');
    if (!c || (c.mode !== 'copy' && c.mode !== 'cut') || !Array.isArray(c.items)) return null;
    const items = c.items.filter(i => i && typeof i.id === 'string' && i.id
                                       && typeof i.week === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(i.week));
    if (!items.length) return null;
    return { mode: c.mode, items, summary: String(c.summary || `${items.length} shift(s)`), at: String(c.at || '') };
  } catch (e) {
    return null;            // missing, damaged, or storage turned off
  }
}

function writeClipboard(clip) {
  try {
    if (clip) localStorage.setItem(CLIP_KEY, JSON.stringify(clip));
    else localStorage.removeItem(CLIP_KEY);
  } catch (e) { /* storage full or turned off: the page still has it */ }
}

// Post a form the ordinary way: the server redirects back with a message.
// An array value sends the field once per item.
function submitForm(action, fields) {
  const form = document.createElement('form');
  form.method = 'post';
  form.action = action;
  form.style.display = 'none';
  for (const [name, value] of Object.entries(fields)) {
    for (const v of [].concat(value)) {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = v;
      form.appendChild(input);
    }
  }
  document.body.appendChild(form);
  form.submit();
}

// Whether keys pressed now go into a box (a text field, list or editable
// text): shortcuts then leave them alone.
function typingIn(el) {
  return !!el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName));
}

// Whether some of the page's text is selected (Ctrl+C then copies the text).
function textSelected() {
  const sel = window.getSelection ? window.getSelection() : null;
  return !!sel && !sel.isCollapsed && sel.toString().trim() !== '';
}

// "Fri Nov 13" for "2026-11-13", as the server writes dates (whatever the
// browser's language).
const DAY_NAMES = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
function shortDay(iso) {
  const [y, m, d] = (iso || '').split('-').map(Number);
  if (!y || !m || !d) return '';
  return `${DAY_NAMES[new Date(y, m - 1, d).getDay()]} ${MONTH_NAMES[m - 1]} ${d}`;
}

function plural(n, word) { return `${n} ${word}${n === 1 ? '' : 's'}`; }

function scheduleEditor(cfg) {
  const blank = {
    id: '', week: '', employee_id: '', role: '', date: '', start: '16:00', end: '22:00',
    break_minutes: 0, break_time: '', note: '', repeat_until: '', scope: 'one', series: false, name: '',
    version: '', also: [],
  };
  const isoDate = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const parseDate = iso => {
    const [y, m, d] = (iso || '').split('-').map(Number);
    return y && m && d ? new Date(y, m - 1, d) : null;
  };
  // Show the page again after a drag is saved, without the message of an
  // earlier action (e.g. "Undone: ...") still in the address.
  const reloadPage = () => {
    const url = new URL(window.location.href);
    url.searchParams.delete('ok');
    url.searchParams.delete('err');
    if (url.href === window.location.href) window.location.reload();
    else window.location.replace(url.href);
  };
  return {
    // The shift dialog's lists (none on the month view).
    employees: cfg.employees || [], // [{id, name, roles: ["Dept||Title", ...]}]: who can be given a shift
    inactive: cfg.inactive || [],   // ids of inactive employees
    roles: cfg.roles || [],         // [{value: "Dept||Title", label}]
    breakRule: cfg.breakRule || { enabled: false, trigger_hours: 0, minutes: 0 },
    shifts: cfg.shifts || {},       // id -> dialog fields (week and day pages)
    weekStart: cfg.weekStart ?? 6,  // weekday the schedule week starts (Monday=0)
    // What the page's Undo / Redo buttons (forms #undo-form, #redo-form) would
    // do: {id, label, ok, why} (why: the reason when ok is false), or null.
    undo: cfg.undo || null,
    redo: cfg.redo || null,
    dlg: false,
    f: { ...blank },
    dupFrom: null,                  // {name, employee_id, date} while duplicating
    breakTouched: false,
    confirmDelete: false,
    copyOpen: false,
    tplOpen: false,
    autoOpen: false,
    breaksOpen: false,
    issuesOpen: cfg.issuesOpen || false,
    dept: '',
    drag: null,
    dragError: '',
    cands: [],
    candLoading: false,
    candTimer: null,
    // The shift dialog's quick fill (see loadQuick): for the date ``day`` and
    // person ``employee_id`` it was asked for, the date's standard shifts
    // from Staffing needs and the person's recent shifts.
    quick: { ...NO_QUICK },
    quickTimer: null,
    quickSeq: 0,                    // the latest request; older answers are ignored
    selected: [],
    dragId: null,
    dropTarget: '',
    actionError: '',
    page: cfg.page || '',           // "week", "day" or "month"
    pageDay: cfg.day || '',         // the day page's date
    returnTo: cfg.returnTo || (window.location.pathname + window.location.search),
    rowDepts: cfg.rowDepts || {},   // week view: employee id -> departments of their row
    clip: readClipboard(),          // see CLIP_KEY, or null
    pointed: null,                  // the roster cell (or month day) under the pointer, {day, row}
    submitting: false,              // a form is on its way (ignore repeats; see holdSubmits)
    submitTimer: null,
    // "Copy day to..." dialog: the day, ticked days, how many more weeks,
    // keep the people, and what to do with days that already have shifts.
    cd: { open: false, day: '', targets: [], weeks: 0, keep: true, mode: 'add' },
    // Keyboard shortcuts: where the arrow keys, T and W go ("" for none),
    // the week shown and today (ISO dates; N adds on today if it's showing).
    urls: { prev: cfg.prevUrl || '', next: cfg.nextUrl || '', today: cfg.todayUrl || '', week: cfg.weekUrl || '' },
    weekOf: cfg.weekOf || '',
    today: cfg.today || '',
    // Month view: the draft shifts starting on each day shown ({iso: [{id,
    // week}]}), and the weeks a week can be copied into ([{iso, label "Nov 29
    // – Dec 5", short "Nov 29", count of draft shifts, page: shown here}]).
    dayShifts: cfg.dayShifts || {},
    monthWeeks: cfg.weeks || [],
    copyAhead: cfg.copyAhead || 0,  // how many weeks after a week "Copy to..." offers
    copiedDay: null,                // the day the month view's Copy just took: {day, at (ms)}
    mDrag: null,                    // a day or week being dragged: {kind: "day"|"week", from: iso}
    mOver: '',                      // the cell it would drop on: "day:ISO" or "week:ISO"
    // Dropping a day on another: "Copy Fri Nov 13 (12 shifts) to Sat Nov 21?"
    dc: { open: false, from: '', to: '', keep: true, mode: 'add' },
    // Copying a week: dropped on another week (pick false: that one), or
    // "Copy to..." (pick true: tick the weeks).
    cw: { open: false, source: '', targets: [], keep: true, mode: 'skip', pick: false },
    keysOpen: false,                // the list of shortcuts (?)
    delOpen: false,                 // "Delete 3 shifts?" (the Delete key)
    hint: '',                       // a short note from a shortcut, shown for a few seconds
    hintTimer: null,
    departments: cfg.departments || [],  // week view: the department filter's choices
    // The latest click ({x, y, at}) and, after it opened or closed a dialog,
    // the double click to ignore ({x, y, until}); see DOUBLE_CLICK_MS.
    lastClick: null,
    clickGuard: null,
    focusBefore: null,              // what had the focus before a dialog opened

    init() {
      this.restoreDept();
      this.restoreScroll();
      // Back from pasting a cut: done unless it came back with an error.
      try {
        const pending = sessionStorage.getItem(CUT_KEY);
        if (pending !== null) {
          sessionStorage.removeItem(CUT_KEY);
          const q = new URLSearchParams(window.location.search);
          if (q.has('ok') && !q.has('err') && this.clip && this.clip.at === pending) this.clearClipboard();
        }
      } catch (e) { /* storage turned off */ }
      // Copied in another tab, or this page shown again with the Back button.
      window.addEventListener('storage', e => {
        if (e.key === CLIP_KEY || e.key === null) this.clip = readClipboard();
      });
      // Shown again from the browser's back/forward cache (the Back button):
      // the page is as it was left, maybe with a question still open that
      // was answered since (a copy made, ready to make again) and out-of-date
      // shifts and Undo. Load it afresh instead, at the same place.
      window.addEventListener('pageshow', e => {
        if (!e.persisted) return;
        this.releaseSubmits();
        this.clip = readClipboard();
        this.rememberScroll(true);
        reloadPage();
      });
      window.addEventListener('click', e => this.guardClick(e), true);
      // Another department chosen: what it hides isn't selected any more, so
      // Copy, Delete and the bulk actions only take shifts you can see. It's
      // kept for this page while it reloads after a change.
      if (this.$watch) {
        this.$watch('dept', () => { this.dropHidden(); this.rememberDept(); });
        this.$watch('dialogOpen()', open => this.dialogChanged(open));
      }
    },
    dropHidden() { this.selected = this.selected.filter(id => this.visible(id)); },
    rememberDept() {
      try {
        sessionStorage.setItem(DEPT_KEY, JSON.stringify({ page: this.returnTo, dept: this.dept }));
      } catch (e) { /* storage turned off: it starts on All departments */ }
    },
    // The filter chosen on this page before it reloaded (if that department
    // is still on it): back after a change (a message in the address, or a
    // reload after a drag or Back; see rememberScroll) or with F5. Come to
    // the page any other way (a link, another week) and it starts on All
    // departments, so no rows are hidden without your choosing it then.
    restoreDept() {
      if (this.page !== 'week') return;
      try {
        const q = new URLSearchParams(window.location.search);
        const nav = (performance.getEntriesByType && performance.getEntriesByType('navigation')[0]) || {};
        const sc = JSON.parse(sessionStorage.getItem(SCROLL_KEY) || 'null');
        const reloaded = !!(sc && sc.reload && sc.page === this.returnTo && Date.now() - sc.at < SCROLL_KEEP_MS);
        if (!(q.has('ok') || q.has('err') || nav.type === 'reload' || reloaded)) {
          sessionStorage.removeItem(DEPT_KEY);
          return;
        }
        const s = JSON.parse(sessionStorage.getItem(DEPT_KEY) || 'null');
        if (s && s.page === this.returnTo && this.departments.includes(s.dept)) this.dept = s.dept;
      } catch (e) { /* storage turned off or damaged */ }
    },

    // --- Dialogs: double clicks, and the keyboard focus ---
    // (capture phase, before anything else sees the click)
    guardClick(e) {
      if (!e.isTrusted || e.detail === 0) return;  // a click from code, or Enter on a button
      const g = this.clickGuard, now = Date.now();
      if (g && now < g.until && Math.abs(e.clientX - g.x) <= CLICK_SLOP && Math.abs(e.clientY - g.y) <= CLICK_SLOP) {
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      this.lastClick = { x: e.clientX, y: e.clientY, at: now };
    },
    // A dialog opened or closed (dialogOpen() changed). If a click just did
    // it, a second click there is ignored for a moment. Opening, the focus
    // moves into it (unless it already went to one of its buttons) and Tab
    // stays inside (trapTab); closing, it goes back to where it was.
    dialogChanged(open) {
      const c = this.lastClick;
      if (c && Date.now() - c.at < 300) this.clickGuard = { x: c.x, y: c.y, until: c.at + DOUBLE_CLICK_MS };
      if (open) {
        const before = document.activeElement;
        this.focusBefore = before && before !== document.body && !before.closest('[data-dialog]') ? before : null;
        this.$nextTick(() => requestAnimationFrame(() => {
          const box = this.openDialogBox();
          if (box && !box.contains(document.activeElement)) box.focus();
        }));
        return;
      }
      const back = this.focusBefore;
      this.focusBefore = null;
      this.$nextTick(() => {
        const at = document.activeElement;     // the page, or a control of the dialog just hidden
        if (back && back.isConnected && back.getClientRects().length && !this.dialogOpen()
            && (!at || at === document.body || at.closest('[data-dialog]'))) back.focus();
      });
    },
    // The dialog showing now (its box, marked data-dialog), or null.
    openDialogBox() {
      return [...document.querySelectorAll('[data-dialog]')].find(el => el.getClientRects().length) || null;
    },
    // Tab and Shift+Tab with a dialog open go round its own controls, never
    // to the page behind it. True when a dialog is open.
    trapTab(e) {
      const box = this.openDialogBox();
      if (!box) return false;
      const items = [...box.querySelectorAll(FOCUSABLE)].filter(el => !el.disabled && el.type !== 'hidden'
        && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden');
      const at = document.activeElement;
      if (!items.length) {
        e.preventDefault();
        box.focus();
      } else if (!box.contains(at)) {
        e.preventDefault();
        (e.shiftKey ? items[items.length - 1] : items[0]).focus();
      } else if (e.shiftKey && (at === items[0] || at === box)) {
        e.preventDefault();
        items[items.length - 1].focus();
      } else if (!e.shiftKey && at === items[items.length - 1]) {
        e.preventDefault();
        items[0].focus();
      }
      return true;
    },

    // --- Week view: select a whole day, a person's week, the open shifts ---
    // Whether a shift's chip shows under the department filter: a person's
    // whole row shows or hides; an open shift goes by its own department.
    visible(id) {
      const s = this.shifts[id];
      if (!s) return false;
      if (s.employee_id) return s.employee_id in this.rowDepts && this.showRow(this.rowDepts[s.employee_id]);
      return this.showRow([s.role.split('||')[0]]);
    },
    shiftIds(test) { return Object.keys(this.shifts).filter(id => test(this.shifts[id], id)); },
    dayIds(day) { return this.shiftIds((s, id) => s.date === day && this.visible(id)); },
    personIds(employeeId) { return this.shiftIds(s => s.employee_id === employeeId); },
    openIds() { return this.shiftIds((s, id) => !s.employee_id && this.visible(id)); },
    allSelected(ids) { return ids.length > 0 && ids.every(id => this.selected.includes(id)); },
    // Select them all, or if they all are already, unselect them.
    toggleMany(ids) {
      if (this.allSelected(ids)) this.selected = this.selected.filter(id => !ids.includes(id));
      else this.selected = this.selected.concat(ids.filter(id => !this.selected.includes(id)));
    },
    // The day header's box: "all", "some" or "none" of its shifts selected.
    daySelection(day) {
      const ids = this.dayIds(day);
      if (this.allSelected(ids)) return 'all';
      return ids.some(id => this.selected.includes(id)) ? 'some' : 'none';
    },

    // --- Clipboard: copy or cut shifts, paste them on any day or week ---
    // "3 shifts · Ana Ruiz · Mon Nov 9 – Wed Nov 11", "4 shifts · Ana Ruiz,
    // Ben Ode and 1 open · Mon Nov 9", "2 shifts · open shifts · Tue Nov 10"
    summarize(ids) {
      const list = ids.map(id => this.shifts[id]).filter(Boolean)
        .sort((a, b) => (a.date + a.start).localeCompare(b.date + b.start));
      if (!list.length) return '';
      const people = [...new Set(list.filter(s => s.employee_id).map(s => s.name))];
      const open = list.filter(s => !s.employee_id).length;
      const parts = people.length > 2 ? [people[0], people[1], `${people.length - 2} more`] : [...people];
      if (open) parts.push(people.length ? `${open} open` : (open === 1 ? 'open shift' : 'open shifts'));
      const who = parts.length > 1 ? `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}` : parts[0];
      const first = list[0].date, last = list[list.length - 1].date;
      const when = first === last ? this.dayLabel(first) : `${this.dayLabel(first)} – ${this.dayLabel(last)}`;
      return `${list.length} shift${list.length === 1 ? '' : 's'} · ${who} · ${when}`;
    },
    setClipboard(mode, ids) {
      ids = ids.filter(id => this.shifts[id]);
      if (!ids.length) return;
      this.clip = {
        mode, items: ids.map(id => ({ id, week: this.shifts[id].week })),
        summary: this.summarize(ids), at: new Date().toISOString(),
      };
      writeClipboard(this.clip);
    },
    // Copy (or cut) the selected shifts; the selection is cleared and the
    // clipboard bar shows what was taken.
    copySelected() { this.setClipboard('copy', this.selected); this.selected = []; },
    cutSelected() { this.setClipboard('cut', this.selected); this.selected = []; },
    clearClipboard() { this.clip = null; writeClipboard(null); },
    isCut(id) { return !!this.clip && this.clip.mode === 'cut' && this.clip.items.some(i => i.id === id); },
    // Paste so the earliest shift starts on ``day``. row: an employee id
    // (theirs, if the shifts were one person's), "open", or "" (keep people).
    pasteAt(day, row) {
      const c = this.clip;
      if (!c || !day || this.submitting) return;
      // A month day's Copy clicked twice (or Ctrl+C, Ctrl+V straight after)
      // would paste the day onto itself: take it as one copy.
      const just = this.copiedDay;
      if (this.page === 'month' && just && just.day === day && Date.now() - just.at < COPY_REPEAT_MS) {
        this.say('Copied. Point at another day and click Paste, or press Ctrl+V.');
        return;
      }
      this.holdSubmits();
      if (c.mode === 'cut') {
        try { sessionStorage.setItem(CUT_KEY, c.at); } catch (e) { /* the clipboard just stays */ }
      }
      submitForm('/admin/schedule/paste', {
        items: c.items.map(i => `${i.week}|${i.id}`), mode: c.mode, day, row: row || '',
        return_to: this.returnTo,
      });
    },
    // The roster cell under the pointer, for pasting from the keyboard.
    pointAt(day, row) { this.pointed = day ? { day, row } : null; },
    // Paste where the pointer is (the week view's cell, the day page's day,
    // or the month view's day, people kept). False when there's nowhere to
    // paste.
    pastePointed() {
      if (!this.clip) return false;
      if (this.page === 'day') { this.pasteHere(); return true; }
      const p = this.page === 'month' ? this.monthPointed() : this.pointed;
      if (!p) return false;
      this.pasteAt(p.day, p.row);
      return true;
    },
    // A form's @submit: send it only once (a double click on "Copy" would
    // otherwise copy the day twice). Reset when the page comes back
    // (pageshow), or after SUBMIT_WAIT_MS.
    submitOnce(ev) {
      if (this.submitting) { ev.preventDefault(); return; }
      this.holdSubmits();
    },
    // A form is on its way: ignore repeats until the page changes, or for
    // SUBMIT_WAIT_MS if it doesn't (stopped while loading), so the page
    // can't be left with every form and key doing nothing.
    holdSubmits() {
      this.submitting = true;
      clearTimeout(this.submitTimer);
      this.submitTimer = setTimeout(() => { this.submitting = false; }, SUBMIT_WAIT_MS);
      this.rememberScroll();
    },
    // Sending a form (it comes back to this page with a message): note
    // where the page and the roster's own list were scrolled. The roster's
    // place on the screen is kept, as the message at the top may change
    // the height above it.
    // ``reload``: the page is about to be loaded again without a message
    // (reloadPage, after a drag or Back), not sent a form.
    rememberScroll(reload = false) {
      try {
        const box = document.querySelector('[data-keep-scroll]');
        sessionStorage.setItem(SCROLL_KEY, JSON.stringify({
          page: this.returnTo, y: window.scrollY, box: box ? box.scrollTop : 0,
          top: box ? box.getBoundingClientRect().top : null, at: Date.now(), reload,
        }));
      } catch (e) { /* storage turned off: it comes back at the top */ }
    },
    // Back with a message from a form sent here (or reloaded after a drag):
    // scroll back to where it was. If that leaves the message at the top
    // (data-flash) even partly out of view, show it as a note too; while
    // it's in full view, once is enough.
    restoreScroll() {
      let s = null;
      try {
        s = JSON.parse(sessionStorage.getItem(SCROLL_KEY) || 'null');
        sessionStorage.removeItem(SCROLL_KEY);
      } catch (e) { return; }
      const q = new URLSearchParams(window.location.search), msg = q.get('err') || q.get('ok');
      q.delete('ok');
      q.delete('err');
      const rest = q.toString(), here = window.location.pathname + (rest ? `?${rest}` : '');
      if (!s || !(msg || s.reload) || s.page !== here || !(Date.now() - s.at < SCROLL_KEEP_MS)) return;
      this.$nextTick(() => requestAnimationFrame(() => {
        const box = document.querySelector('[data-keep-scroll]');
        if (box) box.scrollTop = Number(s.box) || 0;
        if (box && typeof s.top === 'number') window.scrollBy(0, box.getBoundingClientRect().top - s.top);
        else window.scrollTo(0, Number(s.y) || 0);
        const top = document.querySelector('[data-flash]');
        if (msg && (top ? top.getBoundingClientRect().top < 0 : window.scrollY > 0)) this.say(msg);
      }));
    },
    releaseSubmits() {
      clearTimeout(this.submitTimer);
      this.submitting = false;
    },
    // Day timeline: copy all the day's shifts (people kept), or paste here.
    copyDay() { this.setClipboard('copy', this.shiftIds(s => s.date === this.pageDay)); },
    pasteHere() { this.pasteAt(this.pageDay, ''); },

    // --- "Copy day to..." ---
    openCopyDay(day) {
      this.cd = { open: true, day, targets: [], weeks: 0, keep: true, mode: 'add' };
    },
    // The day's shifts the copy takes (only the filtered department's).
    copyDayIds() { return this.copyDayIdsOf(this.cd.day); },
    // The same for any day (the week view greys out a day's Copy… without them).
    copyDayIdsOf(day) {
      if (this.page === 'month') return this.dayItems(day).map(i => i.id);
      return this.shiftIds(s => s.date === day && (!this.dept || s.role.split('||')[0] === this.dept));
    },
    toggleTarget(iso) {
      const i = this.cd.targets.indexOf(iso);
      if (i >= 0) this.cd.targets.splice(i, 1); else this.cd.targets.push(iso);
    },
    // Days in all: the ticked ones, then each later week the ticked days
    // and the day itself.
    copyDayCount() {
      const t = this.cd.targets.length, k = Number(this.cd.weeks) || 0;
      return t + k * (t + 1);
    },
    copyDayNote() {
      const n = this.copyDayIds().length;
      const what = n === 1 ? '1 shift' : `${n} shifts`;
      const only = this.dept ? ` (${this.dept} shifts only)` : '';
      if (!n) return `${this.dayLabel(this.cd.day)} has no ${this.dept ? this.dept + ' ' : ''}shifts to copy.`;
      return `${this.dayLabel(this.cd.day)}: ${what}${only}. Tick the days to copy ${n === 1 ? 'it' : 'them'} to.`;
    },
    copyDaySummary() {
      const days = this.copyDayCount(), k = Number(this.cd.weeks) || 0;
      if (!days) return 'Tick at least one day, or choose more weeks.';
      const weekday = iso => { const d = parseDate(iso); return d ? d.toLocaleDateString('en-CA', { weekday: 'short' }) : ''; };
      const each = [this.cd.day, ...this.cd.targets].sort().map(weekday).join(', ');
      const later = k === 1 ? ` Next week gets ${each} too.` : k ? ` Each of the next ${k} weeks gets ${each}.` : '';
      return `Copies to ${days} day${days === 1 ? '' : 's'} in all.${later}`;
    },

    // --- Month view: copy, paste and drag whole days and weeks ---
    // The draft shifts starting on a day shown: [{id, week}].
    dayItems(iso) { return Array.isArray(this.dayShifts[iso]) ? this.dayShifts[iso] : []; },
    dayCount(iso) { return this.dayItems(iso).length; },
    // Copy a day's shifts (people kept), as the day page's Copy day does.
    copyDayAt(iso) {
      const items = this.dayItems(iso).filter(i => i && i.id && i.week);
      if (!items.length) return;
      this.clip = {
        mode: 'copy', items: items.map(i => ({ id: i.id, week: i.week })),
        summary: `${plural(items.length, 'shift')} · ${this.dayLabel(iso)}`, at: new Date().toISOString(),
      };
      writeClipboard(this.clip);
      this.copiedDay = { day: iso, at: Date.now() };
    },
    // The day the keys copy or paste on: the one pointed at, else the one
    // tabbed to (keyboard focus only: after clicking a day's Copy and
    // moving away, Ctrl+V doesn't paste back on that day).
    monthPointed() {
      if (this.pointed && this.pointed.day) return { day: this.pointed.day, row: '' };
      const el = document.activeElement;
      const cell = el && el.closest ? el.closest('[data-month-day]') : null;
      let keyboard = false;
      try { keyboard = !!cell && el.matches(':focus-visible'); } catch (e) { /* an older browser */ }
      return keyboard ? { day: cell.dataset.monthDay, row: '' } : null;
    },
    // Dragging a day (or week) cell: only one with shifts, and only the cell
    // itself (a drag of selected text stays the browser's). The link inside
    // it isn't draggable, so it isn't dragged as a web address instead.
    monthDragStart(ev, kind, iso) {
      const count = kind === 'day' ? this.dayCount(iso) : (this.weekInfo(iso) || {}).count;
      const dt = ev.dataTransfer;
      if (ev.target !== ev.currentTarget || !count || !dt) return;
      try { dt.clearData(); } catch (e) { /* nothing set yet */ }
      dt.setData('text/plain', kind === 'day' ? shortDay(iso) : `The week of ${this.weekInfo(iso).short}`);
      dt.effectAllowed = 'copy';
      this.mDrag = { kind, from: iso };
    },
    // Over a cell of the same kind (not the one dragged): it takes the drop.
    monthDragOver(ev, kind, iso) {
      const d = this.mDrag;
      if (!d || d.kind !== kind || d.from === iso) {
        if (d && this.mOver === `${kind}:${iso}`) this.mOver = '';
        return;
      }
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'copy';
      this.mOver = `${kind}:${iso}`;
    },
    monthDragLeave(ev, kind, iso) {
      if (ev.relatedTarget && ev.currentTarget.contains(ev.relatedTarget)) return;
      if (this.mOver === `${kind}:${iso}`) this.mOver = '';
    },
    monthDrop(ev, kind, iso) {
      const d = this.mDrag;
      this.monthDragEnd();
      if (!d || d.kind !== kind) return;
      ev.preventDefault();
      if (d.from === iso) return;
      if (kind === 'day') this.openDayDrop(d.from, iso);
      else this.openCopyWeek(d.from, [iso]);
    },
    monthDragEnd() { this.mDrag = null; this.mOver = ''; },
    // The cell's look while dragging: the drop target, or the one dragged.
    // "!" so the highlight also shows on a day of another month (bg-slate-50).
    monthCellClass(kind, iso) {
      if (this.mOver === `${kind}:${iso}`) return '!bg-indigo-100 ring-2 ring-inset ring-indigo-500';
      const d = this.mDrag;
      return d && d.kind === kind && d.from === iso ? 'opacity-50' : '';
    },
    // A day dropped on another day: ask first (Enter copies).
    openDayDrop(from, to) {
      if (!this.dayCount(from)) return;
      this.dc = { open: true, from, to, keep: true, mode: 'add' };
      this.focusOnceShown('day-drop-yes', () => this.dc.open);
    },
    // Focus a dialog's button once it shows (x-show waits a frame).
    focusOnceShown(id, stillOpen) {
      this.$nextTick(() => requestAnimationFrame(() => {
        const el = document.getElementById(id);
        if (el && stillOpen()) el.focus();
      }));
    },
    dayDropQuestion() {
      const d = this.dc;
      return `Copy ${shortDay(d.from)} (${plural(this.dayCount(d.from), 'shift')}) to ${shortDay(d.to)}?`;
    },
    // What the drop will do with the choice made (as copyWeekSummary does).
    dayDropNote() {
      const n = this.dayCount(this.dc.to), to = shortDay(this.dc.to);
      if (!n) return `${to} has no shifts yet.`;
      const then = {
        add: 'these are added alongside',
        replace: 'its draft shifts are replaced',
        skip: "it's left alone, so nothing is copied",
      }[this.dc.mode] || '';
      return `${to} already has ${plural(n, 'shift')}: ${then}.`;
    },
    // A week of the month view, or of the ones after it: {iso, label, short, count, page}.
    weekInfo(iso) { return this.monthWeeks.find(w => w.iso === iso) || null; },
    // Copy a week: into ``targets`` (dropped on a week), or with none, tick
    // the weeks to copy it into.
    openCopyWeek(source, targets) {
      if (!(this.weekInfo(source) || {}).count) return;
      this.cw = { open: true, source, targets: targets ? [...targets] : [], keep: true, mode: 'skip', pick: !targets };
      if (targets) this.focusOnceShown('copy-week-yes', () => this.cw.open);
    },
    // The weeks "Copy to..." offers: the others shown here, and the
    // cfg.copyAhead weeks after the one copied (cfg.weeks has them, in order).
    copyWeekChoices() {
      const list = this.monthWeeks, at = list.findIndex(w => w.iso === this.cw.source);
      if (at < 0) return [];
      return list.filter((w, i) => i !== at && (w.page || (i > at && i <= at + this.copyAhead)));
    },
    toggleWeek(iso) {
      const i = this.cw.targets.indexOf(iso);
      if (i >= 0) this.cw.targets.splice(i, 1); else this.cw.targets.push(iso);
    },
    copyWeekTitle() {
      const src = this.weekInfo(this.cw.source);
      if (!src) return '';
      const what = `Copy the week of ${src.short} (${plural(src.count, 'shift')})`;
      if (this.cw.pick) return what;
      const to = this.weekInfo(this.cw.targets[0]);
      return to ? `${what} to the week of ${to.short}?` : what;
    },
    // What the copy will do, under the choices.
    copyWeekSummary() {
      const weeks = this.cw.targets.map(iso => this.weekInfo(iso)).filter(Boolean);
      if (!weeks.length) return 'Tick at least one week to copy it to.';
      const busy = weeks.filter(w => w.count);
      const into = weeks.length === 1 ? `the week of ${weeks[0].short}` : `${weeks.length} weeks`;
      let text = `Copies each shift into ${into}, on the same weekday and time.`;
      if (busy.length) {
        const one = busy.length === 1;
        const who = weeks.length === 1 ? `It already has ${plural(busy[0].count, 'shift')}`
          : `${busy.length} of them already ${one ? 'has' : 'have'} shifts`;
        const then = {
          skip: one ? "it's left alone" : "they're left alone",
          add: 'these are added alongside',
          replace: one ? 'its draft shifts are replaced' : 'their draft shifts are replaced',
        }[this.cw.mode] || '';
        text += ` ${who}: ${then}.`;
      }
      return text;
    },

    // --- Keyboard shortcuts (@keydown.window="onKey($event)") ---
    // A dialog or overlay is open: other shortcuts wait until it's closed.
    dialogOpen() {
      return !!(this.dlg || this.cd.open || this.copyOpen || this.tplOpen || this.autoOpen
                || this.breaksOpen || this.keysOpen || this.delOpen || this.dc.open || this.cw.open);
    },
    // A short note for a few seconds (why Undo can't be done now, where to
    // point before pasting...).
    say(text) {
      this.hint = text;
      clearTimeout(this.hintTimer);
      this.hintTimer = setTimeout(() => { this.hint = ''; }, 5000);
    },
    onKey(e) {
      if (e.isComposing || typeof e.key !== 'string') return;
      const mod = e.ctrlKey || e.metaKey;           // ⌘ on a Mac works like Ctrl
      const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
      if (key === 'Tab') {
        if (!mod && !e.altKey && !e.defaultPrevented && this.dialogOpen()) this.trapTab(e);
        return;
      }
      if (key === 'Escape') {
        // An open dialog closes itself (its own @keydown.escape.window);
        // with none open, Esc clears the selection.
        this.hint = '';
        if (!this.dialogOpen()) this.selected = [];
        // A change is on its way (e.g. Esc to close the shift dialog just
        // after saving): don't let Esc also stop the page loading, as the
        // browser would. The change may well be saved already; this way the
        // page comes back showing it.
        if (this.submitting) e.preventDefault();
        return;
      }
      if (this.dlg) {
        // The shift dialog: Ctrl+Enter saves it, even from a box.
        if (mod && key === 'Enter' && !e.altKey) {
          e.preventDefault();
          if (!e.repeat) this.saveShift();
        }
        return;
      }
      if (this.delOpen) {
        // "Delete 3 shifts?": Enter deletes, unless one of its buttons has
        // the focus (then Enter presses that button).
        const onButton = e.target && e.target.closest && e.target.closest('#delete-confirm button');
        if (key === 'Enter' && !mod && !e.altKey && !onButton) {
          e.preventDefault();
          if (!e.repeat) this.deleteSelected();
        }
        return;
      }
      if (this.dialogOpen()) {
        if (key === '?' && this.keysOpen && !mod && !e.altKey) this.keysOpen = false;
        return;
      }
      // Typing in a box, Alt (and AltGr) combinations, a timeline drag, or a
      // change already on its way: leave the key alone.
      if (typingIn(e.target) || e.altKey || this.drag || this.submitting) return;
      if (mod ? this.ctrlShortcut(e, key) : this.plainShortcut(e, key)) e.preventDefault();
    },
    // Ctrl + a key. True when it was used (the browser's own action is skipped).
    ctrlShortcut(e, key) {
      if (key === 'z') {
        if (!e.repeat) this.undoRedo(e.shiftKey ? 'redo' : 'undo');
        return true;
      }
      if (e.shiftKey) return false;                 // Ctrl+Shift+C etc. stay the browser's
      if (key === 'y') {
        if (!e.repeat) this.undoRedo('redo');
        return true;
      }
      if (key === 'c') return this.copyKey();
      if (key === 'x') return this.cutKey();
      if (key === 'v') {
        if (!e.repeat) this.pasteKey();
        return true;
      }
      if (key === 'a') return this.selectAllKey();
      return false;
    },
    // A key on its own. True when it was used.
    plainShortcut(e, key) {
      const go = url => {
        if (!url) return false;
        if (!e.repeat) window.location.href = url;
        return true;
      };
      if (key === '?') { this.keysOpen = true; return true; }
      if (key === 'Delete' || key === 'Backspace') {
        if (!this.selected.length) return false;
        if (!e.repeat) this.askDelete();
        return true;
      }
      if (key === 'ArrowLeft' && !e.shiftKey) return go(this.urls.prev);
      if (key === 'ArrowRight' && !e.shiftKey) return go(this.urls.next);
      if (key === 't') return go(this.urls.today);
      if (key === 'w') return go(this.urls.week);
      if (key === 'n' && this.page !== 'month') {    // the month view has no shift dialog
        if (!e.repeat) this.addKey();
        return true;
      }
      return false;
    },
    // Ctrl+Z / Ctrl+Y: press the page's Undo or Redo button (#undo-form,
    // #redo-form), or say why there's nothing to do.
    undoRedo(kind) {
      const t = this[kind];
      if (!t) {
        this.say(`There's nothing to ${kind} on this page.`);
        return;
      }
      if (!t.ok) {
        this.say(t.why || `That can't be ${kind === 'undo' ? 'undone' : 'redone'} now.`);
        return;
      }
      const form = document.getElementById(`${kind}-form`);
      if (!form) return;
      this.holdSubmits();
      form.submit();
    },
    // Ctrl+C: copy the selected shifts, or on the day page the whole day,
    // or on the month view the day pointed at. Text selected on the page is
    // copied as usual instead.
    copyKey() {
      if (textSelected()) return false;
      if (this.selected.length) {
        this.copySelected();
        return true;
      }
      if (this.page === 'month') {
        const p = this.monthPointed();
        if (!p) this.say('Point at a day, then press Ctrl+C.');
        else if (!this.dayCount(p.day)) this.say(`There are no shifts on ${shortDay(p.day)} to copy.`);
        else this.copyDayAt(p.day);
        return true;
      }
      if (this.page === 'week') {
        this.say(SELECT_FIRST.replace('KEY', 'C'));
        return true;
      }
      if (this.page !== 'day') return false;
      if (!this.shiftIds(s => s.date === this.pageDay).length) this.say('There are no shifts on this day to copy.');
      else this.copyDay();
      return true;
    },
    // Ctrl+X: cut the selected shifts (week view).
    cutKey() {
      if (this.selected.length) {
        this.cutSelected();
        return true;
      }
      if (this.page !== 'week' || textSelected()) return false;
      this.say(SELECT_FIRST.replace('KEY', 'X'));
      return true;
    },
    // Ctrl+V: paste on the day pointed at (on the day page, on its day).
    pasteKey() {
      if (!this.clip) {
        this.say({ day: 'Nothing is copied yet. Ctrl+C copies this day.',
                   month: 'Nothing is copied yet. Point at a day and press Ctrl+C.' }[this.page]
                 || 'Nothing is copied yet. Select some shifts, then press Ctrl+C.');
      } else if (!this.pastePointed()) {
        this.say(this.page === 'month' ? 'Point at a day, then press Ctrl+V.'
                                       : "Point at a day in someone's row, then press Ctrl+V.");
      }
    },
    // Ctrl+A (week view): select every shift showing (the department filter
    // decides). The day and month pages have nothing to select: rather than
    // highlight the page's text (Ctrl+C would then copy that text), say how
    // to copy there.
    selectAllKey() {
      if (this.page === 'day') {
        this.say('Ctrl+C copies this whole day; there\'s nothing to select first.');
        return true;
      }
      if (this.page === 'month') {
        this.say('Point at a day and press Ctrl+C to copy it; there\'s nothing to select first.');
        return true;
      }
      if (this.page !== 'week') return false;
      const ids = this.shiftIds((s, id) => this.visible(id));
      if (ids.length) this.selected = ids;
      else this.say('There are no shifts showing to select.');
      return true;
    },
    // N: add a shift. Day page: on its day. Week view: on the cell pointed
    // at (that person, or an open shift on the Unassigned row), else today
    // if it's in the week shown, else the week's first day.
    addKey() {
      if (this.page === 'day') {
        this.openAdd({ date: this.pageDay });
        return;
      }
      const p = this.pointed;
      if (p) {
        this.openAdd(p.row && p.row !== 'open' ? { employee_id: p.row, date: p.day } : { date: p.day });
        return;
      }
      const days = this.weekDaysOf(this.weekOf).map(d => d.iso);
      this.openAdd({ date: days.includes(this.today) || !days.length ? this.today : days[0] });
    },
    // Delete (or Backspace): ask "Delete 3 shifts?" first.
    askDelete() {
      if (!this.selected.length || !document.getElementById('bulk-delete')) return;
      this.delOpen = true;
      // Once it shows (x-show waits a frame), so Enter and Tab start on Delete.
      this.$nextTick(() => requestAnimationFrame(() => {
        const yes = document.getElementById('delete-confirm-yes');
        if (yes && this.delOpen) yes.focus();
      }));
    },
    deleteQuestion() {
      const n = this.selected.length;
      return `Delete ${n} shift${n === 1 ? '' : 's'}?`;
    },
    // Delete them with the bulk bar's Delete button (#bulk-delete), so it's
    // the same action, message and Undo as clicking it.
    deleteSelected() {
      this.delOpen = false;
      const btn = document.getElementById('bulk-delete');
      if (btn && this.selected.length && !this.submitting) btn.click();
    },
    // Ctrl+Enter in the shift dialog: save it as its Save / Add button does
    // (#shift-form). Waits until a time typed in a box is taken in: the time
    // picker hands it over on the next tick, and the break worked out from
    // it reaches the page just after.
    saveShift() {
      this.$nextTick(() => queueMicrotask(() => {
        const form = document.getElementById('shift-form');
        if (!form || !this.dlg || this.submitting) return;
        if (form.requestSubmit) form.requestSubmit();
        else { const save = document.getElementById('shift-save'); if (save) save.click(); }
      }));
    },

    // --- Week view: select, drag to move/copy, drop on a shift to swap ---
    chipClick(ev, id) {
      // Shift-click also highlights the text between clicks; drop that, so
      // Ctrl+C then copies the shifts rather than the text.
      if (ev.shiftKey && window.getSelection) window.getSelection().removeAllRanges();
      if (ev.shiftKey || ev.ctrlKey || ev.metaKey || this.selected.length) this.toggleSelect(id);
      else this.openEdit(id);
    },
    toggleSelect(id) {
      const i = this.selected.indexOf(id);
      if (i >= 0) this.selected.splice(i, 1); else this.selected.push(id);
    },
    isSelected(id) { return this.selected.includes(id); },
    dragStart(ev, id) {
      this.dragId = id;
      ev.dataTransfer.effectAllowed = 'copyMove';
      ev.dataTransfer.setData('text/plain', id);
    },
    dragEnd() { this.dragId = null; this.dropTarget = ''; },
    async dropOnCell(ev, day, employeeId) {
      const id = this.dragId;
      this.dragEnd();
      if (!id) return;
      const s = this.shifts[id];
      const copy = ev.ctrlKey || ev.altKey;
      if (!copy && s.date === day && s.employee_id === employeeId) return;
      await this.post('/admin/schedule/shift/move-to', {
        shift_id: id, week: s.week, day, employee_id: employeeId, duplicate: copy ? '1' : '',
        version: this.shiftVersion(id),
      });
    },
    // Dropped on another shift: swap the people. Holding Ctrl (or Alt) it's
    // a copy, and with the same person on both (or both open) there's no
    // one to swap, so it's a move: either way it goes to the cell under it
    // (the target's day and row), as a drop anywhere else in the cell does.
    async dropOnChip(ev, targetId) {
      const t = this.shifts[targetId], s = this.shifts[this.dragId];
      if (t && s && this.dragId !== targetId
          && (ev.ctrlKey || ev.altKey || (s.employee_id || '') === (t.employee_id || ''))) {
        await this.dropOnCell(ev, t.date, t.employee_id || '');
        return;
      }
      const id = this.dragId;
      this.dragEnd();
      if (!id || id === targetId) return;
      await this.post('/admin/schedule/shift/swap', {
        week: this.shifts[id].week, a: id, b: targetId,
        version_a: this.shiftVersion(id), version_b: this.shiftVersion(targetId),
      });
    },
    // A shift's version as this page shows it, sent with a change so it's
    // refused if someone changed the shift since (app/versions.py).
    shiftVersion(id) {
      const s = this.shifts[id];
      return s && s.version ? String(s.version) : '';
    },
    async post(url, data) {
      this.actionError = '';
      try {
        const r = await fetch(url, { method: 'POST', body: new URLSearchParams(data) });
        const out = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(out.error || 'That change could not be saved.');
        this.rememberScroll(true);
        reloadPage();
      } catch (e) {
        this.actionError = e.message;
      }
    },

    // --- Department filter (week roster) ---
    showRow(depts) { return !this.dept || depts.includes(this.dept); },

    // --- Shift dialog ---
    openAdd(defaults) {
      this.f = { ...blank, also: [], ...defaults };
      // Someone the dialog doesn't offer (inactive, or with no role yet: a
      // row kept for their shifts this week) can't be given a new shift, so
      // it starts as an open shift, with every role and the quick fill.
      if (this.f.employee_id && !this.employees.some(e => e.id === this.f.employee_id)) this.f.employee_id = '';
      if (this.f.employee_id && !this.f.role) {
        const emp = this.employees.find(e => e.id === this.f.employee_id);
        if (emp && emp.roles.length) this.f.role = emp.roles[0];
      }
      this.dupFrom = null;
      this.breakTouched = false;
      this.confirmDelete = false;
      this.autoBreak();
      this.dlg = true;
      this.loadCandidates();
      this.loadQuick(true);
    },
    openEdit(id) {
      if (!this.shifts[id]) return;
      this.f = { ...blank, ...this.shifts[id], also: [] };
      this.dupFrom = null;
      this.breakTouched = true;
      this.confirmDelete = false;
      this.dlg = true;
      this.loadCandidates();
      this.loadQuick(true);
    },
    // Turn the open shift into a new one with the same details, to save for
    // someone else, another day, or (ticking days) several days at once.
    duplicate() {
      const src = this.f;
      this.dupFrom = { name: src.employee_id ? src.name : '', employee_id: src.employee_id,
                       date: src.date, start: src.start, end: src.end };
      this.f = { ...src, id: '', week: '', version: '', series: false, scope: 'one', repeat_until: '', also: [] };
      this.confirmDelete = false;
      this.loadCandidates();
      this.loadQuick(true);
    },
    dupNote() {
      const d = this.dupFrom;
      if (!d) return '';
      const whose = d.name ? `${d.name}'s shift` : 'the open shift';
      return `A copy of ${whose} on ${this.dayLabel(d.date)}. Change the person or the day, or tick more days, then add it.`;
    },
    // The copy would overlap the original for the same person.
    doubleBooked() {
      const d = this.dupFrom, f = this.f;
      if (!d || f.id || !d.employee_id || f.employee_id !== d.employee_id) return false;
      if (f.date !== d.date && !f.also.includes(d.date)) return false;
      const s1 = this.toMinutes(d.start), s2 = this.toMinutes(f.start), len = this.lengthMinutes();
      if (s1 === null || s2 === null || !len) return false;
      let len1 = this.toMinutes(d.end) - s1;
      if (len1 <= 0) len1 += 1440;
      return s1 < s2 + len && s2 < s1 + len1;
    },
    // The seven days of the schedule week holding the dialog's date.
    weekDays() { return this.weekDaysOf(this.f.date); },
    // The seven days of the schedule week holding ``iso``: [{iso, label}].
    weekDaysOf(iso) {
      const day = parseDate(iso);
      if (!day) return [];
      const back = ((day.getDay() + 6) % 7 - this.weekStart + 7) % 7;   // getDay(): Sunday=0
      const first = new Date(day.getFullYear(), day.getMonth(), day.getDate() - back);
      return Array.from({ length: 7 }, (_, i) => {
        const d = new Date(first.getFullYear(), first.getMonth(), first.getDate() + i);
        return { iso: isoDate(d), label: d.toLocaleDateString('en-CA', { weekday: 'short' }) + ' ' + d.getDate() };
      });
    },
    toggleAlso(iso) {
      const i = this.f.also.indexOf(iso);
      if (i >= 0) this.f.also.splice(i, 1); else this.f.also.push(iso);
    },
    // After the date changes: keep only extra days in its week, not the date itself.
    syncAlso() {
      const week = this.weekDays().map(d => d.iso);
      this.f.also = this.f.also.filter(d => d !== this.f.date && week.includes(d));
    },
    // "Fri Nov 13", as everywhere else on these pages (see shortDay).
    dayLabel(iso) { return shortDay(iso); },
    // Minutes into the shift a break can start and still end inside it.
    breakRoom() {
      return Math.max(0, this.lengthMinutes() - (Number(this.f.break_minutes) || 0) + 1);
    },
    // Who can work the shift as it stands, best first (refetched as it changes).
    loadCandidates() {
      clearTimeout(this.candTimer);
      this.candTimer = setTimeout(async () => {
        const f = this.f;
        if (!f.role || !f.date || !f.start || !f.end || f.start === f.end) { this.cands = []; return; }
        this.candLoading = true;
        try {
          const q = new URLSearchParams({
            role: f.role, day: f.date, start: f.start, end: f.end,
            break_minutes: f.break_minutes || 0, shift_id: f.id,
          });
          const r = await fetch('/admin/schedule/candidates?' + q);
          this.cands = r.ok ? (await r.json()).candidates : [];
        } catch (e) {
          this.cands = [];
        }
        this.candLoading = false;
      }, 250);
    },
    pick(c) { this.f.employee_id = c.id; this.loadQuick(); },
    // The Employee list: everyone who can be given a shift and, editing a
    // shift of someone who can't any more (inactive, or no role), them
    // first, so the dialog shows whose shift it is rather than "Open
    // shift" (cantKeep says to choose someone else).
    employeeChoices() {
      const f = this.f;
      if (!f.employee_id || this.employees.some(e => e.id === f.employee_id)) return this.employees;
      const why = this.inactive.includes(f.employee_id) ? 'inactive' : 'no role';
      return [{ id: f.employee_id, name: `${f.name || 'Someone'} (${why})`, roles: f.role ? [f.role] : [] },
              ...this.employees];
    },
    cantKeep() {
      const f = this.f;
      if (!f.employee_id || this.employees.some(e => e.id === f.employee_id)) return '';
      const who = f.name || 'This person', why = this.inactive.includes(f.employee_id) ? 'is inactive' : 'holds no role';
      return `${who} ${why}, so the shift can't be saved for them: choose someone else, or Open shift.`;
    },
    roleChoices() {
      if (!this.f.employee_id) return this.roles;
      const emp = this.employeeChoices().find(e => e.id === this.f.employee_id);
      const held = emp ? emp.roles : [];
      return this.roles.filter(r => held.includes(r.value));
    },
    onEmployeeChange() {
      const choices = this.roleChoices();
      if (!choices.some(r => r.value === this.f.role)) {
        this.f.role = choices.length ? choices[0].value : '';
        this.loadCandidates();      // the list is for the role, which just changed
      }
      this.loadQuick();
    },
    toMinutes(hhmm) {
      if (!hhmm || !hhmm.includes(':')) return null;
      const [h, m] = hhmm.split(':').map(Number);
      return h * 60 + m;
    },
    lengthMinutes() {
      const s = this.toMinutes(this.f.start), e = this.toMinutes(this.f.end);
      if (s === null || e === null || s === e) return 0;
      return e > s ? e - s : e + 1440 - s;
    },
    endsNextDay() {
      const s = this.toMinutes(this.f.start), e = this.toMinutes(this.f.end);
      return s !== null && e !== null && e <= s;
    },
    lengthLabel() {
      const m = this.lengthMinutes();
      if (!m) return '';
      const paid = Math.max(0, m - (Number(this.f.break_minutes) || 0));
      return `${(m / 60).toFixed(2).replace(/\.?0+$/, '')}h shift, ${(paid / 60).toFixed(2).replace(/\.?0+$/, '')}h paid`;
    },
    autoBreak() {
      if (this.breakTouched) return;
      const hours = this.lengthMinutes() / 60;
      const b = this.breakRule;
      this.f.break_minutes = b.enabled && hours > b.trigger_hours ? b.minutes : 0;
    },
    // Whether the planned break time (if any) still fits inside the shift.
    breakFits() {
      const s = this.toMinutes(this.f.start), b = this.toMinutes(this.f.break_time);
      if (s === null || b === null) return true;
      return (b - s + 1440) % 1440 + (Number(this.f.break_minutes) || 0) <= this.lengthMinutes();
    },

    // --- Quick fill (the shift dialog's row of standard and recent shifts) ---
    // Ask /admin/schedule/quick-shifts (app/quick_fill.py) for the date and
    // person, a moment after the last change. ``fresh``: forget the last
    // answer first (a new dialog, or another date), so it isn't offered
    // meanwhile. A failed request just leaves the row empty.
    loadQuick(fresh = false) {
      clearTimeout(this.quickTimer);
      const seq = ++this.quickSeq;
      if (fresh) this.quick = { ...NO_QUICK };
      this.quickTimer = setTimeout(async () => {
        const day = this.f.date, employeeId = this.f.employee_id || '';
        if (!day) { this.quick = { ...NO_QUICK }; return; }
        let data = {};
        try {
          const q = new URLSearchParams({ day, employee_id: employeeId, shift_id: this.f.id || '' });
          const r = await fetch('/admin/schedule/quick-shifts?' + q);
          data = r.ok ? await r.json() : {};
        } catch (e) { /* offline or the server is busy: no quick fill this time */ }
        if (seq !== this.quickSeq) return;          // a newer request is on its way
        const list = v => (Array.isArray(v) ? v : []).filter(c => c && typeof c.value === 'string'
          && typeof c.start === 'string' && typeof c.end === 'string' && c.start !== c.end);
        this.quick = { day, employee_id: employeeId, slots: list(data && data.slots), recent: list(data && data.recent) };
      }, 250);
    },
    // The picks to show: recent shifts first (only the person's they were
    // asked for), then the standard shifts, in roles the role list offers.
    quickChips() {
      const q = this.quick, f = this.f;
      const held = this.roleChoices().map(r => r.value);
      const recent = q.employee_id && q.employee_id === (f.employee_id || '') ? q.recent : [];
      return recent.map((c, i) => ({ ...c, kind: 'recent', key: 'r' + i }))
        .concat(q.slots.map((c, i) => ({ ...c, kind: 'slot', key: 's' + i })))
        .filter(c => held.includes(c.value));
    },
    // The date a pick is for: a standard shift's own (the next morning for
    // one after midnight), else the date the picks were asked for.
    quickDay(c) { return (c.kind === 'slot' && c.day) || this.quick.day; },
    quickOn(c) {
      const f = this.f;
      return c.value === f.role && c.start === f.start && c.end === f.end && this.quickDay(c) === f.date;
    },
    quickTitle(c) {
      const role = `${c.role_title} (${c.department})`;
      if (c.kind === 'recent') {
        const b = Number(c.break_minutes) || 0;
        return `${role}, ${b ? b + ' min break' : 'no break'}`;
      }
      const left = Number(c.missing) || 0, count = Number(c.count) || 0, open = Number(c.open) || 0;
      let state = count > 1 ? (left ? `${left} of ${count} still needed` : `all ${count} planned`)
        : (left ? 'still needed' : 'already planned');
      // Open shifts planned for it count as planned. Say so: adding one more
      // for someone would leave the open one on the kiosk.
      if (open && left) state += `, besides ${plural(open, 'open shift')}`;
      else if (open) {
        const them = open === 1 ? 'the open shift' : 'the open shifts';
        state = (count > open ? `${state}, ${open} as ${open === 1 ? 'an open shift' : 'open shifts'}`
          : (open === 1 ? 'an open shift covers it' : 'open shifts cover it'))
          + `; assign ${them} on the roster rather than add another`;
      }
      return `From Staffing needs: ${state}`;
    },
    // Fill in the role, times and break from a pick (nothing is saved). A
    // standard shift that starts after midnight moves the date to that
    // morning; any other pick puts it back on the date the picks are for.
    applyQuick(c) {
      const f = this.f, day = this.quickDay(c);
      if (day && day !== f.date) { f.date = day; this.syncAlso(); }
      f.role = c.value;
      f.start = c.start;
      f.end = c.end;
      if (c.kind === 'recent') {
        f.break_minutes = Number(c.break_minutes) || 0;
        this.breakTouched = true;
      } else {
        this.breakTouched = false;
        this.autoBreak();
      }
      if (!this.breakFits()) f.break_time = '';     // Plan breaks picks a new one
      this.loadCandidates();
    },

    // --- Day timeline drag (move, or resize from either end) ---
    // cfg.window = {start: "YYYY-MM-DDTHH:MM:SS", minutes}
    minutesFromWindow(iso) {
      return (new Date(iso).getTime() - new Date(cfg.window.start).getTime()) / 60000;
    },
    shiftMinutes(id) {
      const s = this.shifts[id];
      const start = this.minutesFromWindow(`${s.date}T${s.start}`);
      let len = this.toMinutes(s.end) - this.toMinutes(s.start);
      if (len <= 0) len += 1440;
      return [start, start + len];
    },
    barStyle(id, left, width) {
      if (!this.drag || this.drag.id !== id) return `left:${left}%;width:${width}%`;
      const total = cfg.window.minutes;
      const l = Math.max(0, this.drag.start) / total * 100;
      const r = Math.min(total, this.drag.end) / total * 100;
      return `left:${l}%;width:${Math.max(0, r - l)}%`;
    },
    dragLabel(id) {
      if (!this.drag || this.drag.id !== id) return '';
      const fmt = m => {
        const d = new Date(new Date(cfg.window.start).getTime() + m * 60000);
        let h = d.getHours();
        const ap = h < 12 ? 'a' : 'p';
        h = h % 12 || 12;
        return `${h}:${String(d.getMinutes()).padStart(2, '0')}${ap}`;
      };
      return `${fmt(this.drag.start)}–${fmt(this.drag.end)}`;
    },
    startDrag(ev, id, mode) {
      if (ev.button !== 0) return;
      const track = ev.currentTarget.closest('[data-track]');
      const [start, end] = this.shiftMinutes(id);
      this.dragError = '';
      this.drag = {
        id, mode, start, end, origStart: start, origEnd: end,
        x0: ev.clientX, pxPerMin: track.getBoundingClientRect().width / cfg.window.minutes, moved: false,
      };
      const move = e => this.onDrag(e);
      const up = e => {
        window.removeEventListener('pointermove', move);
        window.removeEventListener('pointerup', up);
        this.endDrag(e);
      };
      window.addEventListener('pointermove', move);
      window.addEventListener('pointerup', up);
      ev.preventDefault();
    },
    onDrag(ev) {
      const d = this.drag;
      if (!d) return;
      const dx = ev.clientX - d.x0;
      if (Math.abs(dx) > 3) d.moved = true;
      if (!d.moved) return;
      // Snap to quarter hours on the clock (the window starts on the hour).
      const raw = dx / d.pxPerMin, snap = m => Math.round(m / 15) * 15;
      if (d.mode === 'move') { d.start = snap(d.origStart + raw); d.end = d.start + (d.origEnd - d.origStart); }
      else if (d.mode === 'start') { d.start = Math.min(snap(d.origStart + raw), d.origEnd - 15); }
      else { d.end = Math.max(snap(d.origEnd + raw), d.origStart + 15); }
    },
    // ``ev``: the pointerup. A bar opens its dialog on it, before the click
    // that follows, so it counts as the click (guardClick): the rest of a
    // double click there doesn't land on the backdrop and close it again.
    async endDrag(ev) {
      const d = this.drag;
      if (!d) return;
      if (!d.moved || (d.start === d.origStart && d.end === d.origEnd)) {
        this.drag = null;
        if (!d.moved) {
          if (ev && ev.isTrusted) this.lastClick = { x: ev.clientX, y: ev.clientY, at: Date.now() };
          this.openEdit(d.id);
        }
        return;
      }
      const iso = m => {
        const t = new Date(new Date(cfg.window.start).getTime() + m * 60000);
        const p = n => String(n).padStart(2, '0');
        return `${t.getFullYear()}-${p(t.getMonth() + 1)}-${p(t.getDate())}T${p(t.getHours())}:${p(t.getMinutes())}`;
      };
      const body = new URLSearchParams({
        shift_id: d.id, week: this.shifts[d.id].week, start: iso(d.start), end: iso(d.end),
        version: this.shiftVersion(d.id),
      });
      try {
        const r = await fetch('/admin/schedule/shift/move', { method: 'POST', body });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.error || 'Could not move the shift.');
        this.rememberScroll(true);
        reloadPage();
      } catch (e) {
        this.dragError = e.message;
        this.drag = null;
      }
    },
  };
}
