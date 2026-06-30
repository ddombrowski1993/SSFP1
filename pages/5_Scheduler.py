from datetime import date, timedelta

import pandas as pd
import streamlit as st

from src.database import log_action, safe_query, session_scope, teams
from src.exports import excel_bytes
from src.maps import map_html, render_store_map
from src.models import ScheduleItem, Store
from src.pdf_reports import build_pdf_report, pdf_bytes
from src.scheduler import (
    build_schedule_preview,
    cascade_schedule_items,
    delete_schedule,
    haversine_miles,
    is_company_holiday,
    mark_weather_delay,
    pause_schedule,
    resume_schedule_from_date,
    save_schedule,
    schedule_deferred_work_orders,
    update_schedule_items_status,
)
from src.utils import apply_theme, ensure_database_or_stop, is_all_managed_view, page_header, sidebar_nav
from src.weather import weather_area_for_team


st.set_page_config(page_title="Brand Enhancement Scheduler", layout="wide")
apply_theme()
sidebar_nav()
ensure_database_or_stop()

DEFERRED_WO_RADIUS_MILES = 50
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
ROUTE_CHOICES = {
    "Start near center, then closest next store": "start center",
    "Start at north edge, then closest next store": "start north",
    "Start at northeast corner, then closest next store": "start northeast",
    "Start at northwest corner, then closest next store": "start northwest",
    "Start at south edge, then closest next store": "start south",
    "Start at southeast corner, then closest next store": "start southeast",
    "Start at southwest corner, then closest next store": "start southwest",
    "Start at east edge, then closest next store": "start east",
    "Start at west edge, then closest next store": "start west",
}


def step_header(number, title, instruction, tone="blue"):
    st.markdown(
        f"""
        <div style="
            border-left: 7px solid {'#2563eb' if tone == 'blue' else '#16a34a' if tone == 'green' else '#ea580c' if tone == 'yellow' else '#64748b'};
            background: {'#f8fbff' if tone == 'blue' else '#f7fff9' if tone == 'green' else '#fffaf0' if tone == 'yellow' else '#f8fafc'};
            padding: 0.35rem 0.6rem;
            margin-bottom: 0.65rem;
            border-radius: 7px;">
            <div style="font-weight: 850; color: #0f172a;">STEP {number} - {title}</div>
            <div style="color: #475569; font-size: 0.95rem;">{instruction}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def status_badge(label, value, tone="green"):
    colors = {
        "green": ("#dcfce7", "#166534"),
        "yellow": ("#fef3c7", "#92400e"),
        "orange": ("#ffedd5", "#9a3412"),
        "red": ("#fee2e2", "#991b1b"),
        "gray": ("#e2e8f0", "#334155"),
    }
    bg, fg = colors.get(tone, colors["gray"])
    st.markdown(
        f'<span style="display:inline-block;background:{bg};color:{fg};border:1px solid {fg}33;'
        f'border-radius:999px;padding:0.25rem 0.65rem;font-weight:800;margin:0.12rem 0;">{label}: {value}</span>',
        unsafe_allow_html=True,
    )


def brand_area_for_team(brand_team_df, team_id):
    if team_id is None or brand_team_df.empty:
        return None, None
    team = brand_team_df.set_index("id").loc[team_id]
    return weather_area_for_team(team)


def filter_deferred_wos_for_brand_city(df, brand_team_df, team_id):
    area, error = brand_area_for_team(brand_team_df, team_id)
    if df.empty or not area:
        return df, None, error
    center_lat = area["latitude"]
    center_lon = area["longitude"]
    filtered = df.copy()
    filtered["latitude"] = pd.to_numeric(filtered.get("latitude"), errors="coerce")
    filtered["longitude"] = pd.to_numeric(filtered.get("longitude"), errors="coerce")
    filtered["Miles From City Center"] = filtered.apply(
        lambda row: round(haversine_miles(center_lat, center_lon, float(row["latitude"]), float(row["longitude"])), 1)
        if pd.notna(row.get("latitude")) and pd.notna(row.get("longitude"))
        else None,
        axis=1,
    )
    filtered = filtered[
        filtered["Miles From City Center"].notna()
        & (filtered["Miles From City Center"] <= DEFERRED_WO_RADIUS_MILES)
    ].copy()
    return filtered.sort_values(["Miles From City Center", "priority", "due_date", "id"]), area["label"], error


def projected_completion_date(start_date, workdays, days_needed):
    if not workdays or days_needed <= 0:
        return None
    current = start_date
    counted = 0
    while counted < days_needed:
        if current.strftime("%A") in workdays and not is_company_holiday(current):
            counted += 1
            if counted == days_needed:
                return current
        current += timedelta(days=1)
    return None


def schedule_items_for_day(work_date, team_id=None):
    return safe_query(
        """
        select si.id, si.sequence_number as stop, si.schedule_date, coalesce(t.team_name,'Unassigned') as team,
               s.store_number, s.address, s.city, si.work_type, si.status,
               coalesce(si.completion_notes, si.weather_notes, '') as notes
        from schedule_items si
        left join stores s on s.id = si.store_id
        left join teams t on t.id = si.team_id
        where si.schedule_date = :work_date
          and (:team_id is null or si.team_id = :team_id)
          and si.work_type in ('Brand Enhancement', 'Deferred Work Order')
        order by si.sequence_number, si.id
        """,
        {"work_date": work_date, "team_id": team_id},
    )


def available_deferred_wos():
    return safe_query(
        """
        select d.id, d.work_order_number, s.store_number, s.city, s.state, s.latitude, s.longitude,
               d.title, d.description, d.priority, d.due_date
        from deferred_work_orders d
        left join stores s on s.id = d.store_id
        where d.status in ('Available','Assigned')
        order by
            case d.priority when 'Critical' then 1 when 'High' then 2 when 'Medium' then 3 else 4 end,
            (d.due_date is null), d.due_date, d.id
        """
    )


def schedule_runs():
    return safe_query(
        """
        select sch.id, sch.schedule_name, sch.status, sch.schedule_type, sch.start_date, sch.end_date,
               coalesce(t.team_name, e.full_name, 'Unassigned') as owner,
               count(case when si.work_type = 'Brand Enhancement' then si.id end) as brand_stops,
               sum(case when si.work_type = 'Brand Enhancement' and si.status in ('Scheduled','Needs Rescheduled','Rain Delay','Rescheduled','Not Completed') then 1 else 0 end) as unfinished
        from schedules sch
        left join schedule_items si on si.schedule_id = sch.id
        left join teams t on t.id = sch.team_id
        left join employees e on e.id = sch.employee_id
        where sch.status in ('Published','Draft','Paused')
          and exists (
              select 1 from schedule_items be
              where be.schedule_id = sch.id
                and be.work_type = 'Brand Enhancement'
          )
        group by sch.id, sch.schedule_name, sch.status, sch.schedule_type, sch.start_date, sch.end_date,
                 coalesce(t.team_name, e.full_name, 'Unassigned')
        order by sch.start_date desc, sch.id desc
        """
    )


def schedule_items_for_schedule(schedule_id):
    return safe_query(
        """
        select si.id, si.schedule_date, si.sequence_number as stop, s.store_number, s.address, s.city,
               si.work_type, si.status
        from schedule_items si
        left join stores s on s.id = si.store_id
        where si.schedule_id = :schedule_id
          and si.work_type in ('Brand Enhancement', 'Deferred Work Order')
        order by si.schedule_date, si.sequence_number, si.id
        """,
        {"schedule_id": int(schedule_id)},
    )


def assigned_store_counts(team_id, include_unassigned, exclude_completed, work_type):
    assignment_filter = "s.assigned_brand_team_id = :team_id"
    unassigned_filter = (
        "or (s.assigned_brand_team_id is null and s.assigned_pmt_team_id is null and "
        "s.assigned_calibration_team_id is null and s.assigned_pmt_employee_id is null and "
        "s.assigned_calibration_employee_id is null)"
        if include_unassigned
        else ""
    )
    params = {"team_id": team_id, "work_type": work_type}
    assigned_count = safe_query(
        f"select count(*) as count from stores s where s.active = true and {assignment_filter}",
        params,
    )
    missing_coords = safe_query(
        f"""
        select s.store_number, s.address, s.city, s.state
        from stores s
        where s.active = true
          and ({assignment_filter} {unassigned_filter})
          and (s.latitude is null or s.longitude is null)
        order by s.store_number
        """,
        params,
    )
    conflicts = safe_query(
        f"""
        select s.store_number, s.city, si.schedule_date, si.status
        from stores s
        join schedule_items si on si.store_id = s.id
        where s.active = true
          and ({assignment_filter} {unassigned_filter})
          and si.work_type = :work_type
          and si.status in ('Scheduled','Completed')
        order by si.schedule_date, s.store_number
        """,
        params,
    )
    pool_sql = f"""
        select s.id, s.store_number, s.address, s.city, s.state, s.latitude, s.longitude
        from stores s
        where s.active = true
          and s.latitude is not null and s.longitude is not null
          and ({assignment_filter} {unassigned_filter})
          and not exists (
              select 1 from schedule_items si
              where si.store_id = s.id
                and si.work_type = :work_type
                and si.status in ('Scheduled','Completed')
          )
    """
    if exclude_completed:
        pool_sql += " and coalesce(s.store_status,'') <> 'Completed'"
    store_pool = safe_query(pool_sql, params)
    remaining_sql = f"""
        select count(*) as count
        from stores s
        where s.active = true
          and ({assignment_filter} {unassigned_filter})
          and coalesce(s.store_status,'') <> 'Completed'
          and not exists (
              select 1 from schedule_items done
              where done.store_id = s.id
                and done.status = 'Completed'
                and done.work_type = :work_type
          )
    """
    remaining = safe_query(remaining_sql, params)
    return {
        "assigned": int(assigned_count.iloc[0]["count"]) if not assigned_count.empty else 0,
        "missing_coords": missing_coords,
        "conflicts": conflicts,
        "pool": store_pool,
        "remaining": int(remaining.iloc[0]["count"]) if not remaining.empty else 0,
    }


page_header(
    "Brand Enhancement Scheduler",
    "Build, review, publish, and manage Brand Enhancement schedules.",
)
st.caption("Workflow: 1. Select -> 2. Validate -> 3. Configure -> 4. Generate -> 5. Review -> 6. Publish -> 7. Manage")
st.info("Use this page only for Brand Enhancement scheduling. PMT and Calibration scheduling are handled on their own scheduler pages.")

if is_all_managed_view():
    st.info(
        "You are viewing All Managed Users. This is a roll-up view. "
        "Select one specific workspace to build or edit a Brand Enhancement schedule."
    )
    st.stop()

team_df = teams()
brand_team_df = team_df[team_df["team_type"].isin(["Brand Enhancement", "Other"])] if not team_df.empty else team_df
today = date.today()
work_type = "Brand Enhancement"

if brand_team_df.empty:
    with st.container(border=True):
        step_header(1, "Select Work Area", "Create a Brand Enhancement team before building schedules.", "blue")
        st.warning("No Brand Enhancement teams were found. Add a Brand Enhancement area in Areas and Maps or Employees > Teams.")
    st.stop()

with st.container(border=True):
    step_header(1, "Select What You Are Scheduling", "Choose the Brand Enhancement area, crew, and schedule period.", "blue")
    s1, s2, s3 = st.columns(3)
    team_id = s1.selectbox(
        "Brand Enhancement area / crew",
        brand_team_df["id"].tolist(),
        format_func=lambda x: brand_team_df.set_index("id").loc[x, "team_name"],
        key="be_team_id",
    )
    selected_team = brand_team_df.set_index("id").loc[team_id]
    planning_range = s2.selectbox("Schedule period", ["Custom date range", "Through end of year"], key="be_planning_range")
    schedule_month = s3.date_input("Schedule month starts", value=date(today.year, today.month, 1), key="be_schedule_month")

    d1, d2, d3, d4 = st.columns(4)
    default_end = date(today.year, 12, 31) if planning_range == "Through end of year" else today + timedelta(days=4)
    start = d1.date_input("First work day", value=today, key="be_start")
    end = d2.date_input("Last work day", value=default_end, key="be_end")
    crew_size = d3.number_input("Crew size", min_value=1, max_value=20, value=1, key="be_crew_size")
    stores_per_day = d4.number_input("Stores per day", min_value=1, max_value=40, value=2, key="be_stores_per_day")

    selected_label = selected_team["team_name"]
    selected_workdays = [
        day.date()
        for day in pd.date_range(start, end)
        if day.strftime("%A") in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"] and not is_company_holiday(day.date())
    ] if start <= end else []
    sm1, sm2, sm3, sm4 = st.columns(4)
    sm1.metric("Selected Area", selected_team.get("city") or selected_label)
    sm2.metric("Team / Crew", selected_label)
    sm3.metric("Crew Size", int(crew_size))
    sm4.metric("Default Work Days", len(selected_workdays))

with st.container(border=True):
    step_header(2, "Check Data Before Scheduling", "Review blockers and warnings before generating a draft.", "yellow")
    with st.expander("Advanced filter options", expanded=False):
        include_unassigned = st.checkbox("Also include unassigned stores", value=False, key="be_include_unassigned")
        exclude_completed = st.checkbox("Exclude stores marked Completed", value=True, key="be_exclude_completed")

    counts = assigned_store_counts(team_id, include_unassigned, exclude_completed, work_type)
    dwo_available_count_df = safe_query("select count(*) as count from deferred_work_orders where status in ('Available','Assigned')")
    dwo_available_count = int(dwo_available_count_df.iloc[0]["count"]) if not dwo_available_count_df.empty else 0
    area, weather_error = brand_area_for_team(brand_team_df, team_id)
    existing_conflicts = len(counts["conflicts"])
    missing_coord_count = len(counts["missing_coords"])
    must_fix = counts["assigned"] == 0 and not include_unassigned
    v1, v2, v3, v4 = st.columns(4)
    with v1:
        status_badge("Stores assigned", counts["assigned"], "green" if counts["assigned"] else "red")
        status_badge("Eligible stores", len(counts["pool"]), "green" if len(counts["pool"]) else "yellow")
    with v2:
        status_badge("Missing coordinates", missing_coord_count, "green" if missing_coord_count == 0 else "orange")
        status_badge("Existing conflicts", existing_conflicts, "green" if existing_conflicts == 0 else "yellow")
    with v3:
        status_badge("Crew status", "Active", "green")
        status_badge("Deferred WOs", dwo_available_count, "green" if dwo_available_count else "gray")
    with v4:
        status_badge("Weather area", area["label"].title() if area else "Not found", "green" if area else "yellow")
        status_badge("Date range", "Valid" if start <= end else "Must fix", "green" if start <= end else "red")

    if counts["assigned"] == 0 and not include_unassigned:
        st.error("No Brand Enhancement stores are assigned to this area. Assign stores in Areas and Maps before building a schedule.")
    if missing_coord_count:
        with st.expander(f"Fix Problems: {missing_coord_count} store(s) missing coordinates", expanded=False):
            st.dataframe(counts["missing_coords"], use_container_width=True, hide_index=True)
    if existing_conflicts:
        with st.expander(f"Review: {existing_conflicts} store(s) already scheduled or completed", expanded=False):
            st.dataframe(counts["conflicts"], use_container_width=True, hide_index=True)
    if weather_error:
        st.warning(f"Weather area could not be loaded for this team. Scheduling can continue. {weather_error}")

with st.container(border=True):
    step_header(3, "Schedule Settings", "Choose the settings that control draft generation.", "blue")
    c1, c2 = st.columns(2)
    weekdays = c1.multiselect("Allowed work days", WEEKDAYS, default=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"], key="be_weekdays")
    route_label = c2.selectbox("Route method", list(ROUTE_CHOICES.keys()), key="be_route_label")
    direction = ROUTE_CHOICES[route_label]

    with st.expander("Advanced Routing Options", expanded=False):
        st.caption("After the first store is picked, the route chooses the next closest store by latitude/longitude.")
        st.write(f"Selected route method: {route_label}")
    with st.expander("Holiday / Weekend Rules", expanded=False):
        st.info("Company holidays are always skipped by the scheduling engine. Weekends are only used if selected above.")
    with st.expander("Deferred Work Order Options", expanded=False):
        st.caption(f"Deferred WOs are filtered within {DEFERRED_WO_RADIUS_MILES} miles of the selected team's city when possible.")

    workday_count = len([day for day in pd.date_range(start, end) if day.strftime("%A") in weekdays and not is_company_holiday(day.date())]) if start <= end else 0
    days_needed = (counts["remaining"] + int(stores_per_day) - 1) // int(stores_per_day) if stores_per_day else 0
    weekly_capacity = len(weekdays) * int(stores_per_day)
    estimated_completion = projected_completion_date(start, weekdays, days_needed)
    p1, p2, p3, p4, p5 = st.columns(5)
    p1.metric("Stores Left", counts["remaining"])
    p2.metric("Stores Per Week", weekly_capacity)
    p3.metric("Workdays in Range", workday_count)
    p4.metric("Estimated Days Needed", days_needed)
    p5.metric("Estimated Completion", estimated_completion.strftime("%b %d, %Y") if estimated_completion else "-")
    if estimated_completion and estimated_completion > end:
        st.warning(f"At {int(stores_per_day)} stores/day, this area is projected to finish on {estimated_completion:%B %d, %Y}, which is after the selected last work day.")

signature = (
    "Brand Enhancement",
    int(team_id),
    start.isoformat(),
    end.isoformat(),
    tuple(weekdays),
    int(stores_per_day),
    direction,
    tuple(counts["pool"]["id"].astype(int).tolist()) if not counts["pool"].empty else tuple(),
)
if st.session_state.get("schedule_preview_signature") != signature:
    st.session_state.pop("schedule_preview", None)

with st.container(border=True):
    step_header(4, "Generate Draft Schedule", "Generate a draft from the selected area, validation checks, and schedule settings.", "green")
    disabled_reason = ""
    if must_fix:
        disabled_reason = "Generate Draft is disabled because no Brand Enhancement stores are assigned."
    elif start > end:
        disabled_reason = "Generate Draft is disabled because the start date is after the end date."
    elif not weekdays:
        disabled_reason = "Generate Draft is disabled because no work days are selected."
    elif counts["pool"].empty:
        disabled_reason = "Generate Draft is disabled because no eligible stores are available with the current filters."
    if disabled_reason:
        st.warning(disabled_reason)
    if st.button("Generate Draft Schedule", type="primary", disabled=bool(disabled_reason), key="be_generate_draft"):
        preview = build_schedule_preview(counts["pool"], start, end, weekdays, int(stores_per_day), direction)
        if preview.empty:
            st.warning("No draft was generated. Check that the date range includes work days and that stores are eligible.")
        elif len(preview) < len(counts["pool"]):
            st.warning(f"{len(preview)} stores fit in this date range. {len(counts['pool']) - len(preview)} eligible stores were left unscheduled.")
        st.session_state["schedule_preview"] = preview
        st.session_state["schedule_preview_signature"] = signature
        st.rerun()

preview = st.session_state.get("schedule_preview", pd.DataFrame())
with st.container(border=True):
    step_header(5, "Review Draft Schedule", "Review route order, draft issues, map, and exports before publishing.", "green")
    if preview.empty:
        st.info("No draft generated yet. Complete Steps 1-4 first.")
    else:
        preview_display = preview.copy()
        preview_display["Day"] = pd.to_datetime(preview_display["schedule_date"], errors="coerce").dt.day_name()
        total_distance = pd.to_numeric(preview_display.get("distance_from_previous"), errors="coerce").fillna(0).sum()
        unscheduled = max(0, len(counts["pool"]) - len(preview_display))
        draft_finish = pd.to_datetime(preview_display["schedule_date"], errors="coerce").max()
        a, b, c, d, e, f = st.columns(6)
        a.metric("Stores Scheduled", len(preview_display))
        b.metric("Schedule Days", preview_display["schedule_date"].nunique())
        c.metric("Stores Per Day", int(stores_per_day))
        d.metric("Route Miles", round(float(total_distance), 1))
        e.metric("Unscheduled Stores", unscheduled)
        f.metric("Draft Finish Date", draft_finish.strftime("%b %d, %Y") if pd.notna(draft_finish) else "-")

        st.subheader("Draft Schedule Preview")
        display_cols = [
            "schedule_date",
            "Day",
            "sequence_number",
            "store_number",
            "city",
            "address",
            "status",
            "distance_from_previous",
        ]
        st.dataframe(preview_display[[col for col in display_cols if col in preview_display.columns]], use_container_width=True, hide_index=True)

        st.subheader("Draft Issues")
        if unscheduled:
            st.warning(f"{unscheduled} eligible stores are not included because the selected date range is too short.")
        else:
            st.success("No draft issues found.")

        map_preview = preview.copy()
        map_preview["notes"] = map_preview.apply(lambda row: f"Date: {row['schedule_date']}<br>Stop: {row['sequence_number']}", axis=1)
        draft_map, _ = render_store_map(map_preview, color_by="status", show_homes=False, height=500, key="be_draft_schedule_map", cluster=False, show_route_path=True)
        if draft_map:
            st.download_button("Export Draft Map HTML", data=map_html(draft_map), file_name="brand_enhancement_draft_map.html", mime="text/html")

        actions = st.columns(4)
        actions[0].download_button("Export Draft Excel", data=excel_bytes(preview), file_name="brand_enhancement_draft.xlsx")
        pdf_path = build_pdf_report("Brand Enhancement Draft Schedule", preview, "schedule_preview.pdf") if actions[1].button("Build Draft PDF") else None
        if pdf_path:
            st.download_button("Download Draft PDF", data=pdf_bytes(pdf_path), file_name="brand_enhancement_draft.pdf")
        if actions[2].button("Regenerate Draft"):
            st.session_state.pop("schedule_preview", None)
            st.rerun()
        if actions[3].button("Clear Draft"):
            st.session_state.pop("schedule_preview", None)
            st.session_state.pop("schedule_preview_signature", None)
            st.rerun()

with st.container(border=True):
    step_header(6, "Publish Schedule", "Name and publish the reviewed Brand Enhancement draft.", "green")
    if preview.empty:
        st.info("Generate and review a draft before publishing.")
    else:
        schedule_name = st.text_input("Schedule name", value=f"{selected_label} {start} to {end}", key="be_schedule_name")
        publish_notes = st.text_area("Publish notes", key="be_publish_notes")
        st.warning(f"You are about to publish this Brand Enhancement schedule for {selected_label} from {start} to {end}. This will create scheduled work items.")
        confirm_publish = st.checkbox("I reviewed the draft and want to publish it.", key="be_confirm_publish")
        if st.button("Publish Schedule", type="primary", disabled=not confirm_publish or preview.empty):
            sid = save_schedule(preview, schedule_name, team_id, None, "Weekly", start, end, "Published", work_type)
            if sid:
                log_action("Brand Enhancement schedule published", "schedules", sid, f"{schedule_name} {publish_notes}".strip())
                st.success(f"Schedule published. Schedule ID: #{sid}. Created {len(preview)} scheduled items.")
                st.session_state.pop("schedule_preview", None)
                st.session_state.pop("schedule_preview_signature", None)
                st.rerun()
            else:
                st.error("The schedule was not published because the draft was empty.")

with st.container(border=True):
    step_header(7, "Manage Existing Schedules", "Review, pause/resume, adjust days, export, or delete published Brand Enhancement schedules.", "gray")
    st.info("Management tools are collapsed by default. Open only the section you need.")

    with st.expander("Published and Draft Schedule Runs", expanded=False):
        runs = schedule_runs()
        if runs.empty:
            st.info("No Brand Enhancement schedule runs found.")
        else:
            st.dataframe(runs, use_container_width=True, hide_index=True)
            run_id = st.selectbox(
                "Schedule run",
                runs["id"].tolist(),
                format_func=lambda x: f"#{x} - {runs.set_index('id').loc[x, 'schedule_name']} ({runs.set_index('id').loc[x, 'status']})",
                key="be_manage_run_id",
            )
            run_items = schedule_items_for_schedule(run_id)
            st.dataframe(run_items, use_container_width=True, hide_index=True)
            st.download_button("Export Selected Schedule Excel", data=excel_bytes(run_items), file_name=f"brand_schedule_{run_id}.xlsx", disabled=run_items.empty)

    with st.expander("Pause / Resume Schedule", expanded=False):
        pause_runs = schedule_runs()
        pause_runs = pause_runs[pause_runs["status"].isin(["Published", "Paused"])] if not pause_runs.empty else pause_runs
        if pause_runs.empty:
            st.info("No published or paused Brand Enhancement schedules found.")
        else:
            pause_schedule_id = st.selectbox(
                "Schedule",
                pause_runs["id"].tolist(),
                format_func=lambda x: f"#{x} - {pause_runs.set_index('id').loc[x, 'schedule_name']} ({pause_runs.set_index('id').loc[x, 'status']})",
                key="be_pause_schedule_id",
            )
            ps1, ps2, ps3 = st.columns(3)
            pause_start = ps1.date_input("Pause starting", value=today, key="be_pause_start")
            resume_date = ps2.date_input("Resume on", value=today + timedelta(days=7), key="be_resume_date")
            resume_capacity = ps3.number_input("Stores per day after resume", min_value=1, max_value=40, value=2, key="be_resume_capacity")
            resume_weekdays = st.multiselect("Work days after resume", WEEKDAYS, default=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"], key="be_resume_weekdays")
            pause_notes = st.text_area("Pause notes", key="be_pause_notes")
            pc1, pc2 = st.columns(2)
            if pc1.button("Pause Schedule", key="be_pause_button"):
                result = pause_schedule(int(pause_schedule_id), pause_start, pause_notes)
                if result["paused"]:
                    st.success(f"Paused {result['name']}.")
                    st.rerun()
                st.error("That schedule was not found.")
            if pc2.button("Resume and Move Unfinished Stops", disabled=not resume_weekdays, type="primary", key="be_resume_button"):
                if resume_date < pause_start:
                    st.error("Resume date must be on or after the pause start date.")
                else:
                    result = resume_schedule_from_date(int(pause_schedule_id), pause_start, resume_date, int(resume_capacity), resume_weekdays, pause_notes)
                    if result["resumed"]:
                        st.success(f"Moved {result['items']} unfinished stops. New projected end: {result['end_date']}.")
                        st.rerun()
                    st.error("That schedule was not found.")

    with st.expander("Move, Weather Delay, or Pull Work", expanded=False):
        m1, m2 = st.columns(2)
        adjust_date = m1.date_input("Working date", value=today, key="be_adjust_date")
        adjust_team = m2.selectbox(
            "Team",
            [None] + brand_team_df["id"].tolist(),
            format_func=lambda x: "All Brand Enhancement teams" if x is None else brand_team_df.set_index("id").loc[x, "team_name"],
            key="be_adjust_team",
        )
        day_schedule = schedule_items_for_day(adjust_date, adjust_team)
        normal_open_ids = (
            day_schedule.loc[
                (day_schedule["status"] != "Completed") & (day_schedule["work_type"] == "Brand Enhancement"),
                "id",
            ].tolist()
            if not day_schedule.empty
            else []
        )
        st.dataframe(day_schedule, use_container_width=True, hide_index=True)
        selected_day_items = st.multiselect(
            "Select stops to update",
            day_schedule["id"].tolist() if not day_schedule.empty else [],
            format_func=lambda x: f"#{x} - Stop {day_schedule.set_index('id').loc[x, 'stop']} - Store {day_schedule.set_index('id').loc[x, 'store_number']}" if not day_schedule.empty else "",
            key="be_selected_day_items",
        )
        a1, a2, a3, a4 = st.columns(4)
        reason = a1.selectbox("Reason", ["Could Not Complete", "Rain Delay", "Truck Issue", "Call Off", "Large Site", "Worked Ahead", "Other"], key="be_adjust_reason")
        target_date = a2.date_input("Move selected to", value=adjust_date + timedelta(days=1), key="be_target_date")
        status_after = a3.selectbox("Status after move", ["Scheduled", "Needs Rescheduled", "Rain Delay", "Skipped", "Cancelled"], key="be_status_after")
        capacity = a4.number_input("Daily capacity", min_value=1, max_value=40, value=2, key="be_cascade_capacity")
        cascade_weekdays = st.multiselect("Cascade work days", WEEKDAYS, default=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"], key="be_cascade_weekdays")
        notes = st.text_area("Adjustment notes", key="be_adjust_notes")
        b1, b2, b3 = st.columns(3)
        if b1.button("Push Selected to Date", disabled=not selected_day_items or not cascade_weekdays):
            count = cascade_schedule_items(selected_day_items, target_date, int(capacity), cascade_weekdays, adjust_team, status_after, notes, reason, work_type=work_type)
            st.success(f"{count} stops moved to {target_date}.")
            st.rerun()
        if b2.button("Flag Selected Not Completed", disabled=not selected_day_items):
            count = update_schedule_items_status(selected_day_items, "Not Completed", notes)
            st.success(f"{count} stops marked not completed.")
            st.rerun()
        if b3.button("Mark Whole Day Weather Delay", disabled=not normal_open_ids):
            count = mark_weather_delay(adjust_team, adjust_date, notes or "Weather delay.", work_type=work_type)
            st.success(f"{count} scheduled items marked as needs rescheduled.")
            st.rerun()

        st.subheader("Rain / Snow Day Deferred Work Swap")
        dwo = available_deferred_wos()
        dwo, city_label, city_error = filter_deferred_wos_for_brand_city(dwo, brand_team_df, adjust_team)
        if city_label:
            st.caption(f"Showing deferred WOs within {DEFERRED_WO_RADIUS_MILES} miles of {city_label.title()} city center.")
        elif city_error:
            st.caption(f"Could not find coordinates for selected team city, so all available deferred WOs are shown. {city_error}")
        st.dataframe(dwo, use_container_width=True, hide_index=True)
        selected_dwo = st.multiselect(
            "Deferred WOs to work on this day",
            dwo["id"].tolist() if not dwo.empty else [],
            format_func=lambda x: f"{dwo.set_index('id').loc[x, 'work_order_number']} - Store {dwo.set_index('id').loc[x, 'store_number']}" if not dwo.empty else "",
            key="be_selected_dwo",
        )
        if st.button("Push Normal Work and Schedule Deferred WOs", disabled=not normal_open_ids or not selected_dwo or not cascade_weekdays):
            pushed = cascade_schedule_items(normal_open_ids, target_date, int(capacity), cascade_weekdays, adjust_team, "Scheduled", notes or "Normal work pushed for rain/snow deferred WO day.", reason, work_type=work_type)
            added = schedule_deferred_work_orders(selected_dwo, adjust_date, team_id=adjust_team, employee_id=None, notes=notes or "Deferred work assigned during rain/snow day.")
            st.success(f"Pushed {pushed} normal stops and scheduled {added} deferred WOs on {adjust_date}.")
            st.rerun()

        st.subheader("Pull Work Forward")
        p1, p2 = st.columns(2)
        source_date = p1.date_input("Pull from date", value=adjust_date + timedelta(days=1), key="be_source_date")
        pull_limit = p2.number_input("How many stops", min_value=1, max_value=20, value=1, key="be_pull_limit")
        future_schedule = schedule_items_for_day(source_date, adjust_team)
        future_schedule = future_schedule[future_schedule["work_type"] == "Brand Enhancement"] if not future_schedule.empty else future_schedule
        st.dataframe(future_schedule, use_container_width=True, hide_index=True)
        default_pull = future_schedule["id"].head(int(pull_limit)).tolist() if not future_schedule.empty else []
        pull_items = st.multiselect("Stops to pull forward", future_schedule["id"].tolist() if not future_schedule.empty else [], default=default_pull, key="be_pull_items")
        if st.button("Pull Selected to Working Date", disabled=not pull_items or not cascade_weekdays):
            count = cascade_schedule_items(pull_items, adjust_date, int(capacity), cascade_weekdays, adjust_team, "Scheduled", notes or "Pulled forward after finishing ahead.", "Worked Ahead", work_type=work_type)
            st.success(f"{count} stops pulled forward to {adjust_date}.")
            st.rerun()

    with st.expander("Advanced Manual Schedule Item Edit", expanded=False):
        f1, f2, f3 = st.columns(3)
        filter_date = f1.date_input("Filter by date", value=today, key="be_manual_filter_date")
        show_all_dates = f2.checkbox("Show all dates", value=False, key="be_manual_all_dates")
        filter_status = f3.selectbox("Filter by status", ["All", "Scheduled", "Completed", "Not Completed", "Rain Delay", "Needs Rescheduled", "Rescheduled", "Skipped", "Cancelled"], key="be_manual_status")
        item_params = {}
        item_where = ["si.work_type in ('Brand Enhancement', 'Deferred Work Order')"]
        if not show_all_dates:
            item_where.append("si.schedule_date = :filter_date")
            item_params["filter_date"] = filter_date
        if filter_status != "All":
            item_where.append("si.status = :filter_status")
            item_params["filter_status"] = filter_status
        items = safe_query(
            f"""
            select si.id, si.schedule_date, si.sequence_number, s.store_number, s.address, s.city,
                   t.team_name, si.work_type, si.status, si.completion_notes
            from schedule_items si
            left join stores s on s.id = si.store_id
            left join teams t on t.id = si.team_id
            where {" and ".join(item_where)}
            order by si.schedule_date desc, si.sequence_number
            limit 500
            """,
            item_params,
        )
        st.dataframe(items, use_container_width=True, hide_index=True)
        item_id = st.selectbox("Schedule item", items["id"].tolist() if not items.empty else [], key="be_manual_item")
        e1, e2, e3 = st.columns(3)
        new_date = e1.date_input("Move to date", value=today, key="be_manual_new_date")
        new_status = e2.selectbox("Status", ["Scheduled", "Completed", "Not Completed", "Rain Delay", "Needs Rescheduled", "Rescheduled", "Skipped", "Cancelled"], key="be_manual_new_status")
        sequence = e3.number_input("Sequence", min_value=1, value=1, key="be_manual_sequence")
        manual_notes = st.text_area("Notes", key="be_manual_notes")
        if st.button("Update Schedule Item", disabled=not item_id, key="be_manual_update"):
            with session_scope() as session:
                item = session.get(ScheduleItem, int(item_id))
                if item:
                    item.schedule_date = new_date
                    item.sequence_number = int(sequence)
                    item.status = new_status
                    item.completion_notes = manual_notes
                    if new_status in ("Rain Delay", "Needs Rescheduled"):
                        item.original_schedule_date = item.original_schedule_date or item.schedule_date
                        item.rain_delay = new_status == "Rain Delay"
            st.success("Schedule item updated.")
            st.rerun()

    with st.expander("Danger Zone: Delete Schedule", expanded=False):
        st.error("Deleting a schedule permanently removes its schedule items. Use this only when a schedule was built by mistake.")
        delete_runs = schedule_runs()
        if delete_runs.empty:
            st.info("No draft or published Brand Enhancement schedules found.")
        else:
            delete_id = st.selectbox(
                "Schedule to delete",
                delete_runs["id"].tolist(),
                format_func=lambda x: f"#{x} - {delete_runs.set_index('id').loc[x, 'schedule_name']} ({delete_runs.set_index('id').loc[x, 'status']})",
                key="be_delete_id",
            )
            delete_preview = schedule_items_for_schedule(delete_id)
            st.dataframe(delete_preview, use_container_width=True, hide_index=True)
            completed_count = int((delete_preview["status"] == "Completed").sum()) if not delete_preview.empty else 0
            reset_completed = False
            if completed_count:
                reset_completed = st.checkbox(f"Also reset {completed_count} completed stores to Not Started", key="be_reset_completed_delete")
            confirm_delete = st.text_input("Type DELETE to confirm", key="be_confirm_delete")
            if st.button("Delete This Schedule", disabled=confirm_delete.strip().upper() != "DELETE", key="be_delete_button"):
                result = delete_schedule(int(delete_id), reset_completed_stores=reset_completed)
                if result["deleted"]:
                    st.success(f"Deleted {result['name']} and {result['items']} schedule items.")
                    st.rerun()
                st.error("That schedule was not found.")
