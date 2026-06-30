import sqlite3
from datetime import date, datetime, timedelta

import pandas as pd

from src.auth import account_db_path, accessible_accounts_for_current_user, list_app_users


def _account_label(account):
    return f"{account.get('first_name', '')} {account.get('last_name', '')}".strip() or account.get("email", "")


def _rollup_manager_label(account, current_user_id, users_by_id):
    current_user_id = int(current_user_id)
    manager_id = account.get("manager_user_id")
    if not manager_id:
        return _account_label(account)
    manager_id = int(manager_id)
    manager = users_by_id.get(manager_id)
    while manager and manager.get("manager_user_id") and int(manager["manager_user_id"]) != current_user_id:
        manager_id = int(manager["manager_user_id"])
        manager = users_by_id.get(manager_id)
    if manager_id == current_user_id:
        return _account_label(account)
    return _account_label(manager or account)


def _table_exists(conn, table_name):
    row = conn.execute(
        "select 1 from sqlite_master where type = 'table' and name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _scalar(conn, table_name, sql, params=None):
    if not _table_exists(conn, table_name):
        return 0
    try:
        return conn.execute(sql, params or {}).fetchone()[0] or 0
    except Exception:
        return 0


def _workspace_counts(account):
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    db_path = account_db_path(account["account_slug"])
    label = _account_label(account)
    counts = {
        "Roll-Up Manager": account.get("rollup_manager", label),
        "Managed Area": label,
        "Email": account["email"],
        "Position": account.get("position_title", ""),
        "S Number": account.get("s_number", ""),
        "City": account.get("city", ""),
        "State": account.get("state", ""),
        "ZIP": account.get("zip_code", ""),
        "Workspace": account["account_slug"],
        "Active Stores": 0,
        "Scheduled Today": 0,
        "Completed This Week": 0,
        "Needs Rescheduled": 0,
        "Deferred WOs Available": 0,
        "Active Employees": 0,
        "Employees Off Today": 0,
        "Open Follow-Ups": 0,
        "Overdue Follow-Ups": 0,
        "Missing Coordinates": 0,
        "Unassigned Stores": 0,
        "Schedule Problems": 0,
        "PMT Scheduled": 0,
        "Brand Scheduled": 0,
        "Calibration Scheduled": 0,
        "Database Status": "Missing database",
    }
    if not db_path.exists():
        return counts

    conn = sqlite3.connect(db_path)
    try:
        counts["Database Status"] = "Connected"
        counts["Active Employees"] = _scalar(conn, "employees", "select count(*) from employees where active = 1")
        counts["Active Stores"] = _scalar(conn, "stores", "select count(*) from stores where active = 1")
        counts["Scheduled Today"] = _scalar(conn, "schedule_items", "select count(*) from schedule_items where schedule_date = ?", (today.isoformat(),))
        counts["Completed This Week"] = _scalar(
            conn,
            "schedule_items",
            "select count(*) from schedule_items where status = 'Completed' and schedule_date >= ?",
            (week_start.isoformat(),),
        )
        counts["Needs Rescheduled"] = _scalar(conn, "schedule_items", "select count(*) from schedule_items where status = 'Needs Rescheduled'")
        counts["Deferred WOs Available"] = _scalar(conn, "deferred_work_orders", "select count(*) from deferred_work_orders where status = 'Available'")
        counts["Employees Off Today"] = _scalar(
            conn,
            "calloff_pto",
            "select count(*) from calloff_pto where event_date <= ? and coalesce(end_date,event_date) >= ?",
            (today.isoformat(), today.isoformat()),
        )
        counts["Open Follow-Ups"] = _scalar(conn, "followups", "select count(*) from followups where status not in ('Completed','Cancelled')")
        counts["Overdue Follow-Ups"] = _scalar(
            conn,
            "followups",
            "select count(*) from followups where status not in ('Completed','Cancelled') and coalesce(due_date,next_followup_date) < ?",
            (today.isoformat(),),
        )
        counts["Missing Coordinates"] = _scalar(
            conn,
            "stores",
            "select count(*) from stores where active = 1 and (latitude is null or longitude is null)",
        )
        inactive_scheduled = _scalar(
            conn,
            "schedule_items",
            """
            select count(*)
            from schedule_items si
            join stores s on s.id = si.store_id
            where s.active = 0
              and si.status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')
            """,
        )
        duplicate_open = _scalar(
            conn,
            "schedule_items",
            """
            select count(*)
            from (
                select si.store_id, si.work_type
                from schedule_items si
                where si.status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')
                group by si.store_id, si.work_type
                having count(*) > 1
            ) duplicates
            """,
        )
        counts["Unassigned Stores"] = _scalar(
            conn,
            "stores",
            """
            select count(*)
            from stores
            where active = 1
              and assigned_brand_team_id is null
              and assigned_pmt_team_id is null
              and assigned_calibration_team_id is null
              and assigned_pmt_employee_id is null
              and assigned_calibration_employee_id is null
            """,
        )
        counts["Schedule Problems"] = inactive_scheduled + duplicate_open + counts["Needs Rescheduled"]
        counts["PMT Scheduled"] = _scalar(
            conn,
            "schedule_items",
            "select count(*) from schedule_items where work_type = 'PMT' and status in ('Scheduled','Needs Rescheduled','Rescheduled')",
        )
        counts["Brand Scheduled"] = _scalar(
            conn,
            "schedule_items",
            "select count(*) from schedule_items where work_type = 'Brand Enhancement' and status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')",
        )
        counts["Calibration Scheduled"] = _scalar(
            conn,
            "schedule_items",
            "select count(*) from schedule_items where work_type = 'Calibration' and status in ('Scheduled','Needs Rescheduled','Rescheduled')",
        )
    finally:
        conn.close()
    return counts


def manager_rollup_accounts(current_user_id, include_self=False):
    accounts = accessible_accounts_for_current_user()
    users_by_id = {int(user["id"]): user for user in list_app_users()}
    managed = [
        account for account in accounts
        if (include_self and int(account["id"]) == int(current_user_id)) or int(account["id"]) != int(current_user_id)
    ]
    for account in managed:
        account["rollup_manager"] = _rollup_manager_label(account, current_user_id, users_by_id)
    return managed


def manager_rollup_dataframe(current_user_id, include_self=False):
    rows = [_workspace_counts(account) for account in manager_rollup_accounts(current_user_id, include_self=include_self)]
    return pd.DataFrame(rows)


def manager_rollup_totals(df):
    total_columns = [
        "Active Stores",
        "Scheduled Today",
        "Completed This Week",
        "Needs Rescheduled",
        "Deferred WOs Available",
        "Active Employees",
        "Employees Off Today",
        "Open Follow-Ups",
        "Overdue Follow-Ups",
        "Missing Coordinates",
        "Unassigned Stores",
        "Schedule Problems",
        "PMT Scheduled",
        "Brand Scheduled",
        "Calibration Scheduled",
    ]
    if df.empty:
        return {column: 0 for column in total_columns}
    return {column: int(df[column].sum()) if column in df.columns else 0 for column in total_columns}


def manager_rollup_query(current_user_id, sql, params=None, include_self=False):
    frames = []
    for account in manager_rollup_accounts(current_user_id, include_self=include_self):
        db_path = account_db_path(account["account_slug"])
        if not db_path.exists():
            continue
        label = _account_label(account)
        conn = sqlite3.connect(db_path)
        try:
            df = pd.read_sql_query(sql, conn, params=params or {})
        except Exception:
            df = pd.DataFrame()
        finally:
            conn.close()
        if not df.empty:
            df.insert(0, "Roll-Up Manager", account.get("rollup_manager", label))
            df.insert(1, "Managed Area", label)
            df.insert(2, "Managed Email", account["email"])
            df.insert(3, "Managed Position", account.get("position_title", ""))
            df.insert(4, "Managed S Number", account.get("s_number", ""))
            df.insert(5, "Managed City", account.get("city", ""))
            df.insert(6, "Managed State", account.get("state", ""))
            frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
