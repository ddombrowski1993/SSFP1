import json
import re
from datetime import date
from math import atan2
from math import ceil

import folium
import pandas as pd
import streamlit as st
from folium.plugins import Draw, FastMarkerCluster, MarkerCluster
from streamlit_folium import st_folium

from src.anchor_store import app_city_center_for
from src.database import active_employees, log_action, safe_query, session_scope, teams
from src.exports import csv_bytes, excel_bytes
from src.geo_coverage import geographic_coverage_summary
from src.geocoding import geocode_address
from src.imports import clean_store_number, to_float
from src.manager_rollup import manager_rollup_query
from src.maps import add_area_overlays, center_for, drawing_to_geometry_json, haversine_miles, map_html, stable_color, stores_within_drawings
from src.models import Employee, MapArea, Store, Team
from src.smart_import import display_field, mapped_dataframe, mapping_summary, preview_summary, review_table, scan_issue_rows, scan_workbook
from src.utils import apply_theme, ensure_database_or_stop, page_header, sidebar_nav


GROUPS = {
    "Brand Enhancement": {
        "team_field": "assigned_brand_team_id",
        "employee_field": "assigned_brand_employee_id",
        "label": "Brand Enhancement",
        "default_assignment": "Brand Enhancement area",
    },
    "PMT": {
        "team_field": "assigned_pmt_team_id",
        "employee_field": "assigned_pmt_employee_id",
        "label": "PMT",
        "default_assignment": "PMT area",
    },
    "Calibration": {
        "team_field": "assigned_calibration_team_id",
        "employee_field": "assigned_calibration_employee_id",
        "label": "Calibration",
        "default_assignment": "Calibration area",
    },
}
AUTO_ASSIGN_VERSION = 14
CITY_CENTER_FALLBACKS = {
    ("abilene", "TX"): (32.4487, -99.7331),
    ("amarillo", "TX"): (35.2220, -101.8313),
    ("austin", "TX"): (30.2672, -97.7431),
    ("dallas", "TX"): (32.7767, -96.7970),
    ("el paso", "TX"): (31.7619, -106.4850),
    ("fort worth", "TX"): (32.7555, -97.3308),
    ("houston", "TX"): (29.7604, -95.3698),
    ("killeen", "TX"): (31.1171, -97.7278),
    ("lubbock", "TX"): (33.5779, -101.8552),
    ("midland", "TX"): (31.9973, -102.0779),
    ("odessa", "TX"): (31.8457, -102.3676),
    ("san antonio", "TX"): (29.4252, -98.4946),
    ("waco", "TX"): (31.5493, -97.1467),
}

def group_config(group):
    return GROUPS.get(group)


def safe_json_list(value):
    if not value:
        return []
    try:
        return json.loads(value)
    except Exception:
        return []


def clean_team_place_text(value):
    text = str(value or "").strip()
    text = text.replace("/", " ")
    text = re.sub(r"\b(BET|Team|Area|Brand|Enhancement|PMT|Calibration)\b", " ", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip(" ,-")


def explicit_team_place(team):
    city = clean_team_place_text(team.get("city"))
    state = str(team.get("state") or "").strip().upper()
    return city, state


@st.cache_data(show_spinner=False, ttl=86400)
def city_state_anchor(city, state):
    result = geocode_address("", city, state, "")
    if not result:
        return None
    return float(result["latitude"]), float(result["longitude"])


def team_anchor_center(team, stores_df=None):
    city, state = explicit_team_place(team)
    if not city or not state:
        return None, "Add both Area city and 2-letter State."
    city_key = city.lower()
    anchor_center = app_city_center_for(city, state)
    if anchor_center:
        return anchor_center, ""
    if (city_key, state) in CITY_CENTER_FALLBACKS:
        return CITY_CENTER_FALLBACKS[(city_key, state)], ""
    if stores_df is not None and not stores_df.empty and {"city", "state", "latitude", "longitude"}.issubset(stores_df.columns):
        mapped = stores_df.dropna(subset=["latitude", "longitude"]).copy()
        if not mapped.empty:
            city_values = mapped["city"].fillna("").astype(str).str.strip().str.lower()
            state_values = mapped["state"].fillna("").astype(str).str.strip().str.upper()
            matches = mapped[(city_values == city_key) & (state_values == state)]
            if not matches.empty:
                return (float(matches["latitude"].mean()), float(matches["longitude"].mean())), ""
    try:
        geocoded = city_state_anchor(city, state)
    except Exception:
        geocoded = None
    if geocoded:
        return geocoded, ""
    return None, f"Could not locate {city}, {state}. Check spelling, use a nearby major city, or use a 2-letter state code."


def auto_assign_anchor_issues(teams_df, stores_df):
    rows = []
    if teams_df.empty:
        return pd.DataFrame(rows)
    for _, team in teams_df.iterrows():
        center, issue = team_anchor_center(team, stores_df)
        if issue:
            city, state = explicit_team_place(team)
            rows.append(
                {
                    "team_id": int(team["id"]),
                    "team_name": team["team_name"],
                    "city": city,
                    "state": state,
                    "issue": issue,
                }
            )
    return pd.DataFrame(rows)


def employee_name(employee_id, employees_df):
    if not employee_id or employees_df.empty:
        return ""
    indexed = employees_df.set_index("id")
    return indexed.loc[employee_id, "full_name"] if employee_id in indexed.index else ""


def import_column_key(column):
    return re.sub(r"[^a-z0-9]", "_", str(column or "").strip().lower()).strip("_")


def first_matching_column(columns, candidates):
    candidate_keys = {import_column_key(candidate) for candidate in candidates}
    for column in columns:
        if import_column_key(column) in candidate_keys:
            return column
    return ""


def clean_person_name(value):
    return re.sub(r"\s+", " ", str(value or "").strip())


def person_key(value):
    text = clean_person_name(value).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def detect_home_address_sheet(scans, assignment_sheet):
    best = None
    best_score = 0
    for scan in scans:
        df = scan.get("df")
        if df is None or df.empty or scan.get("sheet") == assignment_sheet:
            continue
        columns = df.columns.tolist()
        score = 0
        if first_matching_column(columns, ["Name", "Full Name", "Technician", "Technician Name", "PMT", "Employee Name"]):
            score += 4
        if first_matching_column(columns, ["Address", "Home Address", "Street Address", "Technician Address", "Employee Address"]):
            score += 4
        if first_matching_column(columns, ["City", "Home City"]):
            score += 1
        if first_matching_column(columns, ["State", "Home State", "ST"]):
            score += 1
        if first_matching_column(columns, ["Zip", "Zip Code", "Home Zip", "Postal Code"]):
            score += 1
        if "address" in import_column_key(scan.get("sheet", "")):
            score += 3
        if score > best_score:
            best = scan
            best_score = score
    return best if best_score >= 8 else None


def home_address_lookup_from_scan(scan):
    if not scan:
        return {}
    df = scan.get("df")
    if df is None or df.empty:
        return {}
    columns = df.columns.tolist()
    mapping = {
        "name": first_matching_column(columns, ["Name", "Full Name", "Technician", "Technician Name", "PMT", "Employee Name"]),
        "address": first_matching_column(columns, ["Address", "Home Address", "Street Address", "Technician Address", "Employee Address"]),
        "city": first_matching_column(columns, ["City", "Home City"]),
        "state": first_matching_column(columns, ["State", "Home State", "ST"]),
        "zip": first_matching_column(columns, ["Zip", "Zip Code", "Home Zip", "Postal Code"]),
        "lat": first_matching_column(columns, ["Home Latitude", "Home Lat", "Latitude", "Lat"]),
        "lon": first_matching_column(columns, ["Home Longitude", "Home Lon", "Home Lng", "Longitude", "Lon", "Lng"]),
    }
    if not mapping["name"]:
        return {}
    lookup = {}
    for _, row in df.iterrows():
        name = clean_person_name(row.get(mapping["name"], ""))
        if not name:
            continue
        lookup[person_key(name)] = {
            "home_address": clean_person_name(row.get(mapping["address"], "")) if mapping["address"] else "",
            "home_city": clean_person_name(row.get(mapping["city"], "")) if mapping["city"] else "",
            "home_state": clean_person_name(row.get(mapping["state"], "")) if mapping["state"] else "",
            "home_zip": clean_person_name(row.get(mapping["zip"], "")) if mapping["zip"] else "",
            "home_latitude": to_float(row.get(mapping["lat"], "")) if mapping["lat"] else None,
            "home_longitude": to_float(row.get(mapping["lon"], "")) if mapping["lon"] else None,
        }
    return lookup


def person_name_variants(name):
    clean_name = clean_person_name(name)
    variants = [clean_name]
    parts = clean_name.split()
    if len(parts) >= 2:
        variants.append(f"{parts[-1]} {' '.join(parts[:-1])}")
        variants.append(f"{parts[-1]}, {' '.join(parts[:-1])}")
    return [person_key(value) for value in variants if person_key(value)]


def apply_home_address(employee, home_info):
    if not employee or not home_info:
        return
    if home_info.get("home_address"):
        employee.home_address = home_info["home_address"]
    if home_info.get("home_city"):
        employee.home_city = home_info["home_city"]
    if home_info.get("home_state"):
        employee.home_state = home_info["home_state"]
    if home_info.get("home_zip"):
        employee.home_zip = home_info["home_zip"]
    if home_info.get("home_latitude") is not None and home_info.get("home_longitude") is not None:
        employee.home_latitude = float(home_info["home_latitude"])
        employee.home_longitude = float(home_info["home_longitude"])


def find_or_create_technician(session, people, name, role, home_lookup=None):
    clean_name = clean_person_name(name)
    if not clean_name:
        return None, False
    for variant in person_name_variants(clean_name):
        if variant in people:
            employee = people[variant]
            employee.active = True
            employee.role = role
            home_info = home_lookup.get(variant, {}) if home_lookup else {}
            apply_home_address(employee, home_info)
            return employee, False
    employee = Employee(full_name=clean_name, role=role, active=True)
    parts = clean_name.split()
    if parts:
        employee.first_name = parts[0]
        employee.last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    home_info = {}
    if home_lookup:
        for variant in person_name_variants(clean_name):
            home_info = home_lookup.get(variant, {})
            if home_info:
                break
    apply_home_address(employee, home_info)
    session.add(employee)
    session.flush()
    for variant in person_name_variants(clean_name):
        people[variant] = employee
    return employee, True


def assignment_assignee_name(row):
    for field in ["full_name", "assigned_pmt", "assigned_brand", "assigned_calibration", "team"]:
        value = clean_person_name(row.get(field, ""))
        if value:
            return value
    return ""


def stores_query():
    return safe_query(
        """
        select s.id, s.store_number, s.address, s.city, s.state, s.zip, s.latitude, s.longitude,
               s.market, s.district, s.area,
               s.store_status, s.notes,
               s.assigned_brand_team_id, s.assigned_brand_employee_id,
               s.assigned_pmt_team_id, s.assigned_pmt_employee_id,
               s.assigned_calibration_team_id, s.assigned_calibration_employee_id,
               bt.team_name as brand_area,
               pt.team_name as pmt_area,
               ct.team_name as calibration_area,
               be.full_name as brand_person,
               pe.full_name as pmt_person,
               ce.full_name as calibration_person
        from stores s
        left join teams bt on bt.id = s.assigned_brand_team_id
        left join teams pt on pt.id = s.assigned_pmt_team_id
        left join teams ct on ct.id = s.assigned_calibration_team_id
        left join employees be on be.id = s.assigned_brand_employee_id
        left join employees pe on pe.id = s.assigned_pmt_employee_id
        left join employees ce on ce.id = s.assigned_calibration_employee_id
        where s.active = true and s.latitude is not null and s.longitude is not null
        order by s.store_number
        """
    )


def smart_assignment_upload_panel(selected_group, employee_field=None, team_field=None, use_employee=True):
    st.subheader(f"Import {selected_group} Assignments")
    upload = st.file_uploader(f"Upload {selected_group} assignment Excel/CSV", type=["xlsx", "xls", "xlsm", "csv"], key=f"{selected_group}_smart_assignment_upload")
    if not upload:
        return
    scans = scan_workbook(upload, "assignments")
    scan_issues = scan_issue_rows(scans)
    if not scan_issues.empty:
        with st.expander("Upload scan warnings", expanded=False):
            st.dataframe(scan_issues, use_container_width=True, hide_index=True)
            if st.session_state.get("account_role") == "Admin":
                technical = [item.get("technical_detail") for item in scans if item.get("technical_detail")]
                if technical:
                    st.caption("Admin debug details")
                    st.code("\n\n".join(technical))
    if not scans or all(item["df"].empty for item in scans):
        st.error("No usable rows were found in this upload. Check that the workbook has a visible sheet with assignment data.")
        return
    sheet_options = [item["sheet"] for item in scans]
    selected_sheet = st.selectbox("Detected assignment sheet", sheet_options, index=0, key=f"{selected_group}_assignment_sheet")
    scan = next(item for item in scans if item["sheet"] == selected_sheet)
    incoming = scan["df"]
    auto = {field: match.column for field, match in scan["mapping"].items()}
    group_assignment_field = {
        "PMT": "assigned_pmt",
        "Brand Enhancement": "assigned_brand",
        "Calibration": "assigned_calibration",
    }.get(selected_group)
    assignee_default = (
        auto.get("full_name")
        or (auto.get(group_assignment_field) if group_assignment_field else "")
        or auto.get("assigned_pmt")
        or auto.get("assigned_calibration")
        or auto.get("assigned_brand")
        or auto.get("team")
    )
    st.caption(f"Header row detected: {scan['header_row'] + 1}. Rows detected: {scan['rows']:,}.")
    st.dataframe(mapping_summary(scan["mapping"], ["store_number", "full_name"]), use_container_width=True, hide_index=True)
    full_name_match = scan["mapping"].get("full_name")
    force_detected_full_name = bool(
        auto.get("full_name")
        and group_assignment_field
        and auto.get(group_assignment_field)
        and auto.get("full_name") != auto.get(group_assignment_field)
        and full_name_match
        and full_name_match.confidence >= 75
    )
    if force_detected_full_name:
        st.info(f"Using `{auto.get('full_name')}` as the {selected_group} technician column. Ignoring lower-confidence `{auto.get(group_assignment_field)}` assignment guess.")
    options = [""] + incoming.columns.tolist()
    required_missing = not auto.get("store_number") or not assignee_default
    with st.expander("Advanced Mapping", expanded=required_missing):
        c1, c2, c3, c4 = st.columns(4)
        store_col = c1.selectbox("Store / Site Number", options, index=options.index(auto.get("store_number", "")) if auto.get("store_number", "") in options else 0, key=f"{selected_group}_upload_store_col")
        assignee_col = c2.selectbox(f"{selected_group} Assignment", options, index=options.index(assignee_default) if assignee_default in options else 0, key=f"{selected_group}_upload_assignee_col")
        lat_col = c3.selectbox("Latitude", options, index=options.index(auto.get("latitude", "")) if auto.get("latitude", "") in options else 0, key=f"{selected_group}_upload_lat_col")
        lon_col = c4.selectbox("Longitude", options, index=options.index(auto.get("longitude", "")) if auto.get("longitude", "") in options else 0, key=f"{selected_group}_upload_lon_col")
    effective_store_col = store_col or auto.get("store_number", "")
    effective_assignee_col = auto.get("full_name") if force_detected_full_name else (assignee_col or assignee_default)
    selected = {"store_number": effective_store_col, "full_name": effective_assignee_col, "latitude": lat_col, "longitude": lon_col}
    try:
        mapped = mapped_dataframe(incoming, selected)
        review = review_table(mapped, "assignments")
    except Exception as exc:
        st.error("The app could not build an assignment preview for this file. Use Advanced Mapping to choose the Store / Site Number and Assignment columns.")
        if st.session_state.get("account_role") == "Admin":
            with st.expander("Admin debug details", expanded=False):
                st.code(str(exc))
        return
    summary = preview_summary(mapped, review)
    m1, m2, m3 = st.columns(3)
    m1.metric("Rows in Upload", f"{summary['rows']:,}")
    m2.metric("Ready to Import", f"{summary['ready']:,}")
    m3.metric("Needs Review", f"{summary['needs_review']:,}")
    if "full_name" not in mapped.columns:
        mapped["full_name"] = ""
    mapped["full_name"] = mapped.apply(assignment_assignee_name, axis=1)
    assignee_count = mapped["full_name"].astype(str).str.strip().ne("").sum()
    unique_assignee_count = mapped.loc[mapped["full_name"].astype(str).str.strip().ne(""), "full_name"].nunique()
    m4, m5 = st.columns(2)
    m4.metric(f"{selected_group} Rows Found", f"{assignee_count:,}")
    m5.metric(f"Unique {selected_group} Techs in Upload", f"{unique_assignee_count:,}")
    if effective_assignee_col and not assignee_col:
        st.info(f"Using detected {selected_group} assignment column: {effective_assignee_col}")
    preview_cols = [column for column in ["store_number", "full_name", "latitude", "longitude"] if column in mapped.columns]
    st.dataframe(mapped[preview_cols].head(50), use_container_width=True, hide_index=True)
    if not review.empty:
        st.dataframe(review, use_container_width=True, hide_index=True)
    home_address_scan = detect_home_address_sheet(scans, selected_sheet) if use_employee else None
    home_lookup = home_address_lookup_from_scan(home_address_scan) if home_address_scan else {}
    if use_employee and home_address_scan:
        st.success(f"Detected home address sheet: {home_address_scan['sheet']}. PMT employees will be created/updated from that sheet during import.")
        home_preview_cols = [
            column
            for column in home_address_scan["df"].columns
            if import_column_key(column) in {"name", "full_name", "address", "home_address", "city", "home_city", "state", "home_state", "zip", "zip_code", "home_zip"}
        ]
        if home_preview_cols:
            with st.expander("Home address rows detected", expanded=False):
                st.dataframe(home_address_scan["df"][home_preview_cols].head(25), use_container_width=True, hide_index=True)
    elif use_employee:
        st.info(f"No separate {selected_group} home address sheet was detected. Existing employee home addresses will be used when names match.")
    if not effective_store_col or not effective_assignee_col:
        st.error("Choose both Store / Site Number and Assignment columns before importing.")
        return
    if st.button(f"Import {selected_group} Assignments", type="primary", key=f"{selected_group}_import_assignments"):
        assigned = 0
        skipped = 0
        created_people = 0
        updated_people = set()
        with session_scope() as session:
            stores = {
                clean_store_number(store.store_number): store
                for store in session.query(Store).filter(Store.active == True).all()
                if clean_store_number(store.store_number)
            }
            if use_employee:
                people = {}
                for employee in session.query(Employee).all():
                    if not employee.full_name:
                        continue
                    for variant in person_name_variants(employee.full_name):
                        people.setdefault(variant, employee)
            else:
                people = {
                    str(team.team_name or "").strip().lower(): team
                    for team in session.query(Team).filter(Team.active == True, Team.team_type == selected_group).all()
                }
            for _, row in mapped.iterrows():
                store = stores.get(clean_store_number(row.get("store_number", "")))
                assignee_name = assignment_assignee_name(row)
                if use_employee:
                    assignee, created = find_or_create_technician(session, people, assignee_name, selected_group, home_lookup)
                    if created:
                        created_people += 1
                    if assignee:
                        updated_people.add(int(assignee.id))
                else:
                    assignee = people.get(str(assignee_name).strip().lower())
                if not store or not assignee:
                    skipped += 1
                    continue
                lat = to_float(row.get("latitude", ""))
                lon = to_float(row.get("longitude", ""))
                if lat is not None and lon is not None and (store.latitude is None or store.longitude is None):
                    store.latitude = lat
                    store.longitude = lon
                if use_employee:
                    team = ensure_technician_team(session, assignee, selected_group)
                    setattr(store, employee_field, int(assignee.id))
                    setattr(store, team_field, int(team.id) if team else None)
                else:
                    setattr(store, team_field, int(assignee.id))
                assigned += 1
        if use_employee:
            sync_technician_areas(selected_group, employee_field, team_field)
        people_note = f" Created {created_people} technician(s); updated {len(updated_people)} technician profile(s)." if use_employee else ""
        st.success(f"Imported {assigned} {selected_group} assignment(s). Skipped {skipped} row(s) that did not match an active store or assignee.{people_note}")
        st.rerun()


def active_areas(group=None):
    params = {"group": group}
    return safe_query(
        """
        select ma.id, ma.area_name, ma.area_type, ma.team_id, ma.employee_id, ma.assignment_type,
               ma.team_members, ma.home_base, ma.geometry_json, ma.assigned_store_ids, ma.color,
               coalesce(t.team_name, ma.area_name) as team_name
        from map_areas ma
        left join teams t on t.id = ma.team_id
        where ma.active = true
          and (:group is null or ma.area_type = :group)
        order by ma.area_type, ma.area_name
        """,
        params,
    )


def assignment_label(row, group):
    if group == "Brand Enhancement":
        return row.get("brand_area") or ""
    if group == "PMT":
        return row.get("pmt_person") or row.get("pmt_area") or ""
    if group == "Calibration":
        return row.get("calibration_area") or row.get("calibration_person") or ""
    return ""


def assignment_id(row, group):
    config = group_config(group)
    if not config:
        return None
    if group == "PMT":
        return row.get("assigned_pmt_employee_id") or row.get("assigned_pmt_team_id")
    if group == "Calibration":
        return row.get("assigned_calibration_employee_id") or row.get("assigned_calibration_team_id")
    return row.get(config["team_field"])


def store_status_for_map(row, group, selected_team_id=None, selected_ids=None):
    selected_ids = selected_ids or set()
    if row["id"] in selected_ids:
        return "selected"
    config = group_config(group)
    if not config:
        if row.get("brand_area") or row.get("pmt_area") or row.get("calibration_area"):
            return "different_group"
        return "unassigned"
    assigned_team = assignment_id(row, group)
    has_other_group = any(
        row.get(field)
        for field in ["assigned_brand_team_id", "assigned_pmt_team_id", "assigned_calibration_team_id"]
        if field != config["team_field"]
    )
    if selected_team_id and assigned_team == selected_team_id:
        return "current_area"
    if assigned_team:
        return "other_same_group"
    if has_other_group:
        return "different_group"
    return "unassigned"


def marker_color(status):
    return {
        "unassigned": "#9ca3af",
        "current_area": "#16a34a",
        "selected": "#f59e0b",
        "other_same_group": "#dc2626",
        "different_group": "#2563eb",
    }.get(status, "#2563eb")


def render_area_manager_map(
    stores_df,
    areas_df,
    group,
    selected_team_id=None,
    selected_ids=None,
    enable_draw=False,
    key="store_area_map",
    teams_df=None,
    team_anchor_stores_df=None,
):
    selected_ids = set(selected_ids or [])
    valid = stores_df.dropna(subset=["latitude", "longitude"]).copy()
    if valid.empty:
        st.info("No mapped stores found. Upload stores with latitude and longitude first.")
        return None, {}

    fmap = folium.Map(location=center_for(valid), zoom_start=8, tiles="OpenStreetMap")
    add_area_overlays(fmap, areas_df)
    if teams_df is not None and not teams_df.empty:
        anchor_source = team_anchor_stores_df if team_anchor_stores_df is not None else valid
        for _, team in teams_df.iterrows():
            center, issue = team_anchor_center(team, anchor_source)
            if not center:
                continue
            city, state = explicit_team_place(team)
            folium.Marker(
                [float(center[0]), float(center[1])],
                icon=folium.Icon(color="black", icon="home", prefix="fa"),
                popup=folium.Popup(
                    f"<b>{team.get('team_name', '')}</b><br>{city}, {state}<br>Team anchor",
                    max_width=260,
                ),
                tooltip=f"{team.get('team_name', '')} anchor - {city}, {state}",
            ).add_to(fmap)
    if group in ("PMT", "Calibration"):
        person_col = "pmt_person" if group == "PMT" else "calibration_person"
        legend_title = "PMT Assignments" if group == "PMT" else "Calibration Assignments"
        tech_names = sorted(valid[person_col].fillna("Unassigned").replace("", "Unassigned").unique().tolist())
        legend_rows = []
        for name in tech_names:
            color = "#9ca3af" if name == "Unassigned" else stable_color(name)
            count = int((valid[person_col].fillna("Unassigned").replace("", "Unassigned") == name).sum())
            legend_rows.append(
                f"<div style='display:flex;align-items:center;gap:6px;margin:3px 0;'>"
                f"<span style='background:{color};width:14px;height:14px;border-radius:999px;display:inline-block;'></span>"
                f"<span>{name}: {count}</span></div>"
            )
        legend_html = (
            "<div style='position: fixed; bottom: 24px; left: 24px; z-index: 9999; "
            "background: white; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px 12px; "
            "font-size: 13px; box-shadow: 0 2px 8px rgba(0,0,0,.18);'>"
            f"<strong>{legend_title}</strong>"
            + "".join(legend_rows)
            + "</div>"
        )
        fmap.get_root().html.add_child(folium.Element(legend_html))

    for _, row in valid.iterrows():
        state = store_status_for_map(row, group, selected_team_id, selected_ids)
        popup = f"""
        <b>Store {row.get('store_number','')}</b><br>
        {row.get('address','')}<br>
        {row.get('city','')}, {row.get('state','')} {row.get('zip','')}<br><br>
        Brand Enhancement: {row.get('brand_area') or 'Unassigned'}<br>
        PMT: {row.get('pmt_person') or row.get('pmt_area') or 'Unassigned'}<br>
        Calibration: {row.get('calibration_area') or row.get('calibration_person') or 'Unassigned'}<br><br>
        Use the manual add/remove controls below the map to change this store.
        """
        folium.CircleMarker(
            [float(row["latitude"]), float(row["longitude"])],
            radius=7 if state in ("selected", "current_area") else 5,
            color="#111827" if state == "selected" else "#ffffff",
            weight=2 if state in ("selected", "current_area") else 1,
            fill=True,
            fill_color=(stable_color(row.get("pmt_person")) if group == "PMT" and row.get("pmt_person") else stable_color(row.get("calibration_person")) if group == "Calibration" and row.get("calibration_person") else marker_color(state)),
            fill_opacity=0.92,
            popup=folium.Popup(popup, max_width=340),
            tooltip=f"Store {row.get('store_number','')} - {state.replace('_', ' ')}",
        ).add_to(fmap)

    if enable_draw:
        Draw(
            export=False,
            draw_options={
                "polyline": False,
                "polygon": True,
                "rectangle": True,
                "circle": False,
                "marker": False,
                "circlemarker": False,
            },
            edit_options={"edit": True, "remove": True},
        ).add_to(fmap)

    returned_objects = ["all_drawings"] if enable_draw else []
    return fmap, st_folium(fmap, width=None, height=620, key=key, returned_objects=returned_objects)


def render_auto_assign_preview_map(preview_df, key="auto_assign_preview_map", enable_draw=False):
    valid = preview_df.dropna(subset=["latitude", "longitude"]).copy()
    if valid.empty:
        st.info("No mapped stores found for this preview.")
        return None
    fmap = folium.Map(location=center_for(valid), zoom_start=8, tiles="OpenStreetMap")
    team_names = sorted(valid["proposed_team_name"].dropna().unique().tolist())
    color_lookup = {team_name: stable_color(team_name) for team_name in team_names}
    legend_rows = []
    for team_name in team_names:
        count = int((valid["proposed_team_name"] == team_name).sum())
        color = color_lookup[team_name]
        legend_rows.append(
            f"<div style='display:flex;align-items:center;gap:6px;margin:3px 0;'>"
            f"<span style='background:{color};width:14px;height:14px;border-radius:999px;display:inline-block;'></span>"
            f"<span>{team_name}: {count}</span></div>"
        )
    legend_html = (
        "<div style='position: fixed; bottom: 24px; left: 24px; z-index: 9999; "
        "background: white; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px 12px; "
        "font-size: 13px; box-shadow: 0 2px 8px rgba(0,0,0,.18);'>"
        "<strong>Proposed Areas</strong>"
        + "".join(legend_rows)
        + "</div>"
    )
    fmap.get_root().html.add_child(folium.Element(legend_html))
    for _, row in valid.iterrows():
        team_name = row.get("proposed_team_name", "Unassigned")
        popup = f"""
        <b>Store {row.get('store_number','')}</b><br>
        {row.get('address','')}<br>
        {row.get('city','')}, {row.get('state','')}<br><br>
        Proposed area: <b>{team_name}</b>
        """
        folium.CircleMarker(
            [float(row["latitude"]), float(row["longitude"])],
            radius=6,
            color="#ffffff",
            weight=1,
            fill=True,
            fill_color=color_lookup.get(team_name, "#2563eb"),
            fill_opacity=0.94,
            popup=folium.Popup(popup, max_width=300),
            tooltip=f"Store {row.get('store_number','')} -> {team_name}",
        ).add_to(fmap)
    if enable_draw:
        Draw(
            export=False,
            draw_options={
                "polyline": False,
                "polygon": True,
                "rectangle": True,
                "circle": False,
                "marker": False,
                "circlemarker": False,
            },
            edit_options={"edit": True, "remove": True},
        ).add_to(fmap)
    returned_objects = ["all_drawings"] if enable_draw else []
    return fmap, st_folium(fmap, width=None, height=620, key=key, returned_objects=returned_objects)


def render_manager_rollup_map(stores_df, key="manager_rollup_store_map"):
    if stores_df.empty:
        st.info("No stores matched the selected filters.")
        return None
    mapped = stores_df.copy()
    mapped["latitude"] = pd.to_numeric(mapped["latitude"], errors="coerce")
    mapped["longitude"] = pd.to_numeric(mapped["longitude"], errors="coerce")
    missing_count = int(mapped["latitude"].isna().sum() + mapped["longitude"].isna().sum())
    mapped = mapped.dropna(subset=["latitude", "longitude"])
    if mapped.empty:
        st.warning("No mapped stores found for this roll-up. The selected records are missing latitude/longitude.")
        return None
    if missing_count:
        st.caption(f"{missing_count} coordinate value(s) were missing and could not be plotted.")

    fmap = folium.Map(location=[48.0, -96.0], zoom_start=3, tiles="OpenStreetMap", prefer_canvas=True)
    use_fast_cluster = len(mapped) >= 500
    marker_parent = MarkerCluster(name="Managed user stores", disableClusteringAtZoom=8).add_to(fmap) if len(mapped) >= 75 and not use_fast_cluster else fmap
    owner_counts = mapped["Managed Area"].fillna("Unknown").astype(str).value_counts().to_dict()
    legend_rows = []
    for owner, count in sorted(owner_counts.items()):
        color = stable_color(owner)
        legend_rows.append(
            f"<div style='display:flex;align-items:center;gap:6px;margin:3px 0;'>"
            f"<span style='background:{color};width:14px;height:14px;border-radius:999px;display:inline-block;'></span>"
            f"<span>{owner}: {count}</span></div>"
        )
    legend_html = (
        "<div style='position: fixed; bottom: 24px; left: 24px; z-index: 9999; "
        "background: white; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px 12px; "
        "font-size: 13px; box-shadow: 0 2px 8px rgba(0,0,0,.18); max-height: 260px; overflow-y: auto;'>"
        "<strong>Managed Users</strong>"
        + "".join(legend_rows)
        + "</div>"
    )
    fmap.get_root().html.add_child(folium.Element(legend_html))

    if use_fast_cluster:
        st.caption("Fast map mode is on for this large roll-up. Click clusters to zoom, then use the table below for full assignment details.")
        data = []
        for _, row in mapped.iterrows():
            owner = str(row.get("Managed Area") or "Unknown")
            popup = (
                f"<b>{owner}</b><br>"
                f"Store {row.get('store_number', '')}<br>"
                f"{row.get('city', '')}, {row.get('state', '')}<br>"
                f"Brand: {row.get('brand_team') or 'Unassigned'}<br>"
                f"PMT: {row.get('pmt_technician') or 'Unassigned'}<br>"
                f"Calibration: {row.get('calibration_technician') or 'Unassigned'}"
            )
            data.append([float(row["latitude"]), float(row["longitude"]), stable_color(owner), popup])
        FastMarkerCluster(
            data=data,
            callback="""
            function (row) {
                var marker = L.circleMarker(new L.LatLng(row[0], row[1]), {
                    radius: 5,
                    color: '#ffffff',
                    weight: 1,
                    fillColor: row[2],
                    fillOpacity: 0.9
                });
                marker.bindPopup(row[3]);
                return marker;
            }
            """,
            name="Managed user stores",
        ).add_to(fmap)
    else:
        for _, row in mapped.iterrows():
            owner = str(row.get("Managed Area") or "Unknown")
            popup = f"""
            <b>{owner}</b><br>
            Roll-Up Manager: {row.get('Roll-Up Manager', '')}<br>
            Store {row.get('store_number', '')}<br>
            {row.get('address', '')}<br>
            {row.get('city', '')}, {row.get('state', '')}<br><br>
            Brand Enhancement: {row.get('brand_team') or 'Unassigned'}<br>
            PMT: {row.get('pmt_technician') or 'Unassigned'}<br>
            Calibration: {row.get('calibration_technician') or 'Unassigned'}
            """
            folium.CircleMarker(
                [float(row["latitude"]), float(row["longitude"])],
                radius=5,
                color="#ffffff",
                weight=1,
                fill=True,
                fill_color=stable_color(owner),
                fill_opacity=0.9,
                popup=folium.Popup(popup, max_width=340),
                tooltip=f"{owner} - Store {row.get('store_number', '')}",
            ).add_to(marker_parent)

    if len(mapped) > 1:
        fmap.fit_bounds(
            [
                [float(mapped["latitude"].min()), float(mapped["longitude"].min())],
                [float(mapped["latitude"].max()), float(mapped["longitude"].max())],
            ],
            padding=(25, 25),
        )
    st_folium(fmap, width=None, height=680, key=key)
    return fmap


def assign_store_to_group(store, group, team_id=None, employee_id=None):
    config = group_config(group)
    if not config:
        return
    setattr(store, config["team_field"], int(team_id) if team_id else None)
    if employee_id:
        setattr(store, config["employee_field"], int(employee_id))


def clear_store_group(store, group):
    config = group_config(group)
    if not config:
        return
    setattr(store, config["team_field"], None)
    setattr(store, config["employee_field"], None)


def stores_for_team(stores_df, group, team_id):
    config = group_config(group)
    if not config or stores_df.empty:
        return stores_df.iloc[0:0].copy()
    return stores_df[stores_df[config["team_field"]] == team_id].copy()


def pmt_assignment_export(stores_df):
    if stores_df.empty:
        return stores_df.iloc[0:0].copy()
    export_cols = [
        "store_number",
        "address",
        "city",
        "state",
        "zip",
        "pmt_person",
        "pmt_area",
        "assigned_pmt_employee_id",
        "assigned_pmt_team_id",
    ]
    available = [col for col in export_cols if col in stores_df.columns]
    export_df = stores_df[available].copy()
    export_df = export_df.rename(
        columns={
            "store_number": "Store Number",
            "address": "Address",
            "city": "City",
            "state": "State",
            "zip": "ZIP",
            "pmt_person": "Assigned PMT",
            "pmt_area": "PMT Area",
            "assigned_pmt_employee_id": "PMT Employee ID",
            "assigned_pmt_team_id": "PMT Area ID",
        }
    )
    return export_df.sort_values(["Assigned PMT", "Store Number"], na_position="last")


def pmt_employee_for_team(session, team_id):
    area = (
        session.query(MapArea)
        .filter(MapArea.team_id == int(team_id), MapArea.area_type == "PMT", MapArea.active == True)
        .order_by(MapArea.id.desc())
        .first()
    )
    return area.employee_id if area and area.employee_id else None


def sync_pmt_employee_areas():
    with session_scope() as session:
        employees = (
            session.query(Employee)
            .filter(Employee.role == "PMT", Employee.active == True)
            .order_by(Employee.full_name)
            .all()
        )
        touched = 0
        for employee in employees:
            stores = session.query(Store).filter(Store.assigned_pmt_employee_id == employee.id, Store.active == True).all()
            if not stores:
                continue
            team_name = employee.full_name
            team = session.query(Team).filter(Team.team_name == team_name, Team.team_type == "PMT").first()
            if not team:
                team = Team(team_name=team_name, team_type="PMT", city=employee.home_city or "", state=employee.home_state or "", active=True)
                session.add(team)
                session.flush()
            else:
                team.active = True
            for store in stores:
                store.assigned_pmt_team_id = team.id
            store_ids = sorted(int(store.id) for store in stores)
            area = session.query(MapArea).filter(MapArea.team_id == team.id, MapArea.area_type == "PMT", MapArea.active == True).first()
            geometry = polygon_from_points(pd.DataFrame([{"latitude": store.latitude, "longitude": store.longitude} for store in stores]))
            if area:
                area.area_name = team_name
                area.employee_id = employee.id
                area.assigned_store_ids = json.dumps(store_ids)
                area.geometry_json = geometry or area.geometry_json
                area.color = area.color or employee.color or stable_color(team_name)
            else:
                session.add(
                    MapArea(
                        area_name=team_name,
                        area_type="PMT",
                        team_id=team.id,
                        employee_id=employee.id,
                        assignment_type=GROUPS["PMT"]["default_assignment"],
                        team_members=json.dumps([employee.id]),
                        home_base=", ".join([value for value in [employee.home_city, employee.home_state] if value]),
                        geometry_json=geometry or json.dumps({"type": "Polygon", "coordinates": [[]]}),
                        assigned_store_ids=json.dumps(store_ids),
                        color=employee.color or stable_color(team_name),
                        active=True,
                    )
                )
            touched += 1
    log_action("pmt areas synced", "map_areas", description=f"{touched} PMT technician areas synced")
    return touched


def pmt_technician_summary():
    return safe_query(
        """
        select
            e.id as employee_id,
            e.full_name as technician,
            e.active,
            e.home_city,
            e.home_state,
            e.home_address,
            e.home_latitude,
            e.home_longitude,
            t.id as team_id,
            t.team_name,
            count(distinct s.id) as assigned_stores,
            count(distinct case when si.work_type = 'PMT' and si.status = 'Scheduled' then si.store_id end) as scheduled_this_cycle
        from employees e
        left join teams t on t.team_name = e.full_name and t.team_type = 'PMT' and t.active = true
        left join stores s on s.assigned_pmt_employee_id = e.id and s.active = true
        left join schedule_items si on si.employee_id = e.id
             and si.store_id = s.id
             and si.work_type = 'PMT'
             and si.status in ('Scheduled','Completed','Not Completed')
        where e.role = 'PMT'
          and e.active = true
        group by e.id, e.full_name, e.active, e.home_city, e.home_state, e.home_address, e.home_latitude, e.home_longitude, t.id, t.team_name
        order by e.full_name
        """
    )


def technician_assignment_summary(role, employee_field, team_field, work_type):
    return safe_query(
        f"""
        select
            e.id as employee_id,
            e.full_name as technician,
            e.active,
            e.home_city,
            e.home_state,
            e.home_address,
            e.home_latitude,
            e.home_longitude,
            t.id as team_id,
            t.team_name,
            count(distinct s.id) as assigned_stores,
            count(distinct case when si.work_type = :work_type and si.status = 'Scheduled' then si.store_id end) as scheduled_this_cycle
        from employees e
        left join teams t on t.team_name = e.full_name and t.team_type = :role and t.active = true
        left join stores s on s.{employee_field} = e.id and s.active = true
        left join schedule_items si on si.employee_id = e.id
             and si.store_id = s.id
             and si.work_type = :work_type
             and si.status in ('Scheduled','Completed','Not Completed','Skipped','Cancelled','Needs Rescheduled','Rescheduled')
        where e.role = :role
          and e.active = true
        group by e.id, e.full_name, e.active, e.home_city, e.home_state, e.home_address, e.home_latitude, e.home_longitude, t.id, t.team_name
        order by e.full_name
        """,
        {"role": role, "work_type": work_type},
    )


def ensure_technician_team(session, employee, role):
    team = session.query(Team).filter(Team.team_name == employee.full_name, Team.team_type == role).first() if employee else None
    if employee and not team:
        team = Team(team_name=employee.full_name, team_type=role, city=employee.home_city or "", state=employee.home_state or "", active=True)
        session.add(team)
        session.flush()
    elif team:
        team.active = True
    return team


def sync_technician_areas(role, employee_field, team_field):
    with session_scope() as session:
        employees = session.query(Employee).filter(Employee.role == role, Employee.active == True).order_by(Employee.full_name).all()
        touched = 0
        for employee in employees:
            stores = session.query(Store).filter(getattr(Store, employee_field) == employee.id, Store.active == True).all()
            if not stores:
                continue
            team = ensure_technician_team(session, employee, role)
            for store in stores:
                setattr(store, team_field, team.id)
            store_ids = sorted(int(store.id) for store in stores)
            area = session.query(MapArea).filter(MapArea.team_id == team.id, MapArea.area_type == role, MapArea.active == True).first()
            geometry = polygon_from_points(pd.DataFrame([{"latitude": store.latitude, "longitude": store.longitude} for store in stores]))
            if area:
                area.area_name = employee.full_name
                area.employee_id = employee.id
                area.assigned_store_ids = json.dumps(store_ids)
                area.geometry_json = geometry or area.geometry_json
                area.color = area.color or employee.color or stable_color(employee.full_name)
            else:
                session.add(
                    MapArea(
                        area_name=employee.full_name,
                        area_type=role,
                        team_id=team.id,
                        employee_id=employee.id,
                        assignment_type=GROUPS[role]["default_assignment"],
                        team_members=json.dumps([employee.id]),
                        home_base=", ".join([value for value in [employee.home_city, employee.home_state] if value]),
                        geometry_json=geometry or json.dumps({"type": "Polygon", "coordinates": [[]]}),
                        assigned_store_ids=json.dumps(store_ids),
                        color=employee.color or stable_color(employee.full_name),
                        active=True,
                    )
                )
            touched += 1
    log_action(f"{role.lower()} areas synced", "map_areas", description=f"{touched} {role} technician areas synced")
    return touched


def pmt_store_export(stores_df, employee_id=None, unassigned_only=False, include_distance=False, employees_df=None):
    df = stores_df.copy()
    if employee_id is not None:
        df = df[df["assigned_pmt_employee_id"] == int(employee_id)]
    if unassigned_only:
        df = df[df["assigned_pmt_employee_id"].isna()]
    if include_distance and employee_id is not None and employees_df is not None and not employees_df.empty:
        employee = employees_df[employees_df["employee_id"] == int(employee_id)]
        if not employee.empty and pd.notna(employee.iloc[0]["home_latitude"]) and pd.notna(employee.iloc[0]["home_longitude"]):
            home_lat = float(employee.iloc[0]["home_latitude"])
            home_lon = float(employee.iloc[0]["home_longitude"])
            df["Home Distance Miles"] = df.apply(
                lambda row: round(((float(row["latitude"]) - home_lat) ** 2 + (float(row["longitude"]) - home_lon) ** 2) ** 0.5 * 69, 1)
                if pd.notna(row["latitude"]) and pd.notna(row["longitude"]) else "",
                axis=1,
            )
    columns = [
        "store_number",
        "address",
        "city",
        "state",
        "latitude",
        "longitude",
        "pmt_person",
        "pmt_area",
        "notes",
    ]
    export = df[[col for col in columns if col in df.columns]].copy()
    export = export.rename(
        columns={
            "store_number": "Store Number",
            "address": "Address",
            "city": "City",
            "state": "State",
            "latitude": "Latitude",
            "longitude": "Longitude",
            "pmt_person": "Assigned PMT",
            "pmt_area": "PMT Area",
            "notes": "Notes",
        }
    )
    if "Home Distance Miles" in df.columns:
        export["Home Distance Miles"] = df["Home Distance Miles"]
    export["Work Group"] = "PMT"
    return export.sort_values(["Assigned PMT", "Store Number"], na_position="last") if not export.empty else export


def technician_store_export(stores_df, role, employee_field, person_column, area_column, employee_id=None, unassigned_only=False, include_distance=False, employees_df=None):
    df = stores_df.copy()
    if employee_id is not None:
        df = df[df[employee_field] == int(employee_id)]
    if unassigned_only:
        df = df[df[employee_field].isna()]
    if include_distance and employee_id is not None and employees_df is not None and not employees_df.empty:
        employee = employees_df[employees_df["employee_id"] == int(employee_id)]
        if not employee.empty and pd.notna(employee.iloc[0]["home_latitude"]) and pd.notna(employee.iloc[0]["home_longitude"]):
            home_lat = float(employee.iloc[0]["home_latitude"])
            home_lon = float(employee.iloc[0]["home_longitude"])
            df["Home/Base Distance Miles"] = df.apply(
                lambda row: round(((float(row["latitude"]) - home_lat) ** 2 + (float(row["longitude"]) - home_lon) ** 2) ** 0.5 * 69, 1)
                if pd.notna(row["latitude"]) and pd.notna(row["longitude"]) else "",
                axis=1,
            )
    export = df[[col for col in ["store_number", "address", "city", "state", "latitude", "longitude", person_column, area_column, "notes"] if col in df.columns]].copy()
    export = export.rename(
        columns={
            "store_number": "Store Number",
            "address": "Address",
            "city": "City",
            "state": "State",
            "latitude": "Latitude",
            "longitude": "Longitude",
            person_column: f"{role} Technician",
            area_column: f"{role} Area",
            "notes": "Notes",
        }
    )
    if "Home/Base Distance Miles" in df.columns:
        export["Home/Base Distance Miles"] = df["Home/Base Distance Miles"]
    export["Work Group"] = role
    tech_col = f"{role} Technician"
    return export.sort_values([tech_col, "Store Number"], na_position="last") if tech_col in export.columns and not export.empty else export


def group_assignment_export(stores_df, group, team_id=None, unassigned_only=False):
    df = stores_df.copy()
    config = group_config(group)
    if not config:
        return df.iloc[0:0].copy()
    if team_id is not None:
        df = df[df[config["team_field"]] == int(team_id)]
    if unassigned_only:
        df = df[df[config["team_field"]].isna()]
    label_column = {
        "Brand Enhancement": "brand_area",
        "PMT": "pmt_person",
        "Calibration": "calibration_area",
    }.get(group)
    columns = ["store_number", "address", "city", "state", "latitude", "longitude", label_column, "notes"]
    export = df[[col for col in columns if col and col in df.columns]].copy()
    export = export.rename(
        columns={
            "store_number": "Store Number",
            "address": "Address",
            "city": "City",
            "state": "State",
            "latitude": "Latitude",
            "longitude": "Longitude",
            "brand_area": "Assigned Brand Team",
            "pmt_person": "Assigned PMT",
            "calibration_area": "Assigned Calibration Team",
            "notes": "Notes",
        }
    )
    export["Work Group"] = group
    sort_col = "Assigned Brand Team" if group == "Brand Enhancement" else "Store Number"
    return export.sort_values([sort_col, "Store Number"], na_position="last") if sort_col in export.columns and not export.empty else export


def polygon_from_points(df):
    valid = df.dropna(subset=["latitude", "longitude"])
    if valid.empty:
        return None
    center_lat = float(valid["latitude"].mean())
    center_lon = float(valid["longitude"].mean())
    points = valid[["latitude", "longitude"]].drop_duplicates().to_dict("records")
    if len(points) < 3:
        lat_min, lat_max = float(valid["latitude"].min()), float(valid["latitude"].max())
        lon_min, lon_max = float(valid["longitude"].min()), float(valid["longitude"].max())
        pad = 0.05
        coords = [
            [lon_min - pad, lat_min - pad],
            [lon_max + pad, lat_min - pad],
            [lon_max + pad, lat_max + pad],
            [lon_min - pad, lat_max + pad],
            [lon_min - pad, lat_min - pad],
        ]
    else:
        ordered = sorted(points, key=lambda p: atan2(float(p["latitude"]) - center_lat, float(p["longitude"]) - center_lon))
        coords = [[float(p["longitude"]), float(p["latitude"])] for p in ordered]
        coords.append(coords[0])
    return json.dumps({"type": "Polygon", "coordinates": [coords]})


def team_store_counts(stores_df, group):
    config = group_config(group)
    if not config or stores_df.empty:
        return pd.DataFrame(columns=["team_id", "store_count"])
    counts = stores_df.dropna(subset=[config["team_field"]]).groupby(config["team_field"]).size().reset_index(name="store_count")
    counts = counts.rename(columns={config["team_field"]: "team_id"})
    counts["team_id"] = counts["team_id"].astype(int)
    return counts


def auto_assign(stores_df, selected_teams_df, group, method=None):
    config = group_config(group)
    if not config or stores_df.empty or selected_teams_df.empty:
        return pd.DataFrame()
    assignable = stores_df.dropna(subset=["latitude", "longitude"]).copy()
    team_count = len(selected_teams_df)

    team_centers = []
    for _, team in selected_teams_df.iterrows():
        profile_center, issue = team_anchor_center(team, stores_df)
        if issue:
            return pd.DataFrame()
        lat, lon = profile_center
        team_centers.append({"team_id": int(team["id"]), "team_name": team["team_name"], "lat": lat, "lon": lon, "count": 0})

    assignments = {}
    nearest_cache = {}
    for _, store in assignable.iterrows():
        distances = []
        for team in team_centers:
            distance = haversine_miles(float(store["latitude"]), float(store["longitude"]), team["lat"], team["lon"])
            distances.append((distance, team))
        distances = sorted(distances, key=lambda item: item[0])
        nearest_cache[int(store["id"])] = distances

    for store in assignable.to_dict("records"):
        distances = nearest_cache[int(store["id"])]
        chosen = distances[0][1]
        chosen["count"] += 1
        assignments[int(store["id"])] = {
            "team": chosen,
            "reason": "Nearest team city/state anchor",
            "locked": False,
        }

    base_size = len(assignable) // team_count
    remainder = len(assignable) % team_count
    natural_order = sorted(team_centers, key=lambda team: team["count"], reverse=True)
    team_quota = {
        team["team_id"]: base_size + (1 if index < remainder else 0)
        for index, team in enumerate(natural_order)
    }
    while True:
        overfull = {team["team_id"]: team for team in team_centers if team["count"] > team_quota[team["team_id"]]}
        underfull = {team["team_id"]: team for team in team_centers if team["count"] < team_quota[team["team_id"]]}
        if not overfull or not underfull:
            break
        best_move = None
        for store_id, assignment in assignments.items():
            distances = nearest_cache.get(store_id, [])
            if len(distances) < 2:
                continue
            nearest_distance, nearest_team = distances[0]
            next_distance, next_team = distances[1]
            current_team = assignment["team"]
            if current_team["team_id"] != nearest_team["team_id"]:
                continue
            if nearest_team["team_id"] not in overfull or next_team["team_id"] not in underfull:
                continue
            move_cost = next_distance - nearest_distance
            if best_move is None or move_cost < best_move["cost"]:
                best_move = {
                    "store_id": store_id,
                    "from_team": nearest_team,
                    "to_team": next_team,
                    "cost": move_cost,
                }
        if best_move is None:
            break
        best_move["from_team"]["count"] -= 1
        best_move["to_team"]["count"] += 1
        assignments[best_move["store_id"]] = {
            "team": best_move["to_team"],
            "reason": "Balanced to neighboring area",
            "locked": False,
        }

    rows = []
    for _, store in assignable.iterrows():
        assignment = assignments[int(store["id"])]
        row = store.to_dict()
        row["proposed_team_id"] = assignment["team"]["team_id"]
        row["proposed_team_name"] = assignment["team"]["team_name"]
        row["assignment_reason"] = assignment["reason"]
        rows.append(row)
    return pd.DataFrame(rows)


st.set_page_config(page_title="Areas and Maps", layout="wide")
apply_theme()
sidebar_nav()

if st.session_state.get("account_role") == "Manager" and st.session_state.get("manager_rollup_active"):
    page_header("Areas and Maps", "Manager roll-up view of store assignments across managed areas.")
    st.info("Read-only All Managed Users view. Select one managed person from the sidebar Viewing Workspace dropdown to open and edit that person's map assignments.")
    assignment_rollup = manager_rollup_query(
        st.session_state.get("user_id"),
        """
        select s.store_number, s.address, s.city, s.state, s.latitude, s.longitude,
               bt.team_name as brand_team,
               p.full_name as pmt_technician,
               c.full_name as calibration_technician
        from stores s
        left join teams bt on bt.id = s.assigned_brand_team_id
        left join employees p on p.id = s.assigned_pmt_employee_id
        left join employees c on c.id = s.assigned_calibration_employee_id
        where s.active = 1
        order by s.store_number
        """,
    )
    if assignment_rollup.empty:
        st.warning("No managed assignment data was found.")
    else:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Managed Areas", assignment_rollup["Managed Area"].nunique())
        c2.metric("Stores", len(assignment_rollup))
        c3.metric("PMT Assigned", int(assignment_rollup["pmt_technician"].fillna("").astype(str).str.strip().ne("").sum()))
        c4.metric("Calibration Assigned", int(assignment_rollup["calibration_technician"].fillna("").astype(str).str.strip().ne("").sum()))
        st.subheader("Managed User Store Map")
        st.caption("This read-only map shows where all claimed users' stores are located. Colors are grouped by managed user; use the map controls to zoom into each person's area.")
        work_group = st.radio("Work Group", ["Brand Enhancement", "PMT", "Calibration"], horizontal=True)
        f1, f2, f3 = st.columns(3)
        owner_filter = f1.selectbox("Owner / Managed User", ["All"] + sorted(assignment_rollup["Managed Area"].dropna().unique().tolist()))
        city_filter = f2.selectbox("City", ["All"] + sorted([value for value in assignment_rollup["city"].fillna("").astype(str).unique().tolist() if value.strip()]))
        assignment_filter = f3.selectbox("Assignment Status", ["All", "Assigned", "Unassigned", "Missing Coordinates"])
        filtered_rollup = assignment_rollup.copy()
        if owner_filter != "All":
            filtered_rollup = filtered_rollup[filtered_rollup["Managed Area"] == owner_filter]
        if city_filter != "All":
            filtered_rollup = filtered_rollup[filtered_rollup["city"].fillna("").astype(str) == city_filter]
        if work_group == "Brand Enhancement":
            cols = ["Managed Area", "store_number", "city", "state", "brand_team", "latitude", "longitude"]
            assigned_col = "brand_team"
        elif work_group == "PMT":
            cols = ["Managed Area", "store_number", "city", "state", "pmt_technician", "latitude", "longitude"]
            assigned_col = "pmt_technician"
        else:
            cols = ["Managed Area", "store_number", "city", "state", "calibration_technician", "latitude", "longitude"]
            assigned_col = "calibration_technician"
        if assignment_filter == "Assigned":
            filtered_rollup = filtered_rollup[filtered_rollup[assigned_col].fillna("").astype(str).str.strip().ne("")]
        elif assignment_filter == "Unassigned":
            filtered_rollup = filtered_rollup[filtered_rollup[assigned_col].fillna("").astype(str).str.strip().eq("")]
        elif assignment_filter == "Missing Coordinates":
            filtered_rollup = filtered_rollup[filtered_rollup["latitude"].isna() | filtered_rollup["longitude"].isna()]
        rollup_map = render_manager_rollup_map(
            filtered_rollup,
            key=f"manager_rollup_map_{work_group}_{owner_filter}_{city_filter}_{assignment_filter}",
        )
        if rollup_map:
            st.download_button("Export Managed User Map", data=map_html(rollup_map), file_name="manager_rollup_store_map.html")
        st.subheader("Filtered Assignment Table")
        cols = [column for column in ["Roll-Up Manager"] + cols if column in filtered_rollup.columns]
        st.dataframe(filtered_rollup[cols], use_container_width=True, hide_index=True)
        e1, e2 = st.columns(2)
        e1.download_button("Export Filtered Assignments to Excel", data=excel_bytes(filtered_rollup[cols]), file_name="manager_rollup_assignments.xlsx", disabled=filtered_rollup.empty)
        e2.download_button("Export Filtered Assignments to CSV", data=csv_bytes(filtered_rollup[cols]), file_name="manager_rollup_assignments.csv", disabled=filtered_rollup.empty)
        st.info("Assignment editing is available when viewing a specific workspace. Select a managed user from the sidebar Viewing Workspace dropdown to edit assignments.")
    st.stop()

ensure_database_or_stop()
page_header(
    "Areas and Maps",
    "View and manage store assignments by work group. Brand Enhancement, PMT, and Calibration assignments are separate layers on the same store list.",
)

team_df = teams()
emp_df = active_employees()
stores_df = stores_query()

st.markdown(
    """
    <div class="asm-panel">
    <strong>Use this page in order:</strong> pick a work group, review the area list, create or edit an area, then save assignments.
    Brand Enhancement, PMT, and Calibration assignments are separate layers, so the same store can belong to one area in each group.
    </div>
    """,
    unsafe_allow_html=True,
)
st.page_link("pages/3_Stores.py", label="Upload / Manage Store List")

control_cols = st.columns([0.25, 0.25, 0.25, 0.25])
view_mode = control_cols[0].selectbox("Select Work Group View", ["All Stores Overview", "Brand Enhancement", "PMT", "Calibration"])
selected_group = None if view_mode == "All Stores Overview" else view_mode
config = group_config(selected_group)
if selected_group:
    group_teams = team_df[team_df["team_type"].isin([selected_group, "Other"])] if not team_df.empty else team_df
    current_area_id = control_cols[1].selectbox(
        "Selected Team / Area",
        [None] + group_teams["id"].tolist() if not group_teams.empty else [None],
        format_func=lambda x: "No area selected" if x is None else group_teams.set_index("id").loc[x, "team_name"],
    )
    task_options = ["View", "Create Area", "Edit Selected Area", "Auto Assign Stores"] if selected_group == "Brand Enhancement" else ["View", "Edit Assignments"]
else:
    group_teams = pd.DataFrame()
    current_area_id = None
    control_cols[1].selectbox("Selected Team / Area", ["Overview only"], disabled=True)
    task_options = ["View"]
task_index = task_options.index(st.session_state.get("map_task", "View")) if st.session_state.get("map_task", "View") in task_options else 0
map_task = control_cols[2].selectbox("Task", task_options, index=task_index)
show_unassigned_only = control_cols[3].checkbox("Only unassigned for this group", value=False, disabled=selected_group is None)

areas_df = active_areas(None if view_mode == "All Stores Overview" else selected_group)
visible_stores = stores_df.copy()
if view_mode != "All Stores Overview" and config:
    if show_unassigned_only:
        visible_stores = visible_stores[visible_stores[config["team_field"]].isna()]
    elif current_area_id:
        visible_stores = visible_stores[visible_stores[config["team_field"]] == current_area_id]
    else:
        visible_stores = visible_stores[visible_stores[config["team_field"]].notna()]

if view_mode == "All Stores Overview":
    st.subheader("All Stores Overview")
    o1, o2, o3, o4 = st.columns(4)
    o1.metric("Active Stores", len(stores_df))
    o2.metric("Brand Assigned", int(stores_df["assigned_brand_team_id"].notna().sum()) if "assigned_brand_team_id" in stores_df.columns else 0)
    o3.metric("PMT Assigned", int(stores_df["assigned_pmt_employee_id"].notna().sum()) if "assigned_pmt_employee_id" in stores_df.columns else 0)
    o4.metric("Calibration Assigned", int(stores_df["assigned_calibration_team_id"].notna().sum()) if "assigned_calibration_team_id" in stores_df.columns else 0)
    overview_map, _ = render_area_manager_map(
        visible_stores,
        pd.DataFrame(),
        None,
        selected_team_id=None,
        selected_ids=set(),
        enable_draw=False,
        key="all_stores_overview_map",
        teams_df=team_df,
        team_anchor_stores_df=stores_df,
    )
    if overview_map:
        st.download_button("Export Overview Map", data=map_html(overview_map), file_name="all_stores_overview_map.html")
    overview_export = stores_df[
        [
            "store_number",
            "address",
            "city",
            "state",
            "latitude",
            "longitude",
            "brand_area",
            "pmt_person",
            "calibration_area",
            "notes",
        ]
    ].rename(
        columns={
            "store_number": "Store Number",
            "address": "Address",
            "city": "City",
            "state": "State",
            "latitude": "Latitude",
            "longitude": "Longitude",
            "brand_area": "Assigned Brand Team",
            "pmt_person": "Assigned PMT",
            "calibration_area": "Assigned Calibration Team",
            "notes": "Notes",
        }
    )
    st.download_button("Export All Store Assignments", data=excel_bytes(overview_export), file_name="all_store_assignments.xlsx")
    st.stop()

if selected_group in ("PMT", "Calibration"):
    tech_config = {
        "PMT": {
            "employee_field": "assigned_pmt_employee_id",
            "team_field": "assigned_pmt_team_id",
            "person_column": "pmt_person",
            "area_column": "pmt_area",
            "work_type": "PMT",
            "label": "PMT",
        },
        "Calibration": {
            "employee_field": "assigned_calibration_employee_id",
            "team_field": "assigned_calibration_team_id",
            "person_column": "calibration_person",
            "area_column": "calibration_area",
            "work_type": "Calibration",
            "label": "Calibration",
        },
    }[selected_group]
    tech_summary = technician_assignment_summary(selected_group, tech_config["employee_field"], tech_config["team_field"], tech_config["work_type"])
    active_tech_count = len(tech_summary)
    assigned_count = int(stores_df[tech_config["employee_field"]].notna().sum()) if tech_config["employee_field"] in stores_df.columns else 0
    total_stores = len(stores_df)
    unassigned_count = total_stores - assigned_count
    avg_count = round(assigned_count / active_tech_count) if active_tech_count else 0
    missing_home_address = int(tech_summary["home_address"].fillna("").eq("").sum()) if not tech_summary.empty else 0
    missing_home_coords = int(tech_summary[["home_latitude", "home_longitude"]].isna().any(axis=1).sum()) if not tech_summary.empty else 0
    stores_missing_coords = int(stores_df[["latitude", "longitude"]].isna().any(axis=1).sum()) if not stores_df.empty else 0
    if not tech_summary.empty:
        largest_row = tech_summary.sort_values("assigned_stores", ascending=False).iloc[0]
        smallest_row = tech_summary.sort_values("assigned_stores", ascending=True).iloc[0]
        largest_label = str(largest_row["technician"])
        largest_count = int(largest_row["assigned_stores"])
        smallest_label = str(smallest_row["technician"])
        smallest_count = int(smallest_row["assigned_stores"])
    else:
        largest_label = "None"
        largest_count = 0
        smallest_label = "None"
        smallest_count = 0

    st.subheader(f"{selected_group} Assignment Summary")
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Total Active Stores", total_stores)
    p2.metric(f"{selected_group} Assigned Stores", assigned_count)
    p3.metric(f"{selected_group} Unassigned Stores", max(unassigned_count, 0))
    p4.metric(f"Active {selected_group} Techs", active_tech_count)
    p5, p6, p7 = st.columns(3)
    p5.metric(f"Average Stores / {selected_group} Tech", avg_count)
    p6.metric(f"Most Stores", largest_count, delta=largest_label, delta_color="off")
    p7.metric(f"Fewest Stores", smallest_count, delta=smallest_label, delta_color="off")
    p8, p9, p10 = st.columns(3)
    p8.metric(f"{selected_group} Techs Missing Home Address", missing_home_address)
    p9.metric(f"{selected_group} Techs Missing Coordinates", missing_home_coords)
    p10.metric("Stores Missing Coordinates", stores_missing_coords)
    coverage = geographic_coverage_summary(stores_df, selected_group)
    if not coverage.empty:
        st.subheader(f"{selected_group} Geographic Coverage Ranking")
        st.caption("Approximate square miles are based on the outer north/south/east/west spread of each assigned store group. Larger coverage usually means more drive time risk.")
        st.dataframe(coverage, use_container_width=True, hide_index=True)
        st.download_button(
            f"Export {selected_group} Geographic Coverage",
            data=excel_bytes(coverage),
            file_name=f"{selected_group.lower()}_geographic_coverage.xlsx",
        )
    st.warning(f"You are editing {selected_group} assignments. This will not change Brand Enhancement or the other technician assignment layer.")

    sync_cols = st.columns([0.35, 0.65])
    if sync_cols[0].button(f"Sync {selected_group} Assignments to Areas", type="secondary"):
        synced = sync_technician_areas(selected_group, tech_config["employee_field"], tech_config["team_field"])
        st.success(f"Synced {synced} {selected_group} technician area(s).")
        st.rerun()
    sync_cols[1].download_button(
        f"Export All {selected_group} Assignments",
        data=excel_bytes(technician_store_export(stores_df, selected_group, tech_config["employee_field"], tech_config["person_column"], tech_config["area_column"])),
        file_name=f"{selected_group.lower()}_store_assignments.xlsx",
        disabled=stores_df.empty,
    )
    smart_assignment_upload_panel(
        selected_group,
        employee_field=tech_config["employee_field"],
        team_field=tech_config["team_field"],
        use_employee=True,
    )

    st.subheader(f"{selected_group} Technician Assignments")
    if tech_summary.empty:
        st.info(f"No active {selected_group} technicians found. Add {selected_group} employees on the Employees page.")
    else:
        tech_table = tech_summary.copy()
        tech_table["active_status"] = tech_table["active"].apply(lambda value: "Active" if value else "Inactive")
        tech_table["home_city_state"] = tech_table.apply(lambda row: ", ".join([value for value in [row.get("home_city"), row.get("home_state")] if value]), axis=1)
        tech_table["unscheduled_stores"] = (tech_table["assigned_stores"].fillna(0) - tech_table["scheduled_this_cycle"].fillna(0)).clip(lower=0).astype(int)
        header = st.columns([0.24, 0.10, 0.16, 0.12, 0.12, 0.12, 0.07, 0.07])
        for col, label in zip(header, [f"{selected_group} Technician", "Status", "Home/Base City / State", "Assigned Stores", "Scheduled This Cycle", "Unscheduled Stores", "View", "Export"]):
            col.markdown(f"**{label}**")
        for _, tech in tech_table.iterrows():
            cols = st.columns([0.24, 0.10, 0.16, 0.12, 0.12, 0.12, 0.07, 0.07])
            cols[0].write(tech["technician"])
            cols[1].write(tech["active_status"])
            cols[2].write(tech["home_city_state"])
            cols[3].write(int(tech["assigned_stores"] or 0))
            cols[4].write(int(tech["scheduled_this_cycle"] or 0))
            cols[5].write(int(tech["unscheduled_stores"] or 0))
            if cols[6].button("View", key=f"{selected_group}_view_{tech['employee_id']}"):
                st.session_state[f"{selected_group}_map_employee_id"] = int(tech["employee_id"])
                st.rerun()
            cols[7].download_button(
                "Export",
                data=excel_bytes(technician_store_export(stores_df, selected_group, tech_config["employee_field"], tech_config["person_column"], tech_config["area_column"], int(tech["employee_id"]), include_distance=True, employees_df=tech_summary)),
                file_name=f"{selected_group.lower()}_{str(tech['technician']).replace(' ', '_').lower()}_stores.xlsx",
                key=f"{selected_group}_export_{tech['employee_id']}",
            )

    st.subheader(f"{selected_group} Map")
    tech_filter_options = [None] + tech_summary["employee_id"].tolist() if not tech_summary.empty else [None]
    default_tech = st.session_state.get(f"{selected_group}_map_employee_id")
    default_index = tech_filter_options.index(default_tech) if default_tech in tech_filter_options else 0
    map_cols = st.columns(3)
    selected_tech_employee = map_cols[0].selectbox(
        f"Show {selected_group} Tech",
        tech_filter_options,
        index=default_index,
        format_func=lambda value: f"All {selected_group} Techs" if value is None else tech_summary.set_index("employee_id").loc[value, "technician"],
        key=f"{selected_group}_map_show_employee",
    )
    show_unassigned_tech = map_cols[1].checkbox(f"Show unassigned {selected_group} stores", value=True)
    search_store = map_cols[2].text_input("Search store number", key=f"{selected_group}_search_store")
    tech_visible = stores_df.copy()
    if selected_tech_employee is not None:
        tech_visible = tech_visible[tech_visible[tech_config["employee_field"]] == int(selected_tech_employee)]
    elif not show_unassigned_tech:
        tech_visible = tech_visible[tech_visible[tech_config["employee_field"]].notna()]
    if search_store.strip():
        tech_visible = tech_visible[tech_visible["store_number"].astype(str).str.contains(search_store.strip(), case=False, na=False)]
    tech_map, tech_map_data = render_area_manager_map(
        tech_visible,
        pd.DataFrame(),
        selected_group,
        selected_team_id=None,
        selected_ids=set(),
        enable_draw=True,
        key=f"{selected_group}_assignment_map_{selected_tech_employee or 'all'}_{show_unassigned_tech}_{search_store}",
    )
    if tech_map:
        st.download_button(f"Export {selected_group} Map", data=map_html(tech_map), file_name=f"{selected_group.lower()}_assignment_map.html")

    st.subheader(f"{selected_group} Map-Based Assignment Editing")
    drawings = tech_map_data.get("all_drawings") if tech_map_data else []
    draw_selected = stores_within_drawings(tech_visible, drawings, close_lines_as_areas=True) if drawings else pd.DataFrame()
    map_selected_ids = draw_selected["id"].tolist() if not draw_selected.empty else []
    if not draw_selected.empty:
        st.metric("Stores inside current drawing", len(draw_selected))
        st.dataframe(draw_selected[["id", "store_number", "address", "city", "state", tech_config["person_column"]]], use_container_width=True, hide_index=True)
    else:
        st.info("Draw a polygon or rectangle on the map to select stores for bulk assignment.")

    st.subheader(f"{selected_group} Manual Assignment Editing")
    st.caption(f"Select stores by drawing on the map or with the dropdown, then assign, move, or remove {selected_group} assignments.")
    edit_source = st.radio("Store list", ["All stores", f"Unassigned {selected_group} stores", f"Selected {selected_group} stores"], horizontal=True, key=f"{selected_group}_edit_source")
    edit_df = stores_df.copy()
    if edit_source == f"Unassigned {selected_group} stores":
        edit_df = edit_df[edit_df[tech_config["employee_field"]].isna()]
    elif edit_source == f"Selected {selected_group} stores" and selected_tech_employee is not None:
        edit_df = edit_df[edit_df[tech_config["employee_field"]] == int(selected_tech_employee)]
    store_choices = edit_df["id"].tolist() if not edit_df.empty else []
    manual_selected_store_ids = st.multiselect(
        "Additional stores to update",
        store_choices,
        format_func=lambda value: f"{edit_df.set_index('id').loc[value, 'store_number']} - {edit_df.set_index('id').loc[value, 'city']} ({edit_df.set_index('id').loc[value, tech_config['person_column']] or 'Unassigned'})",
        key=f"{selected_group}_manual_store_ids",
    )
    selected_store_ids = sorted(set(map_selected_ids + manual_selected_store_ids))
    st.caption(f"Selected stores to update: {len(selected_store_ids)}")
    target_tech = st.selectbox(
        f"Target {selected_group} Technician",
        [None] + tech_summary["employee_id"].tolist() if not tech_summary.empty else [None],
        format_func=lambda value: f"Select {selected_group} Technician" if value is None else tech_summary.set_index("employee_id").loc[value, "technician"],
        key=f"{selected_group}_target_tech",
    )
    edit_cols = st.columns(3)
    if edit_cols[0].button(f"Assign Selected Stores to {selected_group}", disabled=not selected_store_ids or target_tech is None, type="primary"):
        with session_scope() as session:
            employee = session.get(Employee, int(target_tech))
            team = ensure_technician_team(session, employee, selected_group)
            for store_id in selected_store_ids:
                store = session.get(Store, int(store_id))
                if store:
                    setattr(store, tech_config["employee_field"], int(target_tech))
                    setattr(store, tech_config["team_field"], int(team.id) if team else None)
        sync_technician_areas(selected_group, tech_config["employee_field"], tech_config["team_field"])
        st.success(f"Updated {len(selected_store_ids)} {selected_group} assignment(s).")
        st.rerun()
    if edit_cols[1].button(f"Remove {selected_group} From Selected Stores", disabled=not selected_store_ids, type="secondary"):
        with session_scope() as session:
            for store_id in selected_store_ids:
                store = session.get(Store, int(store_id))
                if store:
                    setattr(store, tech_config["employee_field"], None)
                    setattr(store, tech_config["team_field"], None)
        sync_technician_areas(selected_group, tech_config["employee_field"], tech_config["team_field"])
        st.success(f"Removed {selected_group} assignment from {len(selected_store_ids)} store(s).")
        st.rerun()
    edit_cols[2].download_button(
        f"Export {selected_group} Unassigned Stores",
        data=excel_bytes(technician_store_export(stores_df, selected_group, tech_config["employee_field"], tech_config["person_column"], tech_config["area_column"], unassigned_only=True)),
        file_name=f"{selected_group.lower()}_unassigned_stores.xlsx",
    )
    st.stop()

if selected_group == "Brand Enhancement":
    st.warning("You are editing Brand Enhancement assignments. This will not change PMT assignments.")
    be_export_cols = st.columns(3)
    be_export_cols[0].download_button(
        "Export All Brand Enhancement Assignments",
        data=excel_bytes(group_assignment_export(stores_df, "Brand Enhancement")),
        file_name="brand_enhancement_assignments.xlsx",
    )
    be_export_cols[1].download_button(
        "Export Selected Brand Area",
        data=excel_bytes(group_assignment_export(stores_df, "Brand Enhancement", current_area_id)) if current_area_id else excel_bytes(pd.DataFrame()),
        file_name="selected_brand_area_stores.xlsx",
        disabled=current_area_id is None,
    )
    be_export_cols[2].download_button(
        "Export Unassigned Brand Stores",
        data=excel_bytes(group_assignment_export(stores_df, "Brand Enhancement", unassigned_only=True)),
        file_name="unassigned_brand_enhancement_stores.xlsx",
    )
    smart_assignment_upload_panel(
        "Brand Enhancement",
        team_field=GROUPS["Brand Enhancement"]["team_field"],
        use_employee=False,
    )

counts = team_store_counts(stores_df, selected_group)
assigned_count = int(counts["store_count"].sum()) if not counts.empty else 0
total_stores = len(stores_df)
unassigned_count = total_stores - assigned_count if config else 0
team_count = len(group_teams) if not group_teams.empty else 0
avg_count = round(assigned_count / team_count) if team_count else 0
largest = "None"
smallest = "None"
largest_count = 0
smallest_count = 0
if not counts.empty and not group_teams.empty:
    named_counts = counts.merge(group_teams[["id", "team_name"]], left_on="team_id", right_on="id", how="left")
    largest_row = named_counts.sort_values("store_count", ascending=False).iloc[0]
    smallest_row = named_counts.sort_values("store_count", ascending=True).iloc[0]
    largest = str(largest_row["team_name"])
    smallest = str(smallest_row["team_name"])
    largest_count = int(largest_row["store_count"])
    smallest_count = int(smallest_row["store_count"])

st.subheader(f"{selected_group} Summary")
s1, s2, s3, s4, s5 = st.columns(5)
s1.metric("Total Stores", total_stores)
s2.metric("Assigned", assigned_count)
s3.metric("Unassigned", max(unassigned_count, 0))
s4.metric("Teams / Areas", team_count)
s5.metric("Average", avg_count)
s6, s7 = st.columns(2)
s6.metric("Largest Area", largest_count, delta=largest, delta_color="off")
s7.metric("Smallest Area", smallest_count, delta=smallest, delta_color="off")
coverage = geographic_coverage_summary(stores_df, selected_group)
if not coverage.empty:
    st.subheader(f"{selected_group} Geographic Coverage Ranking")
    st.caption("Approximate square miles are based on the outer north/south/east/west spread of each assigned store group. Larger coverage usually means more drive time risk.")
    st.dataframe(coverage, use_container_width=True, hide_index=True)
    st.download_button(
        f"Export {selected_group} Geographic Coverage",
        data=excel_bytes(coverage),
        file_name=f"{selected_group.lower()}_geographic_coverage.xlsx",
    )
if selected_group == "PMT":
    st.caption("PMT upload assignments are synced into PMT technician areas so they can be viewed, edited, moved, and exported here.")

st.subheader("Team / Area Manager")
if group_teams.empty:
    st.info("No teams exist for this group yet. Create one below.")
else:
    count_lookup = dict(zip(counts["team_id"], counts["store_count"])) if not counts.empty else {}
    header = st.columns([0.28, 0.14, 0.14, 0.11, 0.11, 0.11, 0.11])
    header[0].markdown("**Area**")
    header[1].markdown("**Stores**")
    header[2].markdown("**City / State**")
    header[3].markdown("**View**")
    header[4].markdown("**Edit**")
    header[5].markdown("**Rename**")
    header[6].markdown("**Delete**")
    for _, team in group_teams.iterrows():
        cols = st.columns([0.28, 0.14, 0.14, 0.11, 0.11, 0.11, 0.11])
        cols[0].write(team["team_name"])
        cols[1].write(int(count_lookup.get(int(team["id"]), 0)))
        cols[2].write(f"{team.get('city') or ''}, {team.get('state') or ''}".strip(" ,") or "Missing")
        if cols[3].button("View", key=f"view_team_{team['id']}"):
            st.session_state["map_selected_team"] = int(team["id"])
            st.rerun()
        if cols[4].button("Edit", key=f"edit_team_{team['id']}"):
            st.session_state["map_selected_team"] = int(team["id"])
            st.session_state["map_task"] = "Edit Selected Area"
            st.rerun()
        if cols[5].button("Rename", key=f"rename_team_{team['id']}"):
            st.session_state["rename_team_id"] = int(team["id"])
        if cols[6].button("Delete", key=f"delete_team_{team['id']}"):
            st.session_state["delete_team_id"] = int(team["id"])
        team_stores = stores_for_team(stores_df, selected_group, int(team["id"]))
        cols[0].download_button("Export Stores", data=excel_bytes(team_stores), file_name=f"{team['team_name']}_stores.xlsx", key=f"export_team_{team['id']}")

if st.session_state.get("rename_team_id"):
    rename_id = st.session_state["rename_team_id"]
    team_lookup = team_df.set_index("id")
    old_name = team_lookup.loc[rename_id, "team_name"]
    with st.form("rename_area_form"):
        new_name = st.text_input("New area name", value=old_name)
        c1, c2 = st.columns([0.7, 0.3])
        new_city = c1.text_input("Area city", value=str(team_lookup.loc[rename_id, "city"] or ""))
        new_state = c2.text_input("Area state", value=str(team_lookup.loc[rename_id, "state"] or "").upper(), max_chars=2)
        submitted = st.form_submit_button("Save Area")
    if submitted and new_name.strip():
        with session_scope() as session:
            team = session.get(Team, int(rename_id))
            if team:
                team.team_name = new_name.strip()
                team.city = new_city.strip()
                team.state = new_state.strip().upper()
        st.session_state.pop("rename_team_id", None)
        st.success("Area updated.")
        st.rerun()

if st.session_state.get("delete_team_id"):
    delete_id = st.session_state["delete_team_id"]
    delete_name = team_df.set_index("id").loc[delete_id, "team_name"]
    confirm = st.text_input(f"Type DELETE to remove {delete_name}", key="confirm_delete_area")
    if st.button("Delete Area and Clear Assignments", disabled=confirm.strip().upper() != "DELETE"):
        with session_scope() as session:
            team = session.get(Team, int(delete_id))
            if team:
                team.active = False
            for store in session.query(Store).all():
                if config and getattr(store, config["team_field"]) == delete_id:
                    clear_store_group(store, selected_group)
            for area in session.query(MapArea).filter(MapArea.team_id == delete_id, MapArea.area_type == selected_group).all():
                area.active = False
        st.session_state.pop("delete_team_id", None)
        st.success("Area deleted and assignments cleared.")
        st.rerun()

st.divider()
st.subheader("Create New Area")
c1, c2, c3, c4 = st.columns(4)
new_area_group = c1.selectbox("Group", ["Brand Enhancement", "PMT", "Calibration"], index=["Brand Enhancement", "PMT", "Calibration"].index(selected_group) if selected_group in GROUPS else 0)
new_area_name = c2.text_input("Area Name", placeholder="Dallas Brand Enhancement")
tech_options = [None] + emp_df["id"].tolist() if not emp_df.empty else [None]
tech_1 = c3.selectbox("Technician 1", tech_options, format_func=lambda x: "None" if x is None else emp_df.set_index("id").loc[x, "full_name"], key="new_area_tech_1")
tech_2 = c4.selectbox("Technician 2 optional", tech_options, format_func=lambda x: "None" if x is None else emp_df.set_index("id").loc[x, "full_name"], key="new_area_tech_2")
c5, c6, c7, c8 = st.columns([0.35, 0.15, 0.25, 0.25])
area_city = c5.text_input("Area city", placeholder="Dallas")
area_state = c6.text_input("State", placeholder="TX", max_chars=2)
home_base = c7.text_input("Home Base / Starting Address optional", placeholder="City, ST")
area_color = c8.color_picker("Color", value=stable_color(new_area_name or new_area_group))
if st.button("Create Area", type="primary", disabled=not new_area_name.strip() or not area_city.strip() or len(area_state.strip()) != 2):
    with session_scope() as session:
        existing = session.query(Team).filter(Team.team_name == new_area_name.strip()).first()
        if existing:
            existing.active = True
            existing.team_type = new_area_group
            existing.city = area_city.strip()
            existing.state = area_state.strip().upper()
            team_id = existing.id
        else:
            team = Team(team_name=new_area_name.strip(), team_type=new_area_group, city=area_city.strip(), state=area_state.strip().upper(), active=True)
            session.add(team)
            session.flush()
            team_id = team.id
        session.add(
            MapArea(
                area_name=new_area_name.strip(),
                area_type=new_area_group,
                team_id=team_id,
                employee_id=int(tech_1) if tech_1 else None,
                assignment_type=GROUPS[new_area_group]["default_assignment"],
                team_members=json.dumps([value for value in [tech_1, tech_2] if value]),
                home_base=home_base,
                geometry_json=json.dumps({"type": "Polygon", "coordinates": [[]]}),
                assigned_store_ids=json.dumps([]),
                color=area_color,
                active=True,
            )
        )
    st.success("Area created. Draw its boundary on the map, then save the selected stores.")
    st.rerun()

selected_team_id = current_area_id or st.session_state.get("map_selected_team")
selected_store_ids = set()
if selected_team_id and config:
    selected_store_ids = set(stores_for_team(stores_df, selected_group, int(selected_team_id))["id"].tolist())

st.divider()
st.subheader("Map and Area Editing")
st.caption("Draw a polygon or rectangle to select stores. Orange dots are inside the current drawing. Red dots are assigned to another area in the same group.")
map_areas = active_areas(None if view_mode == "All Stores" else selected_group)
fmap, map_data = render_area_manager_map(
    visible_stores,
    map_areas,
    selected_group,
    selected_team_id=int(selected_team_id) if selected_team_id else None,
    selected_ids=selected_store_ids,
    enable_draw=map_task in ("Create Area", "Edit Selected Area"),
    key=f"area_manager_{selected_group}_{map_task}_{selected_team_id or 'none'}",
    teams_df=group_teams,
    team_anchor_stores_df=stores_df,
)
if fmap:
    st.download_button("Export Map", data=map_html(fmap), file_name="store_area_map.html")

drawings = map_data.get("all_drawings") if map_data else []
draw_selected = stores_within_drawings(visible_stores, drawings, close_lines_as_areas=True) if drawings else pd.DataFrame()
if not draw_selected.empty:
    selected_store_ids = set(draw_selected["id"].tolist())
    st.metric("Stores inside current drawing", len(draw_selected))
    if config:
        moved = draw_selected[draw_selected[config["team_field"]].notna() & (draw_selected[config["team_field"]] != selected_team_id)]
        if not moved.empty:
            st.warning(f"{len(moved)} stores are already assigned to another {selected_group} area. Saving will move them if you allow overlap/move.")
    st.dataframe(draw_selected[["id", "store_number", "address", "city", "state"]], use_container_width=True, hide_index=True)

a1, a2, a3 = st.columns(3)
allow_move = a1.checkbox("Allow moving stores from another area in this group", value=False)
store_options = visible_stores["id"].tolist() if not visible_stores.empty else []
manual_store = a2.selectbox("Manual store add/remove", store_options, format_func=lambda x: f"{visible_stores.set_index('id').loc[x, 'store_number']} - {visible_stores.set_index('id').loc[x, 'city']}" if store_options else "", key="manual_store")
selected_target_team = a3.selectbox("Target area", [None] + group_teams["id"].tolist() if not group_teams.empty else [None], format_func=lambda x: "Select area" if x is None else group_teams.set_index("id").loc[x, "team_name"], key="target_area")

b1, b2, b3 = st.columns(3)
if b1.button("Save Drawn Stores to Selected Area", type="primary", disabled=not selected_target_team or not selected_store_ids):
    with session_scope() as session:
        target_employee_id = pmt_employee_for_team(session, selected_target_team) if selected_group == "PMT" else (tech_1 if selected_group != "Brand Enhancement" else None)
        for store_id in selected_store_ids:
            store = session.get(Store, int(store_id))
            current = getattr(store, config["team_field"]) if config else None
            if current and current != selected_target_team and not allow_move:
                continue
            assign_store_to_group(store, selected_group, selected_target_team, target_employee_id)
        geometry = drawing_to_geometry_json(drawings[-1]) if drawings else polygon_from_points(stores_df[stores_df["id"].isin(selected_store_ids)])
        area = session.query(MapArea).filter(MapArea.team_id == int(selected_target_team), MapArea.area_type == selected_group, MapArea.active == True).first()
        if area:
            area.geometry_json = geometry or area.geometry_json
            area.assigned_store_ids = json.dumps(sorted([int(value) for value in selected_store_ids]))
            area.color = area.color or stable_color(str(selected_target_team))
            if selected_group == "PMT" and target_employee_id:
                area.employee_id = int(target_employee_id)
        else:
            team_name = group_teams.set_index("id").loc[selected_target_team, "team_name"]
            session.add(
                MapArea(
                    area_name=team_name,
                    area_type=selected_group,
                    team_id=int(selected_target_team),
                    employee_id=int(target_employee_id) if target_employee_id else None,
                    assignment_type=GROUPS[selected_group]["default_assignment"],
                    geometry_json=geometry or json.dumps({"type": "Polygon", "coordinates": [[]]}),
                    assigned_store_ids=json.dumps(sorted([int(value) for value in selected_store_ids])),
                    color=stable_color(team_name),
                    active=True,
                )
            )
    log_action("stores assigned from map", "stores", description=f"{len(selected_store_ids)} assigned to {selected_group} area {selected_target_team}")
    st.success("Assignments saved.")
    st.rerun()

if b2.button("Assign Manual Store", disabled=not manual_store or not selected_target_team):
    with session_scope() as session:
        store = session.get(Store, int(manual_store))
        target_employee_id = pmt_employee_for_team(session, selected_target_team) if selected_group == "PMT" else None
        assign_store_to_group(store, selected_group, selected_target_team, target_employee_id)
    st.success("Store assigned.")
    st.rerun()

if b3.button("Remove Manual Store", disabled=not manual_store):
    with session_scope() as session:
        store = session.get(Store, int(manual_store))
        clear_store_group(store, selected_group)
    st.success("Store removed from this group assignment.")
    st.rerun()

st.divider()
st.subheader("Auto Assign Stores")
auto_cols = st.columns([0.50, 0.50])
auto_group = auto_cols[0].selectbox("Auto assign group", ["Brand Enhancement", "PMT", "Calibration"], index=["Brand Enhancement", "PMT", "Calibration"].index(selected_group) if selected_group in GROUPS else 0)
auto_teams = team_df[team_df["team_type"].isin([auto_group, "Other"])] if not team_df.empty else team_df
included_team_ids = auto_cols[1].multiselect("Teams to include", auto_teams["id"].tolist() if not auto_teams.empty else [], default=auto_teams["id"].tolist() if not auto_teams.empty else [], format_func=lambda x: auto_teams.set_index("id").loc[x, "team_name"] if not auto_teams.empty else "")
selected_auto_teams = auto_teams[auto_teams["id"].isin(included_team_ids)] if not auto_teams.empty else auto_teams
anchor_issues = auto_assign_anchor_issues(selected_auto_teams, stores_df)
st.caption("Auto Assign starts each store at the nearest team city/state anchor, then balances only by moving close boundary stores to their next-nearest neighboring area. It will not skip over an intermediate city just to force equal counts.")
if not selected_auto_teams.empty:
    anchor_rows = []
    for _, team in selected_auto_teams.iterrows():
        center, issue = team_anchor_center(team, stores_df)
        city, state = explicit_team_place(team)
        anchor_rows.append(
            {
                "Team": team["team_name"],
                "City": city,
                "State": state,
                "Anchor Status": issue or "Ready",
            }
        )
    with st.expander("Team city/state anchors", expanded=not anchor_issues.empty):
        st.dataframe(pd.DataFrame(anchor_rows), use_container_width=True, hide_index=True)
if not anchor_issues.empty:
    st.error("Auto Assign needs one fix before it can continue. Update the highlighted team city/state below.")
    st.dataframe(
        anchor_issues.rename(
            columns={
                "team_name": "Team to fix",
                "city": "Current city",
                "state": "Current state",
                "issue": "What needs fixing",
            }
        )[["Team to fix", "Current city", "Current state", "What needs fixing"]],
        use_container_width=True,
        hide_index=True,
    )
    issue_lookup = anchor_issues.set_index("team_id")
    fix_team_id = st.selectbox(
        "Fix blocked team anchor",
        anchor_issues["team_id"].tolist(),
        format_func=lambda value: issue_lookup.loc[value, "team_name"],
        key="auto_assign_fix_team_id",
    )
    with st.form("auto_assign_fix_anchor_form"):
        fix_cols = st.columns([0.55, 0.20, 0.25])
        fixed_city = fix_cols[0].text_input("Area city to use", value=str(issue_lookup.loc[fix_team_id, "city"] or ""))
        fixed_state = fix_cols[1].text_input("State", value=str(issue_lookup.loc[fix_team_id, "state"] or "").upper(), max_chars=2)
        submitted_fix = fix_cols[2].form_submit_button("Save Fix")
    if submitted_fix:
        if not fixed_city.strip() or len(fixed_state.strip()) != 2:
            st.warning("Enter a city and a 2-letter state code.")
        else:
            with session_scope() as session:
                team = session.get(Team, int(fix_team_id))
                if team:
                    team.city = fixed_city.strip()
                    team.state = fixed_state.strip().upper()
            st.success("Team anchor updated. Preview Auto Assign again.")
            st.rerun()
if st.button("Preview Auto Assign", disabled=not included_team_ids or not anchor_issues.empty):
    preview = auto_assign(stores_df, selected_auto_teams, auto_group)
    st.session_state["auto_assign_preview"] = preview.to_dict("records")
    st.session_state["auto_assign_group"] = auto_group
    st.session_state["auto_assign_version"] = AUTO_ASSIGN_VERSION
    st.session_state["auto_assign_method"] = "Neighbor-balanced nearest city/state anchor"

reset_cols = st.columns([0.35, 0.65])
confirm_clear_assignments = reset_cols[1].checkbox(f"I understand this clears existing {auto_group} assignments")
if reset_cols[0].button("Clear Current Group Assignments", disabled=not confirm_clear_assignments, type="secondary"):
    with session_scope() as session:
        for store in session.query(Store).all():
            clear_store_group(store, auto_group)
        for area in session.query(MapArea).filter(MapArea.area_type == auto_group, MapArea.active == True).all():
            area.active = False
    st.session_state.pop("auto_assign_preview", None)
    st.success(f"Cleared existing {auto_group} assignments. Preview auto assign again.")
    st.rerun()

preview_records = st.session_state.get("auto_assign_preview", []) if st.session_state.get("auto_assign_version") == AUTO_ASSIGN_VERSION else []
if preview_records:
    preview_df = pd.DataFrame(preview_records)
    summary = preview_df.groupby(["proposed_team_id", "proposed_team_name"]).size().reset_index(name="stores")
    st.subheader("Auto Assign Preview")
    st.info(f"Preview method: {st.session_state.get('auto_assign_method')} | Preview version: {AUTO_ASSIGN_VERSION}")
    st.dataframe(summary[["proposed_team_name", "stores"]], use_container_width=True, hide_index=True)
    if "assignment_reason" in preview_df.columns:
        reason_summary = preview_df.groupby(["proposed_team_name", "assignment_reason"]).size().reset_index(name="stores")
        st.dataframe(reason_summary, use_container_width=True, hide_index=True)
    if "city" in preview_df.columns and preview_df["city"].fillna("").astype(str).str.strip().ne("").any():
        city_summary = preview_df.groupby(["proposed_team_name", "city"]).size().reset_index(name="stores").sort_values(
            ["proposed_team_name", "stores"], ascending=[True, False]
        )
        st.dataframe(city_summary, use_container_width=True, hide_index=True)
    st.caption("This is the editable Auto Assign preview. Draw around stores, choose the target team, then move those stores in the preview before saving the preview to the database.")
    preview_edit_count = st.session_state.get("auto_assign_preview_edit_count", 0)
    preview_map, preview_map_data = render_auto_assign_preview_map(
        preview_df,
        key=f"auto_assign_preview_map_{st.session_state.get('auto_assign_version', AUTO_ASSIGN_VERSION)}_{preview_edit_count}",
        enable_draw=True,
    )
    if preview_map:
        st.download_button("Export Auto Assign Preview Map", data=map_html(preview_map), file_name="auto_assign_preview.html")

    preview_drawings = preview_map_data.get("all_drawings") if preview_map_data else []
    drawn_preview_stores = stores_within_drawings(preview_df, preview_drawings, close_lines_as_areas=True) if preview_drawings else pd.DataFrame()
    adjust_cols = st.columns([0.35, 0.35, 0.30])
    if drawn_preview_stores.empty:
        adjust_cols[0].info("Draw around stores on the preview map to switch them before applying.")
    else:
        adjust_cols[0].metric("Stores inside drawing", len(drawn_preview_stores))
        drawn_summary = drawn_preview_stores.groupby("proposed_team_name").size().reset_index(name="stores")
        adjust_cols[1].dataframe(drawn_summary, use_container_width=True, hide_index=True)
    team_options = summary[["proposed_team_id", "proposed_team_name"]].drop_duplicates().sort_values("proposed_team_name")
    target_preview_team = adjust_cols[2].selectbox(
        "Move drawn stores to",
        team_options["proposed_team_id"].tolist(),
        format_func=lambda value: team_options.set_index("proposed_team_id").loc[value, "proposed_team_name"],
        key="preview_move_team",
    )
    if st.button("Move Drawn Stores in Auto Assign Preview", disabled=drawn_preview_stores.empty or target_preview_team is None, type="secondary"):
        target_team_name = team_options.set_index("proposed_team_id").loc[target_preview_team, "proposed_team_name"]
        drawn_ids = set(int(value) for value in drawn_preview_stores["id"].tolist())
        updated_records = []
        for record in st.session_state.get("auto_assign_preview", []):
            updated = dict(record)
            if int(updated["id"]) in drawn_ids:
                updated["proposed_team_id"] = int(target_preview_team)
                updated["proposed_team_name"] = target_team_name
                updated["assignment_reason"] = "Manual preview move"
            updated_records.append(updated)
        st.session_state["auto_assign_preview"] = updated_records
        st.session_state["auto_assign_preview_edit_count"] = preview_edit_count + 1
        st.success(f"Moved {len(drawn_ids)} stores to {target_team_name} in the preview. Click Save Edited Auto Assign Preview to make it permanent.")
        st.rerun()

    confirm_apply_preview = st.checkbox(
        f"I reviewed the preview map and want to replace current {st.session_state.get('auto_assign_group')} assignments",
        key="confirm_apply_auto_assign_preview",
    )
    if st.button("Save Edited Auto Assign Preview", type="primary", disabled=not confirm_apply_preview):
        apply_group = st.session_state.get("auto_assign_group")
        current_preview_df = pd.DataFrame(st.session_state.get("auto_assign_preview", []))
        if current_preview_df.empty:
            st.error("No Auto Assign preview is available to save. Preview Auto Assign again first.")
            st.stop()
        with session_scope() as session:
            for _, row in current_preview_df.iterrows():
                store = session.get(Store, int(row["id"]))
                assign_store_to_group(store, apply_group, int(row["proposed_team_id"]), None)
            for team_id, group_rows in current_preview_df.groupby("proposed_team_id"):
                team_name = group_rows.iloc[0]["proposed_team_name"]
                geometry = polygon_from_points(group_rows)
                area = session.query(MapArea).filter(MapArea.team_id == int(team_id), MapArea.area_type == apply_group, MapArea.active == True).first()
                store_ids = sorted([int(value) for value in group_rows["id"].tolist()])
                if area:
                    area.geometry_json = geometry or area.geometry_json
                    area.assigned_store_ids = json.dumps(store_ids)
                    area.color = area.color or stable_color(team_name)
                else:
                    session.add(
                        MapArea(
                            area_name=team_name,
                            area_type=apply_group,
                            team_id=int(team_id),
                            assignment_type=GROUPS[apply_group]["default_assignment"],
                            geometry_json=geometry or json.dumps({"type": "Polygon", "coordinates": [[]]}),
                            assigned_store_ids=json.dumps(store_ids),
                            color=stable_color(team_name),
                            active=True,
                        )
                    )
        st.session_state.pop("auto_assign_preview", None)
        st.success("Auto assignments applied.")
        st.rerun()

with st.expander("Saved Area Cleanup", expanded=False):
    saved_areas = active_areas()
    st.dataframe(saved_areas[["id", "area_name", "area_type", "team_name", "home_base"]], use_container_width=True, hide_index=True)
    remove_area = st.selectbox("Deactivate saved outline", saved_areas["id"].tolist() if not saved_areas.empty else [], format_func=lambda x: f"#{x} - {saved_areas.set_index('id').loc[x, 'area_name']}" if not saved_areas.empty else "")
    if st.button("Deactivate Outline", disabled=not remove_area, type="secondary"):
        with session_scope() as session:
            area = session.get(MapArea, int(remove_area))
            if area:
                area.active = False
        st.success("Saved outline deactivated.")
        st.rerun()
