# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""Printable switch lists (#107) — the dispatcher consist card and the active
session view both build a hidden #print-switch-list-region and call
window.print(). The OS print dialog can't be driven in CI, so window.print is
stubbed before each click and assertions check the populated region instead.

Waybills are built directly (POST /api/waybills + PUT /cars/{id}/slots)
rather than through /api/generate-waybills + /api/auto-assign-waybills — see
test_dispatcher_preview.py's module docstring for why: those two endpoints
operate over the *entire* accumulated layout across every e2e test sharing
this DB, and auto-assign's weighted shuffle can hand a car a waybill
generated for an earlier test's industry entirely by chance."""

from playwright.sync_api import Page, expect


def _stub_print(page: Page):
    page.evaluate("window.__printed = false; window.print = () => { window.__printed = true; }")


def _seed_car_with_waybill(page: Page, car_type, marks, staging, mill, commodity="grain"):
    req = page.request
    car_id = req.post(
        "/api/cars",
        data={"car_type": car_type, "reporting_marks": marks, "car_number": "1", "current_location_id": staging},
    ).json()["id"]
    wb_id = req.post(
        "/api/waybills",
        data={"name": "test-wb", "origin_id": staging, "destination_id": mill,
              "commodity": commodity, "required_car_type": car_type},
    ).json()["id"]
    req.put(f"/api/cars/{car_id}/slots", data={"slots": [{"slot_index": 0, "waybill_id": wb_id}]})
    return car_id


def test_print_single_stop_consist_has_no_stop_heading(page: Page):
    req = page.request
    # Origin staging lives in its own group, separate from the stop's group —
    # otherwise the car's move is classified as a local "spot" rather than a
    # "setout" (setout means arriving from outside the stop's own area).
    origin_group = req.post("/api/locations", data={"name": "Print Origin Yard"}).json()["id"]
    group = req.post("/api/locations", data={"name": "Single Stop Yard"}).json()["id"]
    staging = req.post(
        "/api/tracks",
        data={"name": "Print Staging", "location_type": "staging", "location_id": origin_group},
    ).json()["id"]
    mill = req.post(
        "/api/tracks",
        data={"name": "Print Mill Spur", "location_type": "industry", "location_id": group},
    ).json()["id"]
    req.post(
        "/api/industries",
        data={"name": "Print Grain Mill", "location_id": mill, "commodities": "grain",
              "inbound_car_types": "gondola", "industry_role": "consumer"},
    )
    _seed_car_with_waybill(page, "gondola", "PRNT", staging, mill)
    loco = req.post(
        "/api/cars",
        data={"car_type": "locomotive", "reporting_marks": "PENG", "car_number": "1", "current_location_id": staging},
    ).json()["id"]

    resp = req.post(
        "/api/dispatcher/build-plan",
        data={"origin_location_id": staging, "location_ids": [group], "destination_location_id": staging},
    )
    assert resp.ok, f"build-plan failed: {resp.status}"
    plan_id = resp.json()["id"]
    req.patch(f"/api/dispatcher/plan/{plan_id}/power", data={"power_ids": [loco], "caboose_id": None})

    page.goto("/")
    page.locator('.tab-link[data-tab="operations"]').click()
    expect(page.locator(f".consist-print[data-plan-id='{plan_id}']")).to_be_visible()

    _stub_print(page)
    page.locator(f".consist-print[data-plan-id='{plan_id}']").click()

    assert page.evaluate("window.__printed") is True
    region = page.locator("#print-switch-list-region")
    expect(region.locator("h1")).to_have_count(1)
    expect(region.locator(".print-stop-heading")).to_have_count(0)
    expect(region).to_contain_text("PRNT 1")
    expect(region).to_contain_text("Set Out")


def test_print_multi_stop_consist_has_one_heading_per_stop_in_order(page: Page):
    req = page.request
    group1 = req.post("/api/locations", data={"name": "Print Route Stop One"}).json()["id"]
    group2 = req.post("/api/locations", data={"name": "Print Route Stop Two"}).json()["id"]
    staging = req.post(
        "/api/tracks",
        data={"name": "Print Multi Staging", "location_type": "staging", "location_id": group1},
    ).json()["id"]
    mill = req.post(
        "/api/tracks",
        data={"name": "Print Multi Mill Spur", "location_type": "industry", "location_id": group1},
    ).json()["id"]
    req.post(
        "/api/industries",
        data={"name": "Print Multi Grain Mill", "location_id": mill, "commodities": "grain",
              "inbound_car_types": "flatcar", "industry_role": "consumer"},
    )
    _seed_car_with_waybill(page, "flatcar", "MULT", staging, mill)
    loco = req.post(
        "/api/cars",
        data={"car_type": "locomotive", "reporting_marks": "MENG", "car_number": "1", "current_location_id": staging},
    ).json()["id"]

    resp = req.post(
        "/api/dispatcher/build-plan",
        data={
            "origin_location_id": staging,
            "location_ids": [group1, group2],
            "destination_location_id": staging,
        },
    )
    assert resp.ok, f"build-plan failed: {resp.status}"
    plan_id = resp.json()["id"]
    req.patch(f"/api/dispatcher/plan/{plan_id}/power", data={"power_ids": [loco], "caboose_id": None})

    page.goto("/")
    page.locator('.tab-link[data-tab="operations"]').click()
    expect(page.locator(f".consist-print[data-plan-id='{plan_id}']")).to_be_visible()

    _stub_print(page)
    page.locator(f".consist-print[data-plan-id='{plan_id}']").click()

    assert page.evaluate("window.__printed") is True
    headings = page.locator("#print-switch-list-region .print-stop-heading")
    expect(headings).to_have_count(2)
    expect(headings.nth(0)).to_contain_text("Stop 1 — Print Route Stop One")
    expect(headings.nth(1)).to_contain_text("Stop 2 — Print Route Stop Two")


def test_print_quick_op_session_has_flat_sections_no_stop_heading(page: Page):
    # Deliberately does NOT drive /api/session/plan ("Generate Switch List"):
    # that endpoint randomly samples at most 5 of *every* car system-wide
    # needing a move, across the entire shared e2e DB — asserting a specific
    # car appears would be flaky by design once enough other tests' cars
    # have accumulated. Instead, inject a session in the exact shape
    # _startSessionFromPlan produces and render it directly, which is what
    # this test actually needs to exercise: the print feature's handling of
    # a flat, stop-less Quick Op session.
    req = page.request
    group = req.post("/api/locations", data={"name": "Quick Op Print Yard"}).json()["id"]
    staging = req.post(
        "/api/tracks",
        data={"name": "QO Staging", "location_type": "staging", "location_id": group},
    ).json()["id"]
    mill = req.post(
        "/api/tracks",
        data={"name": "QO Mill Spur", "location_type": "industry", "location_id": group},
    ).json()["id"]

    page.goto("/")
    page.locator('.tab-link[data-tab="operations"]').click()
    expect(page.locator("#dispatcher-panel")).to_be_visible()

    page.evaluate(f"""
        () => {{
            appState.session = {{
                warnings: [],
                cars: [{{
                    rowId: "9001", id: 9001, marks: "QOPS 1", carType: "hopper",
                    fromLocation: "QO Staging", toLocation: "QO Mill Spur",
                    fromLocationId: {staging}, toLocationId: {mill},
                    photoPath: null, photoUrl: null, industryName: null,
                    toIndustryId: null, cpSessions: 0, isPriority: false, priority: 0,
                    group: "arrivals", status: "pending", conflictDecision: null,
                }}],
            }};
            renderActiveSession();
        }}
    """)

    print_btn = page.locator("#btn-print-session")
    expect(print_btn).to_be_visible()

    _stub_print(page)
    print_btn.click()

    assert page.evaluate("window.__printed") is True
    region = page.locator("#print-switch-list-region")
    expect(region.locator(".print-stop-heading")).to_have_count(0)
    expect(region).to_contain_text("QOPS 1")
    expect(region).to_contain_text("QO Mill Spur (Quick Op Print Yard)")

    # Every sheet gets a blank Notes section — e.g. for writing down where a
    # CP'd car actually ended up, decided during physical switching rather
    # than in the app, so it can't be tied to a specific row at print time.
    expect(region.locator(".print-notes")).to_contain_text("Notes")
    expect(region.locator(".print-note-line")).to_have_count(4)
