from datetime import date, timedelta
from pathlib import Path
import re

import pandas as pd
import streamlit as st

from src.database import active_employees, log_action, safe_query, session_scope, stores_for_select
from src.exports import download_table
from src.imports import clean_store_number
from src.manager_rollup import manager_rollup_query
from src.models import Followup, UploadedFile
from src.pdf_reports import build_pdf_report, pdf_bytes
from src.utils import apply_theme, ensure_database_or_stop, page_header, save_upload, sidebar_nav


st.set_page_config(page_title="Follow-Ups", layout="wide")
apply_theme()
sidebar_nav()

FOLLOWUP_FIELDS = {
    "response_id": ["id", "response id", "unique id"],
    "submitted_date": ["submitted", "submitted date", "created", "created date", "start time", "completion time", "timestamp", "response date", "last modified time"],
    "submitted_by": ["email", "name", "submitted by", "responder", "respondent"],
    "store_number": ["store", "store number", "store #", "site", "site number", "site #", "location number", "unit number", "what store"],
    "issue_title": ["issue", "issue title", "task", "follow up", "follow-up", "followup", "what needs followed up", "what do you need to follow up on", "concern", "problem", "item"],
    "description": ["comments", "notes", "description", "details", "explain", "issue details", "additional comments", "vendor comments", "store comments"],
    "vendor": ["vendor", "contractor", "company", "service provider", "supplier"],
    "fm": ["fm", "facilities manager", "facility manager", "facilities", "field manager"],
    "assigned_to": ["assigned to", "owner", "follow up owner", "responsible person", "who is following up", "employee", "technician", "manager"],
    "status": ["status", "completed", "complete", "done", "closed", "open", "pending", "in progress", "needs follow up", "resolved", "is this completed"],
    "priority": ["priority", "importance", "important", "urgency", "urgent", "severity", "high priority", "low priority"],
    "category": ["category", "issue type", "type", "department", "reason", "topic", "hr", "personal", "vendor", "maintenance"],
    "due_date": ["due date", "date due", "target date"],
    "next_followup_date": ["follow up date", "next follow up", "next follow-up date", "reminder date", "when do you need to follow up"],
    "completed_date": ["completed date", "closed date", "finished date", "date completed", "resolved date"],
    "work_order_number": ["work order", "work order number", "wo", "wo number", "ticket"],
    "invoice_number": ["invoice", "invoice number"],
}


def step_header(number, title, text):
    st.markdown(
        f"""
        <div style="border-left:7px solid #2563eb;background:#f8fbff;border-radius:8px;
        padding:0.55rem 0.75rem;margin-bottom:0.65rem;">
        <div style="font-weight:850;color:#0f172a;">STEP {number} - {title}</div>
        <div style="color:#475569;font-size:0.95rem;">{text}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def clean_text(value):
    if pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", str(value or "").strip())


def key(value):
    return re.sub(r"[^a-z0-9]+", " ", clean_text(value).lower()).strip()


def parse_date_safe(value):
    if value in ("", None) or pd.isna(value):
        return None
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def read_followup_upload(uploaded_file):
    suffix = Path(uploaded_file.name or "").suffix.lower()
    uploaded_file.seek(0)
    if suffix == ".csv":
        try:
            return {"CSV file": pd.read_csv(uploaded_file, dtype=str, sep=None, engine="python").fillna("")}
        except Exception:
            uploaded_file.seek(0)
            return {"CSV file": pd.read_csv(uploaded_file, dtype=str).fillna("")}
    workbook = pd.ExcelFile(uploaded_file)
    sheets = {}
    for sheet in workbook.sheet_names:
        try:
            df = pd.read_excel(workbook, sheet_name=sheet, dtype=str).fillna("")
            if not df.empty:
                sheets[sheet] = df
        except Exception:
            continue
    return sheets


def detect_followup_columns(df):
    candidates = {}
    for field, aliases in FOLLOWUP_FIELDS.items():
        matches = []
        alias_keys = [key(alias) for alias in aliases]
        for column in df.columns:
            column_key = key(column)
            score = 0
            if column_key in alias_keys:
                score = 100
            elif any(alias and alias in column_key for alias in alias_keys):
                score = 82
            elif field == "store_number" and df[column].astype(str).str.extract(r"(\d{4,6})", expand=False).notna().mean() > 0.35:
                score = 70
            elif field in ("due_date", "next_followup_date", "submitted_date", "completed_date") and pd.to_datetime(df[column], errors="coerce").notna().mean() > 0.45:
                score = 62
            elif field == "priority" and df[column].astype(str).str.lower().str.contains("urgent|critical|high|medium|normal|low|important", regex=True).mean() > 0.25:
                score = 65
            elif field == "status" and df[column].astype(str).str.lower().str.contains("open|pending|complete|done|closed|resolved|cancel", regex=True).mean() > 0.25:
                score = 65
            if score:
                matches.append((column, score))
        if matches:
            candidates[field] = sorted(matches, key=lambda item: item[1], reverse=True)[0]
    return candidates


def normalize_status(value):
    text = key(value)
    if not text:
        return "Open", "Blank status mapped to Open."
    if any(term in text for term in ["cancelled", "canceled", "no longer needed", "void"]):
        return "Cancelled", ""
    if any(term in text for term in ["complete", "completed", "done", "closed", "resolved", "yes"]):
        return "Completed", f"Status '{value}' mapped to Completed."
    if any(term in text for term in ["open", "pending", "not complete", "not completed", "no", "in progress", "needs follow up"]):
        return "Open", f"Status '{value}' mapped to Open."
    return "Open", f"Status '{value}' was unclear and mapped to Open."


def normalize_priority(value):
    text = key(value)
    if not text:
        return "Normal", "Blank priority mapped to Normal."
    if any(term in text for term in ["urgent", "critical", "emergency", "severe", "immediate"]):
        return "Urgent", f"Priority '{value}' mapped to Urgent."
    if any(term in text for term in ["high", "important", "needs attention"]):
        return "High", f"Priority '{value}' mapped to High."
    if any(term in text for term in ["low", "not urgent", "whenever"]):
        return "Low", f"Priority '{value}' mapped to Low."
    return "Normal", f"Priority '{value}' mapped to Normal."


def normalize_category(value):
    text = key(value)
    if not text:
        return "Other"
    for term, label in [
        ("vendor", "Vendor"), ("store", "Store issue"), ("maintenance", "Maintenance"), ("landscaping", "Landscaping"),
        ("pest", "Pest"), ("hr", "HR"), ("personal", "Personal"), ("operations", "Operations"), ("pmt", "PMT"),
        ("brand", "Brand Enhancement"), ("calibration", "Calibration"), ("invoice", "Invoice"), ("work order", "Work Order"),
    ]:
        if term in text:
            return label
    return clean_text(value) or "Other"


def employee_match(value, employees):
    text = key(value)
    if not text or employees.empty:
        return None
    for _, row in employees.iterrows():
        name = key(row.get("full_name", ""))
        email = key(row.get("email", "")) if "email" in row else ""
        number = key(row.get("employee_number", ""))
        if text in {name, email, number} or (text and name and (text in name or name in text)):
            return int(row["id"])
    return None


def store_match(value, stores):
    number = clean_store_number(value)
    if not number or stores.empty:
        return None
    matched = stores[stores["store_number"].astype(str).str.strip() == number]
    return int(matched.iloc[0]["id"]) if not matched.empty else None


def mapped_followup_dataframe(df, mapping):
    mapped = pd.DataFrame(index=df.index)
    for field, column in mapping.items():
        if column and column in df.columns:
            mapped[field] = df[column].map(clean_text)
    for field in FOLLOWUP_FIELDS:
        if field not in mapped.columns:
            mapped[field] = ""
    return mapped


def review_followup_rows(mapped, stores, employees):
    rows = []
    duplicate_keys = set()
    seen = set()
    for idx, row in mapped.iterrows():
        row_number = idx + 2
        store_number = clean_store_number(row.get("store_number", ""))
        title = clean_text(row.get("issue_title", ""))
        desc = clean_text(row.get("description", ""))
        submitted = parse_date_safe(row.get("submitted_date", ""))
        if not title and desc:
            rows.append([row_number, "Info", store_number, desc[:80], "No title found; comments will be used as the title.", "Review title if needed.", "", "", ""])
        if not title and not desc:
            rows.append([row_number, "Must Fix", store_number, "", "No issue title or comments found.", "Map the issue/comment column or add an issue.", "", "", ""])
        if store_number and store_match(store_number, stores) is None:
            rows.append([row_number, "Warning", store_number, title, "Store number was not found in Stores.", "Import will keep store number in notes; link later if needed.", "", "", ""])
        assigned_to = clean_text(row.get("assigned_to", ""))
        if assigned_to and employee_match(assigned_to, employees) is None:
            rows.append([row_number, "Warning", store_number, title, "Assigned owner could not be matched.", "Owner name will be kept in notes.", "", "", assigned_to])
        status, status_note = normalize_status(row.get("status", ""))
        priority, priority_note = normalize_priority(row.get("priority", ""))
        if status_note:
            rows.append([row_number, "Info", store_number, title, status_note, "Automatic status cleanup.", status, priority, assigned_to])
        if priority_note:
            rows.append([row_number, "Info", store_number, title, priority_note, "Automatic priority cleanup.", status, priority, assigned_to])
        duplicate_key = (store_number, key(title or desc), str(submitted or ""))
        if duplicate_key in seen:
            duplicate_keys.add(duplicate_key)
            rows.append([row_number, "Info", store_number, title, "Possible duplicate row in upload.", "Importer will update/merge if an existing follow-up is found.", status, priority, assigned_to])
        seen.add(duplicate_key)
    return pd.DataFrame(rows, columns=["Row Number", "Severity", "Store Number", "Follow-up Title", "Problem", "Suggested Fix", "Status", "Priority", "Assigned To"])


def first_nonblank(*values):
    for value in values:
        text = clean_text(value)
        if text:
            return text
    return ""


def assign_if_present(record, attr, value, overwrite=False):
    if value in ("", None):
        return False
    current = getattr(record, attr, None)
    if overwrite or current in ("", None):
        setattr(record, attr, value)
        return True
    return False


def find_existing_followup(session, row, store_id, title):
    response_id = clean_text(row.get("response_id", ""))
    if response_id:
        existing = session.query(Followup).filter(Followup.internal_notes.like(f"%Forms response ID: {response_id}%")).first()
        if existing:
            return existing
    submitted = parse_date_safe(row.get("submitted_date", ""))
    query = session.query(Followup).filter(Followup.issue_title == title)
    if store_id:
        query = query.filter(Followup.store_id == store_id)
    if submitted:
        query = query.filter(Followup.date_opened == submitted)
    return query.first()


def import_followups(mapped, update_mode="fill_missing"):
    stores = stores_for_select()
    employees = active_employees()
    review = review_followup_rows(mapped, stores, employees)
    must_fix_rows = set(review.loc[review["Severity"] == "Must Fix", "Row Number"].astype(int).tolist())
    actionable_review = review[review["Severity"].isin(["Must Fix", "Warning"])] if not review.empty else review
    summary = {
        "rows_in_file": len(mapped), "created": 0, "updated": 0, "skipped": 0, "duplicates": 0,
        "completed": 0, "open": 0, "rows_needing_review": len(actionable_review), "store_matches": 0,
        "store_not_found": 0, "owner_matches": 0, "owner_not_found": 0, "errors": [], "review": review,
    }
    overwrite = update_mode == "overwrite"
    with session_scope() as session:
        for idx, row in mapped.iterrows():
            row_number = idx + 2
            if row_number in must_fix_rows:
                summary["skipped"] += 1
                continue
            store_number = clean_store_number(row.get("store_number", ""))
            store_id = store_match(store_number, stores)
            if store_number and store_id:
                summary["store_matches"] += 1
            elif store_number:
                summary["store_not_found"] += 1
            assigned_text = clean_text(row.get("assigned_to", ""))
            employee_id = employee_match(assigned_text, employees)
            if assigned_text and employee_id:
                summary["owner_matches"] += 1
            elif assigned_text:
                summary["owner_not_found"] += 1
            title = first_nonblank(row.get("issue_title", ""), row.get("description", ""))[:255]
            status, _ = normalize_status(row.get("status", ""))
            priority, _ = normalize_priority(row.get("priority", ""))
            category = normalize_category(row.get("category", ""))
            existing = find_existing_followup(session, row, store_id, title)
            created = existing is None
            follow = existing or Followup(issue_title=title)
            if created:
                session.add(follow)
            else:
                summary["duplicates"] += 1
            assign_if_present(follow, "followup_type", "Store / National Account", overwrite)
            assign_if_present(follow, "issue_title", title, overwrite)
            assign_if_present(follow, "issue_description", row.get("description", ""), overwrite)
            assign_if_present(follow, "category", category, overwrite)
            assign_if_present(follow, "priority", priority, overwrite)
            if follow.status != "Completed" or status == "Completed" or overwrite:
                assign_if_present(follow, "status", status, True)
            if store_id:
                assign_if_present(follow, "store_id", store_id, overwrite)
            if employee_id:
                assign_if_present(follow, "assigned_employee_id", employee_id, overwrite)
            assign_if_present(follow, "vendor", row.get("vendor", ""), overwrite)
            assign_if_present(follow, "organization", row.get("fm", ""), overwrite)
            assign_if_present(follow, "date_opened", parse_date_safe(row.get("submitted_date", "")) or date.today(), overwrite)
            assign_if_present(follow, "due_date", parse_date_safe(row.get("due_date", "")), overwrite)
            assign_if_present(follow, "next_followup_date", parse_date_safe(row.get("next_followup_date", "")), overwrite)
            assign_if_present(follow, "completed_date", parse_date_safe(row.get("completed_date", "")), overwrite)
            notes = "\n".join(
                item for item in [
                    clean_text(row.get("notes", "")),
                    f"Forms response ID: {clean_text(row.get('response_id', ''))}" if clean_text(row.get("response_id", "")) else "",
                    f"Uploaded store number not matched: {store_number}" if store_number and not store_id else "",
                    f"Unmatched owner: {assigned_text}" if assigned_text and not employee_id else "",
                    f"Work order: {clean_text(row.get('work_order_number', ''))}" if clean_text(row.get("work_order_number", "")) else "",
                    f"Invoice: {clean_text(row.get('invoice_number', ''))}" if clean_text(row.get("invoice_number", "")) else "",
                ]
                if item
            )
            assign_if_present(follow, "internal_notes", notes, overwrite)
            summary["created" if created else "updated"] += 1
            if status == "Completed":
                summary["completed"] += 1
            elif status not in ("Cancelled",):
                summary["open"] += 1
    log_action("followups imported", "followups", description=str({k: v for k, v in summary.items() if k != "review"}))
    return summary


def followup_base_query():
    return """
    select f.id, coalesce(f.followup_type,'Store / National Account') as type, f.priority, s.store_number,
           f.issue_title, f.category, e.full_name as owner,
           coalesce(f.related_person, f.external_contact, '') as person,
           coalesce(f.organization, f.vendor, '') as organization,
           f.vendor, f.date_opened, f.next_followup_date, f.due_date, f.completed_date, f.status
    from followups f
    left join stores s on s.id = f.store_id
    left join employees e on e.id = f.assigned_employee_id
    """


def apply_filters(df, manager=False):
    if df.empty:
        return df
    cols = st.columns(4)
    if manager and "Managed Area" in df.columns:
        owner = cols[0].selectbox("Managed User / Owner", ["All"] + sorted(df["Managed Area"].dropna().astype(str).unique().tolist()))
        if owner != "All":
            df = df[df["Managed Area"] == owner]
    status = cols[1 if manager else 0].selectbox("Status", ["All"] + sorted(df["status"].dropna().astype(str).unique().tolist()))
    priority = cols[2 if manager else 1].selectbox("Priority", ["All"] + sorted(df["priority"].dropna().astype(str).unique().tolist()))
    category = cols[3 if manager else 2].selectbox("Category", ["All"] + sorted(df["category"].fillna("").astype(str).unique().tolist()))
    if status != "All":
        df = df[df["status"] == status]
    if priority != "All":
        df = df[df["priority"] == priority]
    if category != "All":
        df = df[df["category"].fillna("").astype(str) == category]
    f1, f2, f3, f4 = st.columns(4)
    vendor = f1.selectbox("Vendor", ["All"] + sorted([v for v in df["vendor"].fillna("").astype(str).unique().tolist() if v]))
    assigned = f2.selectbox("Assigned to", ["All"] + sorted([v for v in df["owner"].fillna("").astype(str).unique().tolist() if v]))
    store_search = f3.text_input("Store number")
    overdue_only = f4.checkbox("Overdue only")
    if vendor != "All":
        df = df[df["vendor"].fillna("").astype(str) == vendor]
    if assigned != "All":
        df = df[df["owner"].fillna("").astype(str) == assigned]
    if store_search.strip():
        df = df[df["store_number"].fillna("").astype(str).str.contains(store_search.strip(), case=False, na=False)]
    if overdue_only:
        due_dates = pd.to_datetime(df["due_date"], errors="coerce").dt.date
        df = df[(~df["status"].isin(["Completed", "Cancelled"])) & (due_dates < date.today())]
    return df


page_header("Follow-Ups", "Add, import, review, and complete follow-up tasks from manual entries or Microsoft Forms.")

if st.session_state.get("account_role") == "Manager" and st.session_state.get("manager_rollup_active"):
    with st.container(border=True):
        step_header(2, "Review Managed Follow-Ups", "Read-only manager roll-up across all managed users.")
        followups_rollup = manager_rollup_query(st.session_state.get("user_id"), followup_base_query() + " order by f.due_date, f.priority desc")
        if followups_rollup.empty:
            st.warning("No managed follow-ups were found.")
        else:
            open_mask = ~followups_rollup["status"].isin(["Completed", "Cancelled"])
            due_dates = pd.to_datetime(followups_rollup["due_date"], errors="coerce").dt.date
            overdue_mask = open_mask & (due_dates < date.today())
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Managed Areas", followups_rollup["Managed Area"].nunique())
            c2.metric("Open Follow-Ups", int(open_mask.sum()))
            c3.metric("Overdue Follow-Ups", int(overdue_mask.sum()))
            c4.metric("Completed", int((followups_rollup["status"] == "Completed").sum()))
            filtered_rollup = apply_filters(followups_rollup, manager=True)
            st.dataframe(filtered_rollup, use_container_width=True, hide_index=True)
            download_table(filtered_rollup, "manager_rollup_followups")
    st.stop()

ensure_database_or_stop()
stores = stores_for_select()
employees = active_employees()

with st.container(border=True):
    step_header(1, "Add or Import Follow-Ups", "Use the app form or upload a Microsoft Forms / Excel follow-up sheet.")
    entry_mode = st.radio("Entry method", ["Add Follow-Up Manually", "Import Follow-Ups From Excel"], horizontal=True)

    if entry_mode == "Add Follow-Up Manually":
        with st.form("followup"):
            c1, c2, c3 = st.columns(3)
            followup_type = c1.selectbox("Follow-up type", ["Store / National Account", "Personnel / Employee", "Leadership / Boss", "HR / Recruiting", "External Contact", "Other / Custom"])
            category = c2.selectbox("Category", ["Vendor", "Store issue", "Maintenance", "Landscaping", "Pest", "HR", "Personal", "Operations", "PMT", "Brand Enhancement", "Calibration", "Invoice", "Work Order", "Other"])
            priority = c3.selectbox("Priority", ["Low", "Normal", "High", "Urgent"])
            c4, c5 = st.columns(2)
            store_id = c4.selectbox("Store", [None] + stores["id"].tolist() if not stores.empty else [None], format_func=lambda x: "No specific store" if x is None else f"{stores.set_index('id').loc[x, 'store_number']} - {stores.set_index('id').loc[x, 'city']}")
            vendor = c5.text_input("Vendor / company")
            c6, c7 = st.columns(2)
            assigned = c6.selectbox("Owner / responsible employee", [None] + employees["id"].tolist() if not employees.empty else [None], format_func=lambda x: "Unassigned" if x is None else employees.set_index("id").loc[x, "full_name"])
            fm = c7.text_input("FM / Facilities Manager")
            title = st.text_input("Follow-up title")
            desc = st.text_area("Comments / details")
            c8, c9, c10 = st.columns(3)
            opened = c8.date_input("Date submitted/opened", value=date.today())
            next_follow = c9.date_input("Next follow-up", value=date.today() + timedelta(days=2))
            due = c10.date_input("Due date", value=date.today() + timedelta(days=7))
            status = st.selectbox("Status", ["Open", "Waiting on Vendor", "Waiting on Store", "Waiting on Internal Team", "Scheduled", "Completed", "Cancelled"])
            notes = st.text_area("Internal notes")
            attachment = st.file_uploader("Attach photos/PDFs/screenshots/Excel", type=["png", "jpg", "jpeg", "pdf", "xlsx", "csv"])
            submitted = st.form_submit_button("Add Follow-Up")
        if submitted and not title:
            st.warning("Add a follow-up title before saving.")
        if submitted and title:
            with session_scope() as session:
                follow = Followup(
                    followup_type=followup_type, store_id=store_id, issue_title=title, issue_description=desc,
                    category=category, priority=priority, assigned_employee_id=assigned, organization=fm,
                    vendor=vendor, status=status, date_opened=opened, next_followup_date=next_follow,
                    due_date=due, internal_notes=notes,
                )
                session.add(follow)
                session.flush()
                follow_id = follow.id
                if attachment:
                    path = save_upload(attachment)
                    session.add(UploadedFile(related_table="followups", related_id=follow_id, file_name=attachment.name, file_type=attachment.type, file_path_or_url=str(path)))
            log_action("followup added", "followups", follow_id, title)
            st.success("Follow-up saved.")

    else:
        upload = st.file_uploader("Upload Microsoft Forms / Excel Follow-Up Sheet", type=["xlsx", "xlsm", "csv"], key="followup_import_upload")
        if upload:
            try:
                sheets = read_followup_upload(upload)
            except Exception as exc:
                st.error("The follow-up upload could not be read. Check that it is a normal Excel or CSV file.")
                if st.session_state.get("account_role") == "Admin":
                    with st.expander("Admin debug details", expanded=False):
                        st.code(str(exc))
                st.stop()
            if not sheets:
                st.error("No usable sheets were found in this upload.")
                st.stop()
            sheet_name = st.selectbox("Sheet", list(sheets.keys()))
            incoming = sheets[sheet_name]
            detected = detect_followup_columns(incoming)
            auto_mapping = {field: match[0] for field, match in detected.items()}
            required_missing = [field for field in ["issue_title", "description"] if field not in auto_mapping]
            needs_mapping = not any(field in auto_mapping for field in ["issue_title", "description"])
            st.caption(f"File: {upload.name}. Sheet: {sheet_name}. Rows found: {len(incoming):,}. Columns found: {len(incoming.columns):,}.")
            mapping_rows = [{"Field": field.replace("_", " ").title(), "Detected Column": col, "Confidence": f"{score}%"} for field, (col, score) in detected.items()]
            st.dataframe(pd.DataFrame(mapping_rows), use_container_width=True, hide_index=True)
            options = [""] + incoming.columns.tolist()
            selected_mapping = auto_mapping.copy()
            with st.expander("Advanced Mapping", expanded=needs_mapping):
                if needs_mapping:
                    st.warning("Map at least an Issue Title or Comments/Description column before importing.")
                fields = ["response_id", "submitted_date", "submitted_by", "store_number", "issue_title", "description", "vendor", "fm", "assigned_to", "status", "priority", "category", "due_date", "next_followup_date", "completed_date", "work_order_number", "invoice_number"]
                for start in range(0, len(fields), 3):
                    cols = st.columns(3)
                    for col, field in zip(cols, fields[start:start + 3]):
                        default = selected_mapping.get(field, "")
                        selected_mapping[field] = col.selectbox(
                            field.replace("_", " ").title(),
                            options,
                            index=options.index(default) if default in options else 0,
                            key=f"followup_map_{field}",
                        )
            mapped = mapped_followup_dataframe(incoming, selected_mapping)
            review = review_followup_rows(mapped, stores, employees)
            must_fix = int((review["Severity"] == "Must Fix").sum()) if not review.empty else 0
            actionable_review = review[review["Severity"].isin(["Must Fix", "Warning"])] if not review.empty else review
            ready = max(0, len(mapped) - must_fix)
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Rows in File", len(mapped))
            c2.metric("Ready to Import", ready)
            c3.metric("Rows Needing Review", len(actionable_review))
            c4.metric("Must Fix", must_fix)
            preview_cols = ["store_number", "issue_title", "description", "vendor", "assigned_to", "status", "priority", "category", "due_date", "next_followup_date"]
            st.subheader("Import Preview")
            st.dataframe(mapped[[col for col in preview_cols if col in mapped.columns]].head(50), use_container_width=True, hide_index=True)
            if not review.empty:
                st.subheader("Rows Needing Review")
                st.dataframe(review, use_container_width=True, hide_index=True)
                download_table(review, "followup_import_review")
            update_mode = st.selectbox("Update Mode", ["Fill missing fields only", "Update existing fields with uploaded values"])
            if st.button("Import Follow-Ups", type="primary", disabled=ready == 0):
                summary = import_followups(mapped, update_mode="overwrite" if update_mode.startswith("Update") else "fill_missing")
                try:
                    path = save_upload(upload)
                    with session_scope() as session:
                        session.add(
                            UploadedFile(
                                related_table="followup_imports",
                                file_name=upload.name,
                                file_type=upload.type,
                                file_path_or_url=str(path),
                                notes=f"Created {summary.get('created', 0)}, updated {summary.get('updated', 0)}, review {summary.get('rows_needing_review', 0)}",
                            )
                        )
                except Exception:
                    pass
                st.session_state["followup_import_summary"] = summary
                st.rerun()
        if st.session_state.get("followup_import_summary"):
            summary = st.session_state["followup_import_summary"]
            st.success("Import Complete")
            cols = st.columns(5)
            for col, (label, key_name) in zip(cols, [("Rows in File", "rows_in_file"), ("Created", "created"), ("Updated", "updated"), ("Skipped", "skipped"), ("Duplicates", "duplicates")]):
                col.metric(label, summary.get(key_name, 0))
            cols = st.columns(5)
            for col, (label, key_name) in zip(cols, [("Open Imported", "open"), ("Completed Imported", "completed"), ("Store Matches", "store_matches"), ("Store Not Found", "store_not_found"), ("Owner Not Found", "owner_not_found")]):
                col.metric(label, summary.get(key_name, 0))
            review = summary.get("review")
            if isinstance(review, pd.DataFrame) and not review.empty:
                with st.expander("View Rows Needing Review", expanded=False):
                    st.dataframe(review, use_container_width=True, hide_index=True)
                    download_table(review, "followup_import_review_last")

open_sql = followup_base_query()
with st.container(border=True):
    step_header(2, "Review Open Follow-Ups", "Active follow-ups that are not completed or cancelled.")
    open_df = safe_query(open_sql + " where f.status not in ('Completed','Cancelled') order by (f.due_date is null), f.due_date")
    filtered_open = apply_filters(open_df)
    st.dataframe(filtered_open, use_container_width=True, hide_index=True)
    download_table(filtered_open, "open_followups")

with st.container(border=True):
    step_header(3, "Overdue / Needs Attention", "Follow-ups past due or marked high importance.")
    attention_df = safe_query(
        open_sql + " where f.status not in ('Completed','Cancelled') and (coalesce(f.due_date,f.next_followup_date) < :today or f.priority in ('High','Urgent','Critical')) order by coalesce(f.due_date,f.next_followup_date)",
        {"today": date.today()},
    )
    st.dataframe(attention_df, use_container_width=True, hide_index=True)
    download_table(attention_df, "followups_needing_attention")

with st.container(border=True):
    step_header(4, "Completed Follow-Ups", "Completed items no longer count as open.")
    completed_df = safe_query(open_sql + " where f.status = 'Completed' order by (f.completed_date is null), f.completed_date desc")
    st.dataframe(completed_df, use_container_width=True, hide_index=True)
    download_table(completed_df, "completed_followups")

with st.container(border=True):
    step_header(5, "Import History / Review Items", "Attachments, generated report export, and last import review rows.")
    files = safe_query("select * from uploaded_files where related_table in ('followups','followup_imports') order by uploaded_at desc")
    st.dataframe(files, use_container_width=True, hide_index=True)
    report = safe_query(open_sql + " order by f.status, (f.due_date is null), f.due_date")
    download_table(report, "followups_report")
    if st.button("Generate Follow-Up PDF"):
        path = build_pdf_report("Follow-Up Report", report, "followups_report.pdf")
        st.download_button("Download PDF", data=pdf_bytes(path), file_name="followups_report.pdf")
