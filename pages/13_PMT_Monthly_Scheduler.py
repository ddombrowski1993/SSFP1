from datetime import date, datetime, timedelta
import io
import json
import re
import time

import pandas as pd
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import select

from src.database import active_employees, log_action, safe_query, session_scope
from src.exports import download_table, excel_bytes
from src.geocoding import build_address, geocode_address
from src.imports import normalize_columns
from src.maps import map_html, render_store_map, stable_color
from src.models import Employee, MapArea, PMTScheduleRun, Schedule, ScheduleItem, Store, Team
from src.pdf_reports import REPORT_DIR, pdf_bytes
from src.scheduler import haversine_miles, is_company_holiday
from src.smart_import import scan_issue_rows, scan_workbook
from src.utils import apply_theme, ensure_database_or_stop, is_all_managed_view, page_header, section_header, sidebar_nav


st.set_page_config(page_title="PMT Monthly Scheduler", layout="wide")
apply_theme()
sidebar_nav()
ensure_database_or_stop()
page_header(
    "PMT Monthly Scheduler",
    "Upload PMT assignments and automatically build monthly PMT schedules from technician home address to assigned stores.",
)

if is_all_managed_view():
    st.info("PMT schedule building is available when viewing a specific workspace. Select My Workspace or one managed user from the sidebar Viewing Workspace dropdown to build or edit PMT schedules.")
    st.stop()


def clean(value):
    return str(value or "").strip()


def key(value):
    return re.sub(r"[^a-z0-9]", "", clean(value).lower())


def store_number_keys(value):
    raw = clean(value)
    if not raw:
        return []
    compact = re.sub(r"\s+", "", raw).upper()
    no_label = re.sub(r"^(STORE|STORE#|STORENO|STORENUMBER|SITE|SITE#|LOCATION|LOCATION#)[:#-]*", "", compact)
    no_decimal = re.sub(r"\.0+$", "", no_label)
    digits = re.sub(r"\D", "", no_decimal)
    keys = [raw, compact, no_label, no_decimal]
    try:
        numeric_value = float(no_decimal)
        if numeric_value.is_integer():
            keys.append(str(int(numeric_value)))
    except ValueError:
        pass
    if digits:
        keys.extend([digits, digits.lstrip("0") or "0"])
    return list(dict.fromkeys([item for item in keys if item]))


def month_start(value):
    return date(value.year, value.month, 1)


def add_months(value, months):
    month = value.month - 1 + months
    year = value.year + month // 12
    month = month % 12 + 1
    return date(year, month, 1)


def month_label(value):
    return value.strftime("%B %Y")


def first_workday(value, avoid_weekends=True, avoid_holidays=True, employee_id=None, avoid_pto=True):
    current = value
    end = add_months(value, 1)
    pto_dates = set()
    if employee_id and avoid_pto:
        pto = safe_query(
            """
            select event_date, coalesce(end_date, event_date) as end_date
            from calloff_pto
            where employee_id = :employee_id
              and event_date < :end_date
              and coalesce(end_date, event_date) >= :start_date
            """,
            {"employee_id": int(employee_id), "start_date": value, "end_date": end},
        )
        for _, row in pto.iterrows():
            start = pd.to_datetime(row["event_date"]).date()
            stop = pd.to_datetime(row["end_date"]).date()
            for item in pd.date_range(start, stop):
                pto_dates.add(item.date())
    while current < end:
        if avoid_weekends and current.weekday() >= 5:
            current += timedelta(days=1)
            continue
        if avoid_holidays and is_company_holiday(current):
            current += timedelta(days=1)
            continue
        if current in pto_dates:
            current += timedelta(days=1)
            continue
        return current
    return value


def normalize_pmt_assignment_columns(df):
    df = normalize_columns(df)
    aliases = {
        "technician": "technician_name",
        "tech": "technician_name",
        "tech_name": "technician_name",
        "technician_name": "technician_name",
        "employee": "technician_name",
        "employee_name": "technician_name",
        "pmt": "technician_name",
        "pmt_name": "technician_name",
        "primary_tech": "technician_name",
        "assigned_tech": "technician_name",
        "assigned_pmt": "technician_name",
        "home_address": "home_address",
        "technician_address": "home_address",
        "employee_address": "home_address",
        "starting_address": "home_address",
        "start_location": "home_address",
        "home_city": "home_city",
        "home_state": "home_state",
        "home_zip": "home_zip",
        "home_latitude": "home_latitude",
        "home_lat": "home_latitude",
        "home_longitude": "home_longitude",
        "home_lon": "home_longitude",
        "home_lng": "home_longitude",
        "store": "store_number",
        "store_number": "store_number",
        "store_#": "store_number",
        "store_no": "store_number",
        "store_num": "store_number",
        "store_nbr": "store_number",
        "store_id": "store_number",
        "store_code": "store_number",
        "str": "store_number",
        "str_#": "store_number",
        "str_no": "store_number",
        "str_num": "store_number",
        "str_nbr": "store_number",
        "site": "store_number",
        "site_id": "store_number",
        "site_number": "store_number",
        "site_no": "store_number",
        "site_num": "store_number",
        "site_nbr": "store_number",
        "location": "store_number",
        "location_id": "store_number",
        "location_number": "store_number",
        "location_no": "store_number",
        "location_num": "store_number",
        "location_nbr": "store_number",
        "branch": "store_number",
        "branch_number": "store_number",
        "branch_no": "store_number",
        "branch_num": "store_number",
        "branch_nbr": "store_number",
        "assigned_store": "store_number",
        "store_address": "store_address",
        "address": "store_address",
        "store_city": "store_city",
        "city": "store_city",
        "store_state": "store_state",
        "state": "store_state",
        "store_zip": "store_zip",
        "zip": "store_zip",
        "latitude": "latitude",
        "lat": "latitude",
        "longitude": "longitude",
        "lng": "longitude",
        "lon": "longitude",
        "active_status": "active_status",
        "active": "active_status",
    }
    df = df.rename(columns={k: v for k, v in aliases.items() if k in df.columns})
    if df.columns.duplicated().any():
        collapsed = pd.DataFrame(index=df.index)
        for column in dict.fromkeys(df.columns):
            matches = df.loc[:, df.columns == column]
            collapsed[column] = matches.replace("", pd.NA).bfill(axis=1).iloc[:, 0].fillna("")
        df = collapsed
    return df.fillna("")


def upload_sheet_names(uploaded_file):
    if uploaded_file.name.lower().endswith(".csv"):
        return ["CSV file"]
    uploaded_file.seek(0)
    workbook = pd.ExcelFile(uploaded_file)
    return workbook.sheet_names


def read_upload_sheet(uploaded_file, sheet_name):
    uploaded_file.seek(0)
    if uploaded_file.name.lower().endswith(".csv"):
        return pd.read_csv(uploaded_file, dtype=str).fillna("")
    return pd.read_excel(uploaded_file, sheet_name=sheet_name, dtype=str).fillna("")


def column_key(column):
    return re.sub(r"[^a-z0-9]", "_", clean(column).lower()).strip("_")


def default_from_candidates(original_columns, candidates):
    candidate_keys = {column_key(candidate) for candidate in candidates}
    for original in original_columns:
        if column_key(original) in candidate_keys:
            return original
    return ""


def default_column(original_columns, target):
    for original in original_columns:
        probe = normalize_pmt_assignment_columns(pd.DataFrame(columns=[original]))
        if target in probe.columns:
            return original
    return ""


ASSIGNMENT_COLUMN_CANDIDATES = {
    "technician_name": ["PMT", "Technician", "Technician Name", "Tech", "Tech Name", "Employee", "Employee Name", "Assigned Tech", "Assigned PMT"],
    "store_number": ["Site Number", "Store Number", "Store #", "Store", "Location Number", "Location", "Site", "STR", "STR #"],
    "store_address": ["Store Address", "Address", "Street Address", "Location Address", "Site Address"],
    "store_city": ["Store City", "City", "Location City", "Site City"],
    "store_state": ["Store State", "State", "ST"],
    "store_zip": ["Store Zip", "Zip", "Zip Code", "Postal Code"],
    "latitude": ["Lat", "Latitude", "Store Latitude", "Location Latitude"],
    "longitude": ["Lon", "Lng", "Long", "Longitude", "Store Longitude", "Location Longitude"],
}


ADDRESS_COLUMN_CANDIDATES = {
    "technician_name": ["Name", "Full Name", "Employee Name", "Technician", "Technician Name", "Tech", "Tech Name", "PMT", "PMT Name"],
    "home_address": ["Address", "Home Address", "Street Address", "Technician Address", "Employee Address", "Starting Address"],
    "home_city": ["City", "Home City"],
    "home_state": ["State", "Home State", "ST"],
    "home_zip": ["Zip", "Zip Code", "Home Zip", "Postal Code"],
    "home_latitude": ["Home Latitude", "Home Lat", "Latitude", "Lat"],
    "home_longitude": ["Home Longitude", "Home Lon", "Home Lng", "Longitude", "Lon", "Lng"],
}


def best_column(original_columns, target, context):
    candidates = ADDRESS_COLUMN_CANDIDATES if context == "address" else ASSIGNMENT_COLUMN_CANDIDATES
    return default_from_candidates(original_columns, candidates.get(target, [])) or default_column(original_columns, target)


def selectbox_with_default(container, label, options, default_value, key):
    index = options.index(default_value) if default_value in options else 0
    return container.selectbox(label, options, index=index, key=key)


def score_sheet_columns(columns, context):
    candidate_map = ADDRESS_COLUMN_CANDIDATES if context == "address" else ASSIGNMENT_COLUMN_CANDIDATES
    score = 0
    for target, candidates in candidate_map.items():
        if default_from_candidates(columns, candidates):
            score += 3 if target in ("technician_name", "store_number", "home_address") else 1
    return score


def detected_sheet_index(sheet_names, uploaded_file, context):
    best_index = 0
    best_score = -1
    for index, sheet_name in enumerate(sheet_names):
        try:
            columns = read_upload_sheet(uploaded_file, sheet_name).columns.tolist()
        except Exception:
            columns = []
        score = score_sheet_columns(columns, context)
        if context == "address" and "address" in column_key(sheet_name):
            score += 4
        if context == "assignment" and ("assign" in column_key(sheet_name) or "store" in column_key(sheet_name)):
            score += 4
        if score > best_score:
            best_index = index
            best_score = score
    return best_index


def apply_column_mapping(normalized, incoming, mapping):
    mapped = normalized.copy()
    for target, source in mapping.items():
        if source:
            mapped[target] = incoming[source]
    return mapped


def merge_home_address_sheet(assignments_df, address_df):
    if assignments_df.empty or address_df.empty or "technician_name" not in address_df.columns:
        return assignments_df
    address_fields = ["home_address", "home_city", "home_state", "home_zip", "home_latitude", "home_longitude"]
    available_fields = ["technician_name"] + [field for field in address_fields if field in address_df.columns]
    clean_address_df = address_df[available_fields].copy()
    clean_address_df["tech_key"] = clean_address_df["technician_name"].apply(key)
    clean_address_df = clean_address_df[clean_address_df["tech_key"] != ""].drop_duplicates("tech_key")
    merged = assignments_df.copy()
    merged["tech_key"] = merged["technician_name"].apply(key)
    merged = merged.merge(clean_address_df.drop(columns=["technician_name"]), on="tech_key", how="left", suffixes=("", "_from_address_sheet"))
    for field in address_fields:
        sheet_field = f"{field}_from_address_sheet"
        if sheet_field in merged.columns:
            if field not in merged.columns:
                merged[field] = ""
            merged[field] = merged[field].where(
                merged[field].notna() & (merged[field].astype(str).str.strip() != ""),
                merged[sheet_field],
            )
    drop_cols = [col for col in merged.columns if col.endswith("_from_address_sheet") or col == "tech_key"]
    return merged.drop(columns=drop_cols)


def employee_lookup():
    employees = active_employees()
    lookup = {}
    for row in employees.to_dict("records") if not employees.empty else []:
        full_name = clean(row["full_name"])
        lookup[key(full_name)] = row
        parts = full_name.split()
        if len(parts) >= 2:
            lookup[key(f"{parts[-1]} {' '.join(parts[:-1])}")] = row
            lookup[key(f"{parts[-1]}, {' '.join(parts[:-1])}")] = row
    return employees, lookup


def match_employee_name(name, lookup):
    name_key = key(name)
    if not name_key:
        return None
    if name_key in lookup:
        return lookup[name_key]
    for lookup_key, employee in lookup.items():
        if name_key in lookup_key or lookup_key in name_key:
            return employee
    return None


def employee_name_keys(name):
    clean_name = clean(name)
    values = [clean_name]
    parts = clean_name.split()
    if len(parts) >= 2:
        values.append(f"{parts[-1]} {' '.join(parts[:-1])}")
        values.append(f"{parts[-1]}, {' '.join(parts[:-1])}")
    return [key(value) for value in values if key(value)]


def ensure_uploaded_pmt_employees(mapped_df):
    if mapped_df.empty or "technician_name" not in mapped_df.columns:
        return {"created": 0, "updated": 0}
    created = 0
    updated = set()
    with session_scope() as session:
        lookup = {}
        for employee in session.query(Employee).all():
            if not employee.full_name:
                continue
            for name_key in employee_name_keys(employee.full_name):
                lookup.setdefault(name_key, employee)
        for _, row in mapped_df.iterrows():
            tech_name = clean(row.get("technician_name", ""))
            if not tech_name:
                continue
            employee = None
            for name_key in employee_name_keys(tech_name):
                employee = lookup.get(name_key)
                if employee:
                    break
            if not employee:
                employee = Employee(full_name=tech_name, role="PMT", active=True)
                parts = tech_name.split()
                if parts:
                    employee.first_name = parts[0]
                    employee.last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
                session.add(employee)
                session.flush()
                created += 1
                for name_key in employee_name_keys(tech_name):
                    lookup[name_key] = employee
            employee.active = True
            employee.role = "PMT"
            for source, target in [
                ("home_address", "home_address"),
                ("home_city", "home_city"),
                ("home_state", "home_state"),
                ("home_zip", "home_zip"),
            ]:
                if clean(row.get(source, "")):
                    setattr(employee, target, clean(row.get(source, "")))
            home_lat = to_float(row.get("home_latitude", ""))
            home_lon = to_float(row.get("home_longitude", ""))
            if home_lat is not None and home_lon is not None:
                employee.home_latitude = home_lat
                employee.home_longitude = home_lon
            updated.add(int(employee.id))
    return {"created": created, "updated": len(updated)}


def to_float(value):
    try:
        if clean(value) == "":
            return None
        return float(value)
    except ValueError:
        return None


def local_coordinate_estimate(city="", state="", zip_code=""):
    city = clean(city)
    state = clean(state)
    zip_code = clean(zip_code)
    if zip_code:
        estimate = safe_query(
            """
            select avg(latitude) as latitude, avg(longitude) as longitude, count(*) as matches
            from stores
            where latitude is not null
              and longitude is not null
              and nullif(trim(coalesce(zip, '')), '') = :zip_code
              and (:state = '' or lower(trim(coalesce(state, ''))) = lower(:state))
            """,
            {"zip_code": zip_code, "state": state},
        )
        if not estimate.empty and int(estimate.iloc[0]["matches"] or 0) > 0:
            return {
                "latitude": float(estimate.iloc[0]["latitude"]),
                "longitude": float(estimate.iloc[0]["longitude"]),
                "display_name": f"{zip_code} local estimate from {int(estimate.iloc[0]['matches'])} saved store(s)",
                "match_quality": "Local ZIP estimate",
            }
    if city:
        estimate = safe_query(
            """
            select avg(latitude) as latitude, avg(longitude) as longitude, count(*) as matches
            from stores
            where latitude is not null
              and longitude is not null
              and lower(trim(coalesce(city, ''))) = lower(:city)
              and (:state = '' or lower(trim(coalesce(state, ''))) = lower(:state))
            """,
            {"city": city, "state": state},
        )
        if not estimate.empty and int(estimate.iloc[0]["matches"] or 0) > 0:
            return {
                "latitude": float(estimate.iloc[0]["latitude"]),
                "longitude": float(estimate.iloc[0]["longitude"]),
                "display_name": f"{city}, {state} local estimate from {int(estimate.iloc[0]['matches'])} saved store(s)",
                "match_quality": "Local city estimate",
            }
    return None


def current_assignments_from_database():
    return safe_query(
        """
        select e.id as employee_id, e.full_name as technician_name, e.home_address, e.home_city, e.home_state, e.home_zip,
               e.home_latitude, e.home_longitude, coalesce(e.monthly_pmt_store_target, 10) as monthly_target,
               s.id as store_id, s.store_number, s.address as store_address, s.city as store_city, s.state as store_state,
               s.zip as store_zip, s.latitude, s.longitude
        from employees e
        join stores s on s.assigned_pmt_employee_id = e.id
        where e.active = true
          and s.active = true
        order by e.full_name, s.store_number
        """
    )


def prepare_uploaded_assignments(mapped_df):
    employees, lookup = employee_lookup()
    stores = safe_query(
        """
        select id as store_id, store_number, address as db_address, city as db_city, state as db_state,
               zip as db_zip, latitude as db_latitude, longitude as db_longitude, active
        from stores
        """
    )
    store_lookup = {}
    if not stores.empty:
        for store_row in stores.to_dict("records"):
            for store_key in store_number_keys(store_row["store_number"]):
                store_lookup.setdefault(store_key, store_row)
    rows = []
    problems = []
    for index, row in mapped_df.iterrows():
        tech_name = clean(row.get("technician_name", ""))
        store_number = clean(row.get("store_number", ""))
        if not tech_name and not store_number:
            continue
        employee = match_employee_name(tech_name, lookup)
        store = None
        for store_key in store_number_keys(store_number):
            store = store_lookup.get(store_key)
            if store is not None:
                break
        if employee is None:
            problems.append({"Problem": "Technician not matched to active employee", "Detail": tech_name or f"Row {index + 2}"})
        if store is None:
            problems.append({"Problem": "Store not found in store database", "Detail": store_number or f"Row {index + 2}"})
        elif not bool(store.get("active", True)):
            problems.append({"Problem": "Store exists but is inactive", "Detail": store["store_number"]})
        if employee is None or store is None:
            continue
        rows.append(
            {
                "employee_id": int(employee["id"]),
                "technician_name": employee["full_name"],
                "home_address": clean(row.get("home_address", "")),
                "home_city": clean(row.get("home_city", "")),
                "home_state": clean(row.get("home_state", "")),
                "home_zip": clean(row.get("home_zip", "")),
                "home_latitude": to_float(row.get("home_latitude", "")),
                "home_longitude": to_float(row.get("home_longitude", "")),
                "monthly_target": 10,
                "store_id": int(store["store_id"]),
                "store_number": clean(store["store_number"]),
                "store_address": clean(row.get("store_address", "")) or store["db_address"],
                "store_city": clean(row.get("store_city", "")) or store["db_city"],
                "store_state": clean(row.get("store_state", "")) or store["db_state"],
                "store_zip": clean(row.get("store_zip", "")) or store["db_zip"],
                "latitude": to_float(row.get("latitude", "")) if clean(row.get("latitude", "")) else store["db_latitude"],
                "longitude": to_float(row.get("longitude", "")) if clean(row.get("longitude", "")) else store["db_longitude"],
            }
        )
    return pd.DataFrame(rows), pd.DataFrame(problems)


def enrich_assignments(df):
    if df.empty:
        return df
    employee_details = safe_query(
        """
        select id as employee_id, full_name, home_address as saved_home_address, home_city as saved_home_city,
               home_state as saved_home_state, home_zip as saved_home_zip, home_latitude as saved_home_latitude,
               home_longitude as saved_home_longitude, coalesce(monthly_pmt_store_target, 10) as saved_monthly_target
        from employees
        where active = true
        """
    )
    if employee_details.empty:
        return df
    merged = df.merge(employee_details, on="employee_id", how="left")
    for target, saved in [
        ("home_address", "saved_home_address"),
        ("home_city", "saved_home_city"),
        ("home_state", "saved_home_state"),
        ("home_zip", "saved_home_zip"),
        ("home_latitude", "saved_home_latitude"),
        ("home_longitude", "saved_home_longitude"),
        ("monthly_target", "saved_monthly_target"),
    ]:
        if target not in merged.columns:
            merged[target] = ""
        merged[target] = merged[target].where(merged[target].notna() & (merged[target].astype(str).str.strip() != ""), merged[saved])
    drop_cols = [col for col in merged.columns if col.startswith("saved_") or col == "full_name"]
    return merged.drop(columns=drop_cols)


def validation_summary(assignments):
    if assignments.empty:
        return {}, pd.DataFrame()
    dupes = assignments.groupby("store_number").filter(lambda group: group["employee_id"].nunique() > 1)
    problems = []
    for _, row in assignments.drop_duplicates("employee_id").iterrows():
        home_has_coordinates = pd.notna(row.get("home_latitude")) and pd.notna(row.get("home_longitude"))
        home_has_address = bool(clean(row.get("home_address", "")) and clean(row.get("home_city", "")) and clean(row.get("home_state", "")))
        home_has_estimate_source = bool(clean(row.get("home_city", "")) and (clean(row.get("home_state", "")) or clean(row.get("home_zip", ""))))
        if not home_has_coordinates and home_has_address:
            problems.append({"Severity": "Must Fix", "Problem": f"{row['technician_name']} needs home coordinates. Use Find Coordinates From Address.", "Technician": row["technician_name"], "Store": ""})
        elif not home_has_coordinates and home_has_estimate_source:
            problems.append({"Severity": "Must Fix", "Problem": f"{row['technician_name']} needs home coordinates. Use City/ZIP Estimate or enter coordinates manually.", "Technician": row["technician_name"], "Store": ""})
        elif not home_has_coordinates:
            problems.append({"Severity": "Must Fix", "Problem": f"{row['technician_name']} has no usable home location in Employees.", "Technician": row["technician_name"], "Store": ""})
    for _, row in assignments.iterrows():
        store_has_coordinates = pd.notna(row.get("latitude")) and pd.notna(row.get("longitude"))
        store_has_address = bool(clean(row.get("store_address", "")) and clean(row.get("store_city", "")) and clean(row.get("store_state", "")))
        if not store_has_coordinates and not store_has_address:
            problems.append({"Severity": "Must Fix", "Problem": f"Store {row['store_number']} has no usable location. Add coordinates or a full address.", "Technician": row["technician_name"], "Store": row["store_number"]})
        elif not store_has_coordinates:
            problems.append({"Severity": "Must Fix", "Problem": f"Store {row['store_number']} needs coordinates before routing.", "Technician": row["technician_name"], "Store": row["store_number"]})
    for _, row in dupes.drop_duplicates("store_number").iterrows():
        owners = ", ".join(sorted(dupes[dupes["store_number"] == row["store_number"]]["technician_name"].unique()))
        problems.append({"Severity": "Warning", "Problem": f"Store {row['store_number']} is assigned to multiple PMTs: {owners}.", "Technician": owners, "Store": row["store_number"]})
    summary = {
        "Rows": len(assignments),
        "Technicians": assignments["employee_id"].nunique(),
        "Stores": assignments["store_id"].nunique(),
        "Missing Home Coordinates": int(assignments.drop_duplicates("employee_id")[["home_latitude", "home_longitude"]].isna().any(axis=1).sum()),
        "Stores Missing Coordinates": int(assignments[["latitude", "longitude"]].isna().any(axis=1).sum()),
        "Stores With Coordinates": int((assignments[["latitude", "longitude"]].notna().all(axis=1)).sum()),
        "Duplicate Store Assignments": int(dupes["store_number"].nunique()) if not dupes.empty else 0,
    }
    return summary, pd.DataFrame(problems)


def nearest_neighbor_order(stores_df, start_lat, start_lon):
    remaining = stores_df.copy()
    ordered_rows = []
    current_lat = float(start_lat)
    current_lon = float(start_lon)
    while not remaining.empty:
        remaining = remaining.copy()
        remaining["_route_distance"] = remaining.apply(
            lambda row: haversine_miles(current_lat, current_lon, float(row["latitude"]), float(row["longitude"])),
            axis=1,
        )
        next_index = remaining["_route_distance"].idxmin()
        next_row = remaining.loc[next_index].drop(labels=["_route_distance"], errors="ignore")
        ordered_rows.append(next_row)
        current_lat = float(next_row["latitude"])
        current_lon = float(next_row["longitude"])
        remaining = remaining.drop(index=next_index)
    return ordered_rows


def nearest_neighbor_route(stores_df, start_lat, start_lon, limit=None):
    remaining = stores_df.copy()
    ordered_rows = []
    current_lat = float(start_lat)
    current_lon = float(start_lon)
    stop_limit = len(remaining) if limit is None else min(int(limit), len(remaining))
    while not remaining.empty and len(ordered_rows) < stop_limit:
        remaining = remaining.copy()
        remaining["_route_distance"] = remaining.apply(
            lambda row: haversine_miles(current_lat, current_lon, float(row["latitude"]), float(row["longitude"])),
            axis=1,
        )
        next_index = remaining["_route_distance"].idxmin()
        next_row = remaining.loc[next_index].drop(labels=["_route_distance"], errors="ignore").copy()
        next_row["miles_from_previous_stop"] = round(float(remaining.loc[next_index, "_route_distance"]), 1)
        ordered_rows.append(next_row)
        current_lat = float(next_row["latitude"])
        current_lon = float(next_row["longitude"])
        remaining = remaining.drop(index=next_index)
    return ordered_rows


def home_distance_route(stores_df, start_lat, start_lon, limit=None):
    ordered = stores_df.sort_values(["distance_from_home", "store_number"], ascending=[True, True]).copy()
    if limit is not None:
        ordered = ordered.head(int(limit)).copy()
    current_lat = float(start_lat)
    current_lon = float(start_lon)
    routed_rows = []
    for _, row in ordered.iterrows():
        next_row = row.copy()
        next_row["miles_from_previous_stop"] = round(
            haversine_miles(current_lat, current_lon, float(next_row["latitude"]), float(next_row["longitude"])),
            1,
        )
        routed_rows.append(next_row)
        current_lat = float(next_row["latitude"])
        current_lon = float(next_row["longitude"])
    return routed_rows


HOME_ROUTE = "Home-Based Route"
NEXT_ROUTE = "Next-Closest Store Route"
ROUTE_EXPORT_OPTIONS = ["Home-Based Route", "Next-Closest Store Route", "Both Route Options"]


def route_notes(route_type):
    if route_type == HOME_ROUTE:
        return "Best if the PMT starts from home each day and works one store per day."
    return "Best if the PMT finishes one store and drives directly to the next closest store."


def route_source_columns(draft):
    df = draft.copy()
    defaults = {
        "zip": "",
        "distance_from_home": None,
        "miles_from_previous_stop": None,
        "estimated_drive_time": "",
        "latitude": None,
        "longitude": None,
        "home_latitude": None,
        "home_longitude": None,
        "notes": "",
    }
    for column, default in defaults.items():
        if column not in df.columns:
            df[column] = default
    return df


def home_coordinates_for_group(group):
    home_lat = to_float(group.iloc[0].get("home_latitude"))
    home_lon = to_float(group.iloc[0].get("home_longitude"))
    return home_lat, home_lon


def build_route_rows_for_group(group, route_type):
    if group.empty:
        return []
    group = route_source_columns(group)
    home_lat, home_lon = home_coordinates_for_group(group)
    has_store_coordinates = group[["latitude", "longitude"]].notna().all().all() if {"latitude", "longitude"}.issubset(group.columns) else False
    if route_type == NEXT_ROUTE and home_lat is not None and home_lon is not None and has_store_coordinates:
        ordered_rows = nearest_neighbor_route(group, home_lat, home_lon)
    elif route_type == HOME_ROUTE and home_lat is not None and home_lon is not None and has_store_coordinates:
        ordered_rows = home_distance_route(group, home_lat, home_lon) if home_lat is not None and home_lon is not None else [
            row.copy() for _, row in group.sort_values(["distance_from_home", "store_number"], ascending=[True, True]).iterrows()
        ]
    else:
        sort_columns = [column for column in ["distance_from_home", "sequence_number", "store_number"] if column in group.columns]
        ordered_rows = [row.copy() for _, row in group.sort_values(sort_columns, ascending=True).iterrows()]
    rows = []
    previous_lat = home_lat
    previous_lon = home_lon
    for route_order, row in enumerate(ordered_rows, start=1):
        distance_from_home = to_float(row.get("distance_from_home"))
        distance_previous = to_float(row.get("miles_from_previous_stop"))
        lat = to_float(row.get("latitude"))
        lon = to_float(row.get("longitude"))
        if route_type == HOME_ROUTE and previous_lat is not None and previous_lon is not None and lat is not None and lon is not None:
            distance_previous = round(haversine_miles(previous_lat, previous_lon, lat, lon), 1)
        elif route_type == NEXT_ROUTE and distance_previous is None and previous_lat is not None and previous_lon is not None and lat is not None and lon is not None:
            distance_previous = round(haversine_miles(previous_lat, previous_lon, lat, lon), 1)
        rows.append(
            {
                "route_order": route_order,
                "technician": row.get("technician", ""),
                "employee_id": row.get("employee_id"),
                "month": row.get("month", ""),
                "month_start": row.get("month_start"),
                "schedule_date": row.get("schedule_date"),
                "store_id": row.get("store_id"),
                "store_number": row.get("store_number", ""),
                "address": row.get("address", ""),
                "city": row.get("city", ""),
                "state": row.get("state", ""),
                "zip": row.get("zip", ""),
                "latitude": row.get("latitude"),
                "longitude": row.get("longitude"),
                "distance_from_home": round(distance_from_home, 1) if distance_from_home is not None else "",
                "miles_from_previous_stop": round(distance_previous, 1) if distance_previous is not None else "",
                "estimated_drive_time": row.get("estimated_drive_time", ""),
                "route_type": route_type,
                "notes": route_notes(route_type),
                "status": row.get("status", "Scheduled"),
            }
        )
        if lat is not None and lon is not None:
            previous_lat = lat
            previous_lon = lon
    return rows


def route_options_for_draft(draft, route_filter="Both Route Options"):
    if draft.empty:
        return pd.DataFrame()
    df = route_source_columns(draft)
    df["_month_sort"] = pd.to_datetime(df["month_start"], errors="coerce")
    route_types = [HOME_ROUTE, NEXT_ROUTE] if route_filter == "Both Route Options" else [route_filter]
    rows = []
    for _, group in df.sort_values(["_month_sort", "technician", "sequence_number", "store_number"]).groupby(["employee_id", "month"], sort=False):
        for route_type in route_types:
            rows.extend(build_route_rows_for_group(group, route_type))
    return pd.DataFrame(rows)


def route_table_view(routes):
    if routes.empty:
        return pd.DataFrame()
    return routes[
        [
            "route_order",
            "technician",
            "month",
            "store_number",
            "address",
            "city",
            "state",
            "distance_from_home",
            "miles_from_previous_stop",
            "estimated_drive_time",
            "route_type",
            "notes",
        ]
    ].rename(
        columns={
            "route_order": "Route Order",
            "technician": "Technician",
            "month": "Month",
            "store_number": "Store Number",
            "address": "Store Address",
            "city": "City",
            "state": "State",
            "distance_from_home": "Distance From Home",
            "miles_from_previous_stop": "Distance From Previous Stop",
            "estimated_drive_time": "Estimated Drive Time",
            "route_type": "Route Type",
            "notes": "Notes",
        }
    )


def draft_with_route_order(draft, route_type):
    if draft.empty:
        return draft
    routes = route_options_for_draft(draft, route_type)
    if routes.empty:
        return draft
    route_lookup = routes.set_index(["employee_id", "month", "store_id"])["route_order"].to_dict()
    updated = draft.copy()
    updated["sequence_number"] = updated.apply(
        lambda row: int(route_lookup.get((row.get("employee_id"), row.get("month"), row.get("store_id")), row.get("sequence_number", 0))),
        axis=1,
    )
    updated["miles_from_previous_stop"] = updated.apply(
        lambda row: routes.set_index(["employee_id", "month", "store_id"])["miles_from_previous_stop"].to_dict().get(
            (row.get("employee_id"), row.get("month"), row.get("store_id")),
            row.get("miles_from_previous_stop", ""),
        ),
        axis=1,
    )
    updated["notes"] = f"Published route order: {route_type}"
    return updated.sort_values(["month_start", "technician", "sequence_number", "store_number"]).reset_index(drop=True)


def pmt_export_views(draft, route_filter="Both Route Options"):
    if draft.empty:
        return pd.DataFrame(), pd.DataFrame()
    export_df = draft.copy()
    for column in ["zip", "distance_from_home", "miles_from_previous_stop", "estimated_drive_time"]:
        if column not in export_df.columns:
            export_df[column] = ""
    if route_filter in (HOME_ROUTE, NEXT_ROUTE):
        export_df = draft_with_route_order(export_df, route_filter)
    export_df["_month_sort"] = pd.to_datetime(export_df["month_start"], errors="coerce")
    export_df = export_df.sort_values(["_month_sort", "technician", "sequence_number", "store_number"])
    schedule_view = export_df[
        ["technician", "month", "sequence_number", "store_number", "address", "city", "state", "zip", "status"]
    ].rename(
        columns={
            "technician": "Technician",
            "month": "Month",
            "sequence_number": "Stop Number",
            "store_number": "Store/Site Number",
            "address": "Address",
            "city": "City",
            "state": "State",
            "zip": "ZIP",
            "status": "Status",
        }
    )
    route_view = route_table_view(route_options_for_draft(export_df, route_filter))
    return schedule_view, route_view


def safe_sheet_name(value, used):
    base = re.sub(r"[\[\]:*?/\\]", "", str(value))[:31] or "Sheet"
    sheet = base
    suffix = 1
    while sheet in used:
        marker = f" {suffix}"
        sheet = f"{base[:31 - len(marker)]}{marker}"
        suffix += 1
    used.add(sheet)
    return sheet


def pmt_schedule_workbook_bytes(draft, route_filter="Both Route Options"):
    schedule_view, route_view = pmt_export_views(draft, route_filter)
    buffer = io.BytesIO()
    used_sheets = set()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        if schedule_view.empty:
            schedule_view.to_excel(writer, index=False, sheet_name="Schedule")
        else:
            month_sort = draft[["month", "month_start"]].drop_duplicates().copy()
            month_sort["_month_sort"] = pd.to_datetime(month_sort["month_start"], errors="coerce")
            for month in month_sort.sort_values("_month_sort")["month"].tolist():
                month_df = schedule_view[schedule_view["Month"] == month]
                month_df.to_excel(writer, index=False, sheet_name=safe_sheet_name(str(month).split()[0], used_sheets))
        if route_filter == "Both Route Options" and not route_view.empty:
            for route_type in [HOME_ROUTE, NEXT_ROUTE]:
                route_sheet = route_view[route_view["Route Type"] == route_type]
                route_sheet.to_excel(writer, index=False, sheet_name=safe_sheet_name(route_type[:31], used_sheets))
        else:
            route_view.to_excel(writer, index=False, sheet_name=safe_sheet_name("Recommended Routes", used_sheets))
    return buffer.getvalue()


def build_pmt_schedule_pdf(draft, filename, title, technician=None, route_filter="Both Route Options"):
    schedule_view, route_view = pmt_export_views(draft, route_filter)
    path = REPORT_DIR / filename
    doc = SimpleDocTemplate(str(path), pagesize=landscape(letter), rightMargin=24, leftMargin=24, topMargin=24, bottomMargin=24)
    styles = getSampleStyleSheet()
    small = ParagraphStyle("Small", parent=styles["Normal"], fontSize=7, leading=8)
    section_style = ParagraphStyle("PMTSection", parent=styles["Heading2"], fontSize=11, leading=13, spaceAfter=6)
    story = [
        Paragraph(title, styles["Title"]),
        Paragraph(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}", styles["Normal"]),
    ]
    if technician:
        story.append(Paragraph(f"Technician: {technician}", styles["Normal"]))
    story.append(Spacer(1, 10))
    if schedule_view.empty:
        story.append(Paragraph("No PMT schedule records are available.", styles["Normal"]))
    else:
        for tech_index, tech in enumerate(sorted(schedule_view["Technician"].dropna().unique())):
            if tech_index and not technician:
                story.append(PageBreak())
            tech_schedule = schedule_view[schedule_view["Technician"] == tech]
            for month in tech_schedule["Month"].drop_duplicates().tolist():
                group = tech_schedule[tech_schedule["Month"] == month]
                story.append(Paragraph(f"{tech} - {month}", section_style))
                rows = [["Stop", "Store/Site", "Address", "City", "State", "Status"]]
                for _, row in group.iterrows():
                    rows.append([row["Stop Number"], row["Store/Site Number"], Paragraph(str(row["Address"] or ""), small), row["City"], row["State"], row["Status"]])
                table = Table(rows, repeatRows=1, colWidths=[36, 62, 250, 92, 42, 72])
                table.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 7),
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cbd5e1")),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]))
                story.append(table)
                story.append(Spacer(1, 8))
        story.append(PageBreak())
        story.append(Paragraph("Recommended Route Options", styles["Heading1"]))
        for route_type in route_view["Route Type"].drop_duplicates().tolist():
            story.append(Paragraph(route_type, styles["Heading2"]))
            story.append(Paragraph(route_notes(route_type), styles["Normal"]))
            story.append(Spacer(1, 6))
            route_type_view = route_view[route_view["Route Type"] == route_type]
            for tech in sorted(route_type_view["Technician"].dropna().unique()):
                tech_routes = route_type_view[route_type_view["Technician"] == tech]
                for month in tech_routes["Month"].drop_duplicates().tolist():
                    group = tech_routes[tech_routes["Month"] == month]
                    story.append(Paragraph(f"{tech} - {month}", section_style))
                    rows = [["Order", "Store", "Address", "From Home", "From Previous", "Drive Time"]]
                    for _, row in group.iterrows():
                        rows.append([row["Route Order"], row["Store Number"], Paragraph(str(row["Store Address"] or ""), small), row["Distance From Home"], row["Distance From Previous Stop"], row["Estimated Drive Time"] or "Unavailable"])
                    table = Table(rows, repeatRows=1, colWidths=[36, 62, 250, 82, 92, 110])
                    table.setStyle(TableStyle([
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#334155")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                        ("FONTSIZE", (0, 0), (-1, -1), 7),
                        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cbd5e1")),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ]))
                    story.append(table)
                    story.append(Spacer(1, 8))
    doc.build(story)
    log_action("PMT schedule PDF exported", "reports", description=title)
    return path


def render_pmt_export_controls(export_draft, key_prefix):
    if export_draft.empty:
        st.info("Generate a PMT draft or select a published PMT schedule run, then the export buttons will appear here.")
        return
    st.subheader("PMT Schedule Exports")
    route_filter = st.radio(
        "Route export option",
        ROUTE_EXPORT_OPTIONS,
        horizontal=True,
        index=2,
        key=f"{key_prefix}_route_export_option",
    )
    full_excel, full_pdf = st.columns(2)
    full_excel.download_button(
        "Full Team Excel",
        data=pmt_schedule_workbook_bytes(export_draft, route_filter),
        file_name="pmt_full_team_schedule.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"{key_prefix}_full_team_excel",
    )
    if full_pdf.button("Build Full Team PDF", key=f"{key_prefix}_full_team_pdf_button"):
        path = build_pmt_schedule_pdf(export_draft, "pmt_full_team_schedule.pdf", "PMT Full Team Schedule", route_filter=route_filter)
        st.download_button("Download Full Team PDF", data=pdf_bytes(path), file_name="pmt_full_team_schedule.pdf", key=f"{key_prefix}_full_team_pdf_download")
    tech_options = sorted(export_draft["technician"].dropna().unique().tolist())
    if not tech_options:
        st.info("No technician names are available for individual exports.")
        return
    selected_export_tech = st.selectbox("Individual Technician", tech_options, key=f"{key_prefix}_individual_export_tech")
    individual = export_draft[export_draft["technician"] == selected_export_tech].copy()
    ind_excel, ind_pdf = st.columns(2)
    ind_excel.download_button(
        "Individual Excel",
        data=pmt_schedule_workbook_bytes(individual, route_filter),
        file_name=f"pmt_schedule_{key(selected_export_tech) or 'technician'}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"{key_prefix}_individual_excel",
    )
    if ind_pdf.button("Build Individual PDF", key=f"{key_prefix}_individual_pdf_button"):
        path = build_pmt_schedule_pdf(individual, f"pmt_schedule_{key(selected_export_tech) or 'technician'}.pdf", "PMT Individual Schedule", selected_export_tech, route_filter)
        st.download_button("Download Individual PDF", data=pdf_bytes(path), file_name=f"pmt_schedule_{key(selected_export_tech) or 'technician'}.pdf", key=f"{key_prefix}_individual_pdf_download")


def published_pmt_run_export_draft(run_id):
    df = safe_query(
        """
        select si.schedule_date, si.sequence_number, si.status, si.completion_notes as notes,
               e.id as employee_id, e.full_name as technician, e.home_latitude, e.home_longitude,
               s.id as store_id, s.store_number, s.address, s.city, s.state, s.zip,
               s.latitude, s.longitude
        from schedule_items si
        left join employees e on e.id = si.employee_id
        left join stores s on s.id = si.store_id
        where si.pmt_schedule_run_id = :run_id
          and si.work_type = 'PMT'
        order by si.schedule_date, e.full_name, si.sequence_number, s.store_number
        """,
        {"run_id": int(run_id)},
    )
    if df.empty:
        return pd.DataFrame()
    df = df.copy()
    df["schedule_date"] = pd.to_datetime(df["schedule_date"], errors="coerce")
    df = df.dropna(subset=["schedule_date"])
    if df.empty:
        return pd.DataFrame()
    df["month_start"] = df["schedule_date"].dt.to_period("M").dt.to_timestamp()
    df["month"] = df["month_start"].apply(lambda value: month_label(value.date()))
    df["schedule_date"] = df["schedule_date"].dt.date
    df["month_start"] = df["month_start"].dt.date
    df["work_type"] = "PMT"
    df["estimated_drive_time"] = ""
    df["distance_from_home"] = df.apply(
        lambda row: round(
            haversine_miles(float(row["home_latitude"]), float(row["home_longitude"]), float(row["latitude"]), float(row["longitude"])),
            1,
        )
        if pd.notna(row.get("home_latitude"))
        and pd.notna(row.get("home_longitude"))
        and pd.notna(row.get("latitude"))
        and pd.notna(row.get("longitude"))
        else None,
        axis=1,
    )
    previous_distances = {}
    for group_key, group in df.sort_values(["employee_id", "month_start", "sequence_number", "store_number"]).groupby(["employee_id", "month"], dropna=False):
        prev_lat = to_float(group.iloc[0].get("home_latitude"))
        prev_lon = to_float(group.iloc[0].get("home_longitude"))
        for idx, row in group.iterrows():
            lat = to_float(row.get("latitude"))
            lon = to_float(row.get("longitude"))
            if prev_lat is not None and prev_lon is not None and lat is not None and lon is not None:
                previous_distances[idx] = round(haversine_miles(prev_lat, prev_lon, lat, lon), 1)
                prev_lat = lat
                prev_lon = lon
            else:
                previous_distances[idx] = None
    df["miles_from_previous_stop"] = df.index.map(previous_distances)
    return df


def build_pmt_draft(assignments, start_month, months, targets, direction, avoid_weekends, avoid_holidays, avoid_pto, schedule_mode):
    rows = []
    unscheduled = []
    for employee_id, tech_df in assignments.groupby("employee_id"):
        tech_df = tech_df.copy()
        tech_name = tech_df.iloc[0]["technician_name"]
        home_lat = to_float(tech_df.iloc[0]["home_latitude"])
        home_lon = to_float(tech_df.iloc[0]["home_longitude"])
        if home_lat is None or home_lon is None:
            unscheduled.extend(
                {
                    "Technician": tech_name,
                    "Store Number": row["store_number"],
                    "Reason": "Technician missing home latitude/longitude",
                }
                for _, row in tech_df.iterrows()
            )
            continue
        tech_df["distance_from_home"] = tech_df.apply(
            lambda row: haversine_miles(home_lat, home_lon, float(row["latitude"]), float(row["longitude"]))
            if pd.notna(row["latitude"]) and pd.notna(row["longitude"]) else None,
            axis=1,
        )
        missing_store_coords = tech_df[tech_df["distance_from_home"].isna()]
        for _, row in missing_store_coords.iterrows():
            unscheduled.append({"Technician": tech_name, "Store Number": row["store_number"], "Reason": "Store missing latitude/longitude"})
        schedulable = tech_df.dropna(subset=["distance_from_home"]).copy()
        target = int(targets.get(int(employee_id), 10))
        capacity = target * int(months)
        scheduled = schedulable.sort_values(["distance_from_home", "store_number"], ascending=[True, True]).head(capacity).copy()
        scheduled_indexes = scheduled.index.tolist()
        left = schedulable.drop(index=scheduled_indexes, errors="ignore")
        for _, row in left.iterrows():
            unscheduled.append({"Technician": tech_name, "Store Number": row["store_number"], "Reason": "Not enough cycle capacity"})
        remaining = scheduled.copy()
        for month_index in range(int(months)):
            if remaining.empty or not target:
                continue
            cycle_month = add_months(start_month, month_index)
            routed_rows = home_distance_route(remaining, home_lat, home_lon, limit=target)
            remaining = remaining.drop(index=[row.name for row in routed_rows], errors="ignore")
            for sequence_number, row in enumerate(routed_rows, start=1):
                schedule_date = first_workday(cycle_month, avoid_weekends, avoid_holidays, int(employee_id), avoid_pto)
                if schedule_mode == "Monthly schedule with daily stops":
                    schedule_date = first_workday(cycle_month + timedelta(days=(sequence_number - 1)), avoid_weekends, avoid_holidays, int(employee_id), avoid_pto)
                rows.append(
                    {
                        "technician": tech_name,
                        "employee_id": int(employee_id),
                        "month": month_label(cycle_month),
                        "month_start": cycle_month,
                        "schedule_date": schedule_date,
                        "sequence_number": sequence_number,
                        "store_id": int(row["store_id"]),
                        "store_number": row["store_number"],
                        "address": row.get("store_address", ""),
                        "city": row.get("store_city", ""),
                        "state": row.get("store_state", ""),
                        "zip": row.get("store_zip", ""),
                        "home_latitude": home_lat,
                        "home_longitude": home_lon,
                        "latitude": row.get("latitude"),
                        "longitude": row.get("longitude"),
                        "distance_from_home": round(float(row["distance_from_home"]), 1),
                        "miles_from_previous_stop": round(float(row.get("miles_from_previous_stop", row["distance_from_home"])), 1),
                        "estimated_drive_time": "",
                        "work_type": "PMT",
                        "status": "Scheduled",
                        "notes": "Closest-to-home monthly route order",
                    }
                )
    return pd.DataFrame(rows), pd.DataFrame(unscheduled)


def publish_draft(preview, run_name, start_month, months, default_target, direction, schedule_mode, replace_existing):
    if preview.empty:
        return None
    cycle_end = add_months(start_month, months) - timedelta(days=1)
    cycle_label = f"{month_label(start_month)} - {month_label(add_months(start_month, months - 1))}"
    with session_scope() as session:
        if replace_existing:
            existing_items = session.scalars(
                select(ScheduleItem).where(
                    ScheduleItem.work_type == "PMT",
                    ScheduleItem.schedule_date >= start_month,
                    ScheduleItem.schedule_date <= cycle_end,
                )
            ).all()
            for item in existing_items:
                session.delete(item)
        run = PMTScheduleRun(
            run_name=run_name,
            cycle_start=start_month,
            cycle_end=cycle_end,
            months=months,
            default_monthly_target=default_target,
            direction=direction,
            schedule_mode=schedule_mode,
            distance_method="Estimated straight-line distance",
            technician_count=int(preview["employee_id"].nunique()),
            store_count=len(preview),
            unscheduled_count=0,
            created_by=st.session_state.get("username", ""),
            notes=cycle_label,
        )
        session.add(run)
        session.flush()
        schedule = Schedule(
            schedule_name=run_name,
            schedule_type="PMT Monthly Auto-Scheduler",
            start_date=start_month,
            end_date=cycle_end,
            status="Published",
            created_by=st.session_state.get("username", ""),
            notes=f"Schedule Source: PMT Monthly Auto-Scheduler | Run ID: {run.id} | Cycle: {cycle_label}",
        )
        session.add(schedule)
        session.flush()
        created = 0
        skipped = 0
        for _, row in preview.iterrows():
            month_start_value = pd.to_datetime(row["month_start"]).date() if not isinstance(row["month_start"], date) else row["month_start"]
            schedule_date_value = pd.to_datetime(row["schedule_date"]).date() if not isinstance(row["schedule_date"], date) else row["schedule_date"]
            month_end = add_months(month_start_value, 1) - timedelta(days=1)
            duplicate = session.scalar(
                select(ScheduleItem.id).where(
                    ScheduleItem.employee_id == int(row["employee_id"]),
                    ScheduleItem.store_id == int(row["store_id"]),
                    ScheduleItem.work_type == "PMT",
                    ScheduleItem.schedule_date >= month_start_value,
                    ScheduleItem.schedule_date <= month_end,
                )
            )
            if duplicate and not replace_existing:
                skipped += 1
                continue
            session.add(
                ScheduleItem(
                    schedule_id=schedule.id,
                    schedule_date=schedule_date_value,
                    sequence_number=int(row["sequence_number"]),
                    store_id=int(row["store_id"]),
                    employee_id=int(row["employee_id"]),
                    work_type="PMT",
                    status=row.get("status", "Scheduled"),
                    schedule_source="PMT Monthly Auto-Scheduler",
                    pmt_schedule_run_id=run.id,
                    cycle_label=cycle_label,
                    completion_notes=row.get("notes", ""),
                )
            )
            created += 1
        run.store_count = created
        run_id = run.id
    log_action("pmt schedule run published", "pmt_schedule_runs", int(run_id), f"{created} items created, {skipped} skipped")
    return {"run_id": run_id, "created": created, "skipped": skipped}


section_header("Step 1: Choose Assignment Source", "Use assignments already saved in the app, or upload a PMT assigned-store file. Employee home addresses come from Employees by default.", "blue")
source_choice = st.radio("Assignment source", ["Use existing PMT assignments in the app", "Upload PMT assignment Excel/CSV"], horizontal=True)
uploaded_assignments = pd.DataFrame()
upload_problems = pd.DataFrame()

if source_choice == "Upload PMT assignment Excel/CSV":
    section_header(
        "Step 2: Upload Assignment File",
        "Upload the PMT assigned-store file. The app will detect PMT, site number, latitude, and longitude automatically.",
        "gray",
    )
    upload = st.file_uploader("Upload PMT assignment file", type=["xlsx", "xls", "xlsm", "csv"], key="pmt_assignment_upload")
    if upload:
        assignment_scans = scan_workbook(upload, "assignments")
        scan_issues = scan_issue_rows(assignment_scans)
        if not scan_issues.empty:
            with st.expander("Upload scan warnings", expanded=False):
                st.dataframe(scan_issues, use_container_width=True, hide_index=True)
                if st.session_state.get("account_role") == "Admin":
                    technical = [item.get("technical_detail") for item in assignment_scans if item.get("technical_detail")]
                    if technical:
                        st.caption("Admin debug details")
                        st.code("\n\n".join(technical))
        if not assignment_scans or all(item["df"].empty for item in assignment_scans):
            st.error("No usable rows were found in this upload. Check that the workbook has a visible sheet with assignment data.")
            st.stop()
        sheet_names = [item["sheet"] for item in assignment_scans]
        if st.button("Auto-Detect Columns", type="secondary"):
            for state_key in list(st.session_state.keys()):
                if state_key.startswith("pmt_map_") or state_key.startswith("pmt_addr_") or state_key in {"pmt_assignment_sheet", "pmt_address_sheet"}:
                    st.session_state.pop(state_key, None)
            st.rerun()
        st.caption("The app automatically matches common column names like PMT, Site Number, Lat, Lon, State, and Type. Only open Advanced Column Mapping if something looks wrong.")
        assignment_default_index = 0
        address_default_index = detected_sheet_index(sheet_names, upload, "address")
        home_source = st.radio(
            "Home Address Source",
            ["Use employee addresses already saved in the app", "Upload a separate home address sheet"],
            horizontal=True,
            index=0,
        )
        assignment_sheet = st.selectbox("Assigned store sheet", sheet_names, index=assignment_default_index, key="pmt_assignment_sheet")
        assignment_scan = next(item for item in assignment_scans if item["sheet"] == assignment_sheet)
        incoming = assignment_scan["df"]
        normalized = normalize_pmt_assignment_columns(incoming)
        original_columns = incoming.columns.tolist()
        mapping_options = [""] + original_columns
        smart_defaults = {field: match.column for field, match in assignment_scan["mapping"].items()}
        defaults = {
            "technician_name": smart_defaults.get("full_name") or smart_defaults.get("assigned_pmt") or best_column(original_columns, "technician_name", "assignment"),
            "store_number": smart_defaults.get("store_number") or best_column(original_columns, "store_number", "assignment"),
            "store_state": smart_defaults.get("state") or best_column(original_columns, "store_state", "assignment"),
            "latitude": smart_defaults.get("latitude") or best_column(original_columns, "latitude", "assignment"),
            "longitude": smart_defaults.get("longitude") or best_column(original_columns, "longitude", "assignment"),
            "store_address": smart_defaults.get("address") or best_column(original_columns, "store_address", "assignment"),
            "store_city": smart_defaults.get("city") or best_column(original_columns, "store_city", "assignment"),
            "store_zip": smart_defaults.get("zip") or best_column(original_columns, "store_zip", "assignment"),
        }
        missing_required_columns = not defaults["technician_name"] or not defaults["store_number"]
        det1, det2, det3, det4, det5 = st.columns(5)
        det1.metric("Assigned Store Sheet", assignment_sheet)
        st.caption(f"Header row detected: {assignment_scan['header_row'] + 1}. Rows detected: {assignment_scan['rows']:,}.")
        det2.metric("Technician Column", defaults["technician_name"] or "Not found")
        det3.metric("Store Number Column", defaults["store_number"] or "Not found")
        det4.metric("Latitude Column", defaults["latitude"] or "Database fallback")
        det5.metric("Longitude Column", defaults["longitude"] or "Database fallback")
        if missing_required_columns:
            st.error("The app could not find the PMT technician column or store number column. Open Advanced Column Mapping and choose those two columns.")
        else:
            st.success("Ready to validate. Advanced mapping is only needed if the detected columns are wrong.")

        with st.expander("Advanced Column Mapping", expanded=missing_required_columns):
            st.caption("Only Technician Name and Store Number are required. Store coordinates are used from the upload when present, otherwise from the saved Stores database.")
            c1, c2 = st.columns(2)
            tech_col = selectbox_with_default(c1, "Technician / PMT Name", mapping_options, defaults["technician_name"], "pmt_map_tech_col")
            store_col = selectbox_with_default(c2, "Store / Site Number", mapping_options, defaults["store_number"], "pmt_map_store_col")
            c3, c4, c5 = st.columns(3)
            lat_col = selectbox_with_default(c3, "Store Latitude", mapping_options, defaults["latitude"], "pmt_map_lat_col")
            lon_col = selectbox_with_default(c4, "Store Longitude", mapping_options, defaults["longitude"], "pmt_map_lon_col")
            store_state_col = selectbox_with_default(c5, "Store State", mapping_options, defaults["store_state"], "pmt_map_store_state_col")
            show_optional_store_address = st.checkbox("Show optional store address fields", value=False)
            store_address_col = defaults["store_address"]
            store_city_col = defaults["store_city"]
            store_zip_col = defaults["store_zip"]
            if show_optional_store_address:
                oc1, oc2, oc3 = st.columns(3)
                store_address_col = selectbox_with_default(oc1, "Store Address", mapping_options, defaults["store_address"], "pmt_map_store_address_col")
                store_city_col = selectbox_with_default(oc2, "Store City", mapping_options, defaults["store_city"], "pmt_map_store_city_col")
                store_zip_col = selectbox_with_default(oc3, "Store Zip", mapping_options, defaults["store_zip"], "pmt_map_store_zip_col")
        tech_col = st.session_state.get("pmt_map_tech_col", defaults["technician_name"])
        store_col = st.session_state.get("pmt_map_store_col", defaults["store_number"])
        lat_col = st.session_state.get("pmt_map_lat_col", defaults["latitude"])
        lon_col = st.session_state.get("pmt_map_lon_col", defaults["longitude"])
        store_state_col = st.session_state.get("pmt_map_store_state_col", defaults["store_state"])
        store_address_col = st.session_state.get("pmt_map_store_address_col", defaults["store_address"])
        store_city_col = st.session_state.get("pmt_map_store_city_col", defaults["store_city"])
        store_zip_col = st.session_state.get("pmt_map_store_zip_col", defaults["store_zip"])
        selected = {
            "technician_name": tech_col,
            "store_number": store_col,
            "store_address": store_address_col,
            "store_city": store_city_col,
            "store_state": store_state_col,
            "store_zip": store_zip_col,
            "latitude": lat_col,
            "longitude": lon_col,
        }
        mapped = apply_column_mapping(normalized, incoming, selected)
        if not tech_col or not store_col:
            st.error("The assigned-store sheet needs a Technician Name column and a Store Number column before it can match records.")

        if home_source == "Upload a separate home address sheet":
            st.markdown("#### Optional Home Address Sheet")
            st.caption("Use this only when Employee Admin does not already have home addresses. These values will be matched by technician name.")
            address_sheet_choices = sheet_names
            address_sheet = st.selectbox(
                "Sheet with PMT home addresses",
                address_sheet_choices,
                index=address_default_index,
                key="pmt_address_sheet",
            )
            address_incoming = read_upload_sheet(upload, address_sheet)
            address_normalized = normalize_pmt_assignment_columns(address_incoming)
            address_columns = address_incoming.columns.tolist()
            address_options = [""] + address_columns
            addr_missing = not best_column(address_columns, "technician_name", "address") or not best_column(address_columns, "home_address", "address")
            with st.expander("Home Address Column Mapping", expanded=addr_missing):
                a1, a2, a3 = st.columns(3)
                address_tech_col = selectbox_with_default(a1, "Technician Name", address_options, best_column(address_columns, "technician_name", "address"), "pmt_addr_tech_col")
                address_home_col = selectbox_with_default(a2, "Home Address", address_options, best_column(address_columns, "home_address", "address"), "pmt_addr_home_col")
                address_city_col = selectbox_with_default(a3, "Home City", address_options, best_column(address_columns, "home_city", "address"), "pmt_addr_city_col")
                a4, a5, a6 = st.columns(3)
                address_state_col = selectbox_with_default(a4, "Home State", address_options, best_column(address_columns, "home_state", "address"), "pmt_addr_state_col")
                address_zip_col = selectbox_with_default(a5, "Home Zip", address_options, best_column(address_columns, "home_zip", "address"), "pmt_addr_zip_col")
                address_home_lat_col = selectbox_with_default(a6, "Home Latitude", address_options, best_column(address_columns, "home_latitude", "address"), "pmt_addr_home_lat_col")
                a7, _ = st.columns(2)
                address_home_lon_col = selectbox_with_default(a7, "Home Longitude", address_options, best_column(address_columns, "home_longitude", "address"), "pmt_addr_home_lon_col")
            address_selected = {
                "technician_name": st.session_state.get("pmt_addr_tech_col", best_column(address_columns, "technician_name", "address")),
                "home_address": st.session_state.get("pmt_addr_home_col", best_column(address_columns, "home_address", "address")),
                "home_city": st.session_state.get("pmt_addr_city_col", best_column(address_columns, "home_city", "address")),
                "home_state": st.session_state.get("pmt_addr_state_col", best_column(address_columns, "home_state", "address")),
                "home_zip": st.session_state.get("pmt_addr_zip_col", best_column(address_columns, "home_zip", "address")),
                "home_latitude": st.session_state.get("pmt_addr_home_lat_col", best_column(address_columns, "home_latitude", "address")),
                "home_longitude": st.session_state.get("pmt_addr_home_lon_col", best_column(address_columns, "home_longitude", "address")),
            }
            address_mapped = apply_column_mapping(address_normalized, address_incoming, address_selected)
            mapped = merge_home_address_sheet(mapped, address_mapped)
            preview_cols = [col for col in ["technician_name", "home_address", "home_city", "home_state", "home_zip", "home_latitude", "home_longitude"] if col in address_mapped.columns]
            if preview_cols:
                st.dataframe(address_mapped[preview_cols].drop_duplicates().head(25), use_container_width=True, hide_index=True)

        employee_import_result = ensure_uploaded_pmt_employees(mapped)
        if employee_import_result["created"] or employee_import_result["updated"]:
            st.info(
                f"Prepared PMT employee records from upload: "
                f"{employee_import_result['created']} created, {employee_import_result['updated']} updated/reactivated."
            )
        uploaded_assignments, upload_problems = prepare_uploaded_assignments(mapped)
        upload_count = int(mapped["store_number"].astype(str).str.strip().ne("").sum()) if "store_number" in mapped.columns else len(mapped)
        match_cols = st.columns(4)
        match_cols[0].metric("Rows in Upload", f"{len(mapped):,}")
        match_cols[1].metric("Store Rows Found", f"{upload_count:,}")
        match_cols[2].metric("Matched Stores", f"{uploaded_assignments['store_id'].nunique():,}" if not uploaded_assignments.empty else "0")
        match_cols[3].metric("Matched PMTs", f"{uploaded_assignments['employee_id'].nunique():,}" if not uploaded_assignments.empty else "0")
        preview_columns = [
            col
            for col in [
                "technician_name",
                "store_number",
                "store_state",
                "latitude",
                "longitude",
            ]
            if col in mapped.columns
        ]
        if home_source == "Upload a separate home address sheet":
            matched_home_addresses = mapped["home_address"].astype(str).str.strip().ne("").sum() if "home_address" in mapped.columns else 0
            st.success(f"Matched home address data onto {matched_home_addresses:,} assigned-store rows.")
        st.dataframe(mapped[preview_columns].head(50) if preview_columns else mapped.head(50), use_container_width=True, hide_index=True)
else:
    section_header("Step 2: Confirm PMT Assignments", "Review existing PMT assignments already saved in Stores and Employees.", "gray")
    uploaded_assignments = current_assignments_from_database()
    if uploaded_assignments.empty:
        st.info("No PMT assignments were found. To continue, either upload a PMT assignment file or assign stores to PMTs under Stores / Areas and Maps.")
        b1, b2, b3 = st.columns(3)
        b1.page_link("pages/13_PMT_Monthly_Scheduler.py", label="Upload PMT Assignment File")
        b2.page_link("pages/4_Map_Center.py", label="Open Areas and Maps")
        b3.page_link("pages/2_Employees.py", label="Open Employees")
    else:
        st.dataframe(uploaded_assignments.head(100), use_container_width=True, hide_index=True)

assignments = enrich_assignments(uploaded_assignments)
section_header("Step 3: Confirm PMT Assignments", "Confirm the upload matched active PMTs, saved stores, store coordinates, and employee home locations.", "yellow")
summary, problems = validation_summary(assignments)
if assignments.empty:
    st.warning("No PMT assignments found yet. Upload an assignment file or assign stores to PMTs in Stores / Areas and Maps.")
    cta1, cta2, cta3 = st.columns(3)
    cta1.page_link("pages/13_PMT_Monthly_Scheduler.py", label="Upload PMT Assignment File")
    cta2.page_link("pages/4_Map_Center.py", label="Open Areas and Maps")
    cta3.page_link("pages/2_Employees.py", label="Open Employees")
else:
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Rows", summary["Rows"])
    m2.metric("PMTs Matched", summary["Technicians"])
    m3.metric("Stores Assigned", summary["Stores"])
    m4.metric("Stores With Coordinates", summary["Stores With Coordinates"])
    m5.metric("Stores Missing Location", summary["Stores Missing Coordinates"])
    m6.metric("PMTs Missing Home Coordinates", summary["Missing Home Coordinates"])
    if not upload_problems.empty:
        st.warning("Some upload rows need review. The table below shows whether the issue is a store match, inactive store, or employee match.")
        st.dataframe(upload_problems, use_container_width=True, hide_index=True)
    if source_choice == "Upload PMT assignment Excel/CSV" and not assignments.empty:
        st.info("This will save the PMT-to-store assignments from the uploaded file into the app. It will not publish a schedule yet.")
        if st.button("Save PMT Assignments", type="secondary"):
            with session_scope() as session:
                saved_stores = 0
                saved_employees = set()
                employee_team_ids = {}
                employee_store_ids = {}
                for _, row in assignments.iterrows():
                    employee = session.get(Employee, int(row["employee_id"]))
                    store = session.get(Store, int(row["store_id"]))
                    if employee:
                        if clean(row.get("home_address", "")):
                            employee.home_address = clean(row.get("home_address", ""))
                        if clean(row.get("home_city", "")):
                            employee.home_city = clean(row.get("home_city", ""))
                        if clean(row.get("home_state", "")):
                            employee.home_state = clean(row.get("home_state", ""))
                        if clean(row.get("home_zip", "")):
                            employee.home_zip = clean(row.get("home_zip", ""))
                        if pd.notna(row.get("home_latitude")):
                            employee.home_latitude = float(row.get("home_latitude"))
                        if pd.notna(row.get("home_longitude")):
                            employee.home_longitude = float(row.get("home_longitude"))
                        saved_employees.add(int(row["employee_id"]))
                        team = session.query(Team).filter(Team.team_name == employee.full_name, Team.team_type == "PMT").first()
                        if not team:
                            team = Team(team_name=employee.full_name, team_type="PMT", city=employee.home_city or "", state=employee.home_state or "", active=True)
                            session.add(team)
                            session.flush()
                        else:
                            team.active = True
                        employee_team_ids[int(employee.id)] = int(team.id)
                    if store:
                        store.assigned_pmt_employee_id = int(row["employee_id"])
                        if int(row["employee_id"]) in employee_team_ids:
                            store.assigned_pmt_team_id = employee_team_ids[int(row["employee_id"])]
                        employee_store_ids.setdefault(int(row["employee_id"]), []).append(int(store.id))
                        saved_stores += 1
                for employee_id, team_id in employee_team_ids.items():
                    employee = session.get(Employee, int(employee_id))
                    area = session.query(MapArea).filter(MapArea.team_id == int(team_id), MapArea.area_type == "PMT", MapArea.active == True).first()
                    store_ids = sorted(employee_store_ids.get(int(employee_id), []))
                    if area:
                        area.area_name = employee.full_name if employee else area.area_name
                        area.employee_id = int(employee_id)
                        area.assigned_store_ids = json.dumps(store_ids)
                    else:
                        session.add(
                            MapArea(
                                area_name=employee.full_name if employee else f"PMT {employee_id}",
                                area_type="PMT",
                                team_id=int(team_id),
                                employee_id=int(employee_id),
                                assignment_type="PMT area",
                                team_members=json.dumps([int(employee_id)]),
                                home_base=", ".join([value for value in [employee.home_city if employee else "", employee.home_state if employee else ""] if value]),
                                geometry_json=json.dumps({"type": "Polygon", "coordinates": [[]]}),
                                assigned_store_ids=json.dumps(store_ids),
                                color=(employee.color if employee else None) or stable_color(employee.full_name if employee else str(employee_id)),
                                active=True,
                            )
                        )
            st.success(
                f"Saved PMT assignments successfully. Technicians updated: {len(saved_employees)}. "
                f"Stores assigned: {saved_stores}. Stores skipped: {len(upload_problems)}. Problems found: {len(upload_problems) + len(problems)}."
            )
            st.rerun()
    if problems.empty:
        st.success("Data check passed. You can generate a draft schedule.")
    else:
        st.dataframe(problems, use_container_width=True, hide_index=True)
        st.info("Only Must Fix items block scheduling. Use the tools below for employee home locations, or open Stores to fix store coordinates.")

    section_header("Step 4: Fix Blocking Problems", "Fix only the items that stop scheduling, like missing employee home coordinates or stores with no usable location.", "yellow")
    missing_home = assignments.drop_duplicates("employee_id")
    missing_home = missing_home[missing_home[["home_latitude", "home_longitude"]].isna().any(axis=1)]
    if not missing_home.empty:
        with st.expander("Enter Missing Technician Home Coordinates", expanded=True):
            st.caption("Use address lookup for exact home coordinates. If it cannot find the street, use City/ZIP Estimate so the PMT scheduler can keep moving.")
            edits = st.data_editor(
                missing_home[["employee_id", "technician_name", "home_address", "home_city", "home_state", "home_zip", "home_latitude", "home_longitude"]],
                use_container_width=True,
                hide_index=True,
                disabled=["employee_id", "technician_name"],
                key="pmt_home_coord_editor",
            )
            geo_col, estimate_col, save_col = st.columns(3)
            if geo_col.button("Find Coordinates From Address", type="primary"):
                found = 0
                not_found = []
                found_details = []
                with session_scope() as session:
                    for _, row in edits.iterrows():
                        if to_float(row.get("home_latitude")) is not None and to_float(row.get("home_longitude")) is not None:
                            continue
                        result = geocode_address(
                            row.get("home_address", ""),
                            row.get("home_city", ""),
                            row.get("home_state", ""),
                            row.get("home_zip", ""),
                        )
                        if not result:
                            result = local_coordinate_estimate(
                                row.get("home_city", ""),
                                row.get("home_state", ""),
                                row.get("home_zip", ""),
                            )
                        if not result:
                            not_found.append(
                                {
                                    "Technician": row["technician_name"],
                                    "Address Tried": build_address(
                                        row.get("home_address", ""),
                                        row.get("home_city", ""),
                                        row.get("home_state", ""),
                                        row.get("home_zip", ""),
                                    ),
                                }
                            )
                            continue
                        employee = session.get(Employee, int(row["employee_id"]))
                        if employee:
                            employee.home_address = clean(row.get("home_address", "")) or employee.home_address
                            employee.home_city = clean(row.get("home_city", "")) or employee.home_city
                            employee.home_state = clean(row.get("home_state", "")) or employee.home_state
                            employee.home_zip = clean(row.get("home_zip", "")) or employee.home_zip
                            employee.home_latitude = float(result["latitude"])
                            employee.home_longitude = float(result["longitude"])
                            found += 1
                            found_details.append(
                                {
                                    "Technician": row["technician_name"],
                                    "Match": result.get("match_quality", "Address match"),
                                    "Found Location": result.get("display_name", ""),
                                }
                            )
                        time.sleep(1)
                if found:
                    st.success(f"Found and saved coordinates for {found} technician(s).")
                    if found_details:
                        st.dataframe(pd.DataFrame(found_details), use_container_width=True, hide_index=True)
                if not_found:
                    st.warning("These addresses still could not be found. Check spelling, city, state, and ZIP, or enter coordinates manually.")
                    st.dataframe(pd.DataFrame(not_found), use_container_width=True, hide_index=True)
                st.rerun()
            if estimate_col.button("Use City/ZIP Estimate", type="secondary"):
                estimated = 0
                not_estimated = []
                estimated_details = []
                with session_scope() as session:
                    for _, row in edits.iterrows():
                        if to_float(row.get("home_latitude")) is not None and to_float(row.get("home_longitude")) is not None:
                            continue
                        result = local_coordinate_estimate(
                            row.get("home_city", ""),
                            row.get("home_state", ""),
                            row.get("home_zip", ""),
                        )
                        if not result:
                            not_estimated.append(
                                {
                                    "Technician": row["technician_name"],
                                    "City": row.get("home_city", ""),
                                    "State": row.get("home_state", ""),
                                    "Zip": row.get("home_zip", ""),
                                }
                            )
                            continue
                        employee = session.get(Employee, int(row["employee_id"]))
                        if employee:
                            employee.home_address = clean(row.get("home_address", "")) or employee.home_address
                            employee.home_city = clean(row.get("home_city", "")) or employee.home_city
                            employee.home_state = clean(row.get("home_state", "")) or employee.home_state
                            employee.home_zip = clean(row.get("home_zip", "")) or employee.home_zip
                            employee.home_latitude = float(result["latitude"])
                            employee.home_longitude = float(result["longitude"])
                            estimated += 1
                            estimated_details.append(
                                {
                                    "Technician": row["technician_name"],
                                    "Estimate Used": result.get("display_name", ""),
                                    "Latitude": result["latitude"],
                                    "Longitude": result["longitude"],
                                }
                            )
                if estimated:
                    st.success(f"Saved city/ZIP coordinate estimates for {estimated} technician(s).")
                    st.dataframe(pd.DataFrame(estimated_details), use_container_width=True, hide_index=True)
                if not_estimated:
                    st.warning("These technicians did not have enough nearby saved store data for a city/ZIP estimate.")
                    st.dataframe(pd.DataFrame(not_estimated), use_container_width=True, hide_index=True)
                st.rerun()
            if save_col.button("Save Manual Home Coordinates", type="secondary"):
                with session_scope() as session:
                    saved = 0
                    for _, row in edits.iterrows():
                        lat = to_float(row.get("home_latitude"))
                        lon = to_float(row.get("home_longitude"))
                        if lat is None or lon is None:
                            continue
                        employee = session.get(Employee, int(row["employee_id"]))
                        if employee:
                            employee.home_address = clean(row.get("home_address", "")) or employee.home_address
                            employee.home_city = clean(row.get("home_city", "")) or employee.home_city
                            employee.home_state = clean(row.get("home_state", "")) or employee.home_state
                            employee.home_zip = clean(row.get("home_zip", "")) or employee.home_zip
                            employee.home_latitude = lat
                            employee.home_longitude = lon
                            saved += 1
                st.success(f"Saved home coordinates for {saved} technician(s).")
                st.rerun()

section_header("Step 5: Choose Schedule Settings", "Pick the cycle and monthly targets. PMT stores are scheduled closest to each technician's home first, then farther away.", "blue")
settings_disabled = assignments.empty
s1, s2, s3 = st.columns(3)
month_options = [add_months(month_start(date.today()), index) for index in range(18)]
selected_start_month = s1.selectbox(
    "Schedule Start Month",
    month_options,
    format_func=month_label,
    disabled=settings_disabled,
)
start_month = selected_start_month
months = s2.selectbox("Number of Months", [1, 2, 3, 4, 5, 6], index=5, disabled=settings_disabled)
default_target = s3.number_input("Default Stores / Tech / Month", min_value=1, max_value=60, value=10, disabled=settings_disabled)
direction = "Closest to home first"
s5, s6, s7, s8 = st.columns(4)
avoid_weekends = s5.checkbox("Avoid weekends", value=True, disabled=settings_disabled)
avoid_holidays = s6.checkbox("Avoid company holidays", value=True, disabled=settings_disabled)
avoid_pto = s7.checkbox("Avoid PTO / call-off days", value=True, disabled=settings_disabled)
schedule_mode = s8.selectbox("Schedule Mode", ["Monthly store list only", "Monthly schedule with dates", "Monthly schedule with daily stops"], disabled=settings_disabled)
publish_mode = st.session_state.get("pmt_publish_mode", "Create Draft Only")

targets = {}
if not assignments.empty:
    section_header("Monthly Targets", "Adjust monthly targets by technician before generating the draft.", "gray")
    target_df = (
        assignments.groupby(["employee_id", "technician_name"], as_index=False)
        .agg(assigned_stores=("store_id", "nunique"), current_target=("monthly_target", "max"))
    )
    target_df["monthly_target"] = target_df["current_target"].fillna(default_target).astype(int)
    target_df["total_cycle_capacity"] = target_df["monthly_target"] * int(months)
    target_df["leftover_stores"] = (target_df["assigned_stores"] - target_df["total_cycle_capacity"]).clip(lower=0)
    edited_targets = st.data_editor(
        target_df[["employee_id", "technician_name", "assigned_stores", "monthly_target", "total_cycle_capacity", "leftover_stores"]],
        use_container_width=True,
        hide_index=True,
        disabled=["employee_id", "technician_name", "assigned_stores", "total_cycle_capacity", "leftover_stores"],
        key="pmt_monthly_targets",
    )
    targets = {int(row["employee_id"]): int(row["monthly_target"]) for _, row in edited_targets.iterrows()}
    if st.button("Save Monthly Targets to Employees", type="secondary"):
        with session_scope() as session:
            for employee_id, target in targets.items():
                employee = session.get(Employee, int(employee_id))
                if employee:
                    employee.monthly_pmt_store_target = int(target)
        st.success("Monthly PMT targets saved to employee profiles.")

section_header("Step 6: Generate Draft PMT Schedule", "The app builds each technician's monthly store list by distance from home, closest to furthest, until the monthly target is filled.", "green")
can_generate = not assignments.empty and problems[problems["Severity"] == "Must Fix"].empty if not problems.empty else not assignments.empty
if st.button("Generate Draft PMT Schedule", disabled=not can_generate, type="primary"):
    draft, unscheduled = build_pmt_draft(assignments, start_month, int(months), targets, direction, avoid_weekends, avoid_holidays, avoid_pto, schedule_mode)
    st.session_state["pmt_schedule_draft"] = draft.to_dict("records")
    st.session_state["pmt_schedule_unscheduled"] = unscheduled.to_dict("records")
    st.session_state["pmt_schedule_draft_settings"] = {
        "start_month": start_month.isoformat(),
        "months": int(months),
        "default_target": int(default_target),
        "direction": direction,
        "schedule_mode": schedule_mode,
    }
    st.success(f"Draft generated with {len(draft)} scheduled stores and {len(unscheduled)} unscheduled stores.")
    st.rerun()
if not can_generate and not assignments.empty:
    st.error("Fix must-fix data problems before generating the draft.")

draft_df = pd.DataFrame(st.session_state.get("pmt_schedule_draft", []))
unscheduled_df = pd.DataFrame(st.session_state.get("pmt_schedule_unscheduled", []))

section_header("Step 7: Review / Edit Draft Schedule", "Review the draft by technician and month. You can edit month, date, order, status, and notes before publishing.", "green")
if draft_df.empty:
    st.info("Generate a draft schedule first.")
else:
    d1, d2, d3 = st.columns(3)
    d1.metric("Draft Stores", len(draft_df))
    d2.metric("Technicians", draft_df["employee_id"].nunique())
    d3.metric("Unscheduled Stores", len(unscheduled_df))
    working_draft = draft_df.copy()
    for column in ["miles_from_previous_stop", "estimated_drive_time"]:
        if column not in working_draft.columns:
            working_draft[column] = ""
    working_draft["_month_sort"] = pd.to_datetime(working_draft["month_start"], errors="coerce")
    ordered_months = (
        working_draft[["month", "_month_sort"]]
        .drop_duplicates()
        .sort_values("_month_sort")["month"]
        .tolist()
    )
    month_tab_names = [
        f"{month_name} ({len(working_draft[working_draft['month'] == month_name])})"
        for month_name in ordered_months
    ]
    tabs = st.tabs(month_tab_names + ["Route Options", "Full Draft / Edit"])

    for index, month_name in enumerate(ordered_months):
        with tabs[index]:
            month_df = working_draft[working_draft["month"] == month_name].sort_values(["technician", "sequence_number", "store_number"])
            st.subheader(f"{month_name} PMT Stores")
            m1, m2 = st.columns(2)
            m1.metric("Stores This Month", len(month_df))
            m2.metric("PMTs This Month", month_df["technician"].nunique())
            month_summary = (
                month_df.groupby("technician")
                .agg(Store_Count=("store_number", "count"), Stores=("store_number", lambda values: ", ".join(values.astype(str))))
                .reset_index()
                .rename(columns={"technician": "PMT"})
            )
            st.dataframe(month_summary, use_container_width=True, hide_index=True)
            month_details = month_df[
                ["technician", "sequence_number", "store_number", "address", "city", "state", "distance_from_home", "miles_from_previous_stop"]
            ].rename(
                columns={
                    "technician": "PMT",
                    "sequence_number": "Recommended Stop",
                    "store_number": "Store",
                    "address": "Address",
                    "city": "City",
                    "state": "State",
                    "distance_from_home": "Miles From Home",
                    "miles_from_previous_stop": "Miles From Previous Stop",
                }
            )
            st.dataframe(month_details, use_container_width=True, hide_index=True)

    with tabs[len(ordered_months)]:
        route_df = working_draft.sort_values(["technician", "_month_sort", "sequence_number", "store_number"]).copy()
        st.subheader("Recommended Route Options")
        route_filters = st.columns(2)
        route_tech = route_filters[0].selectbox("Technician", sorted(route_df["technician"].dropna().unique().tolist()), key="pmt_route_tech_filter")
        route_month = route_filters[1].selectbox("Month", ordered_months, key="pmt_route_month_filter")
        selected_month_stores = route_df[(route_df["technician"] == route_tech) & (route_df["month"] == route_month)].copy()
        st.metric("Stores Scheduled", len(selected_month_stores))
        route_tabs = st.tabs([HOME_ROUTE, NEXT_ROUTE])
        for route_index, route_type in enumerate([HOME_ROUTE, NEXT_ROUTE]):
            with route_tabs[route_index]:
                st.caption(route_notes(route_type))
                selected_routes = route_table_view(route_options_for_draft(selected_month_stores, route_type))
                st.dataframe(selected_routes, use_container_width=True, hide_index=True)
                map_preview = route_options_for_draft(selected_month_stores, route_type)
                if not map_preview.empty and {"latitude", "longitude"}.issubset(map_preview.columns):
                    map_preview = map_preview.rename(columns={"route_order": "sequence_number"}).copy()
                    map_preview["team_name"] = map_preview["technician"]
                    map_preview["notes"] = map_preview.apply(
                        lambda row: f"PMT: {row['technician']}<br>Month: {row['month']}<br>Route: {row['route_type']}<br>Stop: {row['sequence_number']}",
                        axis=1,
                    )
                    draft_map, _ = render_store_map(
                        map_preview,
                        color_by="technician",
                        show_homes=False,
                        height=520,
                        key=f"pmt_route_map_{route_type}",
                        cluster=False,
                        show_route_path=True,
                    )
                    if draft_map:
                        st.download_button(
                            f"Download {route_type} Map HTML",
                            data=map_html(draft_map),
                            file_name=f"pmt_{key(route_type)}_map.html",
                            mime="text/html",
                            key=f"pmt_{key(route_type)}_map_download",
                        )
        all_route_options = route_table_view(route_options_for_draft(route_df, "Both Route Options"))
        st.download_button("Export Both Route Options Excel", data=excel_bytes(all_route_options), file_name="pmt_route_options.xlsx")

    with tabs[len(ordered_months) + 1]:
        editor_columns = [
            col
            for col in [
                "technician",
                "month",
                "schedule_date",
                "sequence_number",
                "store_number",
                "address",
                "city",
                "state",
                "distance_from_home",
                "miles_from_previous_stop",
                "estimated_drive_time",
                "status",
                "notes",
                "employee_id",
                "store_id",
                "month_start",
                "zip",
                "home_latitude",
                "home_longitude",
                "latitude",
                "longitude",
                "work_type",
            ]
            if col in draft_df.columns
        ]
        edited_draft = st.data_editor(
            draft_df[editor_columns],
            use_container_width=True,
            hide_index=True,
            disabled=[
                col
                for col in [
                    "technician",
                    "store_number",
                    "address",
                    "city",
                    "state",
                    "distance_from_home",
                    "miles_from_previous_stop",
                    "employee_id",
                    "store_id",
                    "month_start",
                    "zip",
                    "home_latitude",
                    "home_longitude",
                    "latitude",
                    "longitude",
                    "work_type",
                ]
                if col in editor_columns
            ],
            key="pmt_draft_editor",
        )
        st.session_state["pmt_schedule_draft"] = edited_draft.to_dict("records")
        if not unscheduled_df.empty:
            st.warning("Some stores could not be scheduled.")
            st.dataframe(unscheduled_df, use_container_width=True, hide_index=True)
        e1, e2, e3 = st.columns(3)
        e1.download_button("Export Full Draft Excel", data=excel_bytes(edited_draft), file_name="pmt_monthly_draft.xlsx")
        if not unscheduled_df.empty:
            e2.download_button("Export Unscheduled Stores", data=excel_bytes(unscheduled_df), file_name="pmt_unscheduled_stores.xlsx")
        if e3.button("Clear Draft", type="secondary"):
            st.session_state.pop("pmt_schedule_draft", None)
            st.session_state.pop("pmt_schedule_unscheduled", None)
            st.rerun()

section_header("Step 8: Publish Schedule", "Publishing adds PMT schedule records to the active schedule system.", "yellow")
if draft_df.empty:
    st.info("No draft is ready to publish.")
else:
    draft_settings = st.session_state.get("pmt_schedule_draft_settings", {})
    publish_start_month = pd.to_datetime(draft_settings.get("start_month", start_month.isoformat())).date()
    publish_months = int(draft_settings.get("months", months))
    publish_default_target = int(draft_settings.get("default_target", default_target))
    publish_direction = draft_settings.get("direction", direction)
    publish_schedule_mode = draft_settings.get("schedule_mode", schedule_mode)
    run_name = st.text_input(
        "Schedule Run Name",
        value=f"PMT Monthly Schedule {month_label(publish_start_month)} - {month_label(add_months(publish_start_month, publish_months - 1))}",
    )
    publish_mode = st.radio(
        "Publish option",
        ["Create Draft Only", "Add only new schedule items", "Replace existing PMT schedule for selected months"],
        horizontal=True,
        index=["Create Draft Only", "Add only new schedule items", "Replace existing PMT schedule for selected months"].index(st.session_state.get("pmt_publish_mode", "Create Draft Only")),
        key="pmt_publish_mode",
    )
    publish_route_order = st.radio(
        "Publish Route Order",
        ["Use Home-Based Route", "Use Next-Closest Store Route"],
        horizontal=True,
        index=0,
        key="pmt_publish_route_order",
    )
    if publish_mode == "Create Draft Only":
        st.info("Safe mode is selected. Change this to Add only new schedule items when you are ready to publish.")
    if st.button("Publish PMT Schedule", disabled=publish_mode == "Create Draft Only", type="primary"):
        edited = pd.DataFrame(st.session_state.get("pmt_schedule_draft", []))
        selected_route_type = HOME_ROUTE if publish_route_order == "Use Home-Based Route" else NEXT_ROUTE
        edited = draft_with_route_order(edited, selected_route_type)
        result = publish_draft(
            edited,
            run_name,
            publish_start_month,
            publish_months,
            publish_default_target,
            selected_route_type,
            publish_schedule_mode,
            replace_existing=publish_mode == "Replace existing PMT schedule for selected months",
        )
        st.success(f"Published PMT schedule run #{result['run_id']}. Created {result['created']} schedule items. Skipped {result['skipped']} duplicates.")
        st.rerun()

section_header("Step 9: Manage Published PMT Schedule Runs", "View, export, or delete published PMT schedule runs without hunting through the main scheduler.", "gray")
runs = safe_query(
    """
    select r.id, r.run_name, r.created_at, r.cycle_start, r.cycle_end, r.months, r.technician_count,
           r.store_count, r.unscheduled_count, r.status
    from pmt_schedule_runs r
    order by r.created_at desc, r.id desc
    """
)
if runs.empty:
    st.info("No PMT schedule runs have been published yet.")
else:
    st.dataframe(runs, use_container_width=True, hide_index=True)
    selected_run = st.selectbox("Schedule Run to View / Export / Delete", runs["id"].tolist(), format_func=lambda x: f"#{x} - {runs.set_index('id').loc[x, 'run_name']}")
    run_items = safe_query(
        """
        select si.schedule_date, si.sequence_number, e.full_name as technician, s.store_number, s.address, s.city,
               s.state, s.zip, si.work_type, si.status, si.cycle_label, si.completion_notes as notes
        from schedule_items si
        left join employees e on e.id = si.employee_id
        left join stores s on s.id = si.store_id
        where si.pmt_schedule_run_id = :run_id
        order by si.schedule_date, e.full_name, si.sequence_number
        """,
        {"run_id": int(selected_run)},
    )
    st.dataframe(run_items, use_container_width=True, hide_index=True)
    st.download_button("Export Selected PMT Run", data=excel_bytes(run_items), file_name=f"pmt_schedule_run_{selected_run}.xlsx")

    section_header("Danger Zone: Delete PMT Schedule Run or Draft", "Delete a PMT schedule run only if it was published by mistake. Confirmation is required.", "red")
    st.warning("Deleting a PMT schedule run removes the scheduled PMT store records created by that run.")
    confirm = st.text_input("Type DELETE to confirm schedule run deletion", key="delete_pmt_run_confirm")
    if st.button("Delete Schedule Run", disabled=confirm != "DELETE", type="secondary"):
        with session_scope() as session:
            items = session.scalars(select(ScheduleItem).where(ScheduleItem.pmt_schedule_run_id == int(selected_run))).all()
            schedule_ids = {item.schedule_id for item in items}
            for item in items:
                session.delete(item)
            run = session.get(PMTScheduleRun, int(selected_run))
            if run:
                run.status = "Deleted"
            for schedule_id in schedule_ids:
                remaining = session.scalar(select(ScheduleItem.id).where(ScheduleItem.schedule_id == schedule_id))
                if remaining is None:
                    schedule = session.get(Schedule, int(schedule_id))
                    if schedule:
                        session.delete(schedule)
            deleted = len(items)
        log_action("pmt schedule run deleted", "pmt_schedule_runs", int(selected_run), f"{deleted} PMT schedule items deleted")
        st.success(f"Deleted {deleted} PMT schedule items from run #{selected_run}.")
        st.rerun()

section_header("Step 10: Export PMT Schedule", "Download full-team or individual PMT schedules from the current draft or a published PMT schedule run.", "green")
latest_export_draft = pd.DataFrame(st.session_state.get("pmt_schedule_draft", []))
export_source_options = []
if not latest_export_draft.empty:
    export_source_options.append("Current Draft Schedule")
if not runs.empty:
    export_source_options.append("Published PMT Schedule Run")

if not export_source_options:
    st.info("Generate a PMT draft or publish a PMT schedule run, then export buttons will appear here.")
else:
    default_source = "Published PMT Schedule Run" if "Published PMT Schedule Run" in export_source_options else export_source_options[0]
    export_source = st.radio(
        "Export source",
        export_source_options,
        horizontal=True,
        index=export_source_options.index(default_source),
        key="pmt_export_source",
    )
    if export_source == "Current Draft Schedule":
        render_pmt_export_controls(latest_export_draft, "pmt_bottom_export_draft")
    else:
        run_options = runs["id"].tolist()
        selected_export_run = st.selectbox(
            "Published PMT schedule run",
            run_options,
            format_func=lambda value: f"#{value} - {runs.set_index('id').loc[value, 'run_name']}",
            key="pmt_bottom_export_run",
        )
        published_export_draft = published_pmt_run_export_draft(selected_export_run)
        render_pmt_export_controls(published_export_draft, f"pmt_bottom_export_run_{selected_export_run}")
