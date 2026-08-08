"""Iteration 6 backend tests: Super Admin user management (seed, RBAC, CRUD, activate, reset)."""
import os
import uuid
import pytest
import requests

BASE_URL = os.environ["EXPO_PUBLIC_BACKEND_URL"].rstrip("/")
ORIGINAL = "Goda123!"
SUPER_ADMIN_NIKS = ["ADMIN001", "ADMIN002", "ADMIN003", "ADMIN004", "ADMIN005"]


def _login(nik, pw):
    return requests.post(f"{BASE_URL}/api/auth/login",
                         json={"identifier": nik, "password": pw}, timeout=15)


def H(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def admin_token():
    r = _login("ADMIN001", ORIGINAL)
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture(scope="module")
def promotor_token():
    r = _login("PROMO001", ORIGINAL)
    assert r.status_code == 200, r.text
    return r.json()["token"]


# --- Seed: 5 Super Admins ---
class TestSuperAdminSeed:
    def test_five_super_admins_present(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/users", headers=H(admin_token), timeout=15)
        assert r.status_code == 200
        users = r.json()
        by_nik = {u["nik"]: u for u in users}
        for nik in SUPER_ADMIN_NIKS:
            assert nik in by_nik, f"missing seeded super admin {nik}"
            assert by_nik[nik]["role"] == "SUPER_ADMIN", f"{nik} role != SUPER_ADMIN"
            assert by_nik[nik].get("is_active", True) is True

    def test_each_super_admin_can_login(self):
        for nik in SUPER_ADMIN_NIKS:
            r = _login(nik, ORIGINAL)
            assert r.status_code == 200, f"login failed for {nik}: {r.text}"
            body = r.json()
            assert "token" in body and body["user"]["role"] == "SUPER_ADMIN"
            assert "password_hash" not in body["user"]

    def test_list_users_excludes_password_hash(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/users", headers=H(admin_token), timeout=15)
        assert r.status_code == 200
        for u in r.json():
            assert "password_hash" not in u


# --- RBAC ---
class TestRBAC:
    def test_promotor_list_forbidden(self, promotor_token):
        r = requests.get(f"{BASE_URL}/api/admin/users", headers=H(promotor_token), timeout=15)
        assert r.status_code == 403

    def test_promotor_create_forbidden(self, promotor_token):
        r = requests.post(f"{BASE_URL}/api/admin/users", headers=H(promotor_token),
                          json={"name": "x", "nik": "TEST_X1", "email": "x@x.io",
                                "password": "Goda123!", "role": "PROMOTOR"}, timeout=15)
        assert r.status_code == 403

    def test_promotor_status_forbidden(self, promotor_token):
        r = requests.patch(f"{BASE_URL}/api/admin/users/some-id/status?active=false",
                           headers=H(promotor_token), timeout=15)
        assert r.status_code == 403

    def test_promotor_reset_forbidden(self, promotor_token):
        r = requests.post(f"{BASE_URL}/api/admin/users/some-id/reset-password",
                          headers=H(promotor_token),
                          json={"password": "Goda123!"}, timeout=15)
        assert r.status_code == 403

    def test_no_token_401(self):
        r = requests.get(f"{BASE_URL}/api/admin/users", timeout=15)
        assert r.status_code == 401


# --- Create User / Duplicates / Validation ---
class TestCreateUser:
    def test_create_and_login_lifecycle(self, admin_token):
        suffix = uuid.uuid4().hex[:6].upper()
        nik = f"TEST_{suffix}"
        email = f"test_{suffix}@goda.test"
        payload = {"name": "TEST User", "nik": nik, "email": email,
                   "password": "Goda123!", "role": "PROMOTOR",
                   "area": "Testarea", "store": "Teststore"}
        created_id = None
        try:
            r = requests.post(f"{BASE_URL}/api/admin/users", headers=H(admin_token),
                              json=payload, timeout=15)
            assert r.status_code == 201, r.text
            body = r.json()
            assert "password_hash" not in body
            assert body["nik"] == nik.upper()
            assert body["email"] == email.lower()
            assert body["role"] == "PROMOTOR"
            assert body["is_active"] is True
            created_id = body["id"]

            # Login works
            r_login = _login(nik, "Goda123!")
            assert r_login.status_code == 200, r_login.text

            # Duplicate email/NIK -> 409
            r_dup = requests.post(f"{BASE_URL}/api/admin/users", headers=H(admin_token),
                                  json=payload, timeout=15)
            assert r_dup.status_code == 409

            # Deactivate -> login blocked (403)
            r_off = requests.patch(
                f"{BASE_URL}/api/admin/users/{created_id}/status?active=false",
                headers=H(admin_token), timeout=15)
            assert r_off.status_code == 200
            r_deact_login = _login(nik, "Goda123!")
            assert r_deact_login.status_code == 403
            assert "dinonaktifkan" in r_deact_login.json().get("detail", "").lower()

            # Reactivate -> login works
            r_on = requests.patch(
                f"{BASE_URL}/api/admin/users/{created_id}/status?active=true",
                headers=H(admin_token), timeout=15)
            assert r_on.status_code == 200
            assert _login(nik, "Goda123!").status_code == 200

            # Change password via reset endpoint
            r_reset = requests.post(
                f"{BASE_URL}/api/admin/users/{created_id}/reset-password",
                headers=H(admin_token), json={"password": "NEWpw_iter6!"}, timeout=15)
            assert r_reset.status_code == 200
            assert _login(nik, "NEWpw_iter6!").status_code == 200
            # And reset back to Goda123!
            r_reset2 = requests.post(
                f"{BASE_URL}/api/admin/users/{created_id}/reset-password",
                headers=H(admin_token), json={"password": "Goda123!"}, timeout=15)
            assert r_reset2.status_code == 200
            assert _login(nik, "Goda123!").status_code == 200
        finally:
            # Cleanup: deactivate the test user (harmless leftover). We don't
            # have DELETE endpoint, but leaving is_active=False keeps behaviour clean.
            if created_id:
                requests.patch(
                    f"{BASE_URL}/api/admin/users/{created_id}/status?active=false",
                    headers=H(admin_token), timeout=15)

    def test_invalid_role_400(self, admin_token):
        suffix = uuid.uuid4().hex[:6].upper()
        r = requests.post(f"{BASE_URL}/api/admin/users", headers=H(admin_token),
                          json={"name": "TEST bad role", "nik": f"TEST_R{suffix}",
                                "email": f"badrole_{suffix}@goda.test",
                                "password": "Goda123!", "role": "GOD_MODE"}, timeout=15)
        assert r.status_code == 400

    def test_short_password_422(self, admin_token):
        suffix = uuid.uuid4().hex[:6].upper()
        r = requests.post(f"{BASE_URL}/api/admin/users", headers=H(admin_token),
                          json={"name": "TEST short pw", "nik": f"TEST_S{suffix}",
                                "email": f"shortpw_{suffix}@goda.test",
                                "password": "abc", "role": "PROMOTOR"}, timeout=15)
        assert r.status_code == 422

    def test_duplicate_of_seeded_email_409(self, admin_token):
        r = requests.post(f"{BASE_URL}/api/admin/users", headers=H(admin_token),
                          json={"name": "TEST dup", "nik": "TEST_DUPX",
                                "email": "admin@goda.id",  # already seeded
                                "password": "Goda123!", "role": "PROMOTOR"}, timeout=15)
        assert r.status_code == 409

    def test_duplicate_of_seeded_nik_409(self, admin_token):
        r = requests.post(f"{BASE_URL}/api/admin/users", headers=H(admin_token),
                          json={"name": "TEST dup2", "nik": "PROMO001",
                                "email": "dupnik@goda.test",
                                "password": "Goda123!", "role": "PROMOTOR"}, timeout=15)
        assert r.status_code == 409


# --- Self-deactivation guard ---
class TestSelfDeactivate:
    def test_admin_cannot_deactivate_self(self, admin_token):
        me = requests.get(f"{BASE_URL}/api/me", headers=H(admin_token), timeout=15).json()
        r = requests.patch(
            f"{BASE_URL}/api/admin/users/{me['id']}/status?active=false",
            headers=H(admin_token), timeout=15)
        assert r.status_code == 400
        # Verify still active by logging in
        assert _login("ADMIN001", ORIGINAL).status_code == 200


# --- Demo/seed integrity after tests ---
class TestSeedIntegrityAfter:
    def test_all_demo_accounts_still_work(self):
        for nik in ["PROMO001"] + SUPER_ADMIN_NIKS:
            r = _login(nik, ORIGINAL)
            assert r.status_code == 200, f"{nik} broken: {r.text}"
