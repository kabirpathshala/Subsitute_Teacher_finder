"""
Substitute Finder – EMRS

Quick install (Python 3.10+):

    pip install customtkinter pandas

This app reads `teachers_schedule.json` in the project root, lets you find
available substitute teachers by day/period, assigns them, and logs to a
SQLite DB (`substitutions.db`) and CSV (`substitutions.csv`).
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import customtkinter as ctk
import tkinter as tk
from tkinter import ttk


# ----------------------------- Data & Persistence -----------------------------

SCHEDULE_FILE = "teachers_schedule.json"
DB_FILE = "substitutions.db"
CSV_FILE = "substitutions.csv"


class ScheduleError(Exception):
    pass


def load_schedule(path: str = SCHEDULE_FILE) -> Dict[str, Any]:
    """Load and minimally validate the teachers schedule JSON.

    Required structure:
    - metadata.days: list[str]
    - metadata.periods: list[{"code": str, "time": str}]
    - teachers: { teacher_name: { day: [str,...] } }
    """
    if not os.path.exists(path):
        raise ScheduleError(f"Schedule file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise ScheduleError(f"Error reading schedule JSON: {e}")

    if not isinstance(data, dict) or "metadata" not in data or "teachers" not in data:
        raise ScheduleError("Invalid schedule: missing 'metadata' or 'teachers'")

    md = data.get("metadata", {})
    days = md.get("days")
    periods = md.get("periods")
    if not isinstance(days, list) or not isinstance(periods, list):
        raise ScheduleError("Invalid schedule: 'metadata.days' or 'metadata.periods' malformed")
    for p in periods:
        if not isinstance(p, dict) or "code" not in p or "time" not in p:
            raise ScheduleError("Each period must have 'code' and 'time'")

    teachers = data.get("teachers", {})
    if not isinstance(teachers, dict):
        raise ScheduleError("Invalid schedule: 'teachers' must be an object")

    return data


def get_days(schedule: Dict[str, Any]) -> List[str]:
    return list(schedule.get("metadata", {}).get("days", []))


def get_periods(schedule: Dict[str, Any]) -> List[Dict[str, str]]:
    return list(schedule.get("metadata", {}).get("periods", []))


def build_period_index_map(periods: List[Dict[str, str]]) -> Dict[str, int]:
    return {p["code"]: i for i, p in enumerate(periods)}


def index_for_period(period_code: str, period_index_map: Dict[str, int]) -> int:
    if period_code not in period_index_map:
        raise ValueError(f"Unknown period code: {period_code}")
    return period_index_map[period_code]


def init_db(db_path: str = DB_FILE) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            day TEXT NOT NULL,
            period_code TEXT NOT NULL,
            period_time TEXT NOT NULL,
            absent_teacher TEXT NOT NULL,
            assigned_teacher TEXT NOT NULL,
            class_if_known TEXT,
            notes TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(date, day, period_code, absent_teacher)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_assignments_assigned_teacher ON assignments(assigned_teacher)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_assignments_date ON assignments(date)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_assignments_absent_teacher ON assignments(absent_teacher)"
    )

    # Optional: persist settings
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    conn.commit()
    return conn


def get_setting(conn: sqlite3.Connection, key: str, default: Optional[str] = None) -> Optional[str]:
    cur = conn.execute("SELECT value FROM settings WHERE key=?", (key,))
    row = cur.fetchone()
    return row[0] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("REPLACE INTO settings(key, value) VALUES(?, ?)", (key, value))
    conn.commit()


def export_csv(conn: sqlite3.Connection, path: str = CSV_FILE) -> None:
    cur = conn.execute(
        """
        SELECT date, day, period_code, period_time, absent_teacher, assigned_teacher, class_if_known, notes
        FROM assignments
        ORDER BY date DESC, day, period_code
        """
    )
    rows = cur.fetchall()
    headers = [
        "date",
        "day",
        "period_code",
        "period_time",
        "absent_teacher",
        "assigned_teacher",
        "class_if_known",
        "notes",
    ]
    try:
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            writer.writerows(rows)
    except Exception as e:
        raise RuntimeError(f"Failed to export CSV: {e}")


def insert_assignment(conn: sqlite3.Connection, row: Dict[str, Any]) -> Tuple[bool, Optional[int]]:
    """Insert an assignment. Returns (inserted, existing_id_if_conflict).

    Conflict on unique (date, day, period_code, absent_teacher) returns False and existing id.
    """
    try:
        cur = conn.execute(
            """
            INSERT INTO assignments (date, day, period_code, period_time, absent_teacher, assigned_teacher, class_if_known, notes)
            VALUES (:date, :day, :period_code, :period_time, :absent_teacher, :assigned_teacher, :class_if_known, :notes)
            """,
            row,
        )
        conn.commit()
        return True, cur.lastrowid
    except sqlite3.IntegrityError:
        # Find existing row id
        cur = conn.execute(
            """
            SELECT id FROM assignments
            WHERE date=? AND day=? AND period_code=? AND absent_teacher=?
            """,
            (row["date"], row["day"], row["period_code"], row["absent_teacher"]),
        )
        r = cur.fetchone()
        return False, (r[0] if r else None)


def update_assignment(conn: sqlite3.Connection, row_id: int, updates: Dict[str, Any]) -> None:
    fields = []
    params: List[Any] = []
    for k, v in updates.items():
        fields.append(f"{k}=?")
        params.append(v)
    params.append(row_id)
    sql = f"UPDATE assignments SET {', '.join(fields)} WHERE id=?"
    conn.execute(sql, params)
    conn.commit()


def delete_assignment(conn: sqlite3.Connection, row_id: int) -> None:
    conn.execute("DELETE FROM assignments WHERE id=?", (row_id,))
    conn.commit()


def query_assignments(
    conn: sqlite3.Connection,
    *,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    teacher: Optional[str] = None,
    absent_teacher: Optional[str] = None,
    day: Optional[str] = None,
    period_code: Optional[str] = None,
) -> List[Dict[str, Any]]:
    where = []
    params: List[Any] = []
    if date_from:
        where.append("date >= ?")
        params.append(date_from)
    if date_to:
        where.append("date <= ?")
        params.append(date_to)
    if teacher and teacher != "Any":
        where.append("assigned_teacher = ?")
        params.append(teacher)
    if absent_teacher and absent_teacher != "Any":
        where.append("absent_teacher = ?")
        params.append(absent_teacher)
    if day and day != "Any":
        where.append("day = ?")
        params.append(day)
    if period_code and period_code != "Any":
        where.append("period_code = ?")
        params.append(period_code)

    sql = (
        "SELECT id, date, day, period_code, period_time, absent_teacher, assigned_teacher, class_if_known, notes "
        "FROM assignments"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY date DESC, day, period_code"

    cur = conn.execute(sql, params)
    rows = cur.fetchall()
    results: List[Dict[str, Any]] = []
    for r in rows:
        results.append(
            {
                "id": r[0],
                "date": r[1],
                "day": r[2],
                "period_code": r[3],
                "period_time": r[4],
                "absent_teacher": r[5],
                "assigned_teacher": r[6],
                "class_if_known": r[7],
                "notes": r[8],
            }
        )
    return results


def was_chosen_on_date(conn: sqlite3.Connection, teacher: str, d: date) -> bool:
    cur = conn.execute("SELECT 1 FROM assignments WHERE assigned_teacher=? AND date=? LIMIT 1", (teacher, d.isoformat()))
    return cur.fetchone() is not None


def prior_assignment_count(conn: sqlite3.Connection, teacher: str) -> int:
    cur = conn.execute("SELECT COUNT(1) FROM assignments WHERE assigned_teacher=?", (teacher,))
    r = cur.fetchone()
    return int(r[0] if r and r[0] is not None else 0)


def recent_assignment_count(
    conn: sqlite3.Connection, teacher: str, days_back_inclusive: int = 5
) -> int:
    today = date.today()
    start = today - timedelta(days=days_back_inclusive)
    cur = conn.execute(
        "SELECT COUNT(1) FROM assignments WHERE assigned_teacher=? AND date>=? AND date<=?",
        (teacher, start.isoformat(), today.isoformat()),
    )
    r = cur.fetchone()
    return int(r[0] if r and r[0] is not None else 0)


def resolve_class_for(
    schedules: Dict[str, Any],
    period_index_map: Dict[str, int],
    absent_teacher: str,
    day: str,
    period_code: str,
) -> Optional[str]:
    try:
        idx = index_for_period(period_code, period_index_map)
    except Exception:
        return None
    teacher_sched = schedules.get("teachers", {}).get(absent_teacher, {})
    arr = teacher_sched.get(day, [])
    if idx < len(arr):
        val = arr[idx]
        return val if isinstance(val, str) and val.strip() else None
    return None


def available_teachers(
    schedules: Dict[str, Any],
    period_index_map: Dict[str, int],
    day: str,
    period_code: str,
    absent_teacher: str,
    conn: sqlite3.Connection,
) -> List[Dict[str, Any]]:
    idx = index_for_period(period_code, period_index_map)
    free: List[Dict[str, Any]] = []
    teachers = schedules.get("teachers", {})
    yday = date.today() - timedelta(days=1)
    for t, sched in teachers.items():
        if t == absent_teacher:
            continue
        arr = sched.get(day, [])
        val = arr[idx] if idx < len(arr) else ""
        if val == "":
            info = {
                "teacher": t,
                "chosen_yesterday": was_chosen_on_date(conn, t, yday),
                "prior_count": prior_assignment_count(conn, t),
            }
            free.append(info)
    free.sort(key=lambda x: (x["chosen_yesterday"], x["prior_count"], x["teacher"]))
    return free


def teacher_teaches_class(
    schedules: Dict[str, Any], teacher: str, class_code: str, days: Optional[List[str]] = None
) -> bool:
    """Return True if the given teacher teaches the given class code on any day/period.

    If class_code is empty, returns False.
    """
    if not class_code or not class_code.strip():
        return False
    teacher_sched = schedules.get("teachers", {}).get(teacher, {})
    if not teacher_sched:
        return False
    if days is None:
        days = list(schedules.get("metadata", {}).get("days", []))
    for d in days:
        arr = teacher_sched.get(d, [])
        for v in arr:
            if isinstance(v, str) and v.strip() == class_code:
                return True
    return False


def periods_count_for_day(schedules: Dict[str, Any], teacher: str, day: str) -> int:
    """Return number of non-empty periods the teacher has on the given day."""
    teacher_sched = schedules.get("teachers", {}).get(teacher, {})
    arr = teacher_sched.get(day, [])
    busy = 0
    for v in arr:
        if isinstance(v, str) and v.strip():
            busy += 1
    return busy


# --------------------------------- UI Helpers --------------------------------

def today_day_name() -> str:
    return datetime.today().strftime("%A")


def format_period_option(p: Dict[str, str]) -> str:
    return f"{p['code']} ({p['time']})"


def parse_period_code_from_option(s: str) -> str:
    # Expect format "CODE (time)"
    return s.split(" ", 1)[0].strip()


def center_on_parent(win: tk.Toplevel, parent: tk.Tk) -> None:
    win.update_idletasks()
    pw = parent.winfo_width()
    ph = parent.winfo_height()
    px = parent.winfo_x()
    py = parent.winfo_y()
    ww = win.winfo_reqwidth()
    wh = win.winfo_reqheight()
    x = px + (pw // 2) - (ww // 2)
    y = py + (ph // 2) - (wh // 2)
    win.geometry(f"+{x}+{y}")


def show_confirm(parent: ctk.CTk, title: str, message: str) -> bool:
    dlg = ctk.CTkToplevel(parent)
    dlg.title(title)
    dlg.transient(parent)
    dlg.grab_set()
    ctk.CTkLabel(dlg, text=message, wraplength=400, justify="left").pack(padx=20, pady=(20, 10))
    resp = {"ok": False}

    def _ok():
        resp["ok"] = True
        dlg.destroy()

    def _cancel():
        dlg.destroy()

    btn_frame = ctk.CTkFrame(dlg)
    btn_frame.pack(padx=20, pady=(0, 20), fill="x")
    ctk.CTkButton(btn_frame, text="Yes", command=_ok).pack(side="left", padx=(0, 10))
    ctk.CTkButton(btn_frame, text="No", command=_cancel).pack(side="left")

    center_on_parent(dlg, parent)
    parent.wait_window(dlg)
    return resp["ok"]


def show_toast(parent: ctk.CTk, message: str, ms: int = 1800) -> None:
    toast = ctk.CTkToplevel(parent)
    toast.overrideredirect(True)
    ctk.CTkLabel(toast, text=message).pack(padx=14, pady=10)
    parent.update_idletasks()
    # bottom-right corner of parent
    x = parent.winfo_x() + parent.winfo_width() - 260
    y = parent.winfo_y() + parent.winfo_height() - 100
    toast.geometry(f"240x60+{x}+{y}")

    def _close():
        try:
            toast.destroy()
        except Exception:
            pass

    toast.after(ms, _close)


# ----------------------------------- State -----------------------------------

@dataclass
class AppState:
    schedules: Dict[str, Any]
    days: List[str]
    periods: List[Dict[str, str]]
    period_index_map: Dict[str, int]
    conn: sqlite3.Connection
    schedule_path: str
    warn_repeats: bool = True
    warn_threshold: int = 2  # in last 5 days
    off_days: List[str] = None  # e.g., ["Saturday", "Sunday"]


# ------------------------------------ App ------------------------------------

class SubstituteFinderApp(ctk.CTk):
    def __init__(self, state: AppState) -> None:
        super().__init__()
        # Guard against shadowing Tk's state() method
        if hasattr(self, "state") and getattr(self, "state").__class__.__name__ == "AppState":
            try:
                delattr(self, "state")
            except Exception:
                pass
        self.app_state = state
        self.title("Substitute Finder – EMRS")
        self.geometry("1100x700")
        self.minsize(1000, 600)
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.tab = ctk.CTkTabview(self)
        self.tab.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)

        # Tabs
        self.tab_find = self.tab.add("Find Substitute")
        self.tab_history = self.tab.add("Assignment History")
        self.tab_schedule = self.tab.add("Schedule")
        self.tab_settings = self.tab.add("Settings")

        self._build_tab_find()
        self._build_tab_history()
        self._build_tab_schedule()
        self._build_tab_settings()

        # Populate initial data
        self._refresh_dropdowns()
        self._clear_find_results()
        self._load_history()
        self._refresh_schedule_tab()

    # ------------------------------ Tab: Find --------------------------------

    def _build_tab_find(self) -> None:
        frame = self.tab_find
        frame.rowconfigure(2, weight=1)
        frame.columnconfigure(0, weight=1)

        controls = ctk.CTkFrame(frame)
        controls.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 6))
        for i in range(8):
            controls.columnconfigure(i, weight=1)

        # Day
        ctk.CTkLabel(controls, text="Day").grid(row=0, column=0, sticky="w", padx=(10, 6), pady=6)
        self.var_day = tk.StringVar(value="")
        self.opt_day = ctk.CTkOptionMenu(controls, variable=self.var_day, values=[], command=lambda _: self._on_find_inputs_changed())
        self.opt_day.grid(row=0, column=1, sticky="ew", padx=(0, 10), pady=6)

        # Absent Teacher
        ctk.CTkLabel(controls, text="Absent Teacher").grid(row=0, column=2, sticky="w", padx=(10, 6), pady=6)
        self.var_absent = tk.StringVar(value="")
        self.opt_absent = ctk.CTkOptionMenu(controls, variable=self.var_absent, values=[], command=lambda _: self._on_find_inputs_changed())
        self.opt_absent.grid(row=0, column=3, sticky="ew", padx=(0, 10), pady=6)

        # Find button
        self.btn_find = ctk.CTkButton(controls, text="Find Available", command=self._on_find)
        self.btn_find.grid(row=0, column=4, sticky="ew", padx=(0, 10), pady=6)

        # Optional notes
        ctk.CTkLabel(controls, text="Notes").grid(row=1, column=0, sticky="w", padx=(10, 6), pady=(0, 10))
        self.var_notes = tk.StringVar(value="")
        self.ent_notes = ctk.CTkEntry(controls, textvariable=self.var_notes)
        self.ent_notes.grid(row=1, column=1, columnspan=5, sticky="ew", padx=(0, 10), pady=(0, 10))

        # Results
        results_frame = ctk.CTkFrame(frame)
        results_frame.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))
        results_frame.rowconfigure(0, weight=1)
        results_frame.columnconfigure(0, weight=1)

        columns = ("teacher", "status", "fit", "load", "indicators")
        self.tree_find = ttk.Treeview(results_frame, columns=columns, show="headings")
        self.tree_find.heading("teacher", text="Teacher")
        self.tree_find.heading("status", text="Status")
        self.tree_find.heading("fit", text="Class Fit")
        self.tree_find.heading("load", text="Load")
        self.tree_find.heading("indicators", text="Indicators")
        self.tree_find.column("teacher", width=220)
        self.tree_find.column("status", width=80, anchor="center")
        self.tree_find.column("fit", width=120, anchor="center")
        self.tree_find.column("load", width=110, anchor="center")
        self.tree_find.column("indicators", width=420)

        vsb = ttk.Scrollbar(results_frame, orient="vertical", command=self.tree_find.yview)
        self.tree_find.configure(yscroll=vsb.set)
        self.tree_find.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")

        self.tree_find.bind("<<TreeviewSelect>>", self._on_find_row_selected)
        # Tag for visual separators between groups
        try:
            self.tree_find.tag_configure("sep", background="#e2e8f0", foreground="#334155")
            self.tree_find.tag_configure("odd", background="#f5f6fa")
            self.tree_find.tag_configure("even", background="#ffffff")
        except Exception:
            pass

        # Actions
        actions = ctk.CTkFrame(frame)
        actions.grid(row=3, column=0, sticky="ew", padx=10, pady=(6, 10))
        actions.columnconfigure(0, weight=1)
        self.btn_assign = ctk.CTkButton(actions, text="Assign Substitute", state="disabled", command=self._on_assign)
        self.btn_assign.grid(row=0, column=1, sticky="e", padx=8, pady=6)

        # Selected teacher's schedule (for chosen day)
        sched_container = ctk.CTkFrame(frame)
        sched_container.grid(row=4, column=0, sticky="nsew", padx=10, pady=(0, 10))
        sched_container.rowconfigure(1, weight=1)
        sched_container.columnconfigure(0, weight=1)

        ctk.CTkLabel(sched_container, text="Selected Teacher's Schedule (for chosen day)").grid(
            row=0, column=0, sticky="w", padx=6, pady=(8, 4)
        )

        sched_table_frame = ctk.CTkFrame(sched_container)
        sched_table_frame.grid(row=1, column=0, sticky="nsew")
        sched_table_frame.rowconfigure(0, weight=1)
        sched_table_frame.columnconfigure(0, weight=1)

        cols_sched = ("period", "time", "class")
        self.tree_teacher_sched = ttk.Treeview(sched_table_frame, columns=cols_sched, show="headings", height=8)
        self.tree_teacher_sched.heading("period", text="Period")
        self.tree_teacher_sched.heading("time", text="Time")
        self.tree_teacher_sched.heading("class", text="Class")
        self.tree_teacher_sched.column("period", width=80, anchor="center")
        self.tree_teacher_sched.column("time", width=140, anchor="center")
        self.tree_teacher_sched.column("class", width=240)
        self.tree_teacher_sched.grid(row=0, column=0, sticky="nsew")
        try:
            self.tree_teacher_sched.tag_configure("odd", background="#f5f6fa")
            self.tree_teacher_sched.tag_configure("even", background="#ffffff")
        except Exception:
            pass
        self.tree_teacher_sched.bind("<<TreeviewSelect>>", self._on_schedule_row_selected)

    def _refresh_dropdowns(self) -> None:
        # Apply off-days setting by hiding them from the Day dropdown
        days = [d for d in self.app_state.days if not self.app_state.off_days or d not in self.app_state.off_days]
        if not days:
            days = list(self.app_state.days)
        self.opt_day.configure(values=days)

        # Default Day to today if present
        td = today_day_name()
        self.var_day.set(td if td in days else (days[0] if days else ""))

        # Teachers
        teachers = sorted(self.app_state.schedules.get("teachers", {}).keys())
        self.opt_absent.configure(values=teachers)
        self.var_absent.set(teachers[0] if teachers else "")

        # Refresh schedule table for absent teacher/day
        self._refresh_absent_teacher_schedule()

    def _clear_find_results(self) -> None:
        for i in self.tree_find.get_children():
            self.tree_find.delete(i)
        self.btn_assign.configure(state="disabled")

    def _on_find_inputs_changed(self) -> None:
        self._selected_period_code = None
        self._clear_find_results()
        self._refresh_absent_teacher_schedule()

    def _on_find(self) -> None:
        day = self.var_day.get().strip()
        absent = self.var_absent.get().strip()

        if not day:
            show_toast(self, "Please choose a Day")
            return
        if not absent:
            show_toast(self, "Please choose Absent Teacher")
            return

        # Off-day guard
        if self.app_state.off_days and day in self.app_state.off_days:
            show_toast(self, f"{day} is marked as Off. No results.")
            self._clear_find_results()
            return

        # If a class/period row is selected in the schedule, use it; otherwise ask user to select.
        sel_sched = self.tree_teacher_sched.selection() if hasattr(self, "tree_teacher_sched") else []
        if not sel_sched:
            show_toast(self, "Select a class period from the schedule")
            return
        item = self.tree_teacher_sched.item(sel_sched[0])
        period_code = item.get("values", [None])[0]
        if not period_code:
            show_toast(self, "Invalid period selection")
            return
        self._populate_available_for(day, period_code, absent)

    def _on_find_row_selected(self, _evt=None) -> None:
        sel = self.tree_find.selection()
        if not sel:
            self.btn_assign.configure(state="disabled")
            return
        item = self.tree_find.item(sel[0])
        tags = set(item.get("tags", []))
        if "sep" in tags:
            # prevent selecting separator rows
            self.tree_find.selection_remove(sel[0])
            self.btn_assign.configure(state="disabled")
        else:
            self.btn_assign.configure(state="normal")
        # no-op for schedule; schedule is driven by absent teacher selection

    def _clear_selected_teacher_schedule(self) -> None:
        try:
            for i in self.tree_teacher_sched.get_children():
                self.tree_teacher_sched.delete(i)
        except Exception:
            pass

    def _refresh_absent_teacher_schedule(self) -> None:
        # Show full-day schedule for the selected absent teacher
        self._clear_selected_teacher_schedule()
        day = self.var_day.get().strip()
        teacher = self.var_absent.get().strip()
        if not day or not teacher:
            return
        periods = self.app_state.periods
        sched_map = self.app_state.schedules.get("teachers", {}).get(teacher, {})
        arr = sched_map.get(day, [])
        for i, p in enumerate(periods):
            cls = arr[i] if i < len(arr) else ""
            tag = "odd" if (i % 2) else "even"
            self.tree_teacher_sched.insert("", "end", values=(p["code"], p["time"], cls or ""), tags=(tag,))

    def _on_schedule_row_selected(self, _evt=None) -> None:
        # Populate available teachers for the selected class period
        day = self.var_day.get().strip()
        absent = self.var_absent.get().strip()
        sel = self.tree_teacher_sched.selection()
        if not day or not absent or not sel:
            return
        item = self.tree_teacher_sched.item(sel[0])
        vals = item.get("values", [])
        if not vals:
            return
        period_code = vals[0]
        self._populate_available_for(day, period_code, absent)

    def _populate_available_for(self, day: str, period_code: str, absent: str) -> None:
        try:
            rows = available_teachers(
                self.app_state.schedules,
                self.app_state.period_index_map,
                day,
                period_code,
                absent,
                self.app_state.conn,
            )
        except Exception as e:
            show_toast(self, f"Error: {e}")
            return
        self._clear_find_results()
        # Remember selected period for assignment
        self._selected_period_code = period_code
        # Determine the class being covered (from absent teacher)
        class_code = resolve_class_for(
            self.app_state.schedules,
            self.app_state.period_index_map,
            absent,
            day,
            period_code,
        ) or ""

        # Exclude teachers who have 0 periods today (treat as off day for them)
        busy_counts = {
            r["teacher"]: periods_count_for_day(self.app_state.schedules, r["teacher"], day)
            for r in rows
        }
        rows = [r for r in rows if busy_counts.get(r["teacher"], 0) > 0]

        # Optionally group and sort: teachers who teach this class come first, add a separator line
        if class_code:
            fits_list = []
            not_fits_list = []
            for r in rows:
                fits = teacher_teaches_class(self.app_state.schedules, r["teacher"], class_code, self.app_state.days)
                (fits_list if fits else not_fits_list).append(r)
            # Sort key: lighter load first, then chosen_yesterday (False first), then prior_count, then name
            def sort_key(x):
                return (
                    busy_counts.get(x["teacher"], 0),
                    x["chosen_yesterday"],
                    x["prior_count"],
                    x["teacher"],
                )
            fits_list.sort(key=sort_key)
            not_fits_list.sort(key=sort_key)

            ordered_groups = [fits_list, not_fits_list]
        else:
            # Even without a class filter, sort by lighter load first
            rows_sorted = sorted(
                rows,
                key=lambda x: (
                    busy_counts.get(x["teacher"], 0),
                    x["chosen_yesterday"],
                    x["prior_count"],
                    x["teacher"],
                ),
            )
            ordered_groups = [rows_sorted]

        first_group_emitted = False
        total_periods = len(self.app_state.periods)
        row_idx = 0
        for group in ordered_groups:
            if not group:
                continue
            if first_group_emitted and class_code:
                # Insert a visual separator row
                self.tree_find.insert("", "end", values=("", "", "", "", f"- other teachers -"), tags=("sep",))
                row_idx += 1
            for r in group:
                indicators = []
                if r["chosen_yesterday"]:
                    indicators.append("chosen yesterday")
                indicators.append(f"chosen previously: {r['prior_count']}")
                if class_code:
                    fits = teacher_teaches_class(self.app_state.schedules, r["teacher"], class_code, self.app_state.days)
                    indicators.append((f"teaches {class_code}" if fits else f"not teaching {class_code}"))
                # Add load for the selected day
                busy = periods_count_for_day(self.app_state.schedules, r["teacher"], day)
                indicators.append(f"load today: {busy}/{total_periods}")
                tag = "odd" if (row_idx % 2) else "even"
                # Build Fit / Load columns
                if class_code:
                    fits = teacher_teaches_class(self.app_state.schedules, r["teacher"], class_code, self.app_state.days)
                    fit_text = (f"teaches {class_code}" if fits else f"not teaching {class_code}")
                else:
                    fit_text = ""
                busy = periods_count_for_day(self.app_state.schedules, r["teacher"], day)
                load_text = f"{busy}/{total_periods}"
                self.tree_find.insert(
                    "",
                    "end",
                    values=(r["teacher"], "FREE", fit_text, load_text, ", ".join(indicators)),
                    tags=(tag,),
                )
                row_idx += 1
            first_group_emitted = True

    def _on_assign(self) -> None:
        sel = self.tree_find.selection()
        if not sel:
            return
        item = self.tree_find.item(sel[0])
        assigned_teacher = item["values"][0]
        day = self.var_day.get().strip()
        period_code = getattr(self, "_selected_period_code", None)
        if not period_code:
            show_toast(self, "Select a class period from the schedule")
            return
        period_time = next((p["time"] for p in self.app_state.periods if p["code"] == period_code), "")
        absent = self.var_absent.get().strip()
        notes = self.var_notes.get().strip()
        today_str = date.today().isoformat()

        # Optional warning if repeatedly chosen
        if self.app_state.warn_repeats:
            cnt = recent_assignment_count(self.app_state.conn, assigned_teacher, 5)
            if cnt >= self.app_state.warn_threshold:
                ok = show_confirm(
                    self,
                    "Warning",
                    f"{assigned_teacher} has been chosen {cnt} time(s) in the last 5 days. Proceed?",
                )
                if not ok:
                    return

        class_if_known = resolve_class_for(
            self.app_state.schedules,
            self.app_state.period_index_map,
            absent,
            day,
            period_code,
        )

        row = {
            "date": today_str,
            "day": day,
            "period_code": period_code,
            "period_time": period_time,
            "absent_teacher": absent,
            "assigned_teacher": assigned_teacher,
            "class_if_known": class_if_known or "",
            "notes": notes,
        }

        inserted, existing_id = insert_assignment(self.app_state.conn, row)
        if not inserted:
            # Ask overwrite
            if show_confirm(
                self,
                "Duplicate",
                "An assignment already exists for today with the same day, period and absent teacher.\n\nOverwrite it?",
            ):
                if existing_id is not None:
                    update_assignment(self.app_state.conn, existing_id, {
                        "assigned_teacher": assigned_teacher,
                        "class_if_known": class_if_known or "",
                        "notes": notes,
                    })
                else:
                    # Fallback: try delete then insert
                    self.app_state.conn.execute(
                        "DELETE FROM assignments WHERE date=? AND day=? AND period_code=? AND absent_teacher=?",
                        (row["date"], row["day"], row["period_code"], row["absent_teacher"]),
                    )
                    self.app_state.conn.commit()
                    insert_assignment(self.app_state.conn, row)
            else:
                return

        # Export CSV after insert/update
        try:
            export_csv(self.app_state.conn)
        except Exception as e:
            show_toast(self, f"CSV export failed: {e}")

        self._load_history()
        show_toast(self, "Substitute assigned ✔")

    # ---------------------------- Tab: History --------------------------------

    def _build_tab_history(self) -> None:
        frame = self.tab_history
        frame.rowconfigure(2, weight=1)
        frame.columnconfigure(0, weight=1)

        filters = ctk.CTkFrame(frame)
        filters.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 6))
        for i in range(10):
            filters.columnconfigure(i, weight=1)

        # Date range
        ctk.CTkLabel(filters, text="From (YYYY-MM-DD)").grid(row=0, column=0, sticky="w", padx=(10, 6), pady=6)
        self.var_from = tk.StringVar(value="")
        ctk.CTkEntry(filters, textvariable=self.var_from).grid(row=0, column=1, sticky="ew", padx=(0, 10), pady=6)

        ctk.CTkLabel(filters, text="To (YYYY-MM-DD)").grid(row=0, column=2, sticky="w", padx=(10, 6), pady=6)
        self.var_to = tk.StringVar(value="")
        ctk.CTkEntry(filters, textvariable=self.var_to).grid(row=0, column=3, sticky="ew", padx=(0, 10), pady=6)

        # Teacher filters
        ctk.CTkLabel(filters, text="Teacher").grid(row=0, column=4, sticky="w", padx=(10, 6), pady=6)
        self.var_f_teacher = tk.StringVar(value="Any")
        self.opt_f_teacher = ctk.CTkOptionMenu(filters, variable=self.var_f_teacher, values=["Any"])  # updated later
        self.opt_f_teacher.grid(row=0, column=5, sticky="ew", padx=(0, 10), pady=6)

        ctk.CTkLabel(filters, text="Absent").grid(row=0, column=6, sticky="w", padx=(10, 6), pady=6)
        self.var_f_absent = tk.StringVar(value="Any")
        self.opt_f_absent = ctk.CTkOptionMenu(filters, variable=self.var_f_absent, values=["Any"])  # updated later
        self.opt_f_absent.grid(row=0, column=7, sticky="ew", padx=(0, 10), pady=6)

        # Day / Period filters
        ctk.CTkLabel(filters, text="Day").grid(row=1, column=0, sticky="w", padx=(10, 6), pady=(0, 10))
        self.var_f_day = tk.StringVar(value="Any")
        self.opt_f_day = ctk.CTkOptionMenu(filters, variable=self.var_f_day, values=["Any"])  # updated later
        self.opt_f_day.grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=(0, 10))

        ctk.CTkLabel(filters, text="Period").grid(row=1, column=2, sticky="w", padx=(10, 6), pady=(0, 10))
        self.var_f_period = tk.StringVar(value="Any")
        self.opt_f_period = ctk.CTkOptionMenu(filters, variable=self.var_f_period, values=["Any"])  # updated later
        self.opt_f_period.grid(row=1, column=3, sticky="ew", padx=(0, 10), pady=(0, 10))

        # Buttons
        ctk.CTkButton(filters, text="Search", command=self._load_history).grid(row=1, column=6, sticky="e", padx=(0, 10), pady=(0, 10))
        ctk.CTkButton(filters, text="Clear Filters", command=self._clear_history_filters).grid(row=1, column=7, sticky="e", padx=(0, 10), pady=(0, 10))
        ctk.CTkButton(filters, text="Export CSV", command=self._export_csv_click).grid(row=1, column=8, sticky="e", padx=(0, 10), pady=(0, 10))
        ctk.CTkButton(filters, text="Clear History", fg_color="#b91c1c", hover_color="#991b1b", command=self._clear_all_history).grid(row=1, column=9, sticky="e", padx=(0, 10), pady=(0, 10))

        # Table
        table_frame = ctk.CTkFrame(frame)
        table_frame.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        cols = ("id", "date", "day", "period", "time", "absent", "assigned", "class", "notes")
        self.tree_hist = ttk.Treeview(table_frame, columns=cols, show="headings")
        for c in cols:
            self.tree_hist.heading(c, text=c.capitalize())
        self.tree_hist.column("id", width=60, anchor="center")
        self.tree_hist.column("date", width=100, anchor="center")
        self.tree_hist.column("day", width=100, anchor="center")
        self.tree_hist.column("period", width=80, anchor="center")
        self.tree_hist.column("time", width=120, anchor="center")
        self.tree_hist.column("absent", width=180)
        self.tree_hist.column("assigned", width=180)
        self.tree_hist.column("class", width=120)
        self.tree_hist.column("notes", width=300)

        vsb2 = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree_hist.yview)
        self.tree_hist.configure(yscroll=vsb2.set)
        self.tree_hist.grid(row=0, column=0, sticky="nsew")
        vsb2.grid(row=0, column=1, sticky="ns")

        self.tree_hist.bind("<Double-1>", self._on_hist_double_click)

    def _clear_all_history(self) -> None:
        # Confirm bulk delete of all assignments
        if not show_confirm(self, "Confirm", "This will permanently delete ALL assignment history. Continue?"):
            return
        try:
            self.app_state.conn.execute("DELETE FROM assignments")
            self.app_state.conn.commit()
            try:
                export_csv(self.app_state.conn)
            except Exception:
                pass
            self._load_history()
            show_toast(self, "Assignment history cleared ✔")
        except Exception as e:
            show_toast(self, f"Failed to clear: {e}")

    def _clear_history_filters(self) -> None:
        self.var_from.set("")
        self.var_to.set("")
        self.var_f_teacher.set("Any")
        self.var_f_absent.set("Any")
        self.var_f_day.set("Any")
        self.var_f_period.set("Any")
        self._load_history()

    def _export_csv_click(self) -> None:
        try:
            export_csv(self.app_state.conn)
            show_toast(self, "Exported substitutions.csv ✔")
        except Exception as e:
            show_toast(self, f"Export failed: {e}")

    def _load_history(self) -> None:
        for i in self.tree_hist.get_children():
            self.tree_hist.delete(i)

        # Update filter dropdowns
        teachers = sorted(self.app_state.schedules.get("teachers", {}).keys())
        days = ["Any"] + list(self.app_state.days)
        periods = ["Any"] + [p["code"] for p in self.app_state.periods]
        self.opt_f_teacher.configure(values=["Any"] + teachers)
        self.opt_f_absent.configure(values=["Any"] + teachers)
        self.opt_f_day.configure(values=days)
        self.opt_f_period.configure(values=periods)

        rows = query_assignments(
            self.app_state.conn,
            date_from=self.var_from.get().strip() or None,
            date_to=self.var_to.get().strip() or None,
            teacher=self.var_f_teacher.get().strip() or None,
            absent_teacher=self.var_f_absent.get().strip() or None,
            day=self.var_f_day.get().strip() or None,
            period_code=self.var_f_period.get().strip() or None,
        )

        for r in rows:
            self.tree_hist.insert(
                "",
                "end",
                values=(
                    r["id"],
                    r["date"],
                    r["day"],
                    r["period_code"],
                    r["period_time"],
                    r["absent_teacher"],
                    r["assigned_teacher"],
                    r["class_if_known"] or "",
                    r["notes"] or "",
                ),
            )

    def _on_hist_double_click(self, _evt=None) -> None:
        sel = self.tree_hist.selection()
        if not sel:
            return
        item = self.tree_hist.item(sel[0])
        vals = item["values"]
        row = {
            "id": vals[0],
            "date": vals[1],
            "day": vals[2],
            "period_code": vals[3],
            "period_time": vals[4],
            "absent_teacher": vals[5],
            "assigned_teacher": vals[6],
            "class_if_known": vals[7],
            "notes": vals[8],
        }
        self._open_edit_dialog(row)

    def _open_edit_dialog(self, row: Dict[str, Any]) -> None:
        dlg = ctk.CTkToplevel(self)
        dlg.title("Assignment Details")
        dlg.transient(self)
        dlg.grab_set()

        g = ctk.CTkFrame(dlg)
        g.pack(fill="both", expand=True, padx=16, pady=16)
        for i in range(2):
            g.columnconfigure(i, weight=1)

        # Read-only fields
        def add_ro(label: str, value: str, r: int):
            ctk.CTkLabel(g, text=label).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=6)
            e = ctk.CTkEntry(g)
            e.insert(0, value)
            e.configure(state="disabled")
            e.grid(row=r, column=1, sticky="ew", pady=6)

        add_ro("ID", str(row["id"]), 0)
        add_ro("Date", row["date"], 1)
        add_ro("Day", row["day"], 2)
        add_ro("Period", row["period_code"], 3)
        add_ro("Time", row["period_time"], 4)
        add_ro("Absent", row["absent_teacher"], 5)

        # Editable: Assigned, Class, Notes
        ctk.CTkLabel(g, text="Assigned").grid(row=6, column=0, sticky="w", padx=(0, 8), pady=6)
        var_assigned = tk.StringVar(value=row["assigned_teacher"]) 
        opt_assigned = ctk.CTkOptionMenu(g, variable=var_assigned, values=sorted(self.app_state.schedules.get("teachers", {}).keys()))
        opt_assigned.grid(row=6, column=1, sticky="ew", pady=6)

        ctk.CTkLabel(g, text="Class").grid(row=7, column=0, sticky="w", padx=(0, 8), pady=6)
        var_class = tk.StringVar(value=row["class_if_known"] or "")
        ent_class = ctk.CTkEntry(g, textvariable=var_class)
        ent_class.grid(row=7, column=1, sticky="ew", pady=6)

        ctk.CTkLabel(g, text="Notes").grid(row=8, column=0, sticky="w", padx=(0, 8), pady=6)
        var_notes = tk.StringVar(value=row["notes"] or "")
        ent_notes = ctk.CTkEntry(g, textvariable=var_notes)
        ent_notes.grid(row=8, column=1, sticky="ew", pady=6)

        btns = ctk.CTkFrame(g)
        btns.grid(row=9, column=0, columnspan=2, sticky="e", pady=(10, 0))

        def _save():
            update_assignment(
                self.app_state.conn,
                int(row["id"]),
                {
                    "assigned_teacher": var_assigned.get().strip(),
                    "class_if_known": var_class.get().strip(),
                    "notes": var_notes.get().strip(),
                },
            )
            try:
                export_csv(self.app_state.conn)
            except Exception:
                pass
            dlg.destroy()
            self._load_history()
            show_toast(self, "Updated ✔")

        def _delete():
            if show_confirm(self, "Confirm", "Delete this assignment? This cannot be undone."):
                delete_assignment(self.app_state.conn, int(row["id"]))
                try:
                    export_csv(self.app_state.conn)
                except Exception:
                    pass
                dlg.destroy()
                self._load_history()
                show_toast(self, "Deleted ✔")

        ctk.CTkButton(btns, text="Save", command=_save).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="Delete", fg_color="#b91c1c", hover_color="#991b1b", command=_delete).pack(side="left")

        center_on_parent(dlg, self)

    # ---------------------------- Tab: Settings -------------------------------

    def _build_tab_settings(self) -> None:
        frame = self.tab_settings
        frame.columnconfigure(0, weight=1)

        box = ctk.CTkFrame(frame)
        box.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        for i in range(4):
            box.columnconfigure(i, weight=1)

        ctk.CTkLabel(box, text="teachers_schedule.json path:").grid(row=0, column=0, sticky="w", padx=10, pady=(10, 6))
        self.var_sched_path = tk.StringVar(value=os.path.abspath(self.app_state.schedule_path))
        ent_path = ctk.CTkEntry(box, textvariable=self.var_sched_path, state="disabled")
        ent_path.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=(10, 6))
        ctk.CTkButton(box, text="Reload Schedule", command=self._reload_schedule).grid(row=0, column=3, sticky="e", padx=10, pady=(10, 6))

        # Warn repeats
        self.var_warn = tk.BooleanVar(value=self.app_state.warn_repeats)
        chk = ctk.CTkCheckBox(box, text="Warn if same teacher repeatedly chosen (last 5 days)", variable=self.var_warn, command=self._on_warn_toggle)
        chk.grid(row=1, column=0, columnspan=3, sticky="w", padx=10, pady=6)

        ctk.CTkLabel(box, text="Warn threshold (times)").grid(row=1, column=3, sticky="e", padx=10, pady=6)
        self.var_threshold = tk.StringVar(value=str(self.app_state.warn_threshold))
        ent_thr = ctk.CTkEntry(box, textvariable=self.var_threshold, width=80)
        ent_thr.grid(row=1, column=3, sticky="w", padx=(180, 10), pady=6)

        # Off days
        ctk.CTkLabel(box, text="School off days (comma-separated week days)").grid(row=2, column=0, sticky="w", padx=10, pady=(6, 6))
        self.var_offdays = tk.StringVar(value=", ".join(self.app_state.off_days or []))
        ent_off = ctk.CTkEntry(box, textvariable=self.var_offdays)
        ent_off.grid(row=2, column=1, columnspan=3, sticky="ew", padx=(0, 10), pady=(6, 6))

        # Help
        help_text = "\n".join(
            [
                "Help:",
                '- Empty string "" means FREE/available in the schedule.',
                "- Use Reload Schedule after editing the JSON.",
                "- Off days are hidden from searches on the Find tab.",
            ]
        )
        ctk.CTkLabel(box, text=help_text, justify="left").grid(row=3, column=0, columnspan=4, sticky="w", padx=10, pady=(10, 10))

    def _on_warn_toggle(self) -> None:
        self.app_state.warn_repeats = bool(self.var_warn.get())
        set_setting(self.app_state.conn, "warn_repeats", "1" if self.app_state.warn_repeats else "0")

    def _reload_schedule(self) -> None:
        try:
            self.app_state.schedules = load_schedule(self.app_state.schedule_path)
            self.app_state.days = get_days(self.app_state.schedules)
            self.app_state.periods = get_periods(self.app_state.schedules)
            self.app_state.period_index_map = build_period_index_map(self.app_state.periods)
        except Exception as e:
            show_toast(self, f"Failed to reload: {e}")
            return

        # Apply settings
        off = [d.strip() for d in (self.var_offdays.get() or "").split(",") if d.strip()]
        self.app_state.off_days = off
        set_setting(self.app_state.conn, "off_days", json.dumps(self.app_state.off_days))

        try:
            thr = int(self.var_threshold.get().strip())
            self.app_state.warn_threshold = max(1, thr)
        except Exception:
            self.app_state.warn_threshold = 2
        set_setting(self.app_state.conn, "warn_threshold", str(self.app_state.warn_threshold))

        self._refresh_dropdowns()
        self._load_history()
        # Refresh schedule tab day options and columns
        self.opt_sched_day.configure(values=self.app_state.days)
        if self.var_sched_day.get() not in self.app_state.days:
            self.var_sched_day.set(self.app_state.days[0] if self.app_state.days else "")
        self._refresh_periods_info()
        self._rebuild_schedule_table_columns()
        show_toast(self, "Schedule reloaded ✔")

    # ---------------------------- Tab: Schedule -------------------------------

    def _build_tab_schedule(self) -> None:
        frame = self.tab_schedule
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)

        controls = ctk.CTkFrame(frame)
        controls.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 6))
        for i in range(6):
            controls.columnconfigure(i, weight=1)

        ctk.CTkLabel(controls, text="Day").grid(row=0, column=0, sticky="w", padx=(10, 6), pady=6)
        self.var_sched_day = tk.StringVar(value=today_day_name() if today_day_name() in self.app_state.days else (self.app_state.days[0] if self.app_state.days else ""))
        self.opt_sched_day = ctk.CTkOptionMenu(controls, variable=self.var_sched_day, values=self.app_state.days, command=lambda _: self._refresh_schedule_tab())
        self.opt_sched_day.grid(row=0, column=1, sticky="ew", padx=(0, 10), pady=6)

        # Periods info (code/time)
        info = ctk.CTkFrame(frame)
        info.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 6))
        info.columnconfigure(0, weight=1)
        ctk.CTkLabel(info, text="Periods").grid(row=0, column=0, sticky="w", padx=(10, 6), pady=(8, 4))
        periods_frame = ctk.CTkFrame(info)
        periods_frame.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 8))
        self.tree_periods_info = ttk.Treeview(periods_frame, columns=("code", "time"), show="headings", height=3)
        self.tree_periods_info.heading("code", text="Code")
        self.tree_periods_info.heading("time", text="Time")
        self.tree_periods_info.column("code", width=80, anchor="center")
        self.tree_periods_info.column("time", width=160, anchor="center")
        self.tree_periods_info.grid(row=0, column=0, sticky="ew")
        self._refresh_periods_info()

        # Main schedule table: Teacher vs Period codes
        table = ctk.CTkFrame(frame)
        table.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)

        self._rebuild_schedule_table_columns(parent=table)

    def _refresh_periods_info(self) -> None:
        try:
            for i in self.tree_periods_info.get_children():
                self.tree_periods_info.delete(i)
        except Exception:
            return
        for p in self.app_state.periods:
            self.tree_periods_info.insert("", "end", values=(p["code"], p["time"]))

    def _rebuild_schedule_table_columns(self, parent: Optional[ctk.CTkFrame] = None) -> None:
        # Destroy old schedule tree if exists
        if hasattr(self, "tree_schedule") and self.tree_schedule.winfo_exists():
            try:
                self.tree_schedule.destroy()
            except Exception:
                pass
        if parent is None:
            # find the frame at tab row 2
            parent = self.tab_schedule.grid_slaves(row=2, column=0)[0]

        periods_meta = list(self.app_state.periods)
        period_codes = [p["code"] for p in periods_meta]
        cols = ["teacher"] + period_codes
        self.tree_schedule = ttk.Treeview(parent, columns=cols, show="headings")
        self.tree_schedule.heading("teacher", text="Teacher")
        self.tree_schedule.column("teacher", width=200)
        for p in periods_meta:
            code = p["code"]
            time = p.get("time", "")
            label = f"{code} ({time})" if time else code
            self.tree_schedule.heading(code, text=label)
            self.tree_schedule.column(code, width=130, anchor="center")
        self.tree_schedule.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(parent, orient="vertical", command=self.tree_schedule.yview)
        self.tree_schedule.configure(yscroll=vsb.set)
        vsb.grid(row=0, column=1, sticky="ns")
        try:
            self.tree_schedule.tag_configure("odd", background="#fbfdff")
            self.tree_schedule.tag_configure("even", background="#ffffff")
        except Exception:
            pass
        self._refresh_schedule_tab()

    def _refresh_schedule_tab(self) -> None:
        if not hasattr(self, "tree_schedule"):
            return
        # Clear rows
        for i in self.tree_schedule.get_children():
            self.tree_schedule.delete(i)
        day = self.var_sched_day.get().strip() if hasattr(self, "var_sched_day") else (today_day_name() if today_day_name() in self.app_state.days else (self.app_state.days[0] if self.app_state.days else ""))
        period_codes = [p["code"] for p in self.app_state.periods]
        teachers = sorted(self.app_state.schedules.get("teachers", {}).keys())
        row_idx = 0
        for t in teachers:
            sched = self.app_state.schedules.get("teachers", {}).get(t, {})
            arr = sched.get(day, [])
            row_vals = [t]
            for i in range(len(period_codes)):
                row_vals.append(arr[i] if i < len(arr) and isinstance(arr[i], str) else "")
            tag = "odd" if (row_idx % 2) else "even"
            self.tree_schedule.insert("", "end", values=row_vals, tags=(tag,))
            row_idx += 1


# --------------------------------- Bootstrap ---------------------------------

def build_initial_state() -> AppState:
    schedules = load_schedule(SCHEDULE_FILE)
    days = get_days(schedules)
    periods = get_periods(schedules)
    period_index_map = build_period_index_map(periods)
    conn = init_db(DB_FILE)

    # Load persisted settings
    warn_repeats = (get_setting(conn, "warn_repeats", "1") == "1")
    try:
        warn_threshold = int(get_setting(conn, "warn_threshold", "2") or "2")
        warn_threshold = max(1, warn_threshold)
    except Exception:
        warn_threshold = 2
    off_days_raw = get_setting(conn, "off_days")
    off_days = []
    if off_days_raw:
        try:
            off_days = json.loads(off_days_raw)
            if not isinstance(off_days, list):
                off_days = []
        except Exception:
            off_days = []

    return AppState(
        schedules=schedules,
        days=days,
        periods=periods,
        period_index_map=period_index_map,
        conn=conn,
        schedule_path=SCHEDULE_FILE,
        warn_repeats=warn_repeats,
        warn_threshold=warn_threshold,
        off_days=off_days,
    )


def main() -> None:
    try:
        state = build_initial_state()
    except Exception as e:
        # Fallback minimal Tk to show error
        root = tk.Tk()
        root.withdraw()
        tk.messagebox = tk.Message(master=root, text=f"Failed to start: {e}")
        print(f"Failed to start: {e}")
        return

    app = SubstituteFinderApp(state)
    app.mainloop()


if __name__ == "__main__":
    main()
