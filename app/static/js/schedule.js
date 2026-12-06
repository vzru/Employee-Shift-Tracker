/*
 * Admin schedule pages (week roster and day timeline): the add/edit shift
 * dialog, and on the day timeline, dragging bars to move or resize shifts.
 * Loaded before Alpine (which is deferred), so x-data="scheduleEditor(...)"
 * can find it.
 */
function scheduleEditor(cfg) {
  const blank = {
    id: '', week: '', employee_id: '', role: '', date: '', start: '16:00', end: '22:00',
    break_minutes: 0, break_time: '', note: '', repeat_until: '', scope: 'one', series: false, name: '',
    version: '',
  };
  return {
    employees: cfg.employees,       // [{id, name, roles: ["Dept||Title", ...]}]
    roles: cfg.roles,               // [{value: "Dept||Title", label}]
    breakRule: cfg.breakRule,       // {enabled, trigger_hours, minutes}
    shifts: cfg.shifts,             // id -> dialog fields
    dlg: false,
    f: { ...blank },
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
    selected: [],
    dragId: null,
    dropTarget: '',
    actionError: '',

    // --- Week view: select, drag to move/copy, drop on a shift to swap ---
    chipClick(ev, id) {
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
      });
    },
    async dropOnChip(ev, targetId) {
      const id = this.dragId;
      this.dragEnd();
      if (!id || id === targetId) return;
      await this.post('/admin/schedule/shift/swap', { week: this.shifts[id].week, a: id, b: targetId });
    },
    async post(url, data) {
      this.actionError = '';
      try {
        const r = await fetch(url, { method: 'POST', body: new URLSearchParams(data) });
        const out = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(out.error || 'That change could not be saved.');
        window.location.reload();
      } catch (e) {
        this.actionError = e.message;
      }
    },

    // --- Department filter (week roster) ---
    showRow(depts) { return !this.dept || depts.includes(this.dept); },

    // --- Shift dialog ---
    openAdd(defaults) {
      this.f = { ...blank, ...defaults };
      if (this.f.employee_id && !this.f.role) {
        const emp = this.employees.find(e => e.id === this.f.employee_id);
        if (emp && emp.roles.length) this.f.role = emp.roles[0];
      }
      this.breakTouched = false;
      this.confirmDelete = false;
      this.autoBreak();
      this.dlg = true;
      this.loadCandidates();
    },
    openEdit(id) {
      if (!this.shifts[id]) return;
      this.f = { ...blank, ...this.shifts[id] };
      this.breakTouched = true;
      this.confirmDelete = false;
      this.dlg = true;
      this.loadCandidates();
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
    pick(c) { this.f.employee_id = c.id; },
    roleChoices() {
      if (!this.f.employee_id) return this.roles;
      const emp = this.employees.find(e => e.id === this.f.employee_id);
      const held = emp ? emp.roles : [];
      return this.roles.filter(r => held.includes(r.value));
    },
    onEmployeeChange() {
      const choices = this.roleChoices();
      if (!choices.some(r => r.value === this.f.role)) this.f.role = choices.length ? choices[0].value : '';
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
      const up = () => {
        window.removeEventListener('pointermove', move);
        window.removeEventListener('pointerup', up);
        this.endDrag();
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
      const delta = Math.round(dx / d.pxPerMin / 15) * 15;
      if (d.mode === 'move') { d.start = d.origStart + delta; d.end = d.origEnd + delta; }
      else if (d.mode === 'start') { d.start = Math.min(d.origStart + delta, d.origEnd - 15); }
      else { d.end = Math.max(d.origEnd + delta, d.origStart + 15); }
    },
    async endDrag() {
      const d = this.drag;
      if (!d) return;
      if (!d.moved || (d.start === d.origStart && d.end === d.origEnd)) {
        this.drag = null;
        if (!d.moved) this.openEdit(d.id);
        return;
      }
      const iso = m => {
        const t = new Date(new Date(cfg.window.start).getTime() + m * 60000);
        const p = n => String(n).padStart(2, '0');
        return `${t.getFullYear()}-${p(t.getMonth() + 1)}-${p(t.getDate())}T${p(t.getHours())}:${p(t.getMinutes())}`;
      };
      const body = new URLSearchParams({
        shift_id: d.id, week: this.shifts[d.id].week, start: iso(d.start), end: iso(d.end),
      });
      try {
        const r = await fetch('/admin/schedule/shift/move', { method: 'POST', body });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.error || 'Could not move the shift.');
        window.location.reload();
      } catch (e) {
        this.dragError = e.message;
        this.drag = null;
      }
    },
  };
}
