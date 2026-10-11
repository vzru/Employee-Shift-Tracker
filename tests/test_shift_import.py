"""
CSV shift import: round-trip fidelity with the payroll export, duplicate
detection (stored, voided, and within-file), name matching, open/invalid rows,
and the preview -> confirm routes.
"""

from __future__ import annotations

import shutil
from datetime import date

from app import payroll, repo, shift_import

RANGE = (date(2026, 6, 28), date(2026, 7, 4))  # one Sunday-start work week
HEADER = "Itemized shifts\nEmployee,Date,Clock in,Clock out,Department,Role,Raw Hours,Break (min),Paid Hours,Rate,Flags\n"


def _export() -> str:
    return payroll.to_csv(payroll.compute_payroll(*RANGE), *RANGE)


def _statuses(plan) -> list[str]:
    return [r.status for r in plan.rows]


class TestRoundTrip:
    def test_export_wipe_import_gives_identical_payroll(
        self, data_dir, make_employee, make_shift, settings_writer,
    ):
        settings_writer(break_enabled=True, ot_enabled=True, ot_threshold=10.0)
        make_employee(rate=20.0)
        make_employee(emp_id="e2", first="Zoé", last="Côté", rate=18.0)
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        sid = make_shift("2026-06-30T09:00:00", "2026-06-30T16:00:00")
        make_shift("2026-07-01T22:00:00", "2026-07-02T03:30:00", emp_id="e2", rate=18.0)
        make_shift("2026-07-02T09:00:00", "2026-07-03T09:00:00", auto_clocked_out=True)
        repo.set_break_override(date(2026, 6, 28), sid, 0)   # manual override
        before = payroll.compute_payroll(*RANGE)
        csv_text = _export()

        shutil.rmtree(data_dir / "2026")
        plan = shift_import.plan_import(csv_text)
        assert _statuses(plan) == ["new"] * 4
        shift_import.apply_import(plan)

        after = payroll.compute_payroll(*RANGE)
        for b, a in zip(before, after):
            assert (a.name, a.regular_hours, a.overtime_hours, a.total_pay, a.vacation_pay,
                    a.auto_clocked_out_count) == \
                   (b.name, b.regular_hours, b.overtime_hours, b.total_pay, b.vacation_pay,
                    b.auto_clocked_out_count)

    def test_reupload_adds_nothing(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00")
        plan = shift_import.plan_import(_export())
        assert _statuses(plan) == ["duplicate"]


class TestDuplicates:
    def test_partial_overlap_is_duplicate(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:03:00", "2026-06-29T17:00:00")   # kiosk, a few min off
        plan = shift_import.plan_import(HEADER + "Jane Doe,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["duplicate"]

    def test_touching_shifts_are_not_duplicates(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T13:00:00")
        plan = shift_import.plan_import(HEADER + "Jane Doe,2026-06-29,13:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["new"]

    def test_voided_shift_blocks_reimport(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00", voided=True)
        plan = shift_import.plan_import(HEADER + "Jane Doe,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["duplicate"]
        assert "voided" in plan.rows[0].reason

    def test_overnight_shift_from_previous_week_detected(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_shift("2026-06-27T22:00:00", "2026-06-28T04:00:00")   # Sat night into Sunday
        plan = shift_import.plan_import(HEADER + "Jane Doe,2026-06-28,02:00,06:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["duplicate"]

    def test_overlap_within_file(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        plan = shift_import.plan_import(HEADER
            + "Jane Doe,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n"
            + "Jane Doe,2026-06-29,12:00,18:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["new", "conflict"]
        assert "line 3" in plan.rows[1].reason and "09:00–17:00" in plan.rows[1].reason

    def test_other_employee_same_time_is_not_duplicate(self, make_employee, make_shift, settings_writer):
        settings_writer()
        make_employee()
        make_employee(emp_id="e2", first="Sam", last="Lee")
        make_shift("2026-06-29T09:00:00", "2026-06-29T17:00:00", emp_id="e2")
        plan = shift_import.plan_import(HEADER + "Jane Doe,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["new"]


class TestRows:
    def test_name_matching_ignores_case_accents_and_uses_preferred(self, make_employee, settings_writer):
        settings_writer()
        make_employee(first="Zoé", last="Côté")
        make_employee(emp_id="e2", first="Ranveer", last="Singh", preferred_name="Rob")
        plan = shift_import.plan_import(HEADER
            + "zoe cote,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n"
            + "Rob Singh,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["new", "new"]
        assert [r.shift.employee_id for r in plan.rows] == ["e1", "e2"]

    def test_unknown_and_ambiguous_names_are_errors(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        make_employee(emp_id="e2")                     # second "Jane Doe"
        make_employee(emp_id="e3", first="Sam", last="Lee")
        plan = shift_import.plan_import(HEADER
            + "Nobody Here,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n"
            + "Jane Doe,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["error", "error"]
        assert "No employee" in plan.rows[0].reason
        assert "More than one" in plan.rows[1].reason

    def test_open_shift_skipped_and_bad_time_error(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        plan = shift_import.plan_import(HEADER
            + "Jane Doe,2026-06-29,09:00,—,Restaurant,Cook,—,0,—,20.00,Open — no clock-out\n"
            + "Jane Doe,2026-06-30,9am,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert _statuses(plan) == ["skipped", "error"]
        assert "time" in plan.rows[1].reason

    def test_overnight_marker_and_legacy_bare_time(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        plan = shift_import.plan_import(HEADER
            + "Jane Doe,2026-06-29,22:00,02:30 (+1 day),Restaurant,Cook,,0,,20.00,\n"
            + "Jane Doe,2026-06-30,22:00,03:00,Restaurant,Cook,,0,,20.00,\n")
        assert [r.shift.clock_out for r in plan.rows] == [
            "2026-06-30T02:30:00", "2026-07-01T03:00:00"]

    def test_rate_and_role_kept_from_csv(self, make_employee, settings_writer):
        settings_writer()
        make_employee(rate=25.0)       # current rate differs from the CSV's snapshot
        plan = shift_import.plan_import(HEADER
            + "Jane Doe,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n"
            + "Jane Doe,2026-06-30,09:00,17:00,Bar,Bartender,,0,,18.50,\n")
        a, b = (r.shift for r in plan.rows)
        assert (a.role_id, a.hourly_rate) == ("r1", 20.0)
        assert (b.role_id, b.role_title, b.department, b.hourly_rate) == (None, "Bartender", "Bar", 18.5)
        assert "not on employee's profile" in plan.rows[1].reason

    def test_missing_section_raises(self, settings_writer):
        settings_writer()
        import pytest
        with pytest.raises(ValueError, match="No itemized shifts"):
            shift_import.plan_import("Payroll export\nEmployee,Regular Hours\n")


class TestAddMissing:
    def test_missing_employee_collected_with_latest_rates(self, make_employee, settings_writer):
        settings_writer()
        make_employee()
        plan = shift_import.plan_import(HEADER
            + "Nora M Bolduc,2026-06-29,09:00,17:00,Bowling,Cashier,,0,,17.60,\n"
            + "Nora M Bolduc,2026-06-30,09:00,17:00,Bowling,Cashier,,0,,18.00,\n"
            + "Nora M Bolduc,2026-07-01,09:00,17:00,Bar,Bartender,,0,,19.00,\n")
        m = plan.missing_employees["nora m bolduc"]
        assert (m.first_name, m.last_name, m.rows) == ("Nora M", "Bolduc", 3)
        assert m.roles == {("Cashier", "Bowling"): 18.0, ("Bartender", "Bar"): 19.0}

    def test_add_missing_then_rows_import(self, make_employee, settings_writer):
        settings_writer()
        make_employee(roles=[{"id": "g", "title": "General", "department": "General", "hourly_rate": 0}])
        text = (HEADER
            + "Nora M Bolduc,2026-06-29,09:00,17:00,Bowling,Cashier,,0,,17.60,\n"
            + "Jane Doe,2026-06-30,22:00,01:05 (+1 day),Maintenance,Janitor,,0,,18.00,\n")
        plan = shift_import.plan_import(text)
        assert _statuses(plan) == ["error", "new"]
        [mr] = plan.missing_roles.values()
        assert (mr.employee_id, mr.title, mr.department, mr.rate) == ("e1", "Janitor", "Maintenance", 18.0)

        created, added = shift_import.add_missing(
            plan, [("nora m bolduc", "Nora M", "Bolduc")], [mr.key])
        assert [e.name for e in created] == ["Nora M Bolduc"]
        assert [(r.title, r.department, r.hourly_rate) for r in created[0].roles] == [
            ("Cashier", "Bowling", 17.6)]
        assert [r.title for e, r in added] == ["Janitor"]

        plan = shift_import.plan_import(text)
        assert _statuses(plan) == ["new", "new"]
        assert not plan.missing_employees and not plan.missing_roles
        assert plan.rows[1].shift.role_id == added[0][1].id    # now linked to the new role

    def test_blank_name_part_is_not_created(self, settings_writer):
        settings_writer()
        plan = shift_import.plan_import(HEADER + "Cher,2026-06-29,09:00,17:00,Bowling,Cashier,,0,,17.60,\n")
        created, _ = shift_import.add_missing(plan, [("cher", "Cher", "")], [])
        assert created == [] and repo.load_employees() == []


class TestRoutes:
    def _upload(self, client, text: str):
        return client.post(
            "/admin/shifts/import",
            data={"week_start": "2026-06-28"},
            files={"file": ("payroll.csv", text.encode("utf-8-sig"), "text/csv")},
        )

    def test_preview_then_confirm(self, admin_client, make_employee):
        make_employee()
        r = self._upload(admin_client, HEADER + "Jane Doe,2026-06-29,09:00,17:00,Restaurant,Cook,,0,,20.00,\n")
        assert r.status_code == 200
        assert "Import 1 new shift" in r.text
        assert repo.load_week_shifts(date(2026, 6, 28)) == []      # preview saves nothing

        token = r.text.split('name="token" value="')[1].split('"')[0]
        r = admin_client.post("/admin/shifts/import/confirm",
                              data={"token": token, "week_start": "2026-06-28"})
        assert r.status_code == 303
        assert "Imported+1+shift" in r.headers["location"]
        assert len(repo.load_week_shifts(date(2026, 6, 28))) == 1

        # Token is single-use.
        r = admin_client.post("/admin/shifts/import/confirm",
                              data={"token": token, "week_start": "2026-06-28"})
        assert "expired" in r.headers["location"]
        assert len(repo.load_week_shifts(date(2026, 6, 28))) == 1

    def test_add_missing_route_refreshes_preview(self, admin_client):
        r = self._upload(admin_client, HEADER + "Nora M Bolduc,2026-06-29,09:00,17:00,Bowling,Cashier,,0,,17.60,\n")
        assert "Not in your employee list" in r.text
        token = r.text.split('name="token" value="')[1].split('"')[0]
        r = admin_client.post("/admin/shifts/import/add-missing", data={
            "token": token, "week_start": "2026-06-28",
            "emp_key": ["nora m bolduc"], "emp_first": ["Nora M"], "emp_last": ["Bolduc"],
            "emp_add": ["nora m bolduc"],
        })
        assert r.status_code == 200
        assert "Added 1 employee(s)" in r.text
        assert "Import 1 new shift" in r.text
        assert [e.name for e in repo.load_employees()] == ["Nora M Bolduc"]

    def test_upload_without_section_is_friendly(self, admin_client):
        r = self._upload(admin_client, "just,some,columns\n1,2,3\n")
        assert r.status_code == 303
        assert "No+itemized+shifts" in r.headers["location"]

    def test_requires_admin(self, client, settings_writer):
        settings_writer(password_hash="x")
        r = self._upload(client, HEADER)
        assert r.status_code == 303
        assert "/admin/login" in r.headers["location"]
