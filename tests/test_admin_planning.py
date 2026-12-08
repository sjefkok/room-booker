"""Tests for the admin planning tools, the deadline and the automatic allocation,
run against an in-memory fake of the Google Sheet.

Run from the app folder:  python -m unittest discover -s tests -v
No Google credentials, secrets file or network access are used.
"""
import os
import sys
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import gspread
import streamlit as st
from gspread.utils import a1_to_rowcol
from streamlit.testing.v1 import AppTest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)


def _numeric(value: str):
    return int(value) if value.isdigit() else value


class FakeWorksheet:
    """In-memory worksheet; cells are kept as text, as the Sheets API returns them."""

    def __init__(self, title):
        self.title = title
        self.rows = []
        self.batch_kwargs = []

    def get_all_values(self):
        width = max((len(r) for r in self.rows), default=0)
        return [r + [""] * (width - len(r)) for r in self.rows]

    def get_all_records(self):
        if not self.rows:
            return []
        header, *body = self.get_all_values()
        return [dict(zip(header, map(_numeric, r))) for r in body]

    def append_row(self, values, **kwargs):
        self.rows.append([str(v) for v in values])

    def append_rows(self, values, **kwargs):
        for v in values:
            self.append_row(v)

    def delete_rows(self, index):
        del self.rows[index - 1]

    def batch_update(self, data, **kwargs):
        self.batch_kwargs.append(kwargs)
        for item in data:
            row, col = a1_to_rowcol(item["range"])
            self.rows[row - 1][col - 1] = str(item["values"][0][0])


class FakeSpreadsheet:
    def __init__(self):
        self.sheets = {}

    def worksheet(self, name):
        if name not in self.sheets:
            raise gspread.exceptions.WorksheetNotFound(name)
        return self.sheets[name]

    def add_worksheet(self, title, rows, cols):
        self.sheets[title] = FakeWorksheet(title)
        return self.sheets[title]


SHEET = FakeSpreadsheet()

# database.py connects and seeds the rooms on import, so the fake must be in place first
with mock.patch.object(gspread, "authorize") as _authorize, \
        mock.patch("google.oauth2.service_account.Credentials.from_service_account_info"), \
        mock.patch.object(st, "secrets", {"gcp_service_account": {}, "spreadsheet_id": "fake"}):
    _authorize.return_value.open_by_key.return_value = SHEET
    import database as db  # noqa: E402
import allocation as alloc  # noqa: E402

ADMIN_PASSWORD = "test-only-password"
THIS_MONDAY = date.today() - timedelta(days=date.today().weekday())
LAST_MONDAY = THIS_MONDAY + timedelta(weeks=3)  # last bookable week: every day is in the future
TUE, WED = LAST_MONDAY + timedelta(days=1), LAST_MONDAY + timedelta(days=2)


def reset_bookings():
    for name in ("requests", "allocations", "direct_bookings", "request_archive", "room_blocks"):
        del SHEET.sheets[name].rows[1:]
        SHEET.sheets[name].batch_kwargs.clear()
    db._invalidate_cache()


def add_row(sheet, values):
    SHEET.sheets[sheet].append_row(values)
    db._invalidate_cache(sheet)


def room_id(name):
    return next(r["id"] for r in db.get_all_rooms() if r["name"] == name)


def add_request(rid, project, days, week=THIS_MONDAY):
    add_row("requests", [rid, project, "Req", 4, week.isoformat(),
                         ",".join(d.isoformat() for d in days), "2026-01-01 00:00:00"])


def frozen_utc(*moment):
    """Patch the clock of allocation.py to a fixed UTC moment."""
    fixed = datetime(*moment, tzinfo=timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz)

    return mock.patch.object(alloc, "datetime", FrozenDatetime)


class DeadlineTests(unittest.TestCase):
    def test_deadline_is_16h_dutch_time_in_winter(self):
        # Friday 11 Dec 2026, 16:00 CET = 15:00 UTC
        with frozen_utc(2026, 12, 11, 14, 59, 59):
            self.assertTrue(alloc.is_before_deadline(date(2026, 12, 14)))
        with frozen_utc(2026, 12, 11, 15, 0, 0):
            self.assertFalse(alloc.is_before_deadline(date(2026, 12, 14)))

    def test_deadline_is_16h_dutch_time_in_summer(self):
        # Friday 12 Jun 2026, 16:00 CEST = 14:00 UTC
        with frozen_utc(2026, 6, 12, 13, 59, 59):
            self.assertTrue(alloc.is_before_deadline(date(2026, 6, 15)))
        with frozen_utc(2026, 6, 12, 14, 0, 0):
            self.assertFalse(alloc.is_before_deadline(date(2026, 6, 15)))


class AutoAllocationTests(unittest.TestCase):
    def setUp(self):
        reset_bookings()

    def test_parallel_page_loads_allocate_each_request_once(self):
        for i in (1, 2, 3):
            add_request(i, f"P{i}", [THIS_MONDAY, THIS_MONDAY + timedelta(days=1)])
        real_read = FakeWorksheet.get_all_values
        errors = []

        def slow_read(ws):  # widens the race window between sessions
            time.sleep(0.01)
            return real_read(ws)

        def page_load():
            try:
                alloc.allocate_due_weeks()
            except Exception as exc:  # thread errors would otherwise go unnoticed
                errors.append(exc)

        with mock.patch.object(FakeWorksheet, "get_all_values", slow_read):
            sessions = [threading.Thread(target=page_load) for _ in range(4)]
            for s in sessions:
                s.start()
            for s in sessions:
                s.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(SHEET.sheets["allocations"].rows[1:]), 6)  # 3 projects x 2 days, once
        self.assertEqual(SHEET.sheets["requests"].rows[1:], [])

    def test_late_request_keeps_earlier_allocations(self):
        add_request(1, "P1", [THIS_MONDAY])
        alloc.allocate_due_weeks()
        first = SHEET.sheets["allocations"].rows[1][2:5]
        add_request(2, "P2", [THIS_MONDAY])
        alloc.allocate_due_weeks()
        rows = [r[2:5] for r in SHEET.sheets["allocations"].rows[1:]]
        self.assertEqual(rows[0], first)
        self.assertEqual([r[2] for r in rows], ["P1", "P2"])
        self.assertNotEqual(rows[0][0], rows[1][0])

    def test_week_before_its_deadline_is_not_allocated(self):
        add_request(1, "P1", [LAST_MONDAY], week=LAST_MONDAY)
        self.assertEqual(alloc.allocate_due_weeks(), [])
        self.assertEqual(len(SHEET.sheets["requests"].rows[1:]), 1)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        reset_bookings()

    def test_create_direct_bookings_adds_one_row_per_day(self):
        db.create_direct_bookings(3, ["2030-01-07", "2030-01-08"], "Project A", "Ann", 4)
        rows = SHEET.sheets["direct_bookings"].rows[1:]
        self.assertEqual([r[:6] for r in rows],
                         [["1", "3", "2030-01-07", "Project A", "Ann", "4"],
                          ["2", "3", "2030-01-08", "Project A", "Ann", "4"]])
        self.assertIn(3, db.get_booked_room_ids_for_date("2030-01-08"))

    def test_room_conflicts_cover_allocations_bookings_and_blocks(self):
        add_row("allocations", [1, 10, 1, "2030-01-07", "A", "Ann", 4, ""])
        add_row("direct_bookings", [1, 1, "2030-01-08", "B", "Bob", 4, ""])
        add_row("room_blocks", [1, 1, "C", "Cas", "2030-01-07", "2030-01-09", ""])
        days = ["2030-01-07", "2030-01-08", "2030-01-09", "2030-01-10"]
        self.assertEqual(db.get_room_conflicts(1, days), days[:3])
        self.assertEqual(db.get_room_conflicts(2, days), [])

    def test_room_conflicts_read_past_the_cache(self):
        self.assertEqual(db.get_booked_room_ids_for_date("2030-01-07"), set())  # fills the cache
        SHEET.sheets["allocations"].append_row([1, 10, 2, "2030-01-07", "A", "Ann", 4, ""])
        self.assertEqual(db.get_room_conflicts(2, ["2030-01-07"]), ["2030-01-07"])

    def test_move_allocation_changes_room_and_day_only_for_that_booking(self):
        add_row("allocations", [1, 10, 1, "2030-01-07", "A", "Ann", 4, ""])
        add_row("allocations", [2, 11, 2, "2030-01-07", "B", "Bob", 4, ""])
        db.move_booking("allocation", 1, 3, "2030-01-09")
        rows = SHEET.sheets["allocations"].rows
        self.assertEqual(rows[1][2:5], ["3", "2030-01-09", "A"])
        self.assertEqual(rows[2][2:5], ["2", "2030-01-07", "B"])
        # Dates must be written RAW, or Sheets turns them into date values
        self.assertEqual(SHEET.sheets["allocations"].batch_kwargs[-1]["value_input_option"], "RAW")

    def test_move_takes_hidden_duplicate_rows_along(self):
        add_row("allocations", [1, 10, 1, "2030-01-07", "A", "Ann", 4, ""])
        add_row("allocations", [2, 10, 1, "2030-01-07", "A", "Ann", 4, ""])
        db.move_booking("allocation", 1, 3, "2030-01-07")
        self.assertEqual(db.get_booked_room_ids_for_date("2030-01-07"), {3})

    def test_move_direct_booking(self):
        db.create_direct_bookings(1, ["2030-01-07"], "A", "Ann", 4)
        db.move_booking("direct", 1, 2, "2030-01-08")
        self.assertEqual(db.get_booked_room_ids_for_date("2030-01-07"), set())
        self.assertEqual(db.get_booked_room_ids_for_date("2030-01-08"), {2})

    def test_move_unknown_booking_changes_nothing(self):
        add_row("allocations", [1, 10, 1, "2030-01-07", "A", "Ann", 4, ""])
        db.move_booking("allocation", 99, 3, "2030-01-09")
        self.assertEqual(SHEET.sheets["allocations"].rows[1][2:4], ["1", "2030-01-07"])
        self.assertEqual(SHEET.sheets["allocations"].batch_kwargs, [])


class AdminPageTests(unittest.TestCase):
    def setUp(self):
        reset_bookings()

    def _admin(self, password=ADMIN_PASSWORD, configured=True):
        at = AppTest.from_file(os.path.join(APP_DIR, "app.py"), default_timeout=60)
        # AppTest falls back to the real .streamlit/secrets.toml when no test secrets are given
        at.secrets["spreadsheet_id"] = "fake"
        if configured:
            at.secrets["admin_password"] = ADMIN_PASSWORD
        at.run()
        at.sidebar.radio[0].set_value("🔒 Admin").run()
        at.text_input[0].input(password)
        at.button[0].click().run()
        self.assertFalse(at.exception)
        return at

    def _plan_last_week(self, at):
        week = at.selectbox(key="plan_week")
        week.set_value(week.options[-1]).run()

    def test_wrong_password_is_rejected(self):
        at = self._admin(password="wrong")
        self.assertFalse(at.session_state.admin_authenticated)
        self.assertIn("Incorrect password.", [e.value for e in at.error])

    def test_login_fails_closed_without_configured_password(self):
        at = self._admin(password="", configured=False)
        self.assertFalse(at.session_state.admin_authenticated)
        self.assertIn("Admin login is not configured. Contact the app owner.",
                      [e.value for e in at.error])

    def test_current_week_is_open_for_planning_and_blocking(self):
        at = self._admin()
        week = f"Week {THIS_MONDAY.isocalendar()[1]}:"
        self.assertTrue(at.selectbox(key="plan_week").options[0].startswith(week))
        self.assertTrue(at.selectbox(key="admin_week").options[0].startswith(week))

    def test_add_requires_project_and_requester(self):
        at = self._admin()
        self._plan_last_week(at)
        at.multiselect(key="plan_add_days").set_value([TUE])
        at.button(key="plan_add_btn").click().run()
        self.assertIn("Please fill in project name and requester.", [e.value for e in at.error])
        self.assertEqual(SHEET.sheets["direct_bookings"].rows[1:], [])

    def test_add_move_and_remove_a_booking(self):
        at = self._admin()
        self._plan_last_week(at)
        at.text_input(key="plan_add_project").input("Project Test")
        at.text_input(key="plan_add_requester").input("Tess")
        at.multiselect(key="plan_add_days").set_value([TUE, WED]).run()
        at.selectbox(key="plan_add_room").set_value(room_id("B.08.30"))
        at.button(key="plan_add_btn").click().run()
        rows = SHEET.sheets["direct_bookings"].rows[1:]
        self.assertEqual([(r[1], r[2], r[3]) for r in rows],
                         [(str(room_id("B.08.30")), TUE.isoformat(), "Project Test"),
                          (str(room_id("B.08.30")), WED.isoformat(), "Project Test")])

        sel = at.selectbox(key="plan_booking").value  # first booking: Tuesday
        at.selectbox(key=f"plan_day_{sel}").set_value(WED).run()
        # B.08.30 is already taken on Wednesday (by the second day of this booking)
        self.assertNotIn("B.08.30 (4p, B8)", at.selectbox(key=f"plan_room_{sel}").options)
        at.selectbox(key=f"plan_room_{sel}").set_value(room_id("B.09.21"))
        at.button(key="plan_move_btn").click().run()
        self.assertEqual(db.get_room_conflicts(room_id("B.09.21"), [WED.isoformat()]), [WED.isoformat()])
        self.assertEqual(db.get_room_conflicts(room_id("B.08.30"), [TUE.isoformat()]), [])

        at.button(key="plan_remove_btn").click().run()
        self.assertEqual(len(SHEET.sheets["direct_bookings"].rows), 2)
        self.assertTrue(any("removed" in s.value for s in at.success))
        self.assertFalse(at.exception)

    def test_block_refuses_a_room_that_is_already_allocated(self):
        add_row("allocations", [1, 10, room_id("B.08.19"), TUE.isoformat(), "A", "Ann", 4, ""])
        at = self._admin()
        week = at.selectbox(key="admin_week")
        week.set_value(week.options[-1]).run()
        at.text_input(key="admin_project").input("Secret")
        at.text_input(key="admin_requester").input("Sam")
        at.checkbox(key=f"block_day_{TUE.isoformat()}").check()
        next(b for b in at.button if b.label == "🔒 Block Room").click().run()
        self.assertTrue(any("already booked or blocked" in e.value for e in at.error))
        self.assertEqual(SHEET.sheets["room_blocks"].rows[1:], [])


if __name__ == "__main__":
    unittest.main()
