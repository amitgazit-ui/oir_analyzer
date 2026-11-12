"""Explicit experiment labels shared by movie and spreadsheet recordings."""
import json
from .db import utc_now

TYPES = {"pacmn", "light_control", "neuromodulator", "baseline", "vehicle_control", "frap", "drug_depolarization", "drug_application", "fret", "calcium", "dual_sensor", "other_optogenetic"}
FIELDS = ("experiment_type", "condition", "sensor", "protocol", "culture", "well", "fov")
GROUP_FIELDS = ("experiment_type", "condition", "sensor", "protocol")


def profiles(service):
    if not hasattr(getattr(service, "db", None), "connect"):
        return {}
    with service.db.connect() as conn:
        return {r["recording_id"]: json.loads(r["profile_json"])
                for r in conn.execute("SELECT * FROM experiment_profiles")}


def save_profiles(service, ids, profile):
    from .dashboard import catalog
    known = {p["id"] for p in catalog(service)}
    ids = list(dict.fromkeys(ids))
    if not ids or any(pid not in known for pid in ids):
        raise ValueError("Choose existing recordings to label.")
    if not isinstance(profile, dict) or any(k not in FIELDS for k in profile):
        raise ValueError("Unknown experiment label field.")
    patch = {k: str(v or "").strip() for k, v in profile.items()}
    if any(len(v) > 200 for v in patch.values()):
        raise ValueError("Experiment labels must be at most 200 characters.")
    if patch.get("experiment_type") not in TYPES | {None, ""}:
        raise ValueError("Choose a supported experiment type.")
    existing = profiles(service)
    with service.db.connect() as conn:
        for pid in ids:
            merged = dict(existing.get(pid, {}), **patch)
            conn.execute("INSERT INTO experiment_profiles VALUES (?, ?, ?) "
                         "ON CONFLICT(recording_id) DO UPDATE SET profile_json=excluded.profile_json, updated_at=excluded.updated_at",
                         (pid, json.dumps(merged), utc_now()))
    return {"updated": len(ids)}


def validate_group(selected, strict=False):
    keys = {tuple(p.get(k, "").casefold() for k in GROUP_FIELDS) for p in selected}
    if len(keys) > 1:
        raise ValueError("Different experiment types, conditions, sensors or protocols selected. Choose one group at a time.")
    if strict and any(not p.get(k) for p in selected for k in GROUP_FIELDS):
        raise ValueError("Label experiment type, condition (include dose), sensor/channel and protocol before comparing.")


def summarize_units(traces, selected, mode):
    """Average ROIs upstream, then recordings within well and wells within culture."""
    import numpy as np
    if mode == "recording":
        return [t["values"] for t in traces], "recordings"
    if mode != "culture":
        raise ValueError("Averaging unit must be recording or culture.")
    wells = {}
    for t in traces:
        p = selected[t["id"]]
        if not p.get("culture") or not p.get("well"):
            raise ValueError("Culture averaging needs culture and well IDs for every selected recording. Use recording summaries for older data.")
        wells.setdefault((p["culture"], p["well"]), []).append(t["values"])
    cultures = {}
    for (culture, _well), values in wells.items():
        cultures.setdefault(culture, []).append(np.mean(values, axis=0))
    return [np.mean(values, axis=0).tolist() for values in cultures.values()], "cultures"
