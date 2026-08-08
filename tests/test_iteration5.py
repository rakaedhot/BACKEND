"""Iteration 5 backend tests: change password, KPI config, KPI ranking, dashboard grade."""
import os
import pytest
import requests

BASE_URL = os.environ["EXPO_PUBLIC_BACKEND_URL"].rstrip("/")
ORIGINAL = "Goda123!"
NEW_PW = "TESTpw_iter5!"


def _login(nik, pw):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"identifier": nik, "password": pw}, timeout=15)
    return r


@pytest.fixture(scope="module")
def promotor_token():
    r = _login("PROMO001", ORIGINAL)
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture(scope="module")
def admin_token():
    r = _login("ADMIN001", ORIGINAL)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def H(tok): return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


# --- CHANGE PASSWORD ---
class TestChangePassword:
    def test_no_token_401(self):
        r = requests.post(f"{BASE_URL}/api/users/me/password",
                          json={"current_password": ORIGINAL, "new_password": NEW_PW}, timeout=15)
        assert r.status_code == 401

    def test_wrong_current_400(self, promotor_token):
        r = requests.post(f"{BASE_URL}/api/users/me/password",
                          headers=H(promotor_token),
                          json={"current_password": "wrongPW1!", "new_password": NEW_PW}, timeout=15)
        assert r.status_code == 400
        assert "salah" in r.json().get("detail", "").lower()

    def test_same_as_current_400(self, promotor_token):
        r = requests.post(f"{BASE_URL}/api/users/me/password",
                          headers=H(promotor_token),
                          json={"current_password": ORIGINAL, "new_password": ORIGINAL}, timeout=15)
        assert r.status_code == 400

    def test_too_short_422(self, promotor_token):
        r = requests.post(f"{BASE_URL}/api/users/me/password",
                          headers=H(promotor_token),
                          json={"current_password": ORIGINAL, "new_password": "abc"}, timeout=15)
        assert r.status_code == 422

    def test_success_204_and_revert(self, promotor_token):
        # Change
        r = requests.post(f"{BASE_URL}/api/users/me/password",
                          headers=H(promotor_token),
                          json={"current_password": ORIGINAL, "new_password": NEW_PW}, timeout=15)
        assert r.status_code == 204, r.text
        # Old rejected
        r_old = _login("PROMO001", ORIGINAL)
        assert r_old.status_code == 401
        # New works
        r_new = _login("PROMO001", NEW_PW)
        assert r_new.status_code == 200
        new_tok = r_new.json()["token"]
        # REVERT
        r_rev = requests.post(f"{BASE_URL}/api/users/me/password",
                              headers=H(new_tok),
                              json={"current_password": NEW_PW, "new_password": ORIGINAL}, timeout=15)
        assert r_rev.status_code == 204, r_rev.text
        assert _login("PROMO001", ORIGINAL).status_code == 200


# --- KPI CONFIG (admin only) ---
class TestKpiConfig:
    def test_promotor_forbidden_get(self, promotor_token):
        r = requests.get(f"{BASE_URL}/api/admin/kpi-config", headers=H(promotor_token), timeout=15)
        assert r.status_code == 403

    def test_promotor_forbidden_put(self, promotor_token):
        r = requests.put(f"{BASE_URL}/api/admin/kpi-config", headers=H(promotor_token), json={}, timeout=15)
        assert r.status_code == 403

    def test_promotor_forbidden_kpi(self, promotor_token):
        r = requests.get(f"{BASE_URL}/api/admin/kpi", headers=H(promotor_token), timeout=15)
        assert r.status_code == 403

    def test_admin_get_kpi_config(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), timeout=15)
        assert r.status_code == 200
        d = r.json()
        assert set(d["weights"].keys()) >= {"Attendance", "Activity", "Valid Sales"}
        assert "sales" in d["targets"] and "activity" in d["targets"] and "work_days" in d["targets"]
        assert set(d["thresholds"].keys()) == {"A", "B", "C"}

    def test_admin_put_and_persist(self, admin_token):
        # Grab original
        cfg = requests.get(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), timeout=15).json()
        original = {"weights": cfg["weights"], "targets": cfg["targets"], "thresholds": cfg["thresholds"]}
        new_cfg = {
            "weights": {**cfg["weights"], "Attendance": 25},
            "targets": {**cfg["targets"], "sales": 42},
            "thresholds": {"A": 88, "B": 78, "C": 68},
        }
        r = requests.put(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), json=new_cfg, timeout=15)
        assert r.status_code == 200
        # Persist check
        cfg2 = requests.get(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), timeout=15).json()
        assert cfg2["weights"]["Attendance"] == 25
        assert cfg2["targets"]["sales"] == 42
        assert cfg2["thresholds"]["A"] == 88
        # Revert
        r_rev = requests.put(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), json=original, timeout=15)
        assert r_rev.status_code == 200

    def test_admin_kpi_ranking_shape(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/kpi", headers=H(admin_token), timeout=15)
        assert r.status_code == 200
        d = r.json()
        assert "config" in d and "promotors" in d
        assert isinstance(d["promotors"], list) and len(d["promotors"]) >= 1
        for p in d["promotors"]:
            assert {"name", "total", "grade", "scores"}.issubset(p.keys())
            assert p["grade"] in {"A", "B", "C", "D"}
        totals = [p["total"] for p in d["promotors"]]
        assert totals == sorted(totals, reverse=True)


# --- Threshold change affects grade ---
class TestGradeSensitivity:
    def test_lower_thresholds_raise_grade(self, admin_token):
        cfg = requests.get(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), timeout=15).json()
        original = {"weights": cfg["weights"], "targets": cfg["targets"], "thresholds": cfg["thresholds"]}
        try:
            # Baseline
            base = requests.get(f"{BASE_URL}/api/admin/kpi", headers=H(admin_token), timeout=15).json()
            base_grades = {p["id"]: p["grade"] for p in base["promotors"]}
            base_totals = {p["id"]: p["total"] for p in base["promotors"]}
            # Very low thresholds -> everyone should be A
            low_cfg = {"weights": cfg["weights"], "targets": cfg["targets"],
                       "thresholds": {"A": 1, "B": 1, "C": 1}}
            r = requests.put(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), json=low_cfg, timeout=15)
            assert r.status_code == 200
            after = requests.get(f"{BASE_URL}/api/admin/kpi", headers=H(admin_token), timeout=15).json()
            for p in after["promotors"]:
                assert p["grade"] == "A", f"Expected A for {p['name']} at threshold 1, got {p['grade']} total={p['total']}"
            # And at least one promotor's grade improved vs baseline (unless already A)
            improved = False
            for p in after["promotors"]:
                if base_grades.get(p["id"]) != "A":
                    improved = True
                    break
            # Not strictly required but useful signal
            assert improved or all(g == "A" for g in base_grades.values())
            # Also flip: very high thresholds -> everyone D
            high_cfg = {"weights": cfg["weights"], "targets": cfg["targets"],
                        "thresholds": {"A": 999, "B": 999, "C": 999}}
            requests.put(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), json=high_cfg, timeout=15)
            after2 = requests.get(f"{BASE_URL}/api/admin/kpi", headers=H(admin_token), timeout=15).json()
            for p in after2["promotors"]:
                assert p["grade"] == "D"
                # totals unchanged (only thresholds moved)
                assert p["total"] == base_totals.get(p["id"], p["total"])
        finally:
            # Revert
            requests.put(f"{BASE_URL}/api/admin/kpi-config", headers=H(admin_token), json=original, timeout=15)


# --- Dashboard grade & fields ---
class TestDashboard:
    def test_dashboard_has_computed_fields(self, promotor_token):
        r = requests.get(f"{BASE_URL}/api/dashboard", headers=H(promotor_token), timeout=15)
        assert r.status_code == 200
        d = r.json()
        for key in ["grade", "kpi_total", "attendance", "valid_sales", "activity", "achievement", "work_days", "sales_target"]:
            assert key in d, f"missing {key}"
        assert d["grade"] in {"A", "B", "C", "D"}
        assert isinstance(d["kpi_total"], (int, float))
        # Not the old fake +25/+22 baselines
        assert d["attendance"] < 500 and d["valid_sales"] < 500
