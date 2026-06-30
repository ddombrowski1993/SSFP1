import streamlit as st

from src.utils import apply_theme, ensure_database_or_stop, page_header, sidebar_nav


st.set_page_config(page_title="Help / How To", layout="wide")
apply_theme()
sidebar_nav()
ensure_database_or_stop()


def help_box(title, body, color="#2563eb"):
    st.markdown(
        f"""
        <div class="asm-panel" style="border-left-color:{color};">
            <h3>{title}</h3>
            <p>{body}</p>
        </div>
        """,
        unsafe_allow_html=True,
    )


def step_box(number, title, body):
    st.markdown(
        f"""
        <div class="asm-section">
            <h3>Step {number}: {title}</h3>
            <p>{body}</p>
        </div>
        """,
        unsafe_allow_html=True,
    )


page_header(
    "Help / How To",
    "A short guide for using Field Planner without getting lost.",
)

st.info(
    "Start with clean stores and employees, assign stores in Areas and Maps, build schedules from the correct scheduler, then use Dashboard, Follow-Ups, and Reports to manage what needs attention."
)

st.subheader("Best Order To Use The App")
for number, title, body in [
    ("1", "Dashboard", "Start here. It shows open follow-ups, overdue work, schedule problems, missing setup data, and manager roll-up totals."),
    ("2", "Stores", "Upload or clean the master store list. Store imports now handle messy files, filtered Excel rows, missing coordinates, and address/coordinate lookup when possible."),
    ("3", "Employees", "Add employees, roles, active status, home address, and home coordinates. PMT and Calibration scheduling depend on this data."),
    ("4", "Areas and Maps", "Assign stores to Brand Enhancement, PMT, and Calibration. These are separate assignment layers and should not overwrite each other."),
    ("5", "Schedulers", "Use the correct scheduler for the work group. Brand Enhancement, PMT, and Calibration schedules are built separately."),
    ("6", "View Schedule", "Review published work, completion status, rescheduled work, and schedule problems."),
    ("7", "Follow-Ups", "Add follow-ups manually or import Microsoft Forms / Excel responses. Open and overdue follow-ups feed the Dashboard and Reports."),
    ("8", "Reports", "Use Reports for analysis, PDF exports, Excel exports, exceptions, performance, workload, and manager updates."),
]:
    step_box(number, title, body)

st.subheader("Where Common Work Belongs")
cols = st.columns(2)
with cols[0]:
    help_box("Stores", "Use for store uploads, store details, active status, address cleanup, latitude/longitude, and city/state data. Do not manage assignment layers here.")
    help_box("Employees", "Use for employee records, roles, active/inactive status, home locations, PMT targets, and user/account cleanup.")
    help_box("Areas and Maps", "Use for assigning stores to Brand Enhancement teams, PMT technicians, and Calibration technicians. Map editing is disabled in All Managed Users roll-up mode.")
    help_box("Follow-Ups", "Use for manual follow-up entry, Microsoft Forms / Excel imports, open items, overdue items, completed items, and import review rows.")
with cols[1]:
    help_box("Brand Enhancement Scheduler", "Use the step flow: Select, Validate, Configure, Generate, Review, Publish, Manage. This page includes Brand work, rain delay, deferred WOs, and crew/team scheduling.")
    help_box("PMT Monthly Scheduler", "Use for PMT schedules from PMT assignments, technician home locations, monthly targets, and route settings.")
    help_box("Calibration Scheduler", "Use for Calibration schedules. It is technician-based and separate from Brand Enhancement tools.")
    help_box("Reports", "Use for meaningful analysis. Reports explain performance, workload, problems, follow-ups, PM completion, schedule completion, weather impact, and data quality.")

st.subheader("Imports: What To Expect")
with st.expander("Store, Employee, and Assignment Imports", expanded=True):
    st.markdown(
        """
        - Uploads should show a preview before saving when possible.
        - Bad rows should go to review instead of crashing the app.
        - Filtered Excel store sheets should import only visible filtered rows.
        - Blank sheets, bad headers, missing columns, and messy files should show friendly messages.
        - Store imports can fill missing coordinates from addresses and missing addresses from coordinates when possible.
        - Existing good data should not be overwritten by blank uploaded cells.
        """
    )

with st.expander("Follow-Up Imports From Microsoft Forms / Excel", expanded=True):
    st.markdown(
        """
        Use **Follow-Ups -> Import Follow-Ups From Excel**.

        The importer looks for long Microsoft Forms question headers such as store number, issue, comments, vendor, assigned person, priority, status, due date, and completion date.

        The flow is:

        **Upload -> Scan -> Preview Mapping -> Review Issues -> Import -> Summary**

        If a row is missing a title or comments, it must be fixed. If a store or owner cannot be matched, the row can still import with a warning so it can be fixed later.
        """
    )

st.subheader("Manager And Admin Access")
with st.expander("Roles", expanded=True):
    st.markdown(
        """
        - **User:** Full operational access for their own workspace, but no Admin Controls.
        - **Manager:** User access plus roll-up views for assigned managed users.
        - **Admin:** User access plus Admin Controls.

        In **All Managed Users** mode, managers can review combined data. Build, edit, upload, publish, or delete tools may be hidden when the action requires one specific workspace.
        """
    )

st.subheader("How To Review Work")
tabs = st.tabs(["Daily", "Weekly", "Monthly"])
with tabs[0]:
    st.markdown(
        """
        Daily review:

        - Start on Dashboard.
        - Check scheduled work, employees off today, open follow-ups, overdue follow-ups, weather concerns, and schedule problems.
        - Open Follow-Ups or View Schedule to fix what needs attention.
        """
    )
with tabs[1]:
    st.markdown(
        """
        Weekly review:

        - Use Reports for Schedule Completion, Follow-Up, Exception / Problem, and Team Performance reports.
        - Look for overdue follow-ups, missed work, PM completion gaps, deferred WOs, and data quality issues.
        - Export PDF for sharing or Excel for filtering.
        """
    )
with tabs[2]:
    st.markdown(
        """
        Monthly review:

        - Check PMT monthly progress, Brand Enhancement area progress, Calibration progress, and assignment balance.
        - Use Workload / Store Assignment and Data Quality reports before building new schedules.
        - Adjust assignments in Areas and Maps when workloads are uneven.
        """
    )

st.subheader("Important Rules")
st.markdown(
    """
    - Assignments belong in **Areas and Maps**, not Stores.
    - Brand Enhancement, PMT, and Calibration assignments are separate.
    - Use the scheduler that matches the work group.
    - Fix missing coordinates before relying on maps or routes.
    - Completed follow-ups do not count as open.
    - Reports are for analysis, not just raw exports.
    - In manager roll-up mode, select one specific workspace before editing or building schedules.
    - Bad upload data should create warnings or review rows, not Python errors.
    """
)

st.subheader("Quick Fix Guide")
quick_fixes = [
    ("No stores show up", "Go to Stores and upload stores for the current workspace. Check that you are not viewing the wrong user workspace."),
    ("Wrong stores imported", "If the Excel file is filtered, make sure rows are actually filtered/hidden in Excel before uploading."),
    ("Map is empty", "Stores need valid latitude and longitude. Re-import with addresses or fix coordinates in Stores."),
    ("Cannot build a schedule", "Check assignments first in Areas and Maps, then use the scheduler validation section."),
    ("Follow-up import did not map columns", "Open Advanced Mapping and choose the issue, comments, store, status, priority, and date columns."),
    ("Manager cannot edit", "Switch from All Managed Users to one specific workspace in the sidebar."),
    ("Report looks empty", "Check the date range, scope, work group, and filters."),
]
for problem, fix in quick_fixes:
    st.markdown(f"- **{problem}:** {fix}")
