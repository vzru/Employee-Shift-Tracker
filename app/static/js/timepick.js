/*
 * The time picker behind every schedule time field (the time_input macro in
 * templates/_time_input.html). A text box that takes what you type — "4",
 * "4:30p", "430pm", "16:30", "noon" — and rounds it to the nearest 15
 * minutes, with a list of times to click or arrow through. Given the time
 * it's measured from (rel, e.g. a shift's start), the list starts there and
 * shows each time's length ("10:00 PM · 6h"), and "4" means the next 4
 * o'clock after it. The value is "HH:MM" (24-hour), or "" when blank is
 * allowed. Changes fire a "time-change" event once the bound model has them.
 * opts.round sets what a typed time rounds to (1 keeps it to the minute);
 * the list stays in steps of opts.step (15).
 *
 * Loaded before Alpine (both deferred), so x-data="timePick(...)" finds it.
 */
let timePickCount = 0;

function timePick(opts) {
  const STEP = opts.step || 15;
  const ROUND = opts.round || STEP;     // what a typed time rounds to
  const toMin = v => {
    if (typeof v !== 'string' || !/^\d{1,2}:\d{2}/.test(v)) return null;
    const [h, m] = v.split(':').map(Number);
    return h < 24 && m < 60 ? h * 60 + m : null;
  };
  const hhmm = m => `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
  const label = m => {
    const h = Math.floor(m / 60);
    return `${h % 12 || 12}:${String(m % 60).padStart(2, '0')} ${h < 12 ? 'AM' : 'PM'}`;
  };
  const span = d => {
    const h = Math.floor(d / 60), m = d % 60;
    return (h ? h + 'h' : '') + (m ? (h ? ' ' : '') + m + 'm' : '');
  };
  // Minutes from one clock time forward to another (1–1440).
  const ahead = (from, to) => ((to - from) % 1440 + 1440) % 1440 || 1440;
  // The option list, rebuilt only when what it's measured from changes.
  let cache = { key: null, list: [] };
  let listeners = null;

  return {
    tpId: 'tp' + (++timePickCount),
    tpValue: opts.value || '',
    tpText: '',
    tpRel: '',            // set by x-effect: the time the list is measured from
    tpLimit: 0,           // minutes after tpRel the list stops at (0 = a day)
    tpNear: opts.near || '',
    tpSuffix: opts.suffix || '',
    tpBlank: !!opts.blank,
    tpOpen: false,
    tpHi: -1,
    tpPos: '',
    tpBad: false,

    init() {
      this.tpText = this.tpFmt(this.tpValue);
      this.$watch('tpValue', v => {
        if (document.activeElement !== this.$refs.tpInput) this.tpText = this.tpFmt(v);
      });
    },
    destroy() {
      this.tpClose();
    },
    tpFmt(v) {
      const m = toMin(v);
      return m === null ? '' : label(m);
    },
    tpOptions() {
      const rel = toMin(this.tpRel);
      const limit = rel === null ? 0 : Math.min(this.tpLimit > 0 ? this.tpLimit : 1440, 1440);
      const key = `${rel}|${limit}`;
      if (cache.key === key) return cache.list;
      const out = [];
      if (rel === null) {
        for (let m = 0; m < 1440; m += STEP) {
          out.push({ v: hhmm(m), label: label(m), note: m === 0 ? 'midnight' : m === 720 ? 'noon' : '' });
        }
      } else {
        for (let m = Math.floor(rel / STEP) * STEP + STEP; m < rel + limit; m += STEP) {
          out.push({ v: hhmm(m % 1440), label: label(m % 1440), note: span(m - rel) + this.tpSuffix });
        }
      }
      cache = { key, list: out };
      return out;
    },
    // Index of the option at (or, for a time off the 15-minute grid, nearest) v.
    tpIndexOf(v) {
      const m = toMin(v);
      if (m === null) return -1;
      let best = -1, bestGap = Infinity;
      this.tpOptions().forEach((o, i) => {
        const d = Math.abs(toMin(o.v) - m), gap = Math.min(d, 1440 - d);
        if (gap < bestGap) { best = i; bestGap = gap; }
      });
      return best;
    },
    // What the list opens at when the field is empty.
    tpDefault() {
      if (this.tpNear) return this.tpNear;
      const rel = toMin(this.tpRel);
      return rel === null ? '09:00' : hhmm((rel + Math.min(480, (this.tpLimit || 1440) / 2)) % 1440);
    },

    // "4", "4p", "4:30 pm", "430", "1630", "noon" -> minutes after midnight,
    // rounded to ROUND (the step, unless opts.round); null if it isn't a time.
    tpParse(text) {
      let s = String(text || '').toLowerCase().replace(/[\s.]/g, '');
      if (/^(noon|midday|12noon)$/.test(s)) return 720;
      if (/^(midnight|12midnight)$/.test(s)) return 0;
      s = s.replace(/([ap])m$/, '$1');
      let x = s.match(/^(\d{1,2})(?::(\d{0,2}))?([ap])?$/);
      let h, mm, ap;
      if (x) {
        h = +x[1];
        mm = x[2] ? +(x[2].length === 1 ? x[2] + '0' : x[2]) : 0;
        ap = x[3] || '';
      } else if ((x = s.match(/^(\d{1,2})(\d{2})([ap])?$/))) {
        [h, mm, ap] = [+x[1], +x[2], x[3] || ''];
      } else {
        return null;
      }
      if (mm > 59) return null;
      if (ap) {
        if (h < 1 || h > 12) return null;
        h = (h % 12) + (ap === 'p' ? 12 : 0);
      } else if (h > 23) {
        return null;
      }
      let m = h * 60 + mm;
      if (!ap && h >= 1 && h <= 12) m = this.tpGuess((h % 12) * 60 + mm);
      return Math.round(m / ROUND) * ROUND % 1440;
    },
    // A time typed without AM/PM (am: its morning reading). After a start,
    // the next one after it; otherwise the reading nearer the field's usual
    // time (opts.near). The default, 1 PM, makes 7–11:45 the morning, 12
    // noon and 1–6:45 the afternoon; near "00:00" makes 1 mean 1 AM and 12
    // midnight, for closing times.
    tpGuess(am) {
      const pm = am + 720, rel = toMin(this.tpRel);
      if (rel !== null) return ahead(rel, am) <= ahead(rel, pm) ? am : pm;
      const anchor = toMin(this.tpNear) ?? 780;
      const gap = m => { const d = Math.abs(m - anchor); return Math.min(d, 1440 - d); };
      return gap(am) <= gap(pm) ? am : pm;
    },

    tpSet(v) {
      this.tpText = this.tpFmt(v);
      if (v === (this.tpValue || '')) return;
      this.tpValue = v;
      // After the bound model (x-modelable) has the new value.
      this.$nextTick(() => this.$dispatch('time-change', v));
    },
    tpCommit() {
      const t = (this.tpText || '').trim();
      if (t === this.tpFmt(this.tpValue)) { this.tpText = t; return; }
      if (!t) {
        if (this.tpBlank) this.tpSet(''); else this.tpText = this.tpFmt(this.tpValue);
        return;
      }
      const m = this.tpParse(t);
      if (m === null) {
        this.tpText = this.tpFmt(this.tpValue);
        this.tpBad = true;
        setTimeout(() => { this.tpBad = false; }, 1200);
        return;
      }
      this.tpSet(hhmm(m));
    },
    tpPick(v) {
      this.tpSet(v);
      this.tpClose();
    },

    tpShow() {
      if (this.tpOpen) return;
      this.tpOpen = true;
      this.tpHi = this.tpIndexOf(this.tpValue);
      if (this.tpHi < 0) this.tpHi = this.tpIndexOf(this.tpDefault());
      this.tpPlace();
      this.$nextTick(() => this.tpScroll(true));
      const onScroll = e => {
        if (this.$refs.tpList && this.$refs.tpList.contains(e.target)) return;
        this.tpPlace();
      };
      const onResize = () => this.tpPlace();
      window.addEventListener('scroll', onScroll, true);
      window.addEventListener('resize', onResize);
      listeners = { onScroll, onResize };
    },
    tpClose() {
      this.tpOpen = false;
      if (listeners) {
        window.removeEventListener('scroll', listeners.onScroll, true);
        window.removeEventListener('resize', listeners.onResize);
        listeners = null;
      }
    },
    // The list is position: fixed so a dialog's or table's scrolling can't
    // clip it; it opens upward when there's more room above.
    tpPlace() {
      const r = this.$refs.tpInput.getBoundingClientRect();
      const below = window.innerHeight - r.bottom, above = r.top;
      const up = below < 248 && above > below;
      const max = Math.max(120, Math.min(240, (up ? above : below) - 8));
      this.tpPos = `left:${Math.round(r.left)}px;min-width:${Math.round(r.width)}px;max-height:${max}px;`
        + (up ? `bottom:${Math.round(window.innerHeight - r.top + 4)}px` : `top:${Math.round(r.bottom + 4)}px`);
    },
    tpScroll(center) {
      const list = this.$refs.tpList;
      const li = list && list.querySelector(`[data-i="${this.tpHi}"]`);
      if (!li) return;
      if (center) list.scrollTop = li.offsetTop - list.clientHeight / 2 + li.offsetHeight / 2;
      else if (li.offsetTop < list.scrollTop) list.scrollTop = li.offsetTop;
      else if (li.offsetTop + li.offsetHeight > list.scrollTop + list.clientHeight) {
        list.scrollTop = li.offsetTop + li.offsetHeight - list.clientHeight;
      }
    },

    // --- Events from the text box ---
    tpFocus() {
      this.tpShow();
      this.$nextTick(() => this.$refs.tpInput.select());
    },
    tpBlur() {
      this.tpCommit();
      this.tpClose();
    },
    tpTyped() {
      this.tpShow();
      const m = this.tpParse(this.tpText);
      const i = m === null ? -1 : this.tpIndexOf(hhmm(m));
      if (i >= 0) {
        this.tpHi = i;
        this.$nextTick(() => this.tpScroll(true));
      }
    },
    tpKey(e) {
      const moves = { ArrowDown: 1, ArrowUp: -1, PageDown: 4, PageUp: -4 };
      if (e.key in moves) {
        e.preventDefault();
        if (!this.tpOpen) { this.tpShow(); return; }
        const list = this.tpOptions();
        if (!list.length) return;
        this.tpHi = this.tpHi < 0 ? 0 : Math.max(0, Math.min(list.length - 1, this.tpHi + moves[e.key]));
        this.tpText = list[this.tpHi].label;
        this.$nextTick(() => this.tpScroll(false));
      } else if (e.key === 'Enter') {
        // With the list open, Enter picks; otherwise it also submits the form.
        if (this.tpOpen) e.preventDefault();
        this.tpCommit();
        this.tpClose();
      } else if (e.key === 'Escape' && this.tpOpen) {
        // Close only the list, not the dialog around it.
        e.preventDefault();
        e.stopPropagation();
        this.tpText = this.tpFmt(this.tpValue);
        this.tpClose();
      } else if (e.key === 'Tab') {
        this.tpCommit();
        this.tpClose();
      }
    },
  };
}
