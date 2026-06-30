from pathlib import Path

import streamlit as st

from src.anchor_store import all_anchor_rows, custom_anchor_rows, deactivate_custom_anchor, save_custom_anchor
from src.auth import (
    ACCOUNT_DATABASE_DIR,
    account_db_path,
    get_user_by_id,
    list_app_users,
    update_user_access,
    update_user_profile,
)
from src.database import get_database_status, init_db, log_action, safe_query, session_scope
from src.geocoding import geocode_address
from src.imports import import_employees, import_stores, sample_employee_template, sample_store_template
from src.models import Employee, Store
from src.utils import apply_theme, ensure_database_or_stop, page_header, require_page_access, sidebar_nav


st.set_page_config(page_title="Settings", layout="wide")
apply_theme()
sidebar_nav()
ensure_database_or_stop()
require_page_access("Settings")
page_header("Settings", "Database status, folders, demo data, backups, city anchors, security warnings, and admin actions.")

tabs = st.tabs(["Status", "Sample Data", "Backup", "City Anchors", "Account Access", "Managed Summary", "Admin Hard Delete", "Audit Log", "My Profile"])

with tabs[0]:
    status = get_database_status()
    st.subheader("Database Status")
    st.write("Configured:", status["configured"])
    st.write("Connected:", status["connected"])
    if status["error"]:
        st.code(status["error"])
    if st.button("Create/Update Tables"):
        init_db()
        st.success("Tables checked/created.")
    st.subheader("Folder Status")
    for folder in ["uploads", "reports", "sample_data"]:
        path = Path(folder)
        path.mkdir(exist_ok=True)
        st.write(f"{folder}: {path.resolve()}")
    st.subheader("Security")
    st.success("Account login is enabled. Each username gets its own separate app database.")
    st.caption("Email verification is not required. Use Sign out in the sidebar when switching accounts.")
    st.write("App version: 0.1.0")

with tabs[1]:
    st.info("Sample data imports add demo employees/stores without requiring a CSV upload.")
    if st.button("Import Sample Employees"):
        st.json(import_employees(sample_employee_template()))
    if st.button("Import Sample Stores"):
        st.json(import_stores(sample_store_template()))
    if st.button("Reset Demo Store/Employee Active Flags"):
        with session_scope() as session:
            session.query(Employee).update({"active": True})
            session.query(Store).update({"active": True})
        st.success("Active flags reset.")

with tabs[2]:
    table = st.selectbox("Export table", ["employees", "teams", "stores", "custom_city_anchors", "schedule_items", "pmt_schedule_runs", "followups", "calloff_pto", "deferred_work_orders", "pm_completion_report_rows", "uploaded_files", "reports", "audit_log"])
    df = safe_query(f"select * from {table}")
    st.dataframe(df.head(100), use_container_width=True, hide_index=True)
    st.download_button("Download CSV Backup", data=df.to_csv(index=False).encode("utf-8"), file_name=f"{table}_backup.csv")

with tabs[3]:
    st.subheader("City Anchors")
    st.caption("Auto Assign uses these city/state centers when a team anchor is a city instead of an exact street address.")
    anchors = all_anchor_rows()
    a1, a2, a3 = st.columns([0.45, 0.20, 0.35])
    anchor_search = a1.text_input("Search city", key="anchor_search")
    state_filter = a2.text_input("State", max_chars=2, key="anchor_state_filter")
    source_filter = a3.selectbox("Source", ["All", "Custom", "Built-in"], key="anchor_source_filter")
    filtered_anchors = anchors.copy()
    if anchor_search:
        filtered_anchors = filtered_anchors[filtered_anchors["city"].str.contains(anchor_search.strip().lower(), case=False, na=False)]
    if state_filter:
        filtered_anchors = filtered_anchors[filtered_anchors["state"].str.upper() == state_filter.strip().upper()]
    if source_filter != "All":
        filtered_anchors = filtered_anchors[filtered_anchors["source"] == source_filter]
    st.dataframe(
        filtered_anchors[["source", "city", "state", "latitude", "longitude", "active", "notes"]].head(500),
        use_container_width=True,
        hide_index=True,
    )
    st.caption(f"Showing {min(len(filtered_anchors), 500)} of {len(anchors)} active anchors. Custom anchors override built-in anchors for the same city/state.")

    st.markdown("#### Check or Find an Anchor")
    c1, c2, c3 = st.columns([0.45, 0.15, 0.40])
    lookup_city = c1.text_input("City to check", key="anchor_lookup_city")
    lookup_state = c2.text_input("State code", max_chars=2, key="anchor_lookup_state")
    lookup_button = c3.button("Check Anchor", type="secondary", disabled=not lookup_city or not lookup_state)
    if lookup_button:
        result = geocode_address("", lookup_city, lookup_state, "")
        if result:
            st.success(f"Anchor found: {result['latitude']:.5f}, {result['longitude']:.5f} ({result.get('match_quality', 'match')})")
            st.session_state["anchor_manual_city"] = lookup_city.strip()
            st.session_state["anchor_manual_state"] = lookup_state.strip().upper()
            st.session_state["anchor_manual_latitude"] = str(result["latitude"])
            st.session_state["anchor_manual_longitude"] = str(result["longitude"])
        else:
            st.warning("No anchor was found. Try a nearby major city, check spelling, or enter coordinates manually below.")

    st.markdown("#### Add or Update Custom Anchor")
    with st.form("custom_anchor_form"):
        m1, m2 = st.columns([0.70, 0.30])
        manual_city = m1.text_input("City", key="anchor_manual_city")
        manual_state = m2.text_input("State", max_chars=2, key="anchor_manual_state")
        m3, m4 = st.columns(2)
        manual_latitude = m3.text_input("Latitude", key="anchor_manual_latitude")
        manual_longitude = m4.text_input("Longitude", key="anchor_manual_longitude")
        manual_notes = st.text_input("Notes", key="anchor_manual_notes")
        submitted_anchor = st.form_submit_button("Save Custom Anchor", type="primary")
    if submitted_anchor:
        ok, message = save_custom_anchor(manual_city, manual_state, manual_latitude, manual_longitude, manual_notes)
        if ok:
            log_action("custom city anchor saved", "custom_city_anchors", description=f"{manual_city}, {manual_state}")
            st.success(message)
            st.rerun()
        else:
            st.error(message)

    custom = custom_anchor_rows(active_only=False)
    if not custom.empty:
        st.markdown("#### Custom Anchor Overrides")
        st.dataframe(custom[["id", "city", "state", "latitude", "longitude", "active", "notes"]], use_container_width=True, hide_index=True)
        active_custom = custom[custom["active"] == True]
        if not active_custom.empty:
            custom_index = active_custom.set_index("id")
            deactivate_id = st.selectbox(
                "Deactivate custom anchor",
                active_custom["id"].tolist(),
                format_func=lambda value: f"{custom_index.loc[value, 'city'].title()}, {custom_index.loc[value, 'state']}",
            )
            if st.button("Deactivate Selected Custom Anchor", type="secondary"):
                ok, message = deactivate_custom_anchor(deactivate_id)
                if ok:
                    log_action("custom city anchor deactivated", "custom_city_anchors", int(deactivate_id))
                    st.success(message)
                    st.rerun()
                else:
                    st.error(message)

with tabs[4]:
    st.subheader("Account Access")
    if st.session_state.get("account_role") != "Admin":
        st.info("Only the system admin can manage account roles and manager assignments.")
    else:
        users = list_app_users()
        user_rows = [
            {
                "ID": user["id"],
                "Name": f"{user['first_name']} {user['last_name']}".strip(),
                "Email": user["email"],
                "Role": user["account_role"],
                "Position": user.get("position_title", ""),
                "S Number": user.get("s_number", ""),
                "City": user.get("city", ""),
                "State": user.get("state", ""),
                "ZIP": user.get("zip_code", ""),
                "Manager": user.get("manager_email") or "",
                "Workspace": user["account_slug"],
            }
            for user in users
        ]
        st.dataframe(user_rows, use_container_width=True, hide_index=True)
        user_options = [user["id"] for user in users]
        selected_user_id = st.selectbox(
            "Account",
            user_options,
            format_func=lambda value: next((f"{user['email']} ({user['account_role']})" for user in users if user["id"] == value), str(value)),
        )
        selected_user = next(user for user in users if user["id"] == selected_user_id)
        role = st.selectbox("Role", ["User", "Manager", "Admin"], index=["User", "Manager", "Admin"].index(selected_user["account_role"]))
        manager_candidates = [user for user in users if user["account_role"] in ("Manager", "Admin") and user["id"] != selected_user_id]
        manager_ids = [None] + [user["id"] for user in manager_candidates]
        current_manager = selected_user.get("manager_user_id") if selected_user.get("manager_user_id") in manager_ids else None
        manager_id = st.selectbox(
            "Manager for this user",
            manager_ids,
            index=manager_ids.index(current_manager),
            format_func=lambda value: "No manager" if value is None else next((user["email"] for user in manager_candidates if user["id"] == value), str(value)),
            disabled=role in ("Manager", "Admin"),
        )
        st.caption("Managers can switch into assigned user workspaces from the sidebar. Admins can access all workspaces.")
        if st.button("Save Account Access", type="primary"):
            update_user_access(selected_user_id, role, manager_id)
            log_action("account access updated", "app_users", int(selected_user_id), f"{selected_user['email']} -> {role}")
            st.success("Account access updated.")
            st.rerun()

with tabs[5]:
    st.subheader("Managed Account Summary")
    st.caption("This combines high-level counts across accounts you can access. Use the sidebar Workspace switcher to open a specific account.")
    users = list_app_users()
    current_role = st.session_state.get("account_role", "User")
    current_user_id = st.session_state.get("user_id")
    if current_role == "Admin":
        visible_users = users
    elif current_role == "Manager":
        visible_users = [user for user in users if user["id"] == current_user_id or user.get("manager_user_id") == current_user_id]
    else:
        visible_users = [user for user in users if user["id"] == current_user_id]
    summary_rows = []
    import sqlite3

    for user in visible_users:
        db_path = account_db_path(user["account_slug"])
        row = {
            "Name": f"{user['first_name']} {user['last_name']}".strip() or user["email"],
            "Email": user["email"],
            "Role": user["account_role"],
            "Position": user.get("position_title", ""),
            "S Number": user.get("s_number", ""),
            "City": user.get("city", ""),
            "State": user.get("state", ""),
            "ZIP": user.get("zip_code", ""),
            "Workspace": user["account_slug"],
            "Stores": 0,
            "Employees": 0,
            "Open Schedule Items": 0,
            "Open Follow-Ups": 0,
            "Deferred WOs": 0,
        }
        if db_path.exists():
            try:
                conn = sqlite3.connect(db_path)
                row["Stores"] = conn.execute("select count(*) from stores where active = 1").fetchone()[0]
                row["Employees"] = conn.execute("select count(*) from employees where active = 1").fetchone()[0]
                row["Open Schedule Items"] = conn.execute("select count(*) from schedule_items where status in ('Scheduled','Needs Rescheduled','Rescheduled','Rain Delay')").fetchone()[0]
                row["Open Follow-Ups"] = conn.execute("select count(*) from followups where status not in ('Completed','Cancelled')").fetchone()[0]
                row["Deferred WOs"] = conn.execute("select count(*) from deferred_work_orders where status in ('Available','Assigned','In Progress')").fetchone()[0]
                conn.close()
            except Exception as exc:
                row["Workspace"] = f"{row['Workspace']} ({exc})"
        summary_rows.append(row)
    st.dataframe(summary_rows, use_container_width=True, hide_index=True)

with tabs[8]:
    st.subheader("My Profile")
    profile = get_user_by_id(st.session_state.get("user_id"))
    if not profile:
        st.warning("Your profile could not be loaded. Sign out and sign back in, then try again.")
    else:
        required_profile_fields = [
            "first_name",
            "last_name",
            "position_title",
            "s_number",
            "street_address",
            "city",
            "state",
            "zip_code",
        ]
        missing_profile_fields = [field for field in required_profile_fields if not str(profile.get(field) or "").strip()]
        if missing_profile_fields:
            st.info("Please complete your profile information so managers and admins can identify your account correctly.")
        with st.form("my_profile_form"):
            st.markdown("#### Employee Information")
            c1, c2 = st.columns(2)
            first_name = c1.text_input("First Name", value=profile.get("first_name", ""), key="profile_first_name")
            last_name = c2.text_input("Last Name", value=profile.get("last_name", ""), key="profile_last_name")
            c3, c4 = st.columns(2)
            position_title = c3.text_input("Position / Job Title", value=profile.get("position_title", ""), key="profile_position_title")
            s_number = c4.text_input("S Number / Employee Number", value=profile.get("s_number", ""), key="profile_s_number")

            st.markdown("#### Address / Home Base")
            street_address = st.text_input("Street Address", value=profile.get("street_address", ""), key="profile_street_address")
            a1, a2, a3 = st.columns([2, 1, 1])
            city = a1.text_input("City", value=profile.get("city", ""), key="profile_city")
            state = a2.text_input("State", value=profile.get("state", ""), max_chars=2, key="profile_state")
            zip_code = a3.text_input("ZIP Code", value=profile.get("zip_code", ""), key="profile_zip_code")

            st.markdown("#### Login Information")
            st.text_input("Email", value=profile.get("email", ""), disabled=True)
            st.text_input("Username", value=profile.get("username", ""), disabled=True)
            st.caption("Email, username, password, and role changes are handled through account access controls.")
            submitted = st.form_submit_button("Save Profile", type="primary")
        if submitted:
            ok, message = update_user_profile(
                profile["id"],
                first_name,
                last_name,
                position_title,
                s_number,
                street_address,
                city,
                state,
                zip_code,
            )
            if ok:
                st.session_state["first_name"] = first_name.strip()
                st.session_state["last_name"] = last_name.strip()
                st.session_state["position_title"] = position_title.strip()
                st.session_state["s_number"] = s_number.strip().upper().replace(" ", "")
                st.session_state["street_address"] = street_address.strip()
                st.session_state["city"] = city.strip()
                st.session_state["state"] = state.strip().upper()[:2]
                st.session_state["zip_code"] = zip_code.strip()
                st.session_state["active_account_label"] = f"{first_name.strip()} {last_name.strip()}".strip() or profile.get("email", "")
                st.success(message)
                st.rerun()
            else:
                st.error(message)

with tabs[6]:
    st.error("Hard delete permanently removes records and can break history. Prefer marking employees/stores inactive.")
    delete_type = st.selectbox("Record type", ["Employee", "Store"])
    if delete_type == "Employee":
        df = safe_query("select id, full_name from employees order by full_name")
        label = "full_name"
        model = Employee
    else:
        df = safe_query("select id, store_number from stores order by store_number")
        label = "store_number"
        model = Store
    record_id = st.selectbox("Record", df["id"].tolist() if not df.empty else [], format_func=lambda x: df.set_index("id").loc[x, label] if not df.empty else "")
    confirm = st.text_input("Type DELETE to confirm")
    if st.button("Hard Delete", disabled=confirm != "DELETE" or not record_id):
        with session_scope() as session:
            obj = session.get(model, int(record_id))
            session.delete(obj)
        log_action("admin hard delete", delete_type.lower(), int(record_id))
        st.success("Record deleted.")

with tabs[7]:
    st.dataframe(safe_query("select * from audit_log order by created_at desc limit 500"), use_container_width=True, hide_index=True)
