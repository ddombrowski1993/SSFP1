from datetime import date, datetime, timedelta

import streamlit as st

from src.database import safe_query, teams, using_sqlite
from src.exports import download_table
from src.manager_rollup import manager_rollup_query
from src.pdf_reports import build_pdf_report, pdf_bytes
from src.utils import apply_theme, ensure_database_or_stop, page_header, section_header, sidebar_nav


st.set_page_config(page_title="View Schedule", layout="wide")
apply_theme()
sidebar_nav()

if st.session_state.get("account_role") == "Manager" and st.session_state.get("manager_rollup_active"):
    page_header("View Schedule", "Manager roll-up schedule view across all managed areas.")
    st.info("Read-only All Managed Users view. Select one managed person from the sidebar Viewing Workspace dropdown to open that person's detailed schedule tools.")
    today = date.today()
    default_start = today - timedelta(days=today.weekday())
    default_end = default_start + timedelta(days=7)
    f1, f2, f3, f4 = st.columns(4)
    work_group = f1.selectbox("Work Group", ["All", "Brand Enhancement", "PMT", "Calibration"])
    status_filter = f2.selectbox("Status", ["All", "Scheduled", "Completed", "Needs Rescheduled", "Not Completed", "Rain Delay", "Skipped", "Cancelled"])
    start_date = f3.date_input("Start date", value=default_start)
    end_date = f4.date_input("End date", value=default_end)
    schedule_rollup = manager_rollup_query(
        st.session_state.get("user_id"),
        """
        select si.schedule_date, si.work_type, si.status, coalesce(t.team_name, '') as team,
               coalesce(e.full_name, '') as technician, s.store_number, s.city, s.state,
               si.sequence_number, si.completion_notes
        from schedule_items si
        left join stores s on s.id = si.store_id
        left join employees e on e.id = si.employee_id
        left join teams t on t.id = si.team_id
        where si.schedule_date between :start_date and :end_date
        order by si.schedule_date, si.work_type, si.sequence_number
        """,
        {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
    )
    if schedule_rollup.empty:
        st.warning("No managed schedule items were found for the selected date range.")
    else:
        filtered_rollup = schedule_rollup.copy()
        if work_group != "All":
            filtered_rollup = filtered_rollup[filtered_rollup["work_type"] == work_group]
        if status_filter != "All":
            filtered_rollup = filtered_rollup[filtered_rollup["status"] == status_filter]
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Schedule Items", len(filtered_rollup))
        c2.metric("Completed", int((filtered_rollup["status"] == "Completed").sum()))
        c3.metric("Needs Rescheduled", int((filtered_rollup["status"] == "Needs Rescheduled").sum()))
        c4.metric("Managed Areas", filtered_rollup["Managed Area"].nunique())
        st.subheader("Managed Schedule")
        st.dataframe(filtered_rollup, use_container_width=True, hide_index=True)
        st.subheader("Managed Area Schedule Breakdown")
        breakdown = (
            filtered_rollup.groupby(["Managed Area", "work_type", "status"], dropna=False)
            .size()
            .reset_index(name="Count")
            .sort_values(["Managed Area", "work_type", "status"])
        )
        st.dataframe(breakdown, use_container_width=True, hide_index=True)
        download_table(filtered_rollup, "manager_rollup_schedule")
    st.stop()

ensure_database_or_stop()
page_header(
    "View Schedule",
    "Review schedule progress, weekly schedules, calendar summaries, and schedule problems. Use the Brand Enhancement Scheduler or PMT Monthly Scheduler to build or edit schedules.",
)

today = date.today()
week_default = today - timedelta(days=today.weekday())
year_end = date(today.year, 12, 31)
team_df = teams()


def weekday_name(value):
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%A")
    if isinstance(value, date):
        return value.strftime("%A")
    try:
        return datetime.fromisoformat(str(value)[:10]).strftime("%A")
    except ValueError:
        return ""


def add_schedule_day(df):
    if df.empty or "schedule_date" not in df.columns:
        return df
    df = df.copy()
    if "day_of_week" not in df.columns:
        df.insert(df.columns.get_loc("schedule_date") + 1, "day_of_week", df["schedule_date"].apply(weekday_name))
    return df


def scope_for(view):
    if view == "Brand Enhancement":
        return "and si.work_type = 'Brand Enhancement'", "and s.assigned_brand_team_id is not null"
    if view == "PMT":
        return "and si.work_type = 'PMT' and si.status in ('Scheduled','Completed','Not Completed','Skipped','Cancelled')", "and s.assigned_pmt_employee_id is not null"
    if view == "Calibration":
        return "and si.work_type = 'Calibration'", "and s.assigned_calibration_employee_id is not null"
    return "", ""


section_header("Section 1: Schedule View Selector", "Choose the work group schedule you want to review.", "blue")
view = st.radio("Schedule view", ["Brand Enhancement", "PMT", "Calibration"], horizontal=True)
schedule_where, store_where = scope_for(view)
pmt_view = view == "PMT"
calibration_view = view == "Calibration"
technician_view = pmt_view or calibration_view

section_header("Section 2: Progress Dashboard", "Progress cards update based on the selected schedule view.", "green")
if not technician_view:
    metrics = safe_query(
        f"""
        select status, count(*) as count
        from schedule_items si
        where si.schedule_date >= :week_start
          {schedule_where}
        group by status
        union all
        select 'Rain Delay' as status, count(*) as count
        from schedule_items si
        where si.schedule_date >= :week_start
          and si.rain_delay = true
          {schedule_where}
        """,
        {"week_start": week_default},
    )
    status_map = dict(zip(metrics["status"], metrics["count"])) if not metrics.empty else {}
    metric_cols = st.columns(6)
    for col, status in zip(metric_cols, ["Scheduled", "Completed", "Not Completed", "Rain Delay", "Needs Rescheduled", "Rescheduled"]):
        col.metric(status, int(status_map.get(status, 0)))

completion_expr = "si.status = 'Completed'" if technician_view else "si.status = 'Completed' or (si.schedule_date < :today and si.status not in ('Not Completed','Needs Rescheduled','Rain Delay','Skipped','Cancelled'))"
exception_expr = "si.status in ('Not Completed','Skipped','Cancelled','Needs Rescheduled')" if technician_view else "si.status in ('Not Completed','Needs Rescheduled','Rain Delay','Skipped','Cancelled') or si.rain_delay = true"
summary = safe_query(
    f"""
    select
        count(*) as total_scheduled,
        sum(case when {completion_expr} then 1 else 0 end) as completed,
        sum(case when {exception_expr} then 1 else 0 end) as exceptions
    from schedule_items si
    where 1=1
      {schedule_where}
    """,
    {"today": today},
)
finish_status_sql = "in ('Scheduled','Needs Rescheduled','Rescheduled')" if calibration_view else "= 'Scheduled'" if pmt_view else "in ('Scheduled','Needs Rescheduled','Rescheduled')"
projection = safe_query(
    f"""
    select
        (select count(*) from stores s where s.active = true {store_where}) as active_stores,
        (select count(distinct si.store_id) from schedule_items si where si.schedule_date between :today and :year_end {schedule_where}) as scheduled_by_year_end,
        (select count(distinct si.store_id) from schedule_items si where si.status = 'Completed' {schedule_where}) as completed_stores,
        (select max(si.schedule_date) from schedule_items si where si.status {finish_status_sql} {schedule_where}) as current_finish_date
    """,
    {"today": today, "year_end": year_end},
)
if not summary.empty:
    row = summary.iloc[0]
    total = int(row["total_scheduled"] or 0)
    completed = int(row["completed"] or 0)
    pct = round((completed / total) * 100, 1) if total else 0
    s1, s2, s3, s4 = st.columns(4)
    s1.metric("Scheduled", total)
    s2.metric("Completed", completed)
    s3.metric("Not Completed / Exceptions", int(row["exceptions"] or 0))
    s4.metric("Percent Complete", f"{pct}%")
if not projection.empty:
    row = projection.iloc[0]
    active = int(row["active_stores"] or 0)
    scheduled = int(row["scheduled_by_year_end"] or 0)
    completed_stores = int(row["completed_stores"] or 0)
    remaining = max(active - scheduled - completed_stores, 0)
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Active Stores", active)
    p2.metric("Scheduled By Year End", scheduled)
    p3.metric("Unscheduled Projection", remaining)
    p4.metric("Current Finish Date", row["current_finish_date"] or "-")
if technician_view:
    st.caption(f"{view} progress counts scheduled, completed, and not completed/exceptions only.")
else:
    st.caption("Past scheduled work counts as completed unless it is marked Not Completed, Needs Rescheduled, Rain Delay, Skipped, Cancelled, or another exception.")

section_header("Section 3: Team / Individual Progress", "Brand Enhancement shows teams. PMT and Calibration show technicians.", "gray")
owner_expr = "coalesce(t.team_name, e.full_name, 'Unassigned')"
if view == "Brand Enhancement":
    owner_expr = "coalesce(t.team_name, 'Unassigned Brand Team')"
elif view == "PMT":
    owner_expr = "coalesce(e.full_name, 'Unassigned PMT')"
elif view == "Calibration":
    owner_expr = "coalesce(e.full_name, 'Unassigned Calibration Tech')"
progress_extra_select = "" if technician_view else """
        sum(case when si.status = 'Rain Delay' or si.rain_delay = true then 1 else 0 end) as rain_delay,
        sum(case when si.status = 'Needs Rescheduled' then 1 else 0 end) as needs_rescheduled,
        sum(case when si.status = 'Rescheduled' then 1 else 0 end) as rescheduled,
"""
progress_exception_expr = "si.status in ('Not Completed','Skipped','Cancelled','Needs Rescheduled')" if technician_view else "si.status in ('Not Completed','Needs Rescheduled','Rain Delay','Skipped','Cancelled') or si.rain_delay = true"
progress = safe_query(
    f"""
    select
        {owner_expr} as owner,
        count(*) as total_scheduled,
        sum(case when {completion_expr} then 1 else 0 end) as completed,
        sum(case when si.status = 'Not Completed' then 1 else 0 end) as not_completed,
        {progress_extra_select}
        sum(case when {progress_exception_expr} then 1 else 0 end) as exceptions,
        round(
            100.0 * sum(case when {completion_expr} then 1 else 0 end) / nullif(count(*), 0),
            1
        ) as percent_complete
    from schedule_items si
    left join teams t on t.id = si.team_id
    left join employees e on e.id = si.employee_id
    where 1=1
      {schedule_where}
    group by {owner_expr}
    order by percent_complete asc, total_scheduled desc
    """,
    {"today": today},
)
st.dataframe(progress, use_container_width=True, hide_index=True)

section_header("Section 4: Weekly Schedule", "Filter the weekly schedule by date range, owner, and status.", "blue")
c1, c2, c3, c4 = st.columns(4)
start_filter = c1.date_input("Start date", value=week_default)
end_filter = c2.date_input("End date", value=week_default + timedelta(days=6))
status_options = ["All", "Scheduled", "Completed", "Not Completed", "Needs Rescheduled", "Rescheduled", "Skipped", "Cancelled"] if technician_view else ["All", "Scheduled", "Completed", "Not Completed", "Rain Delay", "Needs Rescheduled", "Rescheduled", "Skipped", "Cancelled"]
status_filter = c3.selectbox("Status", status_options)
owner_ids = [None] + team_df["id"].tolist() if not technician_view and not team_df.empty else [None]
owner_filter = c4.selectbox(
    "Team",
    owner_ids,
    format_func=lambda x: "All teams" if x is None else team_df.set_index("id").loc[x, "team_name"],
    disabled=technician_view,
)
status_sql = "" if status_filter == "All" else "and si.status = :status"
team_sql = "" if owner_filter is None or technician_view else "and si.team_id = :team_id"
agenda = safe_query(
    f"""
    select si.schedule_date, si.sequence_number, t.team_name, e.full_name as technician,
           s.store_number, s.address, s.city, si.work_type, si.status, si.completion_notes
    from schedule_items si
    left join stores s on s.id = si.store_id
    left join teams t on t.id = si.team_id
    left join employees e on e.id = si.employee_id
    where si.schedule_date between :start and :end
      {schedule_where}
      {status_sql}
      {team_sql}
    order by si.schedule_date, t.team_name, e.full_name, si.sequence_number
    """,
    {"start": start_filter, "end": end_filter, "status": status_filter, "team_id": owner_filter},
)
agenda = add_schedule_day(agenda)
st.dataframe(agenda, use_container_width=True, hide_index=True)

section_header("Section 5: Schedule Problems", "These items need attention for the selected schedule view.", "yellow")
problem_exception_filter = "si.status in ('Not Completed','Skipped','Cancelled','Needs Rescheduled')" if technician_view else "si.status in ('Needs Rescheduled','Rain Delay','Not Completed') or si.rain_delay = true"
problems = safe_query(
    f"""
    select si.schedule_date, t.team_name, e.full_name as technician, s.store_number, s.city,
           si.work_type, si.status,
           case
             when s.active = false then 'Inactive store scheduled'
             when {problem_exception_filter} then 'Schedule exception'
             when s.latitude is null or s.longitude is null then 'Missing store coordinates'
             else 'Review'
           end as problem
    from schedule_items si
    left join stores s on s.id = si.store_id
    left join teams t on t.id = si.team_id
    left join employees e on e.id = si.employee_id
    where (
        {problem_exception_filter}
        or s.active = false
        or s.latitude is null
        or s.longitude is null
    )
      {schedule_where}
    order by si.schedule_date desc
    """,
)
problems = add_schedule_day(problems)
st.dataframe(problems, use_container_width=True, hide_index=True)

section_header("Section 6: Navigation / Export", "Open the matching scheduler or export this schedule view.", "green")
nav_cols = st.columns(2)
if view == "Brand Enhancement":
    nav_cols[0].page_link("pages/5_Scheduler.py", label="Open Brand Enhancement Scheduler")
elif view == "PMT":
    nav_cols[0].page_link("pages/13_PMT_Monthly_Scheduler.py", label="Open PMT Monthly Scheduler")
else:
    nav_cols[0].page_link("pages/14_Calibration_Scheduler.py", label="Open Calibration Scheduler")
nav_cols[1].page_link("pages/4_Map_Center.py", label="Open Areas and Maps")
export_cols = st.columns(2)
export_cols[0].download_button(f"Export {view} Schedule", data=agenda.to_csv(index=False).encode("utf-8"), file_name=f"{view.lower().replace(' ', '_')}_schedule.csv", disabled=agenda.empty)
if export_cols[1].button(f"Generate {view} PDF", disabled=agenda.empty):
    path = build_pdf_report("Weekly Schedule", agenda, "schedule_agenda.pdf", f"{view}: {start_filter} to {end_filter}")
    st.download_button("Download PDF", data=pdf_bytes(path), file_name="schedule_agenda.pdf")
download_table(agenda, "schedule_agenda")
