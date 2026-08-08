import csv
from datetime import datetime, timedelta, timezone
import io
from math import atan2, cos, radians, sin, sqrt
import os
from pathlib import Path
from typing import Any, Optional
import uuid

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from motor.motor_asyncio import AsyncIOMotorClient
import bcrypt
from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")
client = AsyncIOMotorClient(os.environ["MONGO_URL"])
db = client[os.environ["DB_NAME"]]
app = FastAPI(title="GODA Promotor API")
api = APIRouter(prefix="/api")
security = HTTPBearer(auto_error=False)
SECRET = os.getenv("JWT_SECRET", "goda-local-secret-change-me")

def hash_password(value: str) -> str:
    return bcrypt.hashpw(value.encode(), bcrypt.gensalt()).decode()

def verify_password(value: str, hashed: str) -> bool:
    return bcrypt.checkpw(value.encode(), hashed.encode())

def now() -> datetime:
    return datetime.now(timezone.utc)

def clean(doc: Optional[dict]) -> Optional[dict]:
    if not doc: return doc
    doc.pop("_id", None)
    return doc

ACTIVITY_LIST = ["Promosi Media Sosial", "Foto Stock", "Aktivasi Polis", "Broadcast WhatsApp", "Mini Event"]
MANDATORY_DAILY = ["Promosi Media Sosial", "Foto Stock"]
ALWAYS_OPEN = "Aktivasi Polis"

async def activity_state(uid: str) -> dict:
    today = now().date().isoformat(); month = now().strftime("%Y-%m")
    async def m_count(cat): return await db.activities.count_documents({"user_id": uid, "category": cat, "date": {"$regex": f"^{month}"}})
    async def t_done(cat): return (await db.activities.count_documents({"user_id": uid, "category": cat, "date": today})) > 0
    sosmed_m = await m_count("Promosi Media Sosial"); stock_m = await m_count("Foto Stock")
    broadcast_mandatory = sosmed_m >= 2 and stock_m >= 2; mini_mandatory = sosmed_m >= 6 and stock_m >= 6
    finalized = (await db.activity_days.find_one({"user_id": uid, "date": today})) is not None
    cats = []
    for cat in ACTIVITY_LIST:
        done = await t_done(cat)
        mandatory = cat in MANDATORY_DAILY or (cat == "Broadcast WhatsApp" and broadcast_mandatory) or (cat == "Mini Event" and mini_mandatory)
        if cat == ALWAYS_OPEN: can_submit, locked = True, False
        else: can_submit, locked = (not done and not finalized), (done or finalized)
        cats.append({"category": cat, "done_today": done, "mandatory": mandatory, "can_submit": can_submit, "locked": locked, "month_count": await m_count(cat)})
    mandatory_pending = [c["category"] for c in cats if c["mandatory"] and not c["done_today"]]
    return {"finalized": finalized, "categories": cats, "mandatory_pending": mandatory_pending, "can_finalize": len(mandatory_pending) == 0 and not finalized, "sales_locked": not finalized}

async def current_user(creds: HTTPAuthorizationCredentials = Depends(security)):
    if not creds: raise HTTPException(401, "Sesi login diperlukan")
    try:
        payload = jwt.decode(creds.credentials, SECRET, algorithms=["HS256"])
        user = await db.users.find_one({"id": payload.get("sub")}, {"_id": 0})
        if not user: raise HTTPException(401, "Sesi tidak valid")
        return user
    except JWTError as exc: raise HTTPException(401, "Sesi tidak valid") from exc

async def admin_only(user=Depends(current_user)):
    if user["role"] not in ["SUPER_ADMIN", "ADMIN", "AREA_MANAGER"]:
        raise HTTPException(403, "Akses admin diperlukan")
    return user

async def super_admin_only(user=Depends(current_user)):
    if user.get("role") != "SUPER_ADMIN": raise HTTPException(403, "Hanya Super Admin yang dapat mengelola akun")
    return user

ALLOWED_ROLES = ["PROMOTOR", "AREA_MANAGER", "ADMIN", "SUPER_ADMIN", "HR", "AUDITOR"]

def public_user(u: dict) -> dict:
    out = {k: u.get(k) for k in ["id", "name", "nik", "email", "role", "area", "store", "position", "grade"]}
    out["is_active"] = u.get("is_active", True)
    return out

class Login(BaseModel):
    identifier: str
    password: str

class AttendanceInput(BaseModel):
    latitude: float
    longitude: float
    accuracy: Optional[float] = None
    device: Optional[str] = "mobile"

class ActivityInput(BaseModel):
    category: str
    note: str = ""
    photos: list[dict] = Field(default_factory=list)

class SalesInput(BaseModel):
    sale_date: str
    customer: str
    units: int = Field(ge=1, le=99)
    warranty_photos: list[dict] = Field(default_factory=list)
    customer_photos: list[dict] = Field(default_factory=list)
    warranty_number: str = ""

class Decision(BaseModel):
    status: str
    reason: str = ""

class ChangePassword(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=6, max_length=72)

class CreateUser(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    nik: str = Field(min_length=1, max_length=40)
    email: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=6, max_length=72)
    role: str = "PROMOTOR"
    area: str = ""
    store: str = ""
    position: str = ""

class ResetPassword(BaseModel):
    password: str = Field(min_length=6, max_length=72)

KPI_DEFAULT = {"id": "kpi", "weights": {"Attendance": 20, "Activity": 30, "Valid Sales": 30, "Training": 10, "Reporting": 10}, "targets": {"sales": 30, "activity": 74, "work_days": 24}, "thresholds": {"A": 90, "B": 80, "C": 70}}

def grade_of(total: float, thresholds: dict) -> str:
    if total >= thresholds.get("A", 90): return "A"
    if total >= thresholds.get("B", 80): return "B"
    if total >= thresholds.get("C", 70): return "C"
    return "D"

async def kpi_config() -> dict:
    cfg = await db.app_settings.find_one({"id": "kpi"}, {"_id": 0})
    return cfg or KPI_DEFAULT

async def compute_kpi(uid: str, cfg: dict) -> dict:
    t = cfg.get("targets", {}); w = cfg.get("weights", {})
    work_days = max(1, int(t.get("work_days", 24))); sales_target = max(1, int(t.get("sales", 30))); activity_target = max(1, int(t.get("activity", 74)))
    attendance_days = await db.attendance.count_documents({"user_id": uid, "check_in": {"$exists": True}})
    valid_sales = await db.sales.count_documents({"user_id": uid, "status": "VALID"})
    approved_activities = await db.activities.count_documents({"user_id": uid, "status": "APPROVED"})
    scores = {"Attendance": min(100, attendance_days / work_days * 100), "Activity": min(100, approved_activities / activity_target * 100), "Valid Sales": min(100, valid_sales / sales_target * 100), "Training": 100.0, "Reporting": 100.0}
    total = sum(scores[k] * w.get(k, 0) for k in scores) / max(1, sum(w.values()))
    return {"scores": {k: round(v) for k, v in scores.items()}, "total": round(total), "grade": grade_of(total, cfg.get("thresholds", {})), "attendance_days": attendance_days, "valid_sales": valid_sales, "approved_activities": approved_activities, "work_days": work_days, "sales_target": sales_target}

class LocationInput(BaseModel):
    name: str
    address: str = ""
    store: str = ""
    latitude: float
    longitude: float
    radius: int = Field(default=100, ge=10, le=5000)
    check_in_start: str = "07:00"
    check_in_end: str = "10:00"
    check_out_start: str = "16:00"
    check_out_end: str = "20:00"
    status: str = "ACTIVE"

@api.get("/")
async def root(): return {"service": "GODA Promotor API", "status": "online"}

@api.get("/time")
async def server_time():
    n = now(); wib = n + timedelta(hours=7)
    return {"iso": n.isoformat(), "wib": wib.strftime("%d/%m/%Y %H:%M:%S") + " WIB"}

@api.post("/auth/login")
async def login(body: Login):
    user = await db.users.find_one({"$or": [{"email": body.identifier.lower()}, {"nik": body.identifier}]}, {"_id": 0})
    if not user or not verify_password(body.password, user["password_hash"]): raise HTTPException(401, "NIK/email atau password salah")
    if user.get("is_active") is False: raise HTTPException(403, "Akun dinonaktifkan. Hubungi Super Admin.")
    token = jwt.encode({"sub": user["id"], "exp": int(now().timestamp()) + 86400}, SECRET, algorithm="HS256")
    user.pop("password_hash", None)
    return {"token": token, "user": user}

SUPER_ADMINS = [
    ("ADMIN002", "andi@goda.id", "Andi Wijaya"),
    ("ADMIN003", "citra@goda.id", "Citra Dewi"),
    ("ADMIN004", "dimas@goda.id", "Dimas Prakoso"),
    ("ADMIN005", "eka@goda.id", "Eka Putri"),
]

async def seed():
    demo = [
        {"id": "demo-promotor", "email": "raka@goda.id", "nik": "PROMO001", "password_hash": hash_password("Goda123!"), "name": "Raka Pratama", "role": "PROMOTOR", "grade": "A", "area": "Semarang", "store": "GODA Official Store Semarang", "position": "Promotor", "is_active": True},
        {"id": "demo-admin", "email": "admin@goda.id", "nik": "ADMIN001", "password_hash": hash_password("Goda123!"), "name": "Budi Santoso", "role": "SUPER_ADMIN", "grade": "-", "area": "Nasional", "store": "-", "position": "Super Admin", "is_active": True},
    ]
    for item in demo: await db.users.update_one({"id": item["id"]}, {"$set": item}, upsert=True)
    for nik, email, name in SUPER_ADMINS:
        await db.users.update_one({"nik": nik}, {"$setOnInsert": {"id": str(uuid.uuid4()), "nik": nik, "email": email, "name": name, "password_hash": hash_password("Goda123!"), "role": "SUPER_ADMIN", "grade": "-", "area": "Nasional", "store": "-", "position": "Super Admin", "is_active": True, "created_at": now().isoformat()}}, upsert=True)
    try:
        await db.users.create_index("email", unique=True); await db.users.create_index("nik", unique=True)
    except Exception: pass

@api.get("/me")
async def me(user=Depends(current_user)): return user

@api.post("/users/me/password", status_code=204)
async def change_password(body: ChangePassword, user=Depends(current_user)):
    if body.current_password == body.new_password: raise HTTPException(400, "Password baru harus berbeda dari password lama")
    doc = await db.users.find_one({"id": user["id"]}, {"password_hash": 1, "_id": 0})
    if not doc: raise HTTPException(401, "Sesi tidak valid")
    ok = await run_in_threadpool(verify_password, body.current_password, doc["password_hash"])
    if not ok: raise HTTPException(400, "Password saat ini salah")
    new_hash = await run_in_threadpool(hash_password, body.new_password)
    await db.users.update_one({"id": user["id"]}, {"$set": {"password_hash": new_hash, "password_changed_at": now().isoformat()}})
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "CHANGE_PASSWORD", "module": "users", "user_id": user["id"], "timestamp": now().isoformat()})
    return Response(status_code=204)

@api.get("/dashboard")
async def dashboard(user=Depends(current_user)):
    uid = user["id"]; cfg = await kpi_config(); kpi = await compute_kpi(uid, cfg)
    input_sales = await db.sales.count_documents({"user_id": uid})
    return {"name": user["name"], "grade": kpi["grade"], "sales_target": kpi["sales_target"], "valid_sales": kpi["valid_sales"], "input_sales": input_sales, "attendance": kpi["attendance_days"], "work_days": kpi["work_days"], "activity": kpi["scores"]["Activity"], "achievement": kpi["scores"]["Valid Sales"], "kpi_total": kpi["total"]}

def distance_m(lat1, lon1, lat2, lon2):
    earth = 6371000
    p1, p2 = radians(lat1), radians(lat2)
    a = sin((radians(lat2)-p1)/2)**2 + cos(p1)*cos(p2)*sin((radians(lon2)-radians(lon1))/2)**2
    return earth * 2 * atan2(sqrt(a), sqrt(1-a))

DEFAULT_LOCATION = {"name": "GODA Official Store Semarang", "address": "Semarang", "store": "GODA Official Store Semarang", "latitude": -7.0051, "longitude": 110.4381, "radius": 100, "check_in_start": "07:00", "check_in_end": "10:00", "check_out_start": "16:00", "check_out_end": "20:00", "status": "ACTIVE"}

async def resolve_location(user: dict) -> dict:
    loc = None
    if user.get("store") and user.get("store") != "-": loc = await db.locations.find_one({"store": user["store"]}, {"_id": 0})
    loc = loc or await db.locations.find_one({"status": "ACTIVE"}, {"_id": 0}) or await db.locations.find_one({}, {"_id": 0})
    return loc or DEFAULT_LOCATION

@api.get("/attendance/today")
async def today_attendance(user=Depends(current_user)):
    loc = await resolve_location(user)
    item = await db.attendance.find_one({"user_id": user["id"], "date": now().date().isoformat()}, {"_id": 0})
    base = {"date": now().date().isoformat(), "status": "BELUM ABSEN", "radius": int(loc.get("radius", 100)), "store": loc.get("name"), "location": loc}
    return {**base, **(item or {}), "location": loc, "radius": int(loc.get("radius", 100))}

@api.post("/attendance/check-in")
async def check_in(body: AttendanceInput, user=Depends(current_user)):
    date = now().date().isoformat(); loc = await resolve_location(user); radius = int(loc.get("radius", 100))
    distance = round(distance_m(body.latitude, body.longitude, loc["latitude"], loc["longitude"]))
    if distance > radius: raise HTTPException(400, f"Di luar radius absensi ({distance} m dari {loc.get('name', 'lokasi')}, maks {radius} m)")
    item = {"id": str(uuid.uuid4()), "user_id": user["id"], "date": date, "check_in": now().isoformat(), "latitude": body.latitude, "longitude": body.longitude, "distance": distance, "location": loc.get("name"), "radius": radius, "status": "CHECK-IN"}
    await db.attendance.update_one({"user_id": user["id"], "date": date}, {"$set": item}, upsert=True)
    return clean(item)

@api.post("/attendance/check-out")
async def check_out(user=Depends(current_user)):
    date = now().date().isoformat(); item = await db.attendance.find_one({"user_id": user["id"], "date": date}, {"_id": 0})
    if not item: raise HTTPException(400, "Lakukan check-in terlebih dahulu")
    item["check_out"] = now().isoformat(); item["status"] = "LENGKAP"
    await db.attendance.update_one({"user_id": user["id"], "date": date}, {"$set": {"check_out": item["check_out"], "status": item["status"]}})
    return item

@api.get("/activities")
async def activities(user=Depends(current_user)):
    return await db.activities.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(50)

@api.get("/activities/status")
async def activities_status(user=Depends(current_user)):
    return await activity_state(user["id"])

@api.post("/activities/finalize")
async def finalize_activities(user=Depends(current_user)):
    state = await activity_state(user["id"])
    if state["finalized"]: raise HTTPException(400, "Activity harian sudah disubmit")
    if state["mandatory_pending"]: raise HTTPException(400, "Lengkapi activity wajib dulu: " + ", ".join(state["mandatory_pending"]))
    await db.activity_days.insert_one({"id": str(uuid.uuid4()), "user_id": user["id"], "date": now().date().isoformat(), "submitted_at": now().isoformat()})
    return await activity_state(user["id"])

@api.post("/activities")
async def create_activity(body: ActivityInput, user=Depends(current_user)):
    if body.category not in ACTIVITY_LIST: raise HTTPException(400, "Kategori activity tidak valid")
    if not body.photos: raise HTTPException(400, "Lampirkan minimal 1 foto sebagai bukti")
    if len(body.photos) > 5: raise HTTPException(400, "Maksimal 5 foto per activity")
    today = now().date().isoformat()
    if body.category != ALWAYS_OPEN:
        if await db.activity_days.find_one({"user_id": user["id"], "date": today}): raise HTTPException(400, "Activity harian sudah disubmit. Hanya Aktivasi Polis yang masih terbuka.")
        if await db.activities.count_documents({"user_id": user["id"], "category": body.category, "date": today}): raise HTTPException(400, f"{body.category} sudah diisi hari ini (maksimal 1x/hari)")
    item = {"id": str(uuid.uuid4()), "user_id": user["id"], "category": body.category, "note": body.note, "photos": body.photos, "status": "PENDING", "date": today, "created_at": now().isoformat()}
    await db.activities.insert_one(item); return clean(item)

@api.get("/sales")
async def sales(user=Depends(current_user)):
    return await db.sales.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(50)

@api.post("/sales")
async def create_sale(body: SalesInput, user=Depends(current_user)):
    if not await db.activity_days.find_one({"user_id": user["id"], "date": now().date().isoformat()}): raise HTTPException(400, "Report penjualan terkunci. Submit activity harian terlebih dahulu.")
    if len(body.warranty_photos) > 5 or len(body.customer_photos) > 5: raise HTTPException(400, "Maksimal 5 foto per lampiran")
    duplicate = await db.sales.find_one({"user_id": user["id"], "customer": body.customer, "sale_date": body.sale_date, "units": body.units}, {"_id": 0})
    item = {"id": str(uuid.uuid4()), "user_id": user["id"], **body.model_dump(), "status": "PENDING", "potential_duplicate": bool(duplicate), "created_at": now().isoformat()}
    await db.sales.insert_one(item); return clean(item)

@api.get("/admin/overview")
async def admin_overview(user=Depends(admin_only)):
    return {"total_promotors": await db.users.count_documents({"role": "PROMOTOR"}), "hadir_hari_ini": await db.attendance.count_documents({"date": now().date().isoformat(), "check_in": {"$exists": True}}), "sales_input": await db.sales.count_documents({}), "sales_valid": await db.sales.count_documents({"status": "VALID"}), "activity_pending": await db.activities.count_documents({"status": "PENDING"}), "duplicate_sales": await db.sales.count_documents({"potential_duplicate": True}), "average_grade": "A-"}

@api.get("/admin/submissions")
async def admin_submissions(user=Depends(admin_only)):
    names = {u["id"]: u for u in await db.users.find({}, {"_id": 0, "id": 1, "name": 1, "store": 1, "area": 1}).to_list(1000)}
    def enrich(d):
        u = names.get(d.get("user_id"), {})
        d["promotor"] = u.get("name", "-"); d["store"] = u.get("store", "-"); d["area"] = u.get("area", "-")
        return d
    acts = [enrich(d) for d in await db.activities.find({}, {"_id": 0}).sort("created_at", -1).to_list(100)]
    sls = [enrich(d) for d in await db.sales.find({}, {"_id": 0}).sort("created_at", -1).to_list(100)]
    return {"activities": acts, "sales": sls}

@api.patch("/admin/{collection}/{item_id}")
async def admin_decision(collection: str, item_id: str, body: Decision, user=Depends(admin_only)):
    if collection not in ["activities", "sales"] or body.status not in ["APPROVED", "VALID", "REJECTED"]: raise HTTPException(400, "Keputusan tidak valid")
    update = {"status": body.status, "reviewed_by": user["id"], "reviewed_at": now().isoformat(), "reason": body.reason}
    result = await db[collection].update_one({"id": item_id}, {"$set": update})
    if result.matched_count == 0: raise HTTPException(404, "Data tidak ditemukan")
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": body.status, "module": collection, "item_id": item_id, "user_id": user["id"], "timestamp": now().isoformat()})
    return {"message": "Status diperbarui", **update}

@api.get("/admin/attendance")
async def admin_attendance(user=Depends(admin_only)):
    names = {u["id"]: u for u in await db.users.find({"role": "PROMOTOR"}, {"_id": 0}).to_list(1000)}
    recs = await db.attendance.find({}, {"_id": 0}).sort("date", -1).to_list(200)
    out = []
    for r in recs:
        u = names.get(r.get("user_id"), {})
        color = "green" if r.get("check_in") and r.get("check_out") else "yellow" if r.get("check_in") or r.get("check_out") else "red"
        out.append({**r, "promotor": u.get("name", "-"), "store_name": u.get("store", r.get("location", "-")), "area": u.get("area", "-"), "color": color})
    return out

@api.get("/admin/locations")
async def list_locations(user=Depends(admin_only)):
    return await db.locations.find({}, {"_id": 0}).sort("name", 1).to_list(200)

@api.post("/admin/locations")
async def create_location(body: LocationInput, user=Depends(admin_only)):
    item = {"id": str(uuid.uuid4()), **body.model_dump(), "created_at": now().isoformat()}
    if not item.get("store"): item["store"] = item["name"]
    await db.locations.insert_one(item)
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "CREATE", "module": "location", "item_id": item["id"], "user_id": user["id"], "timestamp": now().isoformat()})
    return clean(item)

@api.delete("/admin/locations/{item_id}")
async def delete_location(item_id: str, user=Depends(admin_only)):
    r = await db.locations.delete_one({"id": item_id})
    if r.deleted_count == 0: raise HTTPException(404, "Lokasi tidak ditemukan")
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "DELETE", "module": "location", "item_id": item_id, "user_id": user["id"], "timestamp": now().isoformat()})
    return {"message": "Lokasi dihapus"}

@api.get("/admin/kpi-config")
async def get_kpi_config(user=Depends(admin_only)):
    return await kpi_config()

@api.put("/admin/kpi-config")
async def update_kpi_config(body: dict, user=Depends(admin_only)):
    cfg = {"id": "kpi", "weights": body.get("weights", KPI_DEFAULT["weights"]), "targets": body.get("targets", KPI_DEFAULT["targets"]), "thresholds": body.get("thresholds", KPI_DEFAULT["thresholds"])}
    await db.app_settings.update_one({"id": "kpi"}, {"$set": cfg}, upsert=True)
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "UPDATE", "module": "kpi_config", "user_id": user["id"], "timestamp": now().isoformat()})
    return cfg

@api.get("/admin/kpi")
async def admin_kpi(user=Depends(admin_only)):
    cfg = await kpi_config()
    promotors = await db.users.find({"role": "PROMOTOR"}, {"_id": 0}).to_list(1000)
    out = []
    for p in promotors:
        k = await compute_kpi(p["id"], cfg)
        out.append({"id": p["id"], "name": p["name"], "store": p.get("store", "-"), "area": p.get("area", "-"), **k})
    out.sort(key=lambda x: x["total"], reverse=True)
    return {"config": cfg, "promotors": out}

@api.get("/admin/users")
async def list_users(user=Depends(super_admin_only)):
    users = await db.users.find({}, {"_id": 0}).to_list(1000)
    return [public_user(u) for u in users]

@api.post("/admin/users", status_code=201)
async def create_user(body: CreateUser, user=Depends(super_admin_only)):
    if body.role not in ALLOWED_ROLES: raise HTTPException(400, "Role tidak valid")
    email = body.email.strip().lower(); nik = body.nik.strip().upper()
    if await db.users.find_one({"$or": [{"email": email}, {"nik": nik}]}): raise HTTPException(409, "Email atau NIK sudah terdaftar")
    doc = {"id": str(uuid.uuid4()), "name": body.name.strip(), "nik": nik, "email": email, "password_hash": await run_in_threadpool(hash_password, body.password), "role": body.role, "area": body.area or "-", "store": body.store or "-", "position": body.position or body.role.replace("_", " ").title(), "grade": "-", "is_active": True, "created_at": now().isoformat()}
    await db.users.insert_one(doc)
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "CREATE_USER", "module": "users", "item_id": doc["id"], "user_id": user["id"], "timestamp": now().isoformat()})
    return public_user(doc)

@api.patch("/admin/users/{user_id}/status")
async def set_user_status(user_id: str, active: bool = Query(...), user=Depends(super_admin_only)):
    if user_id == user["id"] and not active: raise HTTPException(400, "Tidak dapat menonaktifkan akun sendiri")
    r = await db.users.update_one({"id": user_id}, {"$set": {"is_active": active}})
    if r.matched_count == 0: raise HTTPException(404, "User tidak ditemukan")
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "ACTIVATE" if active else "DEACTIVATE", "module": "users", "item_id": user_id, "user_id": user["id"], "timestamp": now().isoformat()})
    return {"message": "Status diperbarui", "is_active": active}

@api.post("/admin/users/{user_id}/reset-password")
async def reset_user_password(user_id: str, body: ResetPassword, user=Depends(super_admin_only)):
    new_hash = await run_in_threadpool(hash_password, body.password)
    r = await db.users.update_one({"id": user_id}, {"$set": {"password_hash": new_hash, "password_changed_at": now().isoformat()}})
    if r.matched_count == 0: raise HTTPException(404, "User tidak ditemukan")
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "RESET_PASSWORD", "module": "users", "item_id": user_id, "user_id": user["id"], "timestamp": now().isoformat()})
    return {"message": "Password direset"}

@api.get("/settings")
async def settings(user=Depends(current_user)):
    return {"attendance_radius": 100, "sales_target": 30, "activity_targets": {"Promosi Media Sosial": 20, "Foto Stock": 10, "Aktivasi Polis": 20, "Broadcast WhatsApp": 20, "Mini Event": 4}, "kpi_weights": {"Attendance": 20, "Activity": 30, "Valid Sales": 30, "Training": 10, "Reporting": 10}}

REPORT_COLUMNS = {
    "attendance": ["Tanggal", "Promotor", "Store", "Check-In", "Check-Out", "Jarak (m)", "Status"],
    "activity": ["Waktu Input", "Promotor", "Kategori", "Jumlah Foto", "Catatan", "Status", "Alasan"],
    "sales": ["Waktu Input", "Promotor", "Tanggal Penjualan", "Customer", "Unit", "No. Garansi", "Duplikat", "Status", "Alasan"],
}

async def build_report_rows(report_type: str, month: Optional[str], area: Optional[str], store: Optional[str]) -> list[list[Any]]:
    names = {u["id"]: u.get("name", "-") async for u in db.users.find({}, {"_id": 0, "id": 1, "name": 1})}
    allowed = None
    if area or store:
        q: dict = {}
        if area: q["area"] = area
        if store: q["store"] = store
        allowed = {u["id"] async for u in db.users.find(q, {"_id": 0, "id": 1})}
    def id_ok(uid): return allowed is None or uid in allowed
    def month_ok(val): return not month or (isinstance(val, str) and val.startswith(month))
    rows: list[list[Any]] = []
    if report_type == "attendance":
        async for d in db.attendance.find({}, {"_id": 0}).sort("date", -1):
            if not id_ok(d.get("user_id")) or not month_ok(d.get("date", "")): continue
            rows.append([d.get("date", "-"), names.get(d.get("user_id"), "-"), d.get("location") or d.get("store", "-"), d.get("check_in", "-"), d.get("check_out", "-"), d.get("distance", "-"), d.get("status", "-")])
    elif report_type == "activity":
        async for d in db.activities.find({}, {"_id": 0}).sort("created_at", -1):
            if not id_ok(d.get("user_id")) or not month_ok(d.get("date") or d.get("created_at", "")): continue
            rows.append([d.get("created_at", "-"), names.get(d.get("user_id"), "-"), d.get("category", "-"), len(d.get("photos", [])), d.get("note", ""), d.get("status", "-"), d.get("reason", "")])
    elif report_type == "sales":
        async for d in db.sales.find({}, {"_id": 0}).sort("created_at", -1):
            if not id_ok(d.get("user_id")) or not month_ok(d.get("sale_date", "")): continue
            rows.append([d.get("created_at", "-"), names.get(d.get("user_id"), "-"), d.get("sale_date", "-"), d.get("customer", "-"), d.get("units", 0), d.get("warranty_number", ""), "YA" if d.get("potential_duplicate") else "TIDAK", d.get("status", "-"), d.get("reason", "")])
    return rows

@api.get("/admin/reports/export")
async def export_report(report_type: str = Query(...), month: Optional[str] = None, area: Optional[str] = None, store: Optional[str] = None, user=Depends(admin_only)):
    if report_type not in REPORT_COLUMNS: raise HTTPException(400, "Jenis laporan tidak valid")
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(REPORT_COLUMNS[report_type])
    for row in await build_report_rows(report_type, month, area, store): writer.writerow(row)
    await db.audit_logs.insert_one({"id": str(uuid.uuid4()), "action": "EXPORT", "module": f"report:{report_type}", "filters": {"month": month, "area": area, "store": store}, "user_id": user["id"], "timestamp": now().isoformat()})
    suffix = f"-{month}" if month else ""
    filename = f"laporan-{report_type}{suffix}-{now().date().isoformat()}.csv"
    return Response(content="\ufeff" + buffer.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})

app.include_router(api)
app.add_middleware(CORSMiddleware, allow_credentials=True, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
async def startup(): await seed()

@app.on_event("shutdown")
async def shutdown(): client.close()