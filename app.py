from datetime import date, datetime, timedelta

import plotly.express as px
import streamlit as st

from src.database import dashboard_counts, get_database_status, init_db, log_action, safe_query, session_scope, show_database_setup, teams
from src.exports import download_table
from src.manager_rollup import manager_rollup_dataframe, manager_rollup_totals
from src.models import ScheduleItem
from src.scheduler import is_company_holiday
from src.utils import apply_theme, page_header, require_login, sidebar_nav
from src.weather import weather_alerts


st.set_page_config(
    page_title="Dashboard",
    page_icon="calendar",
    layout="wide",
)
apply_theme()

if not require_login():
    st.stop()

sidebar_nav()

if st.session_state.get("account_role") == "Manager" and st.session_state.get("manager_rollup_active"):
    page_header(
        "Dashboard",
        "Manager roll-up view across the people and areas assigned under this account.",
        actions=[("How This App Works", "pages/15_Help_How_It_Works.py")],
    )
    st.info("Viewing Data For: All Managed Users. Use the sidebar Viewing Workspace dropdown to switch to My Workspace or one managed user's workspace.")
    rollup_df = manager_rollup_dataframe(st.session_state.get("user_id"))
    if rollup_df.empty:
        st.warning("No managed areas are assigned to this manager account yet. Ask an admin to assign employees or managers under this account, or claim users from Employees > User Accounts.")
        st.page_link("pages/2_Employees.py", label="Open Employees")
        st.stop()

    totals = manager_rollup_totals(rollup_df)
    metric_rows = [
        [
            ("Active Stores", totals["Active Stores"], "pages/3_Stores.py", "Open Stores"),
            ("Scheduled Today", totals["Scheduled Today"], "pages/12_View_Schedule.py", "View Schedule"),
            ("Completed This Week", totals["Completed This Week"], "pages/12_View_Schedule.py", "View Schedule"),
            ("Needs Rescheduled", totals["Needs Rescheduled"], "pages/12_View_Schedule.py", "View Schedule"),
            ("Deferred WOs Available", totals["Deferred WOs Available"], "pages/8_Deferred_Work_Orders.py", "Open WOs"),
        ],
        [
            ("Active Employees", totals["Active Employees"], "pages/2_Employees.py", "Open Employees"),
            ("Employees Off Today", totals["Employees Off Today"], "pages/6_Call_Off_PTO.py", "Open PTO"),
            ("Open Follow-Ups", totals["Open Follow-Ups"], "pages/7_Follow_Ups.py", "Open Follow-Ups"),
            ("Overdue Follow-Ups", totals["Overdue Follow-Ups"], "pages/7_Follow_Ups.py", "Open Follow-Ups"),
            ("Schedule Health Issues", totals["Schedule Problems"], "pages/12_View_Schedule.py", "Review Issues"),
        ],
    ]
    for row in metric_rows:
        cols = st.columns(len(row))
        for col, (label, value, target, action) in zip(cols, row):
            col.metric(label, value)
            col.page_link(target, label=action)

    st.subheader("Work Group Schedule Status")
    wg1, wg2, wg3, wg4 = st.columns(4)
    wg1.metric("Brand Enhancement Scheduled", totals["Brand Scheduled"])
    wg2.metric("PMT Scheduled", totals["PMT Scheduled"])
    wg3.metric("Calibration Scheduled", totals["Calibration Scheduled"])
    wg4.metric("Missing Coordinates", totals["Missing Coordinates"])
    st.caption(f"Store setup issues not counted as schedule problems: {totals.get('Unassigned Stores', 0)} unassigned active stores.")

    st.subheader("Managed Area Breakdown")
    breakdown_cols = [
        "Managed Area",
        "Active Stores",
        "Scheduled Today",
        "Completed This Week",
        "Open Follow-Ups",
        "Overdue Follow-Ups",
        "Employees Off Today",
        "Needs Rescheduled",
        "Unassigned Stores",
        "Schedule Problems",
        "Database Status",
    ]
    st.dataframe(
        rollup_df[breakdown_cols].sort_values("Active Stores", ascending=False),
        use_container_width=True,
        hide_index=True,
    )
    st.caption("All Managed Users totals come from each managed user's workspace. Select My Workspace or a specific user in the sidebar to work in that workspace directly.")
    st.stop()

status = get_database_status()
if not status["configured"]:
    show_database_setup()
    st.stop()

if not status["connected"]:
    st.error("The database URL is configured, but the app could not connect.")
    st.code(status["error"] or "Unknown connection error")
    st.info("Check that PostgreSQL is running and that DATABASE_URL is correct.")
    st.stop()

init_db()

page_header(
    "Dashboard",
    "Daily operating picture for schedules, attendance, follow-ups, and deferred work.",
    actions=[("How This App Works", "pages/15_Help_How_It_Works.py")],
)
st.markdown(
    """
    <style>
    .dashboard-action-strip {
        background: linear-gradient(90deg, #dbeafe, #dcfce7 35%, #ffedd5 70%, #fee2e2);
        border: 1px solid #c7d7ea;
        border-radius: 8px;
        padding: 0.8rem 1rem;
        margin: 0.25rem 0 1rem 0;
        color: #102a43;
        font-weight: 700;
    }
    </style>
    <div class="dashboard-action-strip">Use the buttons under each number to jump directly to the records behind it.</div>
    """,
    unsafe_allow_html=True,
)

today = date.today()
week_start = today - timedelta(days=today.weekday())
week_end = week_start + timedelta(days=7)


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


def add_day_of_week(df, date_column):
    if df.empty or date_column not in df.columns:
        return df
    df = df.copy()
    insert_at = df.columns.get_loc(date_column) + 1
    df.insert(insert_at, "day_of_week", df[date_column].apply(weekday_name))
    return df


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None


counts = dashboard_counts()
labels = [
    ("Active Stores", counts["active_stores"], "pages/3_Stores.py", "Manage Stores"),
    ("Scheduled Today", counts["scheduled_today"], "pages/5_Scheduler.py", "Edit Schedule"),
    ("Completed This Week", counts["completed_week"], "pages/5_Scheduler.py", "Review Schedule"),
    ("Needs Rescheduled", counts["needs_rescheduled"], "pages/5_Scheduler.py", "Reschedule"),
    ("Deferred WOs Available", counts["deferred_available"], "pages/8_Deferred_Work_Orders.py", "Manage WOs"),
    ("Active Employees", counts["active_employees"], "pages/2_Employees.py", "Manage Employees"),
    ("Employees Off Today", counts["off_today"], "pages/6_Call_Off_PTO.py", "Manage PTO"),
    ("Open Follow-Ups", counts["open_followups"], "pages/7_Follow_Ups.py", "Manage Follow-Ups"),
    ("Overdue Follow-Ups", counts["overdue_followups"], "pages/7_Follow_Ups.py", "Manage Follow-Ups"),
]
for row in [labels[:5], labels[5:]]:
    cols = st.columns(len(row))
    for col, (label, value, target, action) in zip(cols, row):
        col.metric(label, value)
        col.page_link(target, label=action)

future_schedule_check = safe_query(
    """
    select si.id, si.schedule_date, coalesce(t.team_name, 'Unassigned') as team,
           s.store_number, s.city, si.status
    from schedule_items si
    left join stores s on s.id = si.store_id
    left join teams t on t.id = si.team_id
    where si.schedule_date >= :today
      and si.status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')
    order by si.schedule_date, t.team_name, s.store_number
    """,
    {"today": today},
)
if not future_schedule_check.empty and "schedule_date" in future_schedule_check.columns:
    future_schedule_check = future_schedule_check.copy()
    future_schedule_check["schedule_date"] = future_schedule_check["schedule_date"].apply(as_date)
    future_schedule_check = future_schedule_check.dropna(subset=["schedule_date"])
    weekend_or_holiday = future_schedule_check[
        future_schedule_check["schedule_date"].apply(lambda value: value.weekday() >= 5 or is_company_holiday(value))
    ].copy()
    weekend_or_holiday = add_day_of_week(weekend_or_holiday, "schedule_date")
else:
    weekend_or_holiday = future_schedule_check

duplicate_scheduled = safe_query(
    """
    select s.store_number, s.city, si.work_type, count(*) as open_schedule_count,
           min(si.schedule_date) as first_date, max(si.schedule_date) as last_date
    from schedule_items si
    join stores s on s.id = si.store_id
    where si.status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')
    group by s.id, s.store_number, s.city, si.work_type
    having count(*) > 1
    order by open_schedule_count desc, si.work_type, s.store_number
    """
)
inactive_scheduled = safe_query(
    """
    select si.schedule_date, coalesce(t.team_name, 'Unassigned') as team, s.store_number, s.city, si.status
    from schedule_items si
    join stores s on s.id = si.store_id
    left join teams t on t.id = si.team_id
    where s.active = false
      and si.status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')
    order by si.schedule_date, s.store_number
    """
)
missing_coordinates = safe_query(
    """
    select store_number, address, city, state
    from stores
    where active = true and (latitude is null or longitude is null)
    order by store_number
    """
)
unassigned_stores = safe_query(
    """
    select store_number, address, city, state
    from stores
    where active = true
      and assigned_brand_team_id is null
      and assigned_pmt_team_id is null
      and assigned_calibration_team_id is null
      and assigned_pmt_employee_id is null
      and assigned_calibration_employee_id is null
    order by store_number
    """
)
brand_balance = safe_query(
    """
    select coalesce(t.team_name, 'No Brand Team') as team, count(*) as stores
    from stores s
    left join teams t on t.id = s.assigned_brand_team_id
    where s.active = true and s.assigned_brand_team_id is not null
    group by coalesce(t.team_name, 'No Brand Team')
    order by stores desc
    """
)
if len(brand_balance) > 1:
    largest_team = brand_balance.iloc[0]
    smallest_team = brand_balance.iloc[-1]
    brand_gap = int(largest_team["stores"] or 0) - int(smallest_team["stores"] or 0)
else:
    largest_team = None
    smallest_team = None
    brand_gap = 0

health_items = [
    ("Holiday / Weekend Work", len(weekend_or_holiday), "Move these dates or confirm they are intentional.", "pages/5_Scheduler.py", weekend_or_holiday),
    ("Duplicate Open Schedule Items", len(duplicate_scheduled), "A store appears more than once on open schedules.", "pages/5_Scheduler.py", duplicate_scheduled),
    ("Inactive Stores Still Scheduled", len(inactive_scheduled), "These stores are inactive but still on a schedule.", "pages/5_Scheduler.py", inactive_scheduled),
    ("Stores Missing Map Coordinates", len(missing_coordinates), "These stores cannot route correctly until lat/long is fixed.", "pages/3_Stores.py", missing_coordinates),
    ("Stores With No Assignment", len(unassigned_stores), "These stores are not assigned to any work group.", "pages/4_Map_Center.py", unassigned_stores),
]
health_problem_count = sum(count for _, count, _, _, _ in health_items)
st.subheader("Schedule Health Check")
hc1, hc2, hc3, hc4 = st.columns(4)
hc1.metric("Things to Review", health_problem_count)
hc2.metric("Holiday / Weekend", len(weekend_or_holiday))
hc3.metric("Duplicates", len(duplicate_scheduled))
hc4.metric("Missing Coordinates", len(missing_coordinates))
if health_problem_count == 0 and brand_gap <= 40:
    st.success("No obvious schedule or store setup problems found.")
else:
    st.warning("The app found a few things worth checking before you build or publish schedules.")
    with st.expander("Show simple fix list", expanded=True):
        for label, count, help_text, target, detail_df in health_items:
            if count:
                c1, c2, c3 = st.columns([0.35, 0.45, 0.20])
                c1.metric(label, count)
                c2.write(help_text)
                c3.page_link(target, label="Fix")
                st.dataframe(detail_df.head(50), use_container_width=True, hide_index=True)
        if brand_gap > 40 and largest_team is not None and smallest_team is not None:
            c1, c2, c3 = st.columns([0.35, 0.45, 0.20])
            c1.metric("Brand Team Gap", brand_gap)
            c2.write(f"{largest_team['team']} has {int(largest_team['stores'])}; {smallest_team['team']} has {int(smallest_team['stores'])}.")
            c3.page_link("pages/4_Map_Center.py", label="Balance")
            st.dataframe(brand_balance, use_container_width=True, hide_index=True)

brand_teams = teams()
brand_teams = brand_teams[brand_teams["team_type"].isin(["Brand Enhancement", "Other"])] if not brand_teams.empty else brand_teams
weather_risk, weather_errors = weather_alerts(brand_teams, today)
st.subheader("Brand Enhancement Weather Alerts")
if weather_errors:
    st.caption("Weather service was unavailable for at least one area.")
if weather_risk.empty:
    st.success("No major Brand Enhancement weather concerns found for the next 7 days.")
else:
    severe_count = int((weather_risk["Weather Alert"] == "Severe Weather Watch").sum())
    high_count = int((weather_risk["Weather Alert"] == "High Rain Chance").sum())
    medium_count = int((weather_risk["Weather Alert"] == "Medium Rain Chance").sum())
    w1, w2, w3, w4 = st.columns([0.20, 0.20, 0.20, 0.40])
    w1.metric("Severe Watch", severe_count)
    w2.metric("High Rain Chance", high_count)
    w3.metric("Medium Rain Chance", medium_count)
    w4.page_link("pages/16_Weather.py", label="Open Weather")
    st.warning("Weather may affect Brand Enhancement work this week. Rain timeframes show the forecasted windows to monitor.")
    st.dataframe(weather_risk.head(20), use_container_width=True, hide_index=True)

current_month_start = date(today.year, today.month, 1)
next_month_start = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 1)
pmt_status = safe_query(
    """
    select
        (select count(*) from schedule_items
         where work_type = 'PMT'
           and schedule_date >= :month_start
           and schedule_date < :next_month
           and status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')) as scheduled_this_month,
        (select count(*) from pmt_schedule_runs where status = 'Published') as active_runs,
        (select count(*) from employees
         where active = true
           and (home_latitude is null or home_longitude is null)
           and exists (
               select 1 from stores
               where stores.assigned_pmt_employee_id = employees.id
                 and stores.active = true
           )) as pmts_missing_home,
        (select count(*) from stores
         where active = true
           and assigned_pmt_employee_id is not null
           and (latitude is null or longitude is null)) as pmt_stores_missing_coordinates,
        (select count(*) from stores
         where active = true
           and assigned_pmt_employee_id is not null
           and not exists (
               select 1 from schedule_items si
               where si.store_id = stores.id
                 and si.work_type = 'PMT'
                 and si.status in ('Scheduled','Completed','Needs Rescheduled','Rescheduled','Rain Delay')
           )) as unscheduled_pmt_stores
    """,
    {"month_start": current_month_start, "next_month": next_month_start},
)
if not pmt_status.empty:
    row = pmt_status.iloc[0]
    st.subheader("PMT Scheduler Status")
    p1, p2, p3, p4, p5 = st.columns(5)
    p1.metric("PMT Stores This Month", int(row["scheduled_this_month"] or 0))
    p2.metric("Active PMT Runs", int(row["active_runs"] or 0))
    p3.metric("PMTs Missing Home", int(row["pmts_missing_home"] or 0))
    p4.metric("Stores Missing Coordinates", int(row["pmt_stores_missing_coordinates"] or 0))
    p5.metric("Unscheduled PMT Stores", int(row["unscheduled_pmt_stores"] or 0))
    st.page_link("pages/13_PMT_Monthly_Scheduler.py", label="Open PMT Monthly Scheduler")

latest_pm_week = safe_query("select max(report_week) as report_week from pm_completion_report_rows")
if not latest_pm_week.empty and latest_pm_week.iloc[0]["report_week"]:
    pm_week = latest_pm_week.iloc[0]["report_week"]
    pm_summary = safe_query(
        """
        select
            count(*) as assigned,
            sum(case when status = 'Completed' then 1 else 0 end) as completed,
            sum(case when status <> 'Completed' then 1 else 0 end) as open_wos,
            avg(case when status <> 'Completed' then days_open else null end) as avg_days_open
        from pm_completion_report_rows
        where report_week = :report_week
        """,
        {"report_week": pm_week},
    )
    pm_tech = safe_query(
        """
        select technician_name,
               count(*) as assigned,
               sum(case when status = 'Completed' then 1 else 0 end) as completed,
               sum(case when status <> 'Completed' then 1 else 0 end) as open_wos
        from pm_completion_report_rows
        where report_week = :report_week
        group by technician_name
        order by open_wos desc, completed asc
        """,
        {"report_week": pm_week},
    )
    if not pm_summary.empty:
        row = pm_summary.iloc[0]
        assigned = int(row["assigned"] or 0)
        completed = int(row["completed"] or 0)
        open_wos = int(row["open_wos"] or 0)
        completion_rate = round((completed / assigned) * 100, 1) if assigned else 0
        st.subheader("PM Completion Snapshot")
        p1, p2, p3, p4, p5 = st.columns(5)
        p1.metric("Week", pm_week)
        p2.metric("Completed", completed)
        p3.metric("Open WOs", open_wos)
        p4.metric("Completion %", f"{completion_rate}%")
        p5.metric("Avg Days Open", round(float(row["avg_days_open"] or 0), 1))
        if not pm_tech.empty:
            most_behind = pm_tech.iloc[0]
            st.caption(f"Most open right now: {most_behind['technician_name']} with {int(most_behind['open_wos'] or 0)} open WOs.")
        st.page_link("pages/9_Reports.py", label="Open PM Completion Dashboard")

today_schedule = safe_query(
    """
    select si.id, si.schedule_date as date, si.sequence_number as stop, t.team_name as team, e.full_name as technician,
           s.store_number,
           trim(coalesce(s.address,'') || ', ' || coalesce(s.city,'') || ', ' || coalesce(s.state,''), ', ') as address,
           si.work_type, si.status, si.completion_notes as notes
    from schedule_items si
    left join stores s on s.id = si.store_id
    left join employees e on e.id = si.employee_id
    left join teams t on t.id = si.team_id
    where si.schedule_date = :today
    order by si.sequence_number
    """,
    {"today": today},
)
today_schedule = add_day_of_week(today_schedule, "date")

week_schedule = safe_query(
    """
    select si.schedule_date, t.team_name, e.full_name, s.store_number, s.city, si.work_type, si.status
    from schedule_items si
    left join stores s on s.id = si.store_id
    left join employees e on e.id = si.employee_id
    left join teams t on t.id = si.team_id
    where si.schedule_date >= :week_start
      and si.schedule_date < :week_end
    order by si.schedule_date, si.sequence_number
    """,
    {"week_start": week_start, "week_end": week_end},
)
week_schedule = add_day_of_week(week_schedule, "schedule_date")

off_today = safe_query(
    """
    select e.full_name as employee, c.event_type, c.event_date, c.end_date, c.status, c.notes
    from calloff_pto c
    join employees e on e.id = c.employee_id
    where c.event_date <= :today and coalesce(c.end_date,c.event_date) >= :today
    order by e.full_name
    """,
    {"today": today},
)

open_followups = safe_query(
    """
    select f.priority, s.store_number, f.issue_title as issue, e.full_name as assigned_to,
           f.vendor, f.next_followup_date, f.status
    from followups f
    left join stores s on s.id = f.store_id
    left join employees e on e.id = f.assigned_employee_id
    where f.status not in ('Completed','Cancelled')
    order by (f.due_date is null), f.due_date, (f.next_followup_date is null), f.next_followup_date
    limit 25
    """
)

overdue = safe_query(
    """
    select f.priority, s.store_number, f.issue_title as issue, e.full_name as assigned_to,
           f.vendor, f.next_followup_date, f.due_date, f.status
    from followups f
    left join stores s on s.id = f.store_id
    left join employees e on e.id = f.assigned_employee_id
    where f.status not in ('Completed','Cancelled')
      and coalesce(f.due_date, f.next_followup_date) < :today
    order by coalesce(f.due_date, f.next_followup_date)
    """,
    {"today": today},
)

needs_rescheduled = safe_query(
    """
    select si.schedule_date, t.team_name, e.full_name, s.store_number, s.city, si.weather_notes
    from schedule_items si
    left join stores s on s.id = si.store_id
    left join teams t on t.id = si.team_id
    left join employees e on e.id = si.employee_id
    where si.status = 'Needs Rescheduled'
    order by si.schedule_date
    """
)
needs_rescheduled = add_day_of_week(needs_rescheduled, "schedule_date")

deferred = safe_query(
    """
    select d.work_order_number, s.store_number, d.title, d.priority, d.status, d.due_date
    from deferred_work_orders d
    left join stores s on s.id = d.store_id
    where d.status in ('Available','Assigned','In Progress')
    order by d.priority desc, (d.due_date is null), d.due_date
    limit 25
    """
)

tab1, tab2, tab3 = st.tabs(["Today", "Follow-Ups", "Progress"])
with tab1:
    st.subheader("Today's Schedule")
    st.dataframe(today_schedule, use_container_width=True, hide_index=True)
    if not today_schedule.empty:
        delete_today_id = st.selectbox(
            "Delete scheduled item",
            today_schedule["id"].tolist(),
            format_func=lambda x: f"#{x} - Store {today_schedule.set_index('id').loc[x, 'store_number']} on {today}",
        )
        if st.button("Delete Selected Scheduled Item", type="secondary"):
            with session_scope() as session:
                item = session.get(ScheduleItem, int(delete_today_id))
                if item:
                    session.delete(item)
            log_action("schedule item deleted from dashboard", "schedule_items", int(delete_today_id), f"Deleted item scheduled for {today}")
            st.success("Scheduled item deleted.")
            st.rerun()
    st.subheader("This Week's Schedule")
    st.dataframe(week_schedule, use_container_width=True, hide_index=True)
    st.subheader("Employees Off Today")
    st.dataframe(off_today, use_container_width=True, hide_index=True)

with tab2:
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Open Follow-Ups")
        st.dataframe(open_followups, use_container_width=True, hide_index=True)
    with c2:
        st.subheader("Overdue Follow-Ups")
        st.dataframe(overdue, use_container_width=True, hide_index=True)
    st.subheader("Needs Rescheduled Stores")
    st.dataframe(needs_rescheduled, use_container_width=True, hide_index=True)

with tab3:
    progress = safe_query(
        """
        select coalesce(t.team_name,'Unassigned') as team, si.status, count(*) as count
        from schedule_items si
        left join teams t on t.id = si.team_id
        group by coalesce(t.team_name,'Unassigned'), si.status
        """
    )
    if not progress.empty:
        st.plotly_chart(px.bar(progress, x="team", y="count", color="status", barmode="stack"), use_container_width=True)
    st.subheader("Available Deferred Work Orders")
    st.dataframe(deferred, use_container_width=True, hide_index=True)
    download_table(deferred, "available_deferred_work_orders")
