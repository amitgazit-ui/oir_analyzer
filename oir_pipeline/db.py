from __future__ import annotations

import json
import math
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA = """\
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    project_dir TEXT NOT NULL,
    status TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    parameters_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiment_profiles (
    recording_id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saved_comparisons (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    result_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recordings (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    channel INTEGER NOT NULL DEFAULT 0,
    z_index INTEGER NOT NULL DEFAULT 0,
    frames INTEGER NOT NULL,
    height INTEGER NOT NULL,
    width INTEGER NOT NULL,
    pixel_size_um REAL,
    timestamps_json TEXT NOT NULL,
    shifts_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS stimulus_events (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    start_s REAL NOT NULL,
    end_s REAL
);
CREATE TABLE IF NOT EXISTS rois (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    class_name TEXT NOT NULL,
    label TEXT NOT NULL,
    color TEXT,
    geometry_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    parent_id TEXT,
    visible INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roi_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    roi_id TEXT NOT NULL REFERENCES rois(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    geometry_json TEXT NOT NULL,
    class_name TEXT NOT NULL,
    label TEXT NOT NULL,
    status TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    roi_id TEXT NOT NULL REFERENCES rois(id) ON DELETE CASCADE,
    method TEXT NOT NULL,
    baseline_start_s REAL,
    baseline_end_s REAL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roi_layouts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    pixel_size_um REAL,
    rois_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saved_analysis_rois (
    roi_id TEXT PRIMARY KEY REFERENCES rois(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_safe_numbers(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [json_safe_numbers(item) for item in value]
    if isinstance(value, dict):
        return {key: json_safe_numbers(item) for key, item in value.items()}
    return value


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            if "details_json" not in {r["name"] for r in conn.execute("PRAGMA table_info(stimulus_events)")}:
                conn.execute("ALTER TABLE stimulus_events ADD COLUMN details_json TEXT NOT NULL DEFAULT '{}'")
            roi_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(rois)")
            }
            if "color" not in roi_columns:
                conn.execute("ALTER TABLE rois ADD COLUMN color TEXT")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def create_project(self, name: str, source_path: Path, project_dir: Path) -> str:
        project_id = uuid.uuid4().hex[:12]
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO projects
                (id, name, source_path, project_dir, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'created', ?, ?)
                """,
                (project_id, name, str(source_path), str(project_dir), now, now),
            )
        return project_id

    def save_project_details(self, project_id: str, name: str, notes: str) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
            raise ValueError("Enter an experiment name of 1 to 200 characters.")
        if not isinstance(notes, str) or len(notes) > 100000:
            raise ValueError("Notes must be text, up to 100,000 characters.")
        with self.connect() as conn:
            row = conn.execute("SELECT metadata_json FROM projects WHERE id = ?", (project_id,)).fetchone()
            if row is None:
                raise ValueError("Project not found.")
            metadata = json.loads(row['metadata_json'])
            metadata['experiment_notes'] = notes
            conn.execute("UPDATE projects SET name = ?, metadata_json = ?, updated_at = ? WHERE id = ?",
                         (name.strip(), json.dumps(metadata), utc_now(), project_id))
        return self.get_project(project_id)

    def update_project(self, project_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            "metadata_json",
            "parameters_json",
            "error",
            "updated_at",
        }
        values = {key: value for key, value in fields.items() if key in allowed}
        values["updated_at"] = utc_now()
        assignments = ", ".join(f"{key} = ?" for key in values)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE projects SET {assignments} WHERE id = ?",
                (*values.values(), project_id),
            )

    def get_project(self, project_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown project: {project_id}")
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        result["parameters"] = json.loads(result.pop("parameters_json"))
        return result

    def list_projects(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY created_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def save_recording(self, project_id: str, metadata: dict[str, Any]) -> str:
        recording_id = uuid.uuid4().hex[:12]
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO recordings
                (id, project_id, channel, z_index, frames, height, width,
                 pixel_size_um, timestamps_json, shifts_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    recording_id,
                    project_id,
                    metadata.get("channel", 0),
                    metadata.get("z_index", 0),
                    metadata["frames"],
                    metadata["height"],
                    metadata["width"],
                    metadata.get("pixel_size_um"),
                    json.dumps(metadata["timestamps_s"]),
                    json.dumps(metadata.get("shifts", [])),
                ),
            )
        return recording_id

    def update_shifts(self, project_id: str, shifts: list[list[float]]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE recordings SET shifts_json = ? WHERE project_id = ?",
                (json.dumps(shifts), project_id),
            )

    def get_recording(self, project_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM recordings WHERE project_id = ?", (project_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Project has no recording: {project_id}")
        result = dict(row)
        result["timestamps_s"] = json.loads(result.pop("timestamps_json"))
        result["shifts"] = json.loads(result.pop("shifts_json"))
        return result

    def replace_events(self, project_id: str, events: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM stimulus_events WHERE project_id = ?", (project_id,))
            for event in events:
                conn.execute(
                    """
                    INSERT INTO stimulus_events
                    (id, project_id, label, start_s, end_s, details_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid.uuid4().hex[:12],
                        project_id,
                        event.get("label", "Stimulus"),
                        float(event["start_s"]),
                        event.get("end_s"),
                        json.dumps(event),
                    ),
                )

    def list_events(self, project_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM stimulus_events WHERE project_id = ? ORDER BY start_s",
                (project_id,),
            ).fetchall()
        return [{**json.loads(row["details_json"]), **{k: row[k] for k in row.keys() if k != "details_json"}} for row in rows if row["label"] != "OIR stimulation" or json.loads(row["details_json"]).get("source")]

    def add_roi(
        self,
        project_id: str,
        class_name: str,
        label: str,
        geometry: dict[str, Any],
        confidence: float = 1.0,
        status: str = "pending",
        source: str = "manual",
        parent_id: str | None = None,
        color: str | None = None,
    ) -> str:
        roi_id = uuid.uuid4().hex[:12]
        now = utc_now()
        payload = json.dumps(geometry, separators=(",", ":"))
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO rois
                (id, project_id, class_name, label, color, geometry_json, confidence,
                 status, source, parent_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    roi_id,
                    project_id,
                    class_name,
                    label,
                    color,
                    payload,
                    confidence,
                    status,
                    source,
                    parent_id,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO roi_revisions
                (roi_id, revision, geometry_json, class_name, label, status, changed_at)
                VALUES (?, 1, ?, ?, ?, ?, ?)
                """,
                (roi_id, payload, class_name, label, status, now),
            )
        return roi_id

    def update_roi(self, roi_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        current = self.get_roi(roi_id)
        geometry = changes.get("geometry", current["geometry"])
        class_name = changes.get("class_name", current["class_name"])
        label = changes.get("label", current["label"])
        color = changes.get("color", current.get("color"))
        status = changes.get("status", current["status"])
        visible = int(changes.get("visible", current["visible"]))
        revision = current["revision"] + 1
        now = utc_now()
        payload = json.dumps(geometry, separators=(",", ":"))
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE rois SET geometry_json=?, class_name=?, label=?, color=?, status=?,
                    visible=?, revision=?, updated_at=? WHERE id=?
                """,
                (
                    payload,
                    class_name,
                    label,
                    color,
                    status,
                    visible,
                    revision,
                    now,
                    roi_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO roi_revisions
                (roi_id, revision, geometry_json, class_name, label, status, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (roi_id, revision, payload, class_name, label, status, now),
            )
            conn.execute("DELETE FROM traces WHERE roi_id = ?", (roi_id,))
        return self.get_roi(roi_id)

    def set_roi_color(self, roi_id: str, color: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE rois SET color = ?, updated_at = ? WHERE id = ?",
                (color, utc_now(), roi_id),
            )

    def get_roi(self, roi_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM rois WHERE id = ?", (roi_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown ROI: {roi_id}")
        result = dict(row)
        result["geometry"] = json.loads(result.pop("geometry_json"))
        return result

    def list_rois(self, project_id: str, include_hidden: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM rois WHERE project_id = ?"
        if not include_hidden:
            query += " AND visible = 1"
        query += " ORDER BY class_name, label"
        with self.connect() as conn:
            rows = conn.execute(query, (project_id,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["geometry"] = json.loads(item.pop("geometry_json"))
            result.append(item)
        return result

    def replace_trace(
        self,
        roi_id: str,
        method: str,
        baseline_start_s: float,
        baseline_end_s: float,
        data: dict[str, Any],
    ) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM traces WHERE roi_id = ?", (roi_id,))
            conn.execute(
                """
                INSERT INTO traces
                (roi_id, method, baseline_start_s, baseline_end_s, data_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    roi_id,
                    method,
                    baseline_start_s,
                    baseline_end_s,
                    json.dumps(
                        json_safe_numbers(data),
                        separators=(",", ":"),
                        allow_nan=False,
                    ),
                    utc_now(),
                ),
            )

    def get_trace(self, roi_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM traces WHERE roi_id = ? ORDER BY id DESC LIMIT 1",
                (roi_id,),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["data"] = json_safe_numbers(json.loads(result.pop("data_json")))
        return result

    def delete_project_traces(self, project_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                DELETE FROM traces WHERE roi_id IN
                (SELECT id FROM rois WHERE project_id = ?)
                """,
                (project_id,),
            )

    def save_analysis_roi(self, roi_id: str, project_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO saved_analysis_rois
                (roi_id, project_id, created_at)
                VALUES (?, ?, ?)
                """,
                (roi_id, project_id, utc_now()),
            )

    def remove_analysis_roi(self, roi_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM saved_analysis_rois WHERE roi_id = ?",
                (roi_id,),
            )

    def clear_analysis_rois(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM saved_analysis_rois")

    def list_saved_analysis_rois(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            conn.execute(
                """
                DELETE FROM saved_analysis_rois
                WHERE roi_id NOT IN (
                    SELECT id FROM rois
                    WHERE visible = 1
                      AND status = 'accepted'
                      AND class_name IN ('soma', 'axon', 'stim')
                )
                """
            )
            rows = conn.execute(
                """
                SELECT
                    saved.roi_id,
                    saved.project_id,
                    saved.created_at,
                    projects.name AS project_name,
                    projects.source_path,
                    rois.label,
                    rois.class_name,
                    rois.color
                FROM saved_analysis_rois saved
                JOIN rois ON rois.id = saved.roi_id
                JOIN projects ON projects.id = saved.project_id
                WHERE rois.visible = 1
                  AND rois.status = 'accepted'
                  AND rois.class_name IN ('soma', 'axon', 'stim')
                ORDER BY projects.source_path, rois.class_name, rois.label
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def saved_analysis_roi_ids(self) -> list[str]:
        return [row["roi_id"] for row in self.list_saved_analysis_rois()]

    def save_roi_layout(
        self,
        name: str,
        source_project_id: str,
        width: int,
        height: int,
        pixel_size_um: float | None,
        rois: list[dict[str, Any]],
    ) -> dict[str, Any]:
        layout_id = uuid.uuid4().hex[:12]
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO roi_layouts
                (id, name, source_project_id, width, height, pixel_size_um,
                 rois_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    layout_id,
                    name,
                    source_project_id,
                    width,
                    height,
                    pixel_size_um,
                    json.dumps(rois, separators=(",", ":")),
                    utc_now(),
                ),
            )
        return self.get_roi_layout(layout_id)

    def get_roi_layout(self, layout_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM roi_layouts WHERE id = ?", (layout_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown ROI layout: {layout_id}")
        result = dict(row)
        result["rois"] = json.loads(result.pop("rois_json"))
        return result

    def list_roi_layouts(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, source_project_id, width, height,
                       pixel_size_um, created_at
                FROM roi_layouts
                ORDER BY created_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]
