# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""ZIP backup import (`/api/import`), including backward compatibility with
older backup formats (issue #66)."""

import io
import json
import zipfile


def _zip_payload(tables: dict) -> bytes:
    payload = {"version": 1, "exported_at": "2026-01-01T00:00:00", "tables": tables}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("data.json", json.dumps(payload))
    return buf.getvalue()


def test_import_old_format_remaps_switching_area_id_to_location_id(client):
    """Pre-rename backups named the Track model's group FK `switching_area_id`;
    the current Track model column is `location_id`. Without remapping it,
    import_table's column-key filter silently drops it and every imported
    track comes in unassigned (issue #66)."""
    old_format = _zip_payload({
        "switching_areas": [{"id": 1, "name": "Moline Alley", "car_capacity": 8}],
        "locations": [
            {"id": 5, "name": "SPNS 1201", "location_type": "industry",
             "switching_area_id": 1, "car_capacity": 2},
            {"id": 9, "name": "Cornfield", "location_type": "staging",
             "switching_area_id": None, "car_capacity": None},
        ],
    })
    r = client.post("/api/import", files={"file": ("backup.zip", old_format, "application/zip")})
    assert r.status_code == 200

    groups = client.get("/api/locations").json()
    assert len(groups) == 1
    assert groups[0]["name"] == "Moline Alley"

    tracks = {t["name"]: t for t in client.get("/api/tracks").json()}
    assert tracks["SPNS 1201"]["location_id"] == groups[0]["id"]
    assert tracks["Cornfield"]["location_id"] is None


def test_import_new_format_unaffected(client):
    """The current backup format ("locations" + "tracks") needs no remap —
    confirm the old-format fix didn't disturb it."""
    new_format = _zip_payload({
        "locations": [{"id": 1, "name": "Moline Alley", "car_capacity": 8}],
        "tracks": [{"id": 5, "name": "SPNS 1201", "location_type": "industry",
                    "location_id": 1, "car_capacity": 2}],
    })
    r = client.post("/api/import", files={"file": ("backup.zip", new_format, "application/zip")})
    assert r.status_code == 200

    tracks = client.get("/api/tracks").json()
    assert len(tracks) == 1
    assert tracks[0]["location_id"] == 1


def test_import_pre_multi_stop_dispatch_plan_synthesizes_one_stop(client):
    """Issue #80: a backup from before DispatchPlanStop existed has no
    "dispatch_plan_stop" key at all — its dispatch_plan rows still carry the
    legacy flat location_id/setout_ids_json/pickup_ids_json/spots_ids_json/
    available_spots fields directly. Without the synthesis fix, import_table's
    column-key filter would silently drop all five and every restored plan
    would come back with zero stops and zero cars — not an error, just quietly
    wrong. Confirm it instead synthesizes exactly one stop-0 row per legacy
    plan with the original car lists intact."""
    old_format = _zip_payload({
        "locations": [{"id": 1, "name": "Industrial Park", "car_capacity": 20}],
        "tracks": [
            {"id": 10, "name": "Staging", "location_type": "staging", "location_id": None},
            {"id": 11, "name": "Yard", "location_type": "yard", "location_id": None},
        ],
        "dispatch_plan": [{
            "id": 1, "plan_type": "switching", "status": "draft",
            "origin_location_id": 10, "destination_location_id": 11,
            "location_id": 1,
            "setout_ids_json": "[101, 102]", "pickup_ids_json": "[201]",
            "spots_ids_json": "[]", "available_spots": 5,
            "power_ids_json": "[]", "warnings_json": "[]", "built_at": 0.0,
        }],
    })
    r = client.post("/api/import", files={"file": ("backup.zip", old_format, "application/zip")})
    assert r.status_code == 200

    plans = client.get("/api/dispatcher/plans").json()
    assert len(plans) == 1
    assert len(plans[0]["stops"]) == 1
    stop = plans[0]["stops"][0]
    assert stop["location_id"] == 1
    assert stop["available_spots"] == 5
    assert plans[0]["location_id"] == 1  # back-compat stop-0 field also populated


def test_import_pre_multi_stop_area_less_dispatch_plan_gets_zero_stops(client):
    """A legacy plan with no area set (location_id: None — a real, legitimate
    state, e.g. a plan only used for power assignment) must import with zero
    stops, not raise a NOT NULL violation and abort the whole import."""
    old_format = _zip_payload({
        "locations": [],
        "tracks": [{"id": 10, "name": "Staging", "location_type": "staging", "location_id": None}],
        "dispatch_plan": [{
            "id": 1, "plan_type": "switching", "status": "draft",
            "origin_location_id": 10, "destination_location_id": None,
            "location_id": None,
            "setout_ids_json": "[]", "pickup_ids_json": "[]",
            "spots_ids_json": "[]", "available_spots": 0,
            "power_ids_json": "[]", "warnings_json": "[]", "built_at": 0.0,
        }],
    })
    r = client.post("/api/import", files={"file": ("backup.zip", old_format, "application/zip")})
    assert r.status_code == 200

    plans = client.get("/api/dispatcher/plans").json()
    assert len(plans) == 1
    assert plans[0]["stops"] == []


def test_import_pre_multi_stop_dispatch_plan_with_dangling_location_gets_zero_stops(client):
    """A legacy plan's location_id can reference a Location that isn't in
    this same backup (deleted after the plan was built, or a hand-edited
    file). Without checking that reference, inserting the synthesized
    DispatchPlanStop would hit a dangling FK on Postgres and abort the
    *entire* import — must import with zero stops for that plan instead,
    leaving every other table's data intact."""
    old_format = _zip_payload({
        "locations": [],  # no location with id 1 anywhere in this backup
        "tracks": [{"id": 10, "name": "Staging", "location_type": "staging", "location_id": None}],
        "cars": [{"id": 1, "car_type": "boxcar", "reporting_marks": "BNSF", "car_number": "1",
                  "current_location_id": 10}],
        "dispatch_plan": [{
            "id": 1, "plan_type": "switching", "status": "draft",
            "origin_location_id": 10, "destination_location_id": None,
            "location_id": 1,  # dangling — no such location in this backup
            "setout_ids_json": "[]", "pickup_ids_json": "[]",
            "spots_ids_json": "[]", "available_spots": 0,
            "power_ids_json": "[]", "warnings_json": "[]", "built_at": 0.0,
        }],
    })
    r = client.post("/api/import", files={"file": ("backup.zip", old_format, "application/zip")})
    assert r.status_code == 200  # the whole import must still succeed

    plans = client.get("/api/dispatcher/plans").json()
    assert len(plans) == 1
    assert plans[0]["stops"] == []
    # The rest of the backup's data (the car) still came in — the dangling
    # reference only dropped that one plan's stop, not the whole import.
    assert len(client.get("/api/cars").json()) == 1


def test_import_new_format_dispatch_plan_stop_round_trips(client):
    """A post-#80 backup carries an explicit "dispatch_plan_stop" table —
    confirm it imports directly, including a multi-stop (2-row) plan,
    without going through the legacy-synthesis path at all."""
    new_format = _zip_payload({
        "locations": [
            {"id": 1, "name": "Area One", "car_capacity": 20},
            {"id": 2, "name": "Area Two", "car_capacity": 20},
        ],
        "tracks": [
            {"id": 10, "name": "Staging", "location_type": "staging", "location_id": None},
            {"id": 11, "name": "Yard", "location_type": "yard", "location_id": None},
        ],
        "dispatch_plan": [{
            "id": 1, "plan_type": "switching", "status": "draft",
            "origin_location_id": 10, "destination_location_id": 11,
            "power_ids_json": "[]", "warnings_json": "[]", "built_at": 0.0,
        }],
        "dispatch_plan_stop": [
            {"id": 1, "plan_id": 1, "location_id": 1, "position": 0,
             "setout_ids_json": "[]", "pickup_ids_json": "[]", "spots_ids_json": "[]",
             "available_spots": 3, "status": "pending"},
            {"id": 2, "plan_id": 1, "location_id": 2, "position": 1,
             "setout_ids_json": "[]", "pickup_ids_json": "[]", "spots_ids_json": "[]",
             "available_spots": 7, "status": "pending"},
        ],
    })
    r = client.post("/api/import", files={"file": ("backup.zip", new_format, "application/zip")})
    assert r.status_code == 200

    plans = client.get("/api/dispatcher/plans").json()
    assert len(plans) == 1
    stops = plans[0]["stops"]
    assert len(stops) == 2
    assert [s["location_id"] for s in stops] == [1, 2]
    assert [s["available_spots"] for s in stops] == [3, 7]
