from datetime import date, timedelta

import pandas as pd
import streamlit as st

from src.database import log_action, safe_query, session_scope
from src.exports import excel_bytes
from src.maps import map_html, render_store_map
from src.pdf_reports import build_pdf_report, pdf_bytes
from src.scheduler import build_schedule_preview, delete_schedule, save_schedule
from src.models import ScheduleItem
from src.utils import apply_theme, ensure_database_or_stop, is_all_managed_view, page_header, section_header, sidebar_nav


st.set_page_config(page_title="Calibration Scheduler", layout="wide")
apply_theme()
sidebar_nav()
ensure_database_or_stop()
page_header("Calibration Scheduler", "Build, review, publish, and manage individual Calibration technician schedules.")

if is_all_managed_view():
    st.info("Calibration schedule building is available when viewing a specific workspace. Select My Workspace or one managed user from the sidebar Viewing Workspace dropdown to build or edit schedules.")
    st.stop()

today = date.today()


def calibration_technicians():
    return safe_query(
        """
        select id, full_name, home_city, home_state, home_latitude, home_longitude
        from employees
        where active = true and role = 'Calibration'
        order by full_name
        """
    )


def assigned_calibration_stores(employee_id):
    return safe_query(
        """
        select id, store_number, address, city, state, zip, latitude, longitude
        from stores
        where active = true
          and assigned_calibration_employee_id = :employee_id
          and latitude is not null
          and longitude is not null
        order by store_number
        """,
        {"employee_id": int(employee_id)},
    )


section_header("Step 1: Select Calibration Technician", "Choose a Calibration technician and the assigned stores to schedule.", "blue")
techs = calibration_technicians()
if techs.empty:
    st.info("No active Calibration technicians found. Add Calibration employees first, then assign stores in Areas and Maps.")
    st.stop()

t1, t2, t3 = st.columns(3)
selected_tech = t1.selectbox("Calibration technician", techs["id"].tolist(), format_func=lambda x: techs.set_index("id").loc[x, "full_name"])
start_date = t2.date_input("Start date", value=today)
end_date = t3.date_input("End date", value=today + timedelta(days=30))

tech_row = techs.set_index("id").loc[selected_tech]
stores = assigned_calibration_stores(selected_tech)
s1, s2, s3 = st.columns(3)
s1.metric("Assigned Stores", len(stores))
s2.metric("Home/Base City", ", ".join([value for value in [tech_row.get("home_city"), tech_row.get("home_state")] if value]) or "-")
s3.metric("Stores Missing Coordinates", int(safe_query("select count(*) as count from stores where active = true and assigned_calibration_employee_id = :employee_id and (latitude is null or longitude is null)", {"employee_id": int(selected_tech)}).iloc[0]["count"]))

st.dataframe(stores, use_container_width=True, hide_index=True)
if stores.empty:
    st.warning("Assign Calibration stores in Areas and Maps before generating a schedule.")

section_header("Step 2: Schedule Settings", "Choose working days, max stores per day, and route direction.", "gray")
c1, c2, c3 = st.columns(3)
stores_per_day = c1.number_input("Max stores per day", min_value=1, max_value=10, value=2)
weekdays = c2.multiselect(
    "Allowed work days",
    ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    default=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
)
direction = c3.selectbox(
    "Route direction",
    ["closest to start", "start north", "start south", "start east", "start west", "start northeast", "start northwest", "start southeast", "start southwest"],
)

section_header("Step 3: Generate Draft", "Create a route and schedule draft for review before publishing.", "green")
if st.button("Generate Calibration Draft", disabled=stores.empty or not weekdays, type="primary"):
    start_lat = tech_row.get("home_latitude") if pd.notna(tech_row.get("home_latitude")) else None
    start_lon = tech_row.get("home_longitude") if pd.notna(tech_row.get("home_longitude")) else None
    preview = build_schedule_preview(stores, start_date, end_date, weekdays, int(stores_per_day), direction, start_lat, start_lon)
    st.session_state["calibration_schedule_preview"] = preview.to_dict("records")
    st.session_state["calibration_schedule_settings"] = {
        "employee_id": int(selected_tech),
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "stores_per_day": int(stores_per_day),
        "direction": direction,
    }
    st.success(f"Draft generated with {len(preview)} scheduled stores.")
    st.rerun()

preview_df = pd.DataFrame(st.session_state.get("calibration_schedule_preview", []))
section_header("Step 4: Review / Edit Draft", "Adjust dates, order, status, and notes before publishing.", "green")
if preview_df.empty:
    st.info("Generate a draft first.")
else:
    editable_cols = [col for col in ["schedule_date", "sequence_number", "store_number", "address", "city", "distance_from_previous", "status", "store_id", "latitude", "longitude"] if col in preview_df.columns]
    edited = st.data_editor(
        preview_df[editable_cols],
        use_container_width=True,
        hide_index=True,
        disabled=[col for col in ["store_number", "address", "city", "distance_from_previous", "store_id", "latitude", "longitude"] if col in editable_cols],
        key="calibration_preview_editor",
    )
    st.session_state["calibration_schedule_preview"] = edited.to_dict("records")
    if {"latitude", "longitude"}.issubset(edited.columns):
        map_df = edited.copy()
        map_df["team_name"] = tech_row["full_name"]
        route_map, _ = render_store_map(map_df, color_by="team_name", height=520, key="calibration_preview_map", cluster=False, show_route_path=True)
        if route_map:
            st.download_button("Export Calibration Route Map", data=map_html(route_map), file_name="calibration_route_map.html")
    e1, e2 = st.columns(2)
    e1.download_button("Export Draft Excel", data=excel_bytes(edited), file_name="calibration_schedule_draft.xlsx")
    if e2.button("Build Draft PDF"):
        path = build_pdf_report("Calibration Schedule Draft", edited, "calibration_schedule_draft.pdf")
        st.download_button("Download Draft PDF", data=pdf_bytes(path), file_name="calibration_schedule_draft.pdf")

section_header("Step 5: Publish Schedule", "Publishing adds Calibration schedule records to View Schedule.", "yellow")
if preview_df.empty:
    st.info("No draft is ready to publish.")
else:
    settings = st.session_state.get("calibration_schedule_settings", {})
    publish_employee_id = int(settings.get("employee_id", selected_tech))
    publish_start = pd.to_datetime(settings.get("start_date", start_date.isoformat())).date()
    publish_end = pd.to_datetime(settings.get("end_date", end_date.isoformat())).date()
    run_name = st.text_input("Schedule name", value=f"Calibration Schedule {techs.set_index('id').loc[publish_employee_id, 'full_name']} {publish_start} to {publish_end}")
    if st.button("Publish Calibration Schedule", type="primary"):
        edited = pd.DataFrame(st.session_state.get("calibration_schedule_preview", []))
        schedule_id = save_schedule(
            edited,
            run_name,
            team_id=None,
            employee_id=publish_employee_id,
            schedule_type="Calibration Scheduler",
            start_date=publish_start,
            end_date=publish_end,
            status="Published",
            work_type="Calibration",
            created_by=st.session_state.get("username", ""),
        )
        st.success(f"Published Calibration schedule #{schedule_id}.")
        st.rerun()

section_header("Step 6: Manage Calibration Schedules", "View, export, edit statuses, or delete Calibration schedule runs.", "gray")
runs = safe_query(
    """
    select s.id, s.schedule_name, s.start_date, s.end_date, s.status, e.full_name as technician
    from schedules s
    left join employees e on e.id = s.employee_id
    where s.schedule_type = 'Calibration Scheduler'
    order by s.created_at desc, s.id desc
    """
)
if runs.empty:
    st.info("No Calibration schedules have been published yet.")
else:
    st.dataframe(runs, use_container_width=True, hide_index=True)
    selected_run = st.selectbox("Calibration schedule run", runs["id"].tolist(), format_func=lambda x: f"#{x} - {runs.set_index('id').loc[x, 'schedule_name']}")
    run_items = safe_query(
        """
        select si.id, si.schedule_date, si.sequence_number, e.full_name as technician, s.store_number,
               s.address, s.city, s.state, si.status, si.completion_notes
        from schedule_items si
        left join stores s on s.id = si.store_id
        left join employees e on e.id = si.employee_id
        where si.schedule_id = :schedule_id
        order by si.schedule_date, si.sequence_number
        """,
        {"schedule_id": int(selected_run)},
    )
    st.dataframe(run_items, use_container_width=True, hide_index=True)
    m1, m2 = st.columns(2)
    m1.download_button("Export Selected Calibration Schedule", data=excel_bytes(run_items), file_name=f"calibration_schedule_{selected_run}.xlsx")
    if m2.button("Build Selected Schedule PDF"):
        path = build_pdf_report("Calibration Schedule", run_items, "calibration_schedule.pdf")
        st.download_button("Download Calibration PDF", data=pdf_bytes(path), file_name="calibration_schedule.pdf")

    with st.expander("Edit one schedule item", expanded=False):
        item_id = st.selectbox("Schedule item", run_items["id"].tolist() if not run_items.empty else [], format_func=lambda x: f"#{x} - Store {run_items.set_index('id').loc[x, 'store_number']}" if not run_items.empty else "")
        ec1, ec2, ec3 = st.columns(3)
        new_date = ec1.date_input("Move to date", value=today, key="cal_edit_date")
        new_status = ec2.selectbox("Status", ["Scheduled", "Completed", "Not Completed", "Needs Rescheduled", "Rescheduled", "Skipped", "Cancelled"], key="cal_edit_status")
        new_sequence = ec3.number_input("Sequence", min_value=1, value=1, key="cal_edit_sequence")
        notes = st.text_area("Notes", key="cal_edit_notes")
        if st.button("Update Calibration Item", disabled=not item_id):
            with session_scope() as session:
                item = session.get(ScheduleItem, int(item_id))
                if item:
                    item.schedule_date = new_date
                    item.status = new_status
                    item.sequence_number = int(new_sequence)
                    item.completion_notes = notes
            st.success("Calibration schedule item updated.")
            st.rerun()
        if st.button("Delete Calibration Item", disabled=not item_id, type="secondary"):
            with session_scope() as session:
                item = session.get(ScheduleItem, int(item_id))
                if item:
                    session.delete(item)
            log_action("calibration schedule item deleted", "schedule_items", int(item_id), "Deleted from Calibration Scheduler")
            st.success("Calibration schedule item deleted.")
            st.rerun()

    confirm = st.text_input("Type DELETE to delete the selected Calibration schedule", key="delete_calibration_schedule_confirm")
    if st.button("Delete Calibration Schedule", disabled=confirm != "DELETE", type="secondary"):
        result = delete_schedule(int(selected_run))
        st.success(f"Deleted {result['items']} schedule items from {result['name']}.")
        st.rerun()
