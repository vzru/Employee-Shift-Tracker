/*
 * Cash tab: the float sheet, count sheet and shift change count pages
 * (saved as you type) and the cash settings page. With records off
 * (cfg.calcOnly) the count page is only a calculator: the server works out
 * each change and saves nothing.
 *
 * The browser never does money math. Every change sends the whole form, as
 * typed, to the server, which reads it with app/cash_calc.py (integer cents)
 * and sends back the figures to show: line totals, the summary, warnings,
 * and a message for any field it couldn't read.
 *
 * Loaded before Alpine (which is deferred), so x-data="countSheet(...)" can
 * find these functions.
 */

/* Puts the cursor in the last matching field, just added. Alpine's x-show
   shows a list that was empty on the next animation frame, after $nextTick,
   and a hidden field can't take the cursor, so this waits for that frame. */
function cashFocusLast(page, selector) {
  page.$nextTick(() => requestAnimationFrame(() => {
    const fields = page.$root.querySelectorAll(selector);
    if (fields.length) fields[fields.length - 1].focus();
  }));
}

function cashNewId() {
  return Math.random().toString(16).slice(2, 10) + Date.now().toString(16).slice(-4);
}

function cashNowHHMM() {
  const d = new Date();
  return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}

function cashSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/* Tailwind classes for a Balanced / Over / Short badge. */
function cashBadge(status) {
  if (status === 'Over') return 'bg-amber-100 text-amber-800 ring-amber-300';
  if (status === 'Short') return 'bg-red-100 text-red-800 ring-red-300';
  return 'bg-emerald-100 text-emerald-800 ring-emerald-300';
}

/*
 * Keyboard: Enter moves to the next field like Tab (Shift+Enter goes back),
 * and a field's text is selected when it gets focus so typing replaces it.
 */
function cashKeys(root) {
  const fieldsIn = () => [...root.querySelectorAll('input, select, textarea, button[data-tabstop]')]
    .filter((f) => !f.disabled && f.type !== 'hidden' && f.tabIndex >= 0 && f.offsetParent !== null);
  root.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' || ev.isComposing || ev.ctrlKey || ev.altKey || ev.metaKey) return;
    const el = ev.target;
    if (!(el instanceof HTMLInputElement || el instanceof HTMLSelectElement)) return;
    if (['checkbox', 'radio', 'file', 'submit', 'button'].includes(el.type)) return;
    ev.preventDefault();
    const fields = fieldsIn();
    const next = fields[fields.indexOf(el) + (ev.shiftKey ? -1 : 1)];
    if (next) next.focus();
  });
  let justFocused = null;
  root.addEventListener('focusin', (ev) => {
    const el = ev.target;
    if (el instanceof HTMLInputElement && ['text', 'search', 'tel'].includes(el.type) && !el.readOnly) {
      justFocused = el;
      el.select();
    }
  });
  // A click would otherwise put the caret back where it landed.
  root.addEventListener('mouseup', (ev) => {
    if (justFocused && ev.target === justFocused) ev.preventDefault();
    justFocused = null;
  });
}

/*
 * Save-as-you-type for one sheet. Saves go one at a time: a change made
 * while one is on its way is sent straight after it, with the new
 * revision number, so a slow save can never overwrite a newer one.
 */
function cashAutosave(cfg) {
  return {
    date: cfg.date,
    drawer: cfg.drawer,
    rev: cfg.rev,
    form: cfg.form,
    view: cfg.view,
    errors: {},
    state: cfg.rev ? 'idle' : 'new',  // new | idle | pending | saving | saved | invalid | error | conflict | locked
    message: '',
    savedAt: '',
    timer: null,
    retryTimer: null,
    inFlight: false,
    dirty: false,
    busy: false,
    touched: false,     // the calculator: something has been typed

    init() {
      cashKeys(this.$el);
      if (cfg.calcOnly) this.blankBeforeLinks();
      window.addEventListener('beforeunload', (ev) => {
        if (cfg.calcOnly) {
          // Nothing is saved, so leaving loses what was typed.
          if (this.touched) {
            ev.preventDefault();
            ev.returnValue = '';
          }
          return;
        }
        if (this.dirty || this.inFlight) {
          this.save();
          ev.preventDefault();
          ev.returnValue = '';
        }
      });
    },
    /*
     * The calculator saves nothing, but a browser can keep what was typed in
     * its own form history when the page goes away: Edge's "Save and fill
     * basic info" does, whatever autocomplete says. For a link on the page
     * that's avoidable: it asks, empties the fields, then goes, and Edge
     * keeps nothing (tested). A reload, Back or closing the window is up to
     * the browser: only turning that Edge setting off stops it (see README).
     * Back to a page kept in the browser's cache shows a blank sheet.
     */
    blankBeforeLinks() {
      const blankFields = () => {
        for (const el of document.querySelectorAll('input, textarea')) {
          if (!['checkbox', 'radio', 'hidden', 'button', 'submit'].includes(el.type)) el.value = '';
        }
      };
      window.addEventListener('pageshow', (ev) => {
        if (ev.persisted) {
          this.touched = false;
          window.location.reload();
        }
      });
      document.addEventListener('click', (ev) => {
        const a = ev.target instanceof Element ? ev.target.closest('a[href]') : null;
        if (!a || ev.defaultPrevented || ev.button !== 0 || ev.ctrlKey || ev.metaKey
            || ev.shiftKey || ev.altKey || (a.target && a.target !== '_self')) return;
        ev.preventDefault();
        if (this.touched && !window.confirm('Leave this count? Nothing is saved, '
            + 'so the numbers typed here will be cleared.')) return;
        clearTimeout(this.timer);
        this.touched = false;           // no second "leave site?" question
        this.dirty = false;
        blankFields();
        window.location.href = a.href;
      }, true);
    },

    readOnly() { return false; },
    err(key) { return this.errors[key] || ''; },
    badge(status) { return cashBadge(status); },

    changed() {
      if (this.readOnly() || this.state === 'conflict') return;
      this.touched = true;
      this.dirty = true;
      this.state = 'pending';
      clearTimeout(this.timer);
      this.timer = setTimeout(() => this.save(), 300);
    },

    async save() {
      clearTimeout(this.timer);
      clearTimeout(this.retryTimer);
      if (this.inFlight || !this.dirty || this.state === 'conflict' || this.state === 'locked') return;
      this.dirty = false;
      this.inFlight = true;
      this.state = 'saving';
      try {
        this.applySaved(await this.send(cfg.saveUrl, this.payload()));
      } catch (e) {
        this.failed(e);
      } finally {
        this.inFlight = false;
        if (this.dirty && ['pending', 'saving', 'saved', 'invalid'].includes(this.state)) this.save();
      }
    },

    payload(extra) {
      const base = { date: this.date, drawer: this.drawer, rev: this.rev, form: this.form };
      if (cfg.id) base.id = cfg.id;
      return Object.assign(base, extra || {});
    },

    async send(url, body) {
      let r;
      try {
        r = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
      } catch (e) {
        const err = new Error(cfg.calcOnly
          ? "Couldn't reach the app to work out the totals. Trying again…"
          : "Couldn't reach the app, so the last changes aren't saved yet. "
            + 'They stay on this page and are saved as soon as it answers.');
        err.offline = true;
        throw err;
      }
      let out = {};
      try { out = await r.json(); } catch (e) { /* not JSON */ }
      if (!r.ok) {
        const detail = typeof out.detail === 'string' ? out.detail : '';
        const err = new Error(out.error || detail || 'That change could not be saved.');
        err.out = out;
        err.status = r.status;
        throw err;
      }
      return out;
    },

    applySaved(out) {
      this.rev = out.rev;
      this.view = out.view;
      this.errors = out.errors || {};
      this.savedAt = out.saved_at || '';
      // Keys starting with "_" are about the whole sheet, not a field.
      const fieldErrors = Object.keys(this.errors).filter((k) => !k.startsWith('_'));
      this.state = fieldErrors.length ? 'invalid' : 'saved';
      this.afterSave(out);
    },
    afterSave(out) {},

    // Wait for any save on its way, then send what's left.
    async flush() {
      clearTimeout(this.timer);
      while (this.inFlight) await cashSleep(40);
    },

    failed(e) {
      const out = e.out || {};
      this.message = e.message;
      if (out.conflict) {
        this.state = 'conflict';
      } else if (out.locked) {
        this.state = 'locked';
      } else {
        this.state = 'error';
        this.dirty = true;
        if (e.offline) this.retryTimer = setTimeout(() => this.save(), 4000);
      }
    },

    statusText() {
      if (cfg.calcOnly) {
        switch (this.state) {
          case 'new':
          case 'idle':
          case 'saved': return 'Calculator: nothing is saved';
          case 'pending':
          case 'saving': return 'Working it out…';
          case 'invalid': return 'Check the fields marked in red';
          default: return this.message;
        }
      }
      switch (this.state) {
        case 'new': return 'Nothing saved yet';
        case 'idle': return 'Saved';
        case 'pending':
        case 'saving': return 'Saving…';
        case 'saved': return 'Saved' + (this.savedAt ? ' at ' + this.savedAt : '');
        case 'invalid': return 'Saved, except the fields marked in red';
        default: return this.message;
      }
    },
    statusClass() {
      if (['error', 'conflict', 'locked'].includes(this.state)) return 'text-red-700';
      if (this.state === 'invalid') return 'text-amber-700';
      if (this.state === 'pending' || this.state === 'saving') return 'text-slate-500';
      return 'text-emerald-700';
    },

    // Change the business date of this sheet (or, before it's saved, just
    // open the sheet for that date).
    moveOpen: false,
    newDate: '',
    moveError: '',
    async moveTo() {
      this.moveError = '';
      if (!this.newDate || this.newDate === this.date) { this.moveOpen = false; return; }
      if (!this.rev) {
        window.location = cfg.pageUrl + '?date=' + this.newDate + '&drawer=' + encodeURIComponent(this.drawer);
        return;
      }
      await this.flush();
      try {
        const out = await this.send(cfg.moveUrl, { date: this.date, drawer: this.drawer, new_date: this.newDate });
        window.location = out.url;
      } catch (e) {
        this.moveError = e.message;
      }
    },
  };
}

function floatSheet(cfg) {
  return Object.assign(cashAutosave(cfg), {
    mix: cfg.mix,
    loadMix() {
      for (const id of Object.keys(this.form.counts)) this.form.counts[id] = this.mix[id] || '';
      this.changed();
    },
  });
}

/*
 * What the count sheet and the shift change count share: line items, the
 * float (typed over or taken from the float sheet), finalize / sign off,
 * and reopening (which needs the manager or admin password).
 */
function cashSheet(cfg) {
  return Object.assign(cashAutosave(cfg), {
    final: cfg.final,
    categories: cfg.categories,
    lineTypes: cfg.lineTypes,
    signedIn: cfg.signedIn,
    finalizeError: '',
    reopenOpen: false,
    reason: '',
    reopenError: '',

    readOnly() { return this.final; },

    categoryType(id) {
      const c = this.categories.find((x) => x.id === id);
      return c ? this.lineTypes[c.type] : '';
    },
    addLine() {
      this.form.line_items.push({
        id: cashNewId(), category_id: this.categories.length ? this.categories[0].id : '',
        amount: '', note: '', time: cashNowHHMM(),
      });
      this.changed();
      this.$nextTick(() => {
        const rows = this.$root.querySelectorAll('[data-line-category]');
        if (rows.length) rows[rows.length - 1].focus();
      });
    },
    removeLine(i) {
      this.form.line_items.splice(i, 1);
      this.changed();
    },
    floatTyped() {
      this.form.float_source = 'entered';
      this.changed();
    },
    useAutoFloat() {
      this.form.float_source = 'auto';
      this.changed();
    },
    afterSave(out) {
      if (this.form.float_source !== 'entered' && out.float_text !== undefined) {
        this.form.float = out.float_text;
        this.form.float_source = out.view.float_source;
      }
    },

    // A message to show instead of finalizing, or '' to go ahead.
    checkBeforeFinalize() { return ''; },

    async finalize() {
      this.finalizeError = this.checkBeforeFinalize();
      if (this.finalizeError) return;
      this.busy = true;
      await this.flush();
      this.dirty = false;
      try {
        const out = await this.send(cfg.finalizeUrl, this.payload());
        this.applySaved(out);
        if (out.status === 'final') {
          window.location.reload();
          return;
        }
        this.finalizeError = (out.errors && out.errors._finalize) || cfg.notFinalMessage
          || 'Not finalized yet: fix the fields marked in red first.';
      } catch (e) {
        this.failed(e);
        this.finalizeError = e.message;
      } finally {
        this.busy = false;
      }
    },

    async reopen() {
      this.reopenError = '';
      if (!this.reason.trim()) {
        this.reopenError = 'Enter why it is being reopened.';
        return;
      }
      this.busy = true;
      try {
        await this.send(cfg.reopenUrl, { date: this.date, drawer: this.drawer, id: cfg.id, reason: this.reason });
        window.location.reload();
      } catch (e) {
        if (e.out && e.out.login) {
          window.location = cfg.loginUrl;
          return;
        }
        this.reopenError = e.message;
      } finally {
        this.busy = false;
      }
    },
  });
}

/* Field errors set in the browser, merged with the server's. */
function cashSetErrors(sheet, errs) {
  sheet.errors = Object.assign({}, sheet.errors, errs);
}

function countSheet(cfg) {
  const blankForm = JSON.stringify(cfg.form);
  const blankView = JSON.stringify(cfg.view);
  return Object.assign(cashSheet(cfg), {
    // The calculator: back to a blank sheet.
    clearAsk: false,
    async clearSheet() {
      await this.flush();
      this.form = JSON.parse(blankForm);
      this.view = JSON.parse(blankView);
      this.errors = {};
      this.dirty = false;
      this.touched = false;
      this.clearAsk = false;
      this.state = 'new';
      window.scrollTo(0, 0);
    },
    // More cashiers on one drawer: each has a float and a count, added in.
    maxCashiers: cfg.maxCashiers || 3,
    addCashier() {
      const cs = this.form.cashiers;
      if (cs.length + 1 >= this.maxCashiers) return;
      const counts = {};
      for (const id of Object.keys(this.form.counts)) counts[id] = '';
      cs.push({ id: 'c' + (cs.length + 2), float: cfg.defaultFloat || '', counts });
      this.changed();
      this.$nextTick(() => {
        const first = this.$root.querySelector('[data-cashier="' + cs[cs.length - 1].id + '"]');
        if (first) first.focus();
      });
    },
    removeCashier() {
      const cs = this.form.cashiers;
      const last = cs[cs.length - 1];
      if (!last) return;
      const typed = Object.values(last.counts).some((v) => String(v).trim());
      if (typed && !window.confirm('Take Cashier ' + last.id.slice(1) + "'s count off this sheet?")) return;
      cs.pop();
      this.changed();
    },

    // The calculator: every other POS on the drawer has its own grand total,
    // added to the first one's.
    canAddPos() { return this.form.more_pos.length + 1 < (cfg.maxPos || 10); },
    addPos() {
      if (!this.canAddPos()) return;
      this.form.more_pos.push('');
      this.changed();
      this.$nextTick(() => {
        const fields = this.$root.querySelectorAll('[data-more-pos]');
        if (fields.length) fields[fields.length - 1].focus();
      });
    },
    removePos(k) {
      this.form.more_pos.splice(k, 1);
      this.changed();
    },
    // Enough typed in for the over/short to mean something.
    ready() {
      return this.view.summary.counted_cash !== '$0.00'
        && [this.form.pos_grand_total, ...this.form.more_pos].some((v) => String(v).trim());
    },
    resultBox() {
      if (!this.ready()) return 'border-slate-200 bg-slate-50';
      const status = this.view.summary.cash_status;
      if (status === 'Over') return 'border-amber-400 bg-amber-50';
      if (status === 'Short') return 'border-red-300 bg-red-50';
      return 'border-emerald-300 bg-emerald-50';
    },

    // Card terminals: the drawer's own, plus any added on this sheet. With
    // fewer than two, a per-terminal payment type is one actual field.
    maxTerminals: cfg.maxTerminals || 10,
    canRemoveTerminal(k) {
      const n = this.form.terminals.length;
      return !this.readOnly() && k === n - 1 && k >= Math.max(cfg.baseTerminals || 0, 1);
    },
    addTerminal(tid) {
      const xs = this.form.terminals;
      if (xs.length >= this.maxTerminals) return;
      const wasOne = xs.length < 2;
      if (!xs.length) xs.push({ id: 't1', name: 'Terminal 1' });
      const k = xs.length + 1;
      xs.push({ id: 't' + k, name: 'Terminal ' + k });
      for (const id of cfg.perTerminal || []) {
        const e = this.form.tenders[id];
        // The single field becomes the first terminal's batch total.
        if (wasOne) e.terminals = { [xs[0].id]: { actual: e.actual, tips: e.tips } };
        for (const x of xs) if (!e.terminals[x.id]) e.terminals[x.id] = { actual: '', tips: '' };
      }
      this.changed();
      cashFocusLast(this, '[data-terminal="' + tid + '"]');
    },
    removeTerminal() {
      const xs = this.form.terminals;
      if (xs.length < 2) return;
      const gone = xs.pop();
      for (const id of cfg.perTerminal || []) {
        const e = this.form.tenders[id];
        delete e.terminals[gone.id];
        if (xs.length < 2) {
          const a = e.terminals[xs[0].id] || { actual: '', tips: '' };
          e.actual = a.actual;
          e.tips = a.tips;
          e.terminals = {};
        }
      }
      this.changed();
    },
    addItem(tid) {
      this.form.tenders[tid].items.push({
        id: cashNewId(), ref: '', amount: '', paid_by: (cfg.paidBy || {})[tid] || '',
      });
      this.changed();
      cashFocusLast(this, '[data-item-ref="' + tid + '"]');
    },
    removeItem(tid, i) {
      this.form.tenders[tid].items.splice(i, 1);
      this.changed();
    },
    checkBeforeFinalize() {
      if (this.form.counted_by.trim()) return '';
      cashSetErrors(this, { counted_by: 'Enter who counted the drawer' });
      this.$root.querySelector('[name=counted_by]').focus();
      return 'Enter who counted the drawer before finalizing.';
    },
  });
}

/* A shift change count: the person finishing counts, the person taking over signs too. */
function shiftSheet(cfg) {
  return Object.assign(cashSheet(cfg), {
    deleteAsk: false,
    deleteError: '',

    checkBeforeFinalize() {
      const by = this.form.counted_by.trim();
      const to = this.form.verified_by.trim();
      const same = (a, b) => a.split(/\s+/).join(' ').toLowerCase() === b.split(/\s+/).join(' ').toLowerCase();
      let field = '';
      let msg = '';
      if (!by) { field = 'counted_by'; msg = 'Enter who is handing the drawer over'; }
      else if (!to) { field = 'verified_by'; msg = 'Enter who is taking the drawer over'; }
      else if (same(by, to)) { field = 'verified_by'; msg = 'Has to be someone other than the person handing over'; }
      if (!field) return '';
      cashSetErrors(this, { [field]: msg });
      this.$root.querySelector('[name=' + field + ']').focus();
      return msg + '.';
    },

    async deleteDraft() {
      this.deleteError = '';
      this.busy = true;
      clearTimeout(this.timer);
      await this.flush();
      try {
        const out = await this.send(cfg.deleteUrl, { date: this.date, drawer: this.drawer, id: cfg.id });
        this.dirty = false;
        window.location = out.url;
      } catch (e) {
        this.deleteError = e.message;
      } finally {
        this.busy = false;
      }
    },
  });
}

/* Admin > Settings > Cash settings. */
function cashSettings(cfg) {
  const blank = {
    drawers: () => ({ name: '', default_float: '300.00', default_mix: {}, terminals: 'Terminal 1', extra_cashiers: false, active: true }),
    tenders: () => ({ name: '', itemized: false, includes_tips: false, per_terminal: false, in_deposit: false, paid_by: false, role: '', active: true }),
    categories: () => ({ name: '', type: 'SPENT', active: true }),
    denominations: () => ({ label: '', value: '', kind: 'roll', active: true }),
  };
  return {
    f: cfg.form,
    kinds: cfg.kinds,
    lineTypes: cfg.lineTypes,
    errors: {},
    message: '',
    state: '',
    mixOpen: null,
    dirty: false,

    init() {
      cashKeys(this.$el);
      this.$watch('f', () => { this.dirty = true; this.state = ''; });
      window.addEventListener('beforeunload', (ev) => {
        if (this.dirty) { ev.preventDefault(); ev.returnValue = ''; }
      });
    },
    err(key) { return this.errors[key] || ''; },
    add(list) {
      const row = Object.assign(blank[list](), { id: cashNewId(), saved: false });
      this.f[list].push(row);
      this.$nextTick(() => {
        const inputs = this.$root.querySelectorAll('[data-name="' + list + '"]');
        if (inputs.length) inputs[inputs.length - 1].focus();
      });
    },
    remove(list, i) {
      if (!this.f[list][i].saved) this.f[list].splice(i, 1);
    },
    move(list, i, step) {
      const j = i + step;
      const rows = this.f[list];
      if (j < 0 || j >= rows.length) return;
      [rows[i], rows[j]] = [rows[j], rows[i]];
    },
    async save() {
      this.state = 'saving';
      this.message = '';
      try {
        const r = await fetch(cfg.saveUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(this.f),
        });
        const out = await r.json().catch(() => ({}));
        if (!r.ok) {
          this.errors = out.errors || {};
          this.state = 'error';
          this.message = out.error || 'The settings could not be saved.';
          return;
        }
        this.errors = {};
        this.f = out.form;
        this.$nextTick(() => { this.dirty = false; this.state = 'saved'; });
        this.message = 'Cash settings saved. Sheets already saved keep the settings they were made with.';
      } catch (e) {
        this.state = 'error';
        this.message = "Couldn't reach the app. Is it still running?";
      }
    },
  };
}
