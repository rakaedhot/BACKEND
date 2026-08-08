"""Iteration 3 tests: /api/time, admin locations CRUD, attendance radius from
configured location, admin/attendance enrichment (color/distance),
photos-as-dict on activities & sales, promotor sees rejection reason.
"""
import os
import base64
import uuid

import pytest
import requests

BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL", "").rstrip("/")
assert BASE_URL, "EXPO_PUBLIC_BACKEND_URL must be set"

PIXEL_B64 = base64.b64encode(bytes.fromhex(
    "89504E470D0A1A0A0000000D49484452000000010000000108060000001F15C4"
    "890000000A49444154789C6300010000000500010D0A2DB40000000049454E44AE426082"
)).decode()
PHOTO_URI = f"data:image/png;base64,{PIXEL_B64}"
PHOTO_OBJ = {"uri": PHOTO_URI, "ts": "08/08/2026 18:00:00 WIB", "src": "Kamera"}


@pytest.fixture(scope="session")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def login(api, ident):
    r = api.post(f"{BASE_URL}/api/auth/login",
                 json={"identifier": ident, "password": "Goda123!"})
    assert r.status_code == 200, r.text
    return r.json()


def h(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture(scope="session")
def promotor(api): return login(api, "PROMO001")


@pytest.fixture(scope="session")
def admin(api): return login(api, "ADMIN001")


# ---- 1. /api/time ----
class TestServerTime:
    def test_time_shape(self, api):
        r = api.get(f"{BASE_URL}/api/time")
        assert r.status_code == 200
        b = r.json()
        assert "iso" in b and "wib" in b
        assert b["wib"].endswith(" WIB")
        # iso should be ISO 8601 with tz
        assert "T" in b["iso"] and ("+" in b["iso"] or "Z" in b["iso"])


# ---- 2. Admin locations CRUD ----
class TestAdminLocations:
    def test_promotor_forbidden(self, api, promotor):
        r = api.get(f"{BASE_URL}/api/admin/locations", headers=h(promotor["token"]))
        assert r.status_code == 403
        r2 = api.post(f"{BASE_URL}/api/admin/locations",
                      headers=h(promotor["token"]),
                      json={"name": "X", "latitude": 0, "longitude": 0})
        assert r2.status_code == 403

    def test_create_list_delete(self, api, admin):
        payload = {"name": f"TEST_LOC_{uuid.uuid4().hex[:6]}",
                   "address": "TEST addr", "store": "TEST_STORE",
                   "latitude": -6.2, "longitude": 106.8, "radius": 150,
                   "check_in_start": "07:00", "check_in_end": "10:00",
                   "check_out_start": "16:00", "check_out_end": "20:00"}
        c = api.post(f"{BASE_URL}/api/admin/locations",
                     headers=h(admin["token"]), json=payload)
        assert c.status_code == 200, c.text
        created = c.json()
        assert created["radius"] == 150
        assert created["name"] == payload["name"]
        loc_id = created["id"]

        # list contains it
        lst = api.get(f"{BASE_URL}/api/admin/locations",
                      headers=h(admin["token"]))
        assert lst.status_code == 200
        assert any(l["id"] == loc_id for l in lst.json())

        # delete
        d = api.delete(f"{BASE_URL}/api/admin/locations/{loc_id}",
                       headers=h(admin["token"]))
        assert d.status_code == 200

        # delete unknown -> 404
        d2 = api.delete(f"{BASE_URL}/api/admin/locations/does-not-exist",
                        headers=h(admin["token"]))
        assert d2.status_code == 404


# ---- 3. Attendance uses configured location radius ----
class TestAttendanceRadius:
    def test_today_returns_location(self, api, promotor):
        r = api.get(f"{BASE_URL}/api/attendance/today",
                    headers=h(promotor["token"]))
        assert r.status_code == 200
        b = r.json()
        assert "location" in b and isinstance(b["location"], dict)
        assert "radius" in b
        assert isinstance(b["radius"], int)

    def test_check_in_far_rejected_with_configured_radius(self, api, admin, promotor):
        # Create tight-radius location bound to promotor's store
        payload = {"name": "TEST_TIGHT_LOC",
                   "store": "GODA Official Store Semarang",
                   "latitude": -7.0051, "longitude": 110.4381,
                   "radius": 10}
        c = api.post(f"{BASE_URL}/api/admin/locations",
                     headers=h(admin["token"]), json=payload)
        assert c.status_code == 200
        loc_id = c.json()["id"]
        try:
            # Try to check-in far away
            r = api.post(f"{BASE_URL}/api/attendance/check-in",
                         headers=h(promotor["token"]),
                         json={"latitude": -6.2, "longitude": 106.8})
            assert r.status_code == 400
            body_text = r.text.lower()
            assert "radius" in body_text or "luar" in body_text
        finally:
            api.delete(f"{BASE_URL}/api/admin/locations/{loc_id}",
                       headers=h(admin["token"]))


# ---- 4. Admin/attendance enrichment ----
class TestAdminAttendance:
    def test_enriched(self, api, admin):
        r = api.get(f"{BASE_URL}/api/admin/attendance",
                    headers=h(admin["token"]))
        assert r.status_code == 200
        arr = r.json()
        assert isinstance(arr, list)
        if arr:
            item = arr[0]
            for k in ("promotor", "store_name", "area", "color"):
                assert k in item, f"missing {k}"
            assert item["color"] in ("green", "yellow", "red")

    def test_promotor_forbidden(self, api, promotor):
        r = api.get(f"{BASE_URL}/api/admin/attendance",
                    headers=h(promotor["token"]))
        assert r.status_code == 403


# ---- 5. Photos as dict objects on activities and sales ----
class TestPhotoObjects:
    def test_activity_accepts_photo_dicts(self, api, promotor):
        r = api.post(f"{BASE_URL}/api/activities",
                     headers=h(promotor["token"]),
                     json={"category": "Aktivasi Polis",
                           "note": "TEST_iter3_dict",
                           "photos": [PHOTO_OBJ]})
        # Aktivasi Polis always open, so should be 200 or a valid 400
        # If backend rejects list[dict] this returns 422/400 from Pydantic.
        assert r.status_code == 200, f"Expected dict photos accepted: {r.status_code} {r.text}"
        item = r.json()
        assert len(item["photos"]) == 1
        # persisted as dict (uri present)
        stored = item["photos"][0]
        assert isinstance(stored, dict), f"photos not stored as dict: {stored}"
        assert "uri" in stored and "ts" in stored and "src" in stored

    def test_activity_max_5_with_dicts(self, api, promotor):
        r = api.post(f"{BASE_URL}/api/activities",
                     headers=h(promotor["token"]),
                     json={"category": "Aktivasi Polis",
                           "photos": [PHOTO_OBJ] * 6})
        assert r.status_code == 400

    def test_activity_min_1(self, api, promotor):
        r = api.post(f"{BASE_URL}/api/activities",
                     headers=h(promotor["token"]),
                     json={"category": "Aktivasi Polis", "photos": []})
        assert r.status_code == 400

    def test_sales_accepts_dict_photos(self, api, promotor):
        # Sales requires activity finalized today; iter 2 test already
        # finalizes. If not finalized, skip.
        st = api.get(f"{BASE_URL}/api/activities/status",
                     headers=h(promotor["token"])).json()
        if not st.get("finalized"):
            pytest.skip("Activity not finalized today")
        r = api.post(f"{BASE_URL}/api/sales",
                     headers=h(promotor["token"]),
                     json={"sale_date": "2026-01-15",
                           "customer": f"TEST_iter3_{uuid.uuid4().hex[:6]}",
                           "units": 1,
                           "warranty_photos": [PHOTO_OBJ],
                           "customer_photos": [PHOTO_OBJ],
                           "warranty_number": "W-ITER3"})
        assert r.status_code == 200, r.text
        s = r.json()
        assert isinstance(s["warranty_photos"][0], dict)
        assert s["warranty_photos"][0]["ts"] == PHOTO_OBJ["ts"]


# ---- 6. Rejection reason flows to promotor list ----
class TestRejectionVisibleToPromotor:
    def test_reject_then_promotor_sees_reason(self, api, admin, promotor):
        # find any pending activity, else create one via Aktivasi Polis
        subs = api.get(f"{BASE_URL}/api/admin/submissions",
                       headers=h(admin["token"])).json()
        pending = [a for a in subs["activities"] if a["status"] == "PENDING"
                   and a["user_id"] == promotor["user"]["id"]]
        if not pending:
            c = api.post(f"{BASE_URL}/api/activities",
                         headers=h(promotor["token"]),
                         json={"category": "Aktivasi Polis",
                               "note": "TEST_reject_flow",
                               "photos": [PHOTO_OBJ]})
            assert c.status_code == 200, c.text
            item_id = c.json()["id"]
        else:
            item_id = pending[0]["id"]

        reason = f"TEST_iter3_reason_{uuid.uuid4().hex[:6]}"
        pat = api.patch(f"{BASE_URL}/api/admin/activities/{item_id}",
                        headers=h(admin["token"]),
                        json={"status": "REJECTED", "reason": reason})
        assert pat.status_code == 200
        assert pat.json()["reason"] == reason

        # promotor list must include reason on that item
        acts = api.get(f"{BASE_URL}/api/activities",
                       headers=h(promotor["token"]))
        assert acts.status_code == 200
        arr = acts.json()
        target = next((a for a in arr if a["id"] == item_id), None)
        assert target is not None, "activity not returned to promotor"
        assert target.get("status") == "REJECTED"
        assert target.get("reason") == reason
