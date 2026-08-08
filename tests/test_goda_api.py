"""GODA Promotor API tests — covers auth, promotor activity/sales lock,
admin submissions/validation/export.
"""
import os
import base64

import pytest
import requests

BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL", "").rstrip("/")
assert BASE_URL, "EXPO_PUBLIC_BACKEND_URL must be set for tests"

# 1x1 png so activity photo validation passes (min 1)
PIXEL_B64 = base64.b64encode(bytes.fromhex(
    "89504E470D0A1A0A0000000D49484452000000010000000108060000001F15C4"
    "890000000A49444154789C6300010000000500010D0A2DB40000000049454E44AE426082"
)).decode()
PHOTO_URI = f"data:image/png;base64,{PIXEL_B64}"
# Backend requires photos as list[dict] {uri, ts, src}
PHOTO_DATA_URI = {"uri": PHOTO_URI, "ts": "08/08/2026 18:00 WIB", "src": "Kamera"}


@pytest.fixture(scope="session")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def login(api, identifier):
    r = api.post(f"{BASE_URL}/api/auth/login",
                 json={"identifier": identifier, "password": "Goda123!"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(scope="session")
def promotor(api):
    return login(api, "PROMO001")


@pytest.fixture(scope="session")
def admin(api):
    return login(api, "ADMIN001")


def h(token):
    return {"Authorization": f"Bearer {token}"}


# ---------- Auth & basic ----------
class TestAuth:
    def test_promotor_login(self, promotor):
        assert promotor["user"]["role"] == "PROMOTOR"

    def test_admin_login(self, admin):
        assert admin["user"]["role"] == "SUPER_ADMIN"

    def test_promotor_forbidden_admin(self, api, promotor):
        r = api.get(f"{BASE_URL}/api/admin/overview",
                    headers=h(promotor["token"]))
        assert r.status_code == 403


# ---------- Activity status & rules ----------
class TestActivityRules:
    def test_status_shape(self, api, promotor):
        r = api.get(f"{BASE_URL}/api/activities/status",
                    headers=h(promotor["token"]))
        assert r.status_code == 200
        body = r.json()
        # Required fields
        for k in ["finalized", "categories", "mandatory_pending",
                  "can_finalize", "sales_locked"]:
            assert k in body, f"missing {k}"
        # Category shape
        cats = {c["category"]: c for c in body["categories"]}
        for req in ["Promosi Media Sosial", "Foto Stock", "Aktivasi Polis",
                    "Broadcast WhatsApp", "Mini Event"]:
            assert req in cats
            for f in ["done_today", "mandatory", "can_submit",
                      "locked", "month_count"]:
                assert f in cats[req]
        # Mandatory rule
        assert cats["Promosi Media Sosial"]["mandatory"] is True
        assert cats["Foto Stock"]["mandatory"] is True

    def test_activity_requires_photo(self, api, promotor):
        r = api.post(f"{BASE_URL}/api/activities",
                     headers=h(promotor["token"]),
                     json={"category": "Promosi Media Sosial",
                           "note": "test", "photos": []})
        assert r.status_code == 400
        assert "foto" in r.text.lower()

    def test_invalid_category(self, api, promotor):
        r = api.post(f"{BASE_URL}/api/activities",
                     headers=h(promotor["token"]),
                     json={"category": "NotACategory",
                           "photos": [PHOTO_DATA_URI]})
        assert r.status_code in (400, 422)

    def test_max_photos(self, api, promotor):
        r = api.post(f"{BASE_URL}/api/activities",
                     headers=h(promotor["token"]),
                     json={"category": "Aktivasi Polis",
                           "photos": [PHOTO_DATA_URI] * 6})
        assert r.status_code == 400


# ---------- Sales lock ----------
class TestSalesLock:
    def test_sales_locked_before_finalize(self, api, promotor):
        # If not finalized today, POST /sales should be blocked
        st = api.get(f"{BASE_URL}/api/activities/status",
                     headers=h(promotor["token"])).json()
        if st["finalized"]:
            pytest.skip("Already finalized today; skip lock check")
        r = api.post(f"{BASE_URL}/api/sales",
                     headers=h(promotor["token"]),
                     json={"sale_date": "2026-01-15",
                           "customer": "TEST_lock",
                           "units": 1,
                           "warranty_photos": [],
                           "customer_photos": [],
                           "warranty_number": "W-LOCK"})
        assert r.status_code == 400
        assert "terkunci" in r.text.lower() or "locked" in r.text.lower()


# ---------- Finalize flow ----------
class TestFinalizeFlow:
    def test_finalize_and_unlock_sales(self, api, promotor):
        token = promotor["token"]
        st = api.get(f"{BASE_URL}/api/activities/status",
                     headers=h(token)).json()
        if st["finalized"]:
            pytest.skip("Already finalized today (fresh state required)")

        # If mandatory pending, finalize should be blocked
        if st["mandatory_pending"]:
            r = api.post(f"{BASE_URL}/api/activities/finalize",
                         headers=h(token))
            assert r.status_code == 400
            assert "wajib" in r.text.lower()

        # Fulfill mandatory ones if not done
        cats = {c["category"]: c for c in st["categories"]}
        for m in ["Promosi Media Sosial", "Foto Stock"]:
            if not cats[m]["done_today"]:
                r = api.post(f"{BASE_URL}/api/activities",
                             headers=h(token),
                             json={"category": m, "note": "TEST_mandatory",
                                   "photos": [PHOTO_DATA_URI]})
                assert r.status_code == 200, r.text

        # 1x/day enforcement
        dup = api.post(f"{BASE_URL}/api/activities",
                       headers=h(token),
                       json={"category": "Promosi Media Sosial",
                             "note": "dup",
                             "photos": [PHOTO_DATA_URI]})
        assert dup.status_code == 400
        assert "1x/hari" in dup.text or "sudah diisi" in dup.text.lower()

        # Finalize succeeds
        r = api.post(f"{BASE_URL}/api/activities/finalize", headers=h(token))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["finalized"] is True
        assert body["sales_locked"] is False

        # Finalize again -> 400
        r2 = api.post(f"{BASE_URL}/api/activities/finalize", headers=h(token))
        assert r2.status_code == 400

        # Aktivasi Polis still open after finalize
        ap = api.post(f"{BASE_URL}/api/activities",
                      headers=h(token),
                      json={"category": "Aktivasi Polis",
                            "note": "TEST_after_final",
                            "photos": [PHOTO_DATA_URI]})
        assert ap.status_code == 200

        # Non-Aktivasi Polis blocked after finalize
        blocked = api.post(f"{BASE_URL}/api/activities",
                           headers=h(token),
                           json={"category": "Broadcast WhatsApp",
                                 "photos": [PHOTO_DATA_URI]})
        assert blocked.status_code == 400

        # Sales now unlocked
        s = api.post(f"{BASE_URL}/api/sales",
                     headers=h(token),
                     json={"sale_date": "2026-01-15",
                           "customer": "TEST_unlocked",
                           "units": 1,
                           "warranty_photos": [PHOTO_DATA_URI],
                           "customer_photos": [PHOTO_DATA_URI],
                           "warranty_number": "W-TEST"})
        assert s.status_code == 200, s.text
        sale = s.json()
        assert sale["status"] == "PENDING"
        assert sale["customer"] == "TEST_unlocked"


# ---------- Admin submissions & decisions ----------
class TestAdminValidation:
    def test_submissions_enriched(self, api, admin):
        r = api.get(f"{BASE_URL}/api/admin/submissions",
                    headers=h(admin["token"]))
        assert r.status_code == 200
        body = r.json()
        assert "activities" in body and "sales" in body
        # Enrichment check
        for coll in ("activities", "sales"):
            if body[coll]:
                item = body[coll][0]
                assert "promotor" in item and "store" in item and "area" in item

    def test_approve_activity(self, api, admin):
        subs = api.get(f"{BASE_URL}/api/admin/submissions",
                       headers=h(admin["token"])).json()
        pending = [a for a in subs["activities"] if a["status"] == "PENDING"]
        if not pending:
            pytest.skip("No pending activity to approve")
        item = pending[0]
        r = api.patch(f"{BASE_URL}/api/admin/activities/{item['id']}",
                      headers=h(admin["token"]),
                      json={"status": "APPROVED", "reason": ""})
        assert r.status_code == 200
        assert r.json()["status"] == "APPROVED"

    def test_reject_sale(self, api, admin):
        subs = api.get(f"{BASE_URL}/api/admin/submissions",
                       headers=h(admin["token"])).json()
        pending = [s for s in subs["sales"] if s["status"] == "PENDING"]
        if not pending:
            pytest.skip("No pending sale to reject")
        item = pending[0]
        r = api.patch(f"{BASE_URL}/api/admin/sales/{item['id']}",
                      headers=h(admin["token"]),
                      json={"status": "REJECTED",
                            "reason": "TEST_bad photo"})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "REJECTED"
        assert body["reason"] == "TEST_bad photo"

    def test_invalid_decision(self, api, admin):
        r = api.patch(f"{BASE_URL}/api/admin/activities/does-not-exist",
                      headers=h(admin["token"]),
                      json={"status": "MAYBE"})
        assert r.status_code == 400

    def test_admin_only_patch(self, api, promotor):
        r = api.patch(f"{BASE_URL}/api/admin/sales/anything",
                      headers=h(promotor["token"]),
                      json={"status": "VALID"})
        assert r.status_code == 403


# ---------- Export ----------
class TestExport:
    def test_export_forbidden_for_promotor(self, api, promotor):
        r = api.get(f"{BASE_URL}/api/admin/reports/export",
                    params={"report_type": "sales"},
                    headers=h(promotor["token"]))
        assert r.status_code == 403

    def test_export_invalid_type(self, api, admin):
        r = api.get(f"{BASE_URL}/api/admin/reports/export",
                    params={"report_type": "xxx"},
                    headers=h(admin["token"]))
        assert r.status_code == 400

    @pytest.mark.parametrize("rtype", ["sales", "activity", "attendance"])
    def test_export_csv_headers(self, api, admin, rtype):
        r = api.get(f"{BASE_URL}/api/admin/reports/export",
                    params={"report_type": rtype},
                    headers=h(admin["token"]))
        assert r.status_code == 200
        assert "text/csv" in r.headers.get("content-type", "").lower()
        cd = r.headers.get("content-disposition", "")
        assert "attachment" in cd and f"laporan-{rtype}" in cd

    def test_export_month_filter(self, api, admin):
        r = api.get(f"{BASE_URL}/api/admin/reports/export",
                    params={"report_type": "sales", "month": "2026-01"},
                    headers=h(admin["token"]))
        assert r.status_code == 200
        assert "2026-01" in r.headers.get("content-disposition", "")

    def test_export_area_filter_no_leak(self, api, admin):
        # Filter by non-existent area -> body just contains header row
        r = api.get(f"{BASE_URL}/api/admin/reports/export",
                    params={"report_type": "sales", "area": "TIDAK_ADA"},
                    headers=h(admin["token"]))
        assert r.status_code == 200
        # BOM + header only (no data rows)
        text = r.text.lstrip("\ufeff")
        rows = [ln for ln in text.splitlines() if ln.strip()]
        assert len(rows) == 1
