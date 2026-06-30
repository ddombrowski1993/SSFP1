import hashlib
import json

import folium
import pandas as pd
import streamlit as st
from folium.plugins import Draw, MarkerCluster, PolyLineTextPath
from streamlit_folium import st_folium


STATUS_COLORS = {
    "Scheduled": "#2563eb",
    "Completed": "#16a34a",
    "Not Completed": "#dc2626",
    "Rain Delay": "#f97316",
    "Needs Rescheduled": "#7c3aed",
    "Available": "#6b7280",
    "Available Deferred WO": "#6b7280",
    "Assigned": "#0891b2",
    "In Progress": "#0f766e",
    "Open": "#d97706",
    "Overdue": "#b91c1c",
    "Cancelled": "#64748b",
}


PALETTE = [
    "#2563eb",
    "#dc2626",
    "#16a34a",
    "#7c3aed",
    "#ea580c",
    "#0891b2",
    "#be123c",
    "#4f46e5",
    "#0f766e",
    "#ca8a04",
    "#9333ea",
    "#0284c7",
    "#65a30d",
    "#c026d3",
    "#db2777",
    "#475569",
    "#1d4ed8",
    "#b45309",
    "#15803d",
    "#6d28d9",
    "#0369a1",
    "#a21caf",
    "#047857",
    "#9f1239",
    "#4338ca",
    "#92400e",
    "#155e75",
    "#854d0e",
    "#166534",
    "#581c87",
]


def stable_color(value):
    if not value:
        return "gray"
    digest = hashlib.md5(str(value).encode("utf-8")).hexdigest()
    return PALETTE[int(digest[:2], 16) % len(PALETTE)]


def center_for(df):
    valid = df.dropna(subset=["latitude", "longitude"])
    if valid.empty:
        return [41.4993, -81.6944]
    return [float(valid["latitude"].mean()), float(valid["longitude"].mean())]


def map_html(fmap):
    return fmap.get_root().render().encode("utf-8")


def drawing_to_geometry_json(drawing):
    return json.dumps(drawing.get("geometry", drawing))


def add_area_overlays(fmap, areas_df):
    if areas_df is None or areas_df.empty:
        return fmap
    for _, row in areas_df.iterrows():
        try:
            geometry = json.loads(row["geometry_json"])
        except Exception:
            continue
        if not geometry or not geometry.get("coordinates"):
            continue
        if geometry.get("type") == "Polygon" and (not geometry.get("coordinates", [[]])[0]):
            continue
        label = row.get("area_name", "Area")
        color = row.get("color") or stable_color(label)
        folium.GeoJson(
            {"type": "Feature", "geometry": geometry, "properties": {"name": label}},
            name=label,
            style_function=lambda feature, line_color=color: {
                "color": line_color,
                "weight": 4,
                "fillColor": line_color,
                "fillOpacity": 0.12,
            },
            tooltip=label,
        ).add_to(fmap)
    return fmap


def point_in_polygon(lat, lon, polygon):
    inside = False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        lat_i, lon_i = polygon[i]
        lat_j, lon_j = polygon[j]
        intersects = ((lat_i > lat) != (lat_j > lat)) and (
            lon < (lon_j - lon_i) * (lat - lat_i) / ((lat_j - lat_i) or 1e-12) + lon_i
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def distance_to_line_miles(lat, lon, line):
    from math import cos, radians

    if len(line) < 2:
        return float("inf")
    lat_scale = 69.0
    lon_scale = 69.0 * cos(radians(float(lat)))
    best = float("inf")
    px = float(lon) * lon_scale
    py = float(lat) * lat_scale
    for start, end in zip(line, line[1:]):
        lat1, lon1 = start
        lat2, lon2 = end
        ax = float(lon1) * lon_scale
        ay = float(lat1) * lat_scale
        bx = float(lon2) * lon_scale
        by = float(lat2) * lat_scale
        dx = bx - ax
        dy = by - ay
        if dx == 0 and dy == 0:
            best = min(best, ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5)
            continue
        t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        nearest_x = ax + t * dx
        nearest_y = ay + t * dy
        best = min(best, ((px - nearest_x) ** 2 + (py - nearest_y) ** 2) ** 0.5)
    return best


def drawing_contains_point(drawing, lat, lon, line_buffer_miles=3.0, close_lines_as_areas=True):
    geometry = drawing.get("geometry", {})
    properties = drawing.get("properties", {})
    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates", [])

    if geometry_type == "Polygon" and coordinates:
        polygon = [(point[1], point[0]) for point in coordinates[0]]
        return point_in_polygon(float(lat), float(lon), polygon)

    if geometry_type == "LineString" and coordinates:
        line = [(point[1], point[0]) for point in coordinates]
        if close_lines_as_areas and len(line) >= 3:
            return point_in_polygon(float(lat), float(lon), line)
        return distance_to_line_miles(float(lat), float(lon), line) <= line_buffer_miles

    if geometry_type == "Point" and properties.get("radius"):
        center_lon, center_lat = coordinates
        radius_miles = float(properties["radius"]) / 1609.344
        return haversine_miles(float(center_lat), float(center_lon), float(lat), float(lon)) <= radius_miles

    return False


def stores_within_drawings(stores_df, drawings, line_buffer_miles=3.0, close_lines_as_areas=True):
    if stores_df.empty or not drawings:
        return stores_df.iloc[0:0].copy()
    stores_df = stores_df.copy()
    stores_df["latitude"] = pd.to_numeric(stores_df["latitude"], errors="coerce")
    stores_df["longitude"] = pd.to_numeric(stores_df["longitude"], errors="coerce")
    stores_df = stores_df.dropna(subset=["latitude", "longitude"])
    mask = stores_df.apply(
        lambda row: any(
            drawing_contains_point(
                drawing,
                row["latitude"],
                row["longitude"],
                line_buffer_miles,
                close_lines_as_areas,
            )
            for drawing in drawings
        ),
        axis=1,
    )
    return stores_df[mask].copy()


def haversine_miles(lat1, lon1, lat2, lon2):
    from math import asin, cos, radians, sin, sqrt

    r = 3958.8
    d_lat = radians(lat2 - lat1)
    d_lon = radians(lon2 - lon1)
    a = sin(d_lat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(d_lon / 2) ** 2
    return 2 * r * asin(sqrt(a))


def render_store_map(
    stores_df,
    employees_df=None,
    color_by="status",
    show_homes=True,
    height=650,
    enable_draw=False,
    key=None,
    cluster=True,
    area_overlays=None,
    show_route_path=False,
):
    stores_df = stores_df.copy()
    if stores_df.empty:
        st.info("No mapped records found. Upload stores with latitude and longitude first.")
        return None, {}
    stores_df["latitude"] = pd.to_numeric(stores_df["latitude"], errors="coerce")
    stores_df["longitude"] = pd.to_numeric(stores_df["longitude"], errors="coerce")
    stores_df = stores_df.dropna(subset=["latitude", "longitude"])
    fmap = folium.Map(location=center_for(stores_df), zoom_start=8, tiles="OpenStreetMap")
    marker_parent = fmap
    if cluster and len(stores_df) >= 75:
        marker_parent = MarkerCluster(name="Stores", disableClusteringAtZoom=11).add_to(fmap)
    if show_route_path and len(stores_df) >= 2:
        route_df = stores_df.copy()
        sort_cols = [col for col in ["schedule_date", "sequence_number", "store_number"] if col in route_df.columns]
        if sort_cols:
            route_df = route_df.sort_values(sort_cols)
        route_points = [
            [float(row["latitude"]), float(row["longitude"])]
            for _, row in route_df.iterrows()
            if pd.notna(row["latitude"]) and pd.notna(row["longitude"])
        ]
        if len(route_points) >= 2:
            route_line = folium.PolyLine(
                route_points,
                color="#111827",
                weight=4,
                opacity=0.78,
                tooltip="Scheduled route order",
            ).add_to(fmap)
            PolyLineTextPath(
                route_line,
                "  >  ",
                repeat=True,
                offset=7,
                attributes={"fill": "#111827", "font-weight": "bold", "font-size": "16"},
            ).add_to(fmap)
        for stop_number, (_, row) in enumerate(route_df.iterrows(), start=1):
            folium.Marker(
                [float(row["latitude"]), float(row["longitude"])],
                icon=folium.DivIcon(
                    html=f"""
                    <div style="
                        background:#111827;
                        color:white;
                        border:2px solid white;
                        border-radius:999px;
                        width:24px;
                        height:24px;
                        line-height:20px;
                        text-align:center;
                        font-size:12px;
                        font-weight:800;
                        box-shadow:0 1px 4px rgba(0,0,0,.35);
                    ">{stop_number}</div>
                    """
                ),
                tooltip=f"Stop {stop_number}: Store {row.get('store_number', '')}",
            ).add_to(fmap)
    for _, row in stores_df.iterrows():
        if color_by == "technician":
            color = stable_color(row.get("technician", "") or row.get("team_name", ""))
        elif color_by == "team":
            color = stable_color(row.get("team_name", "") or row.get("technician", ""))
        else:
            color = STATUS_COLORS.get(row.get("status", row.get("store_status", "")), "#2563eb")
        popup = f"""
        <b>Store {row.get('store_number','')}</b><br>
        {row.get('address','')}<br>
        {row.get('city','')}, {row.get('state','')}<br>
        Technician: {row.get('technician','')}<br>
        Team: {row.get('team_name','')}<br>
        Status: {row.get('status', row.get('store_status',''))}<br>
        Notes: {row.get('notes','')}
        """
        tooltip = f"Store {row.get('store_number','')} - {row.get('city','')}"
        folium.CircleMarker(
            [float(row["latitude"]), float(row["longitude"])],
            radius=6,
            color="#ffffff",
            weight=1,
            fill=True,
            fill_color=color,
            fill_opacity=0.92,
            popup=folium.Popup(popup, max_width=320),
            tooltip=tooltip,
        ).add_to(marker_parent)
    if show_homes and employees_df is not None and not employees_df.empty:
        employees_df = employees_df.copy()
        employees_df["home_latitude"] = pd.to_numeric(employees_df["home_latitude"], errors="coerce")
        employees_df["home_longitude"] = pd.to_numeric(employees_df["home_longitude"], errors="coerce")
        for _, row in employees_df.dropna(subset=["home_latitude", "home_longitude"]).iterrows():
            popup = f"<b>{row.get('full_name','')}</b><br>{row.get('role','')}<br>{row.get('home_city','')}, {row.get('home_state','')}"
            folium.CircleMarker(
                [float(row["home_latitude"]), float(row["home_longitude"])],
                radius=8,
                color="#111827",
                weight=2,
                fill=True,
                fill_color="#111827",
                fill_opacity=0.9,
                popup=popup,
            ).add_to(fmap)
    add_area_overlays(fmap, area_overlays)
    if enable_draw:
        Draw(
            export=False,
            draw_options={
                "polyline": True,
                "polygon": False,
                "rectangle": True,
                "circle": True,
                "marker": False,
                "circlemarker": False,
            },
            edit_options={"edit": True, "remove": True},
        ).add_to(fmap)
    returned_objects = ["all_drawings"] if enable_draw else []
    map_data = st_folium(fmap, width=None, height=height, key=key, returned_objects=returned_objects)
    return fmap, map_data
