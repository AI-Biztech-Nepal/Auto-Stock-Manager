from fastapi import FastAPI, APIRouter, HTTPException, Depends, UploadFile, File, Form, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import StreamingResponse, Response, HTMLResponse, RedirectResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from passlib.context import CryptContext
from typing import Optional, List, Literal, Union
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, quote
from pathlib import Path
from collections import OrderedDict
import tempfile
import os, logging, jwt, uuid, hmac, html, json, base64, io, asyncio, re, copy, contextvars, secrets, hashlib
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pydantic import BaseModel, Field, EmailStr
from PIL import Image, ImageOps
import pillow_heif
pillow_heif.register_heif_opener()  # lets Image.open() decode HEIC/HEIF from iPhone cameras
from pypdf import PdfReader, PdfWriter
from google import genai
from google.genai import types as genai_types
from google.genai import errors as genai_errors
import httpx
import media_storage
import perf_stats
import auto_backup
import crm
import portal_bridge
import portal_sso
import staff_access
import shop_sync
import terms
import assistant_api
import storefront_sold
import hanuman_levels
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

import certifi
from pymongo.server_api import ServerApi
from pymongo import ReturnDocument

# Force Python SSL to use certifi CA bundle (fixes Atlas TLS when the host's system CA bundle is missing/incomplete)
os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

# DB_BACKEND=mysql points the app at Hostinger MySQL (backend/sqldb.py, a thin
# shim over the same db.<collection>.<method>(...) calls below) instead of
# MongoDB Atlas. Defaults to mongo so this switch is safe to deploy before cutover.
DB_BACKEND = os.environ.get('DB_BACKEND', 'mongo').lower()
if DB_BACKEND == 'postgres' and os.environ.get('MYSQL_USER'):
    # Safety net for a switch nobody is watching: if Supabase cannot be reached when the app starts, run on MariaDB
    # (still intact) instead of staying down. /api/health then reports "mysql". Anything saved after the switch is in
    # Supabase only, so a fallback means: fix the Supabase connection, then copy again before switching once more.
    try:
        import psycopg
        with psycopg.connect(os.environ['SUPABASE_DB_URL'], connect_timeout=10, prepare_threshold=None) as _probe:
            _probe.execute('select 1')
    except Exception as _e:
        logging.getLogger("server").error(
            "DB_BACKEND=postgres but Supabase is not reachable (%s) - FALLING BACK to MariaDB", type(_e).__name__)
        DB_BACKEND = 'mysql'
if DB_BACKEND == 'mysql':
    from sqldb import MySQLDatabase
    db = MySQLDatabase()
    client = db  # shutdown() below calls client.close(); same object serves both roles
elif DB_BACKEND == 'postgres':
    # Supabase Postgres (backend/pgdb.py, same interface as sqldb.py). Needs SUPABASE_DB_URL; the tables come from
    # backend/supabase/schema.sql, so none of the MariaDB startup DDL below runs.
    from pgdb import PostgresDatabase
    db = PostgresDatabase()
    client = db
else:
    mongo_url = os.environ['MONGO_URL']
    _is_atlas = "mongodb+srv" in mongo_url or "mongodb.net" in mongo_url
    client = AsyncIOMotorClient(
        mongo_url,
        tls=True,
        tlsCAFile=certifi.where(),
        server_api=ServerApi('1')
    ) if _is_atlas else AsyncIOMotorClient(mongo_url)
    db = client[os.environ['DB_NAME']]

# ── Multi-tenant data isolation ─────────────────────────────────────────
# Every business that signs up (see /auth/signup) gets its own company_id. The previous
# attempt at this scoped each endpoint by hand (merging company_id into every filter/insert
# across ~100 call sites) -- one missed call site was exactly how company_id corruption and
# cross-tenant data leaks happened before. Instead, scoping is enforced once, here, at the DB
# access layer: get_current_user sets current_company_id from the caller's JWT for the
# duration of the request, and _ScopedCollection transparently merges/stamps company_id onto
# every query and write for tenant collections -- an endpoint would have to go out of its way
# to bypass this, rather than having to remember to apply it.
current_company_id: contextvars.ContextVar = contextvars.ContextVar("current_company_id", default=None)

# Every collection that holds one business's own data. Deliberately excludes:
#  - "users": login accounts need both company-scoped queries (list/edit/delete my company's
#    accounts) AND global ones (login-by-username, uniqueness check) -- see the handful of
#    /auth/* routes below, which apply company_scope() by hand instead.
#  - "companies": the tenant registry itself, never scoped to a tenant.
TENANT_COLLECTIONS = {
    "customers", "emi_payments", "emi_records", "expenses", "job_cards", "kit_components",
    "leads", "legal_documents", "part_transactions", "partners", "sales", "spare_parts",
    "sync_logs", "team_members", "vehicle_photos", "vehicles", "vendor_payments", "vendors",
    "audit_logs", "ai_chat_sessions", "settings", "facebook_pages", "bookings",
    "offer_prizes", "offer_codes", "page_views", "crm_followups", "crm_interactions", "items", "staff_access",
    # Finance books (see finance_books.py); tables are created by migration_add_finance_books.sql.
    "fin_parties", "fin_bank_accounts", "fin_account_transfers", "fin_expense_categories", "fin_items",
    "fin_transactions", "fin_customer_ledger", "fin_vendor_ledger", "fin_statement_imports",
    # Rent and the Cash account's details; created by migration_add_finance_rent.sql.
    "fin_rentals", "fin_cash_account",
    # Ledger types and quotations; created at start-up by finance_books.ensure_schema.
    "fin_party_types", "fin_quotations",
}

def company_scope(cu: dict) -> dict:
    """For the handful of "users" queries that need explicit company scoping (that
    collection is deliberately excluded from the automatic wrapper -- see above)."""
    return {"company_id": cu.get("company_id")}

class _ScopedCollection:
    def __init__(self, coll):
        self._coll = coll

    def _scoped(self, filt):
        filt = dict(filt or {})
        cid = current_company_id.get()
        if cid is not None:
            filt["company_id"] = cid
        return filt

    def _stamped(self, doc):
        cid = current_company_id.get()
        if "company_id" not in doc:
            if cid is None:
                # A session with no company_id (e.g. a token minted before this account
                # had one assigned) must never silently write untagged data -- that data
                # becomes invisible to every company-scoped read afterward with no error
                # raised anywhere, which is exactly how 3 real sales went missing on
                # 2026-08-18. Fail loudly instead so the user knows to log out/in again.
                raise HTTPException(401, "Your session is missing company info -- please log out and log back in, then retry.")
            doc = {**doc, "company_id": cid}
        return doc

    async def find_one(self, filt=None, *a, **k):
        return await self._coll.find_one(self._scoped(filt), *a, **k)

    def find(self, filt=None, *a, **k):
        return self._coll.find(self._scoped(filt), *a, **k)

    async def count_documents(self, filt=None, *a, **k):
        return await self._coll.count_documents(self._scoped(filt), *a, **k)

    def distinct(self, field, filt=None, *a, **k):
        return self._coll.distinct(field, self._scoped(filt), *a, **k)

    async def insert_one(self, doc, *a, **k):
        return await self._coll.insert_one(self._stamped(doc), *a, **k)

    async def insert_many(self, docs, *a, **k):
        return await self._coll.insert_many([self._stamped(d) for d in docs], *a, **k)

    async def update_one(self, filt, update, *a, **k):
        return await self._coll.update_one(self._scoped(filt), update, *a, **k)

    async def update_many(self, filt, update, *a, **k):
        return await self._coll.update_many(self._scoped(filt), update, *a, **k)

    async def delete_one(self, filt, *a, **k):
        return await self._coll.delete_one(self._scoped(filt), *a, **k)

    async def delete_many(self, filt, *a, **k):
        return await self._coll.delete_many(self._scoped(filt), *a, **k)

    async def find_one_and_update(self, filt, update, *a, **k):
        return await self._coll.find_one_and_update(self._scoped(filt), update, *a, **k)

    def create_index(self, *a, **k):
        return self._coll.create_index(*a, **k)

class _ScopedDB:
    """Drop-in wrapper: db.vehicles.find(...) etc. all still work unchanged. Only
    collections in TENANT_COLLECTIONS get company_id auto-merged/stamped."""
    def __init__(self, real_db):
        self._real_db = real_db

    def __getattr__(self, name):
        coll = getattr(self._real_db, name)
        return _ScopedCollection(coll) if name in TENANT_COLLECTIONS else coll

db = _ScopedDB(db)  # db.users / db.companies pass through unscoped automatically (not in TENANT_COLLECTIONS)

# Fails startup rather than silently signing tokens with a known, public default --
# 'hamro-gng-2024' was the code fallback for years and is effectively a published secret
# (it's right here in git history), so any deployment still relying on it can have its
# tokens forged by anyone who's read this file. Set a real random JWT_SECRET in the
# environment before deploying; see DEPLOYMENT.md.
JWT_SECRET = os.environ.get('JWT_SECRET')
if not JWT_SECRET or JWT_SECRET == 'hamro-gng-2024':
    raise RuntimeError(
        "JWT_SECRET is not set (or is still the old insecure default 'hamro-gng-2024'). "
        "Set it to a long random value in the environment before starting the app -- "
        "e.g. `python -c \"import secrets; print(secrets.token_hex(32))\"` -- "
        "see DEPLOYMENT.md's Security Checklist."
    )

# ── AI Assistant (Google Gemini) ────────────────────────────────────────
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
AI_MODEL = "gemini-3.5-flash"
ai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

app = FastAPI(title="Auto Stock Manager", version="1.0.0")
api_router = APIRouter(prefix="/api")
security = HTTPBearer()
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=10)

# ── Rate limiting (brute-force login / signup-spam guard) ──────────────
# Keyed by client IP, in-memory -- fine for this app's single-process deployment (see
# ecosystem.config.js: one PM2/uvicorn process, no horizontal scaling). Reads
# X-Forwarded-For first, same as _public_photo_url below, since the VPS puts nginx in
# front of this app; falls back to the direct connection IP for local/dev use.
def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    return xff.split(",")[0].strip() if xff else get_remote_address(request)

limiter = Limiter(key_func=_client_ip)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Storefront revalidation ─────────────────────────────────────────────
# The Next.js storefront (hamroauto.com.np) caches its public pages for 60s (ISR) and
# otherwise has no way to know inventory changed. This pings its on-demand revalidation
# route right after a change so listings/photos update within seconds instead of up to
# a minute later. Both env vars are optional — with either unset this silently no-ops,
# so it's safe to deploy before the storefront side is configured.
# Public address of the storefront; vehicle pages live at <STOREFRONT_URL>/inventory/<vehicle id>.
STOREFRONT_URL = os.environ.get("STOREFRONT_URL", "https://hamroauto.com.np").rstrip("/")
# How photos kept in Supabase Storage are handed out. "app" (the default): every photo address stays on this app and the
# app sends the picture itself - the public storefront only loads photos from an approved list of addresses
# (next.config remotePatterns) and this app is on it. "cdn": the Supabase address directly (faster), which needs the
# storefront's list to include the project's host first (e.g. <project>.supabase.co).
PHOTO_LINKS = os.environ.get("PHOTO_LINKS", "app").lower()
STOREFRONT_REVALIDATE_URL = os.environ.get("STOREFRONT_REVALIDATE_URL")
STOREFRONT_REVALIDATE_SECRET = os.environ.get("STOREFRONT_REVALIDATE_SECRET")

async def _notify_storefront():
    if not STOREFRONT_REVALIDATE_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=5) as http:
            await http.post(STOREFRONT_REVALIDATE_URL, params={"secret": STOREFRONT_REVALIDATE_SECRET})
    except Exception:
        logger.warning("Storefront revalidation ping failed", exc_info=True)

# ── Transactional email (Resend) ─────────────────────────────────────────
# Powers email verification and password reset below. Optional like the storefront ping
# above: with RESEND_API_KEY unset, sending silently no-ops (just logs) instead of
# raising, so this is safe to deploy before a Resend account/domain is set up -- signup
# and login just won't be able to email anyone until it's configured. See DEPLOYMENT.md.
RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
RESEND_FROM = os.environ.get("RESEND_FROM", "Auto Stock Manager <onboarding@resend.dev>")
# Used to build the links inside verification/reset emails (they open in the browser,
# not the API) -- must be the frontend's real URL in production. Defaults to local dev.
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")

async def _send_email(to: str, subject: str, html: str):
    if not RESEND_API_KEY:
        logger.warning(f"RESEND_API_KEY not set — skipped sending {subject!r} to {to}")
        return
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            resp = await http.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {RESEND_API_KEY}"},
                json={"from": RESEND_FROM, "to": [to], "subject": subject, "html": html},
            )
            if resp.status_code >= 400:
                logger.warning(f"Resend API error sending to {to}: {resp.status_code} {resp.text}")
    except Exception:
        logger.warning(f"Failed to send email to {to}", exc_info=True)

# ── Email-verification / password-reset tokens ──────────────────────────
# See schema.sql's auth_tokens table. Only the raw token's SHA-256 hash is ever stored --
# same reasoning as password hashing: a DB leak alone can't be used to claim a still-valid
# link. Not company-scoped (excluded from TENANT_COLLECTIONS, same as users/companies) --
# looked up by hash alone, before any tenant context is known.
async def _create_auth_token(user_id: str, purpose: str, ttl_minutes: int) -> str:
    raw = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    await db.auth_tokens.insert_one({
        "id": str(uuid.uuid4()), "user_id": user_id, "purpose": purpose,
        "token_hash": hashlib.sha256(raw.encode()).hexdigest(),
        "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat(),
        "used_at": None, "created_at": now.isoformat(),
    })
    return raw

async def _consume_auth_token(raw_token: str, purpose: str) -> Optional[dict]:
    """Validates and single-use-marks a token in one step. Returns None (rather than
    raising) for any invalid/expired/already-used/wrong-purpose token -- callers can't
    tell those apart, which is deliberate: distinguishing them would let an attacker probe
    which failure mode a guessed token hit."""
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    rec = await db.auth_tokens.find_one({"token_hash": token_hash, "purpose": purpose})
    if not rec or rec.get("used_at"):
        return None
    if datetime.now(timezone.utc) > datetime.fromisoformat(rec["expires_at"]):
        return None
    await db.auth_tokens.update_one({"id": rec["id"]}, {"$set": {"used_at": datetime.now(timezone.utc).isoformat()}})
    return rec

@app.get("/api/health")
async def health():
    # A cheap, backend-agnostic round trip (works against both Mongo and MySQL via the
    # same db.<collection> interface) so this actually proves the DB is reachable, not
    # just that the process is up. 5s cap so a hung DB doesn't hang this check itself.
    # No exception detail in the response (public, unauthenticated endpoint) -- the full
    # error still goes to the server log for whoever's debugging.
    try:
        await asyncio.wait_for(db.companies.count_documents({}), timeout=5)
        db_status = "ok"
    except Exception:
        logger.error("Health check: database unreachable", exc_info=True)
        db_status = "unreachable"
    return {"status": "ok", "service": "Auto Stock Manager", "db_backend": DB_BACKEND, "database": db_status}

# ── Auth Helpers ──────────────────────────────────────────────────────
def hash_pw(pw: str) -> str: return pwd_context.hash(pw)
def verify_pw(pw: str, hashed: str) -> bool: return pwd_context.verify(pw, hashed)

# bcrypt is CPU-bound and blocks the event loop; run it in a worker thread so one
# slow login doesn't stall every other concurrent request on this single-worker server.
async def hash_pw_async(pw: str) -> str: return await asyncio.to_thread(hash_pw, pw)
async def verify_pw_async(pw: str, hashed: str) -> bool: return await asyncio.to_thread(verify_pw, pw, hashed)

def create_token(user_id: str, username: str, role: str = "admin", company_id: Optional[str] = None) -> str:
    return jwt.encode(
        {"user_id": user_id, "username": username, "role": role, "company_id": company_id,
         "exp": datetime.now(timezone.utc) + timedelta(days=7)},
        JWT_SECRET, algorithm="HS256"
    )

async def get_current_user(request: Request, creds: HTTPAuthorizationCredentials = Depends(security)):
    try:
        payload = jwt.decode(creds.credentials, JWT_SECRET, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Token expired")
    except jwt.InvalidTokenError:
        # Not a Stock token. A portal login always sends X-Org-Id; without it this is just a bad token, as before.
        org_id = request.headers.get("x-org-id")
        if not org_id:
            raise HTTPException(401, "Invalid token")
        payload = await portal_bridge.resolve(creds.credentials, org_id)
        await portal_bridge.enforce_feature(request.url.path, payload["company_id"], payload["org_id"])
        current_company_id.set(payload["company_id"])
        return payload
    # platform_owner is the one role that legitimately has no company_id -- its endpoints
    # pass explicit company_id filters per call instead of relying on auto-scoping. Any
    # other role showing up here with no company_id means its token was minted while the
    # account had none set (e.g. a stale token from before this account was assigned to a
    # company) -- letting that through would make _ScopedCollection silently stop scoping
    # this session's reads/writes at all (see _scoped/_stamped above), which is exactly
    # how 3 real sales went untagged and invisible on 2026-08-18. Reject it here, at the
    # first possible point, instead of letting a broken session touch any data.
    if payload.get("role") != "platform_owner" and not payload.get("company_id"):
        raise HTTPException(401, "Your session is missing company info -- please log out and log back in.")
    # Every tenant-scoped db.<collection> call for the rest of this request now
    # automatically filters/stamps by this company_id -- see _ScopedCollection above.
    await portal_bridge.enforce_feature(request.url.path, payload.get("company_id"))  # 403 {"feature"} if this route's feature is off
    current_company_id.set(payload.get("company_id"))
    # Settings > Staff & Access: a paused login is refused, and per-person access is applied (see staff_access.py).
    await staff_access.check(db, payload, request.method, request.url.path)
    return payload

@api_router.get("/features")
async def my_features(cu: dict = Depends(get_current_user)):
    """Which stock.* features are on for the caller's organization, so screens can hide the rest. features is null when
    the portal cannot say (not connected, company not linked): show everything, the server still refuses what is off."""
    features = await portal_bridge.features_for(cu)
    if shop_sync.is_shop(await _company_site(cu.get("company_id"))):  # a company that sells goods, not vehicles (Settings > Website)
        features = {**(features or {}), **portal_bridge.ITEMS_ONLY_FEATURES}
    # This person's own Staff & Access changes (section -> none / view / edit), so the menu shows what they can open.
    access = {}
    if staff_access.ready and cu.get("role", "admin") not in ("admin", "platform_owner") and cu.get("user_id"):
        try:
            access = (await staff_access.record_for(db, cu["user_id"]) or {}).get("access") or {}
        except Exception:
            logger.warning("Could not read staff access for the menu", exc_info=True)  # the server still enforces it
    return {"features": features, "terms": terms.terms_for(features), "access": access}

# require_feature('stock.x') for Prompt 2: portal logins are checked against core.feature_on, old tokens pass.
require_feature = portal_bridge.make_feature_guard(get_current_user)

# ── Role-based access control ─────────────────────────────────────────
# "admin" (Admin) always has full access. Other roles only get what's
# listed here as {resource: {allowed actions}}; anything not listed is denied.
ROLE_PERMISSIONS = {
    "stock_supervisor": {  # Showroom floor: stock, sales, marketing and workshop. The offered and lowest prices are Admin's.
        "vehicles": {"view", "create", "edit", "edit_status"},
        "items": {"view", "create", "edit"},
        "vehicle_media": {"view", "create", "edit"},
        "vehicle_photos": {"view", "create", "edit"},
        "expenses": {"view", "create", "edit"},
        "sales": {"view", "create", "edit"},  # sales and bookings; deleting and returns stay admin-only
        "customers": {"view", "create", "edit"},  # Ledger > Customers and Marketing > CRM
        "marketing": {"manage"},  # Marketing > Leads / Offers / Visits tabs
        "finance": {"manage"},  # Finance page (/fin/* books, quotations, summary)
        "jobs": {"view", "create", "edit"},
        "spare_parts": {"view", "create", "edit"},
        "team": {"view"},  # staff names for the pickers; the Staff register itself is hidden
        "vendor_lookup": {"view", "create"},  # pick or add the vendor on the vehicle form; the Vendors register is hidden
        # Restoring a voided warranty or changing its length is admin-only.
        "warranty": {"view", "edit"},
        # A sold vehicle's name-transfer / sanakhat status and sanakhat date (PATCH /vehicles/{vid}/sale-statuses)
        "sale_statuses": {"edit"},
    },
    "sanakhat_officer": {  # Sanakhat desk -- sees every vehicle's Sanaakhat status and updates it, nothing else (no prices, no sales)
        "sanakhat": {"view", "edit"},
    },
    "parts_supervisor": {  # Parts department
        "spare_parts": {"view", "create", "edit", "delete"},
        "jobs": {"view", "create", "edit", "delete"},
        # No prices: adds and edits basic details and the purchase / sanakhat dates (PARTS_VEHICLE_FIELDS), and moves
        # the status within PARTS_ALLOWED_STATUSES.
        "vehicles": {"view", "edit_status", "create_basic", "edit_basic"},
        "warranty": {"view", "edit"},
        "vehicle_media": {"view"},  # read-only, so opening a vehicle's detail page doesn't 403 loading photos/documents
        "vehicle_photos": {"view"},
        "vendor_lookup": {"view", "create"},  # supplier picker + inline "add new vendor" on a part
        "vendors": {"view", "edit", "delete", "manage_payments"},  # full Vendor Management tab access
        "team": {"view"},  # mechanic names on job cards
    },
    "social_media": {  # Social Media -- adds new stock (basic details only) and manages photos, nothing else
        # "create_basic", not "create": create_vehicle strips everything but SOCIAL_MEDIA_VEHICLE_FIELDS
        # and parks the vehicle as Unlisted until an admin fills in purchase/pricing details.
        "vehicles": {"view", "create_basic"},
        "items": {"view", "create", "edit"},  # lists new stock and its photos; cost stays hidden, deleting stays admin-only
        "vehicle_photos": {"view", "create", "delete"},
        # Legal documents stay admin-only -- view only so the vehicle detail page loads cleanly.
        "vehicle_media": {"view"},
        "marketing": {"manage"},  # Leads / CRM / Offers / Visits; deleting stays admin-only
        "customers": {"view", "create", "edit"},  # the CRM's own customer form
    },
}

# The only fields a social_media account may set when adding a vehicle -- no purchase,
# pricing, sourcing, status, or paperwork fields.
SOCIAL_MEDIA_VEHICLE_FIELDS = {
    "brand", "model", "variant", "year", "engine_cc", "fuel_type", "vehicle_type",
    "ownership_number", "kilometer_run", "condition", "condition_rating", "color",
    "registration_number", "confirm_reused_registration", "store",
}
PARTS_VEHICLE_FIELDS = SOCIAL_MEDIA_VEHICLE_FIELDS | {"purchase_date", "sanakhat_date"}
SEES_COST = ("admin", "stock_supervisor")  # purchase price, and so profit

# parts_supervisor's "edit_status" permission is intentionally narrower than full vehicle "edit":
# they can only move a vehicle between Available / In Repair (job cards require In Repair, see
# POST /jobs) and mark it Scrap. Sold/Reserved/Unlisted and all other vehicle fields stay
# restricted to admin / stock_supervisor.
PARTS_ALLOWED_STATUSES = {"available", "in_repair", "scrap"}

def _check_min_price(vehicle: dict, price) -> None:
    """Nobody sells or books below a vehicle's minimum price. A vehicle without one has no floor."""
    floor = vehicle.get("minimum_selling_price")
    if floor and price is not None and price < floor - 0.005:
        raise HTTPException(400, f"NPR {price:,.0f} is below this vehicle's discounted price (the lowest it may go for) of NPR {floor:,.0f}")

def require(resource: str, action: str):
    async def _checker(cu: dict = Depends(get_current_user)):
        role = cu.get("role", "admin")
        if role == "admin" or cu.get("access_grant"):  # access_grant: given to this person in Staff & Access
            return cu
        if action in ROLE_PERMISSIONS.get(role, {}).get(resource, set()):
            return cu
        raise HTTPException(403, "You do not have permission to perform this action")
    return _checker

def require_any(resource: str, actions: set):
    async def _checker(cu: dict = Depends(get_current_user)):
        role = cu.get("role", "admin")
        if role == "admin" or cu.get("access_grant"):
            return cu
        if ROLE_PERMISSIONS.get(role, {}).get(resource, set()) & actions:
            return cu
        raise HTTPException(403, "You do not have permission to perform this action")
    return _checker

async def admin_only(cu: dict = Depends(get_current_user)):
    # access_grant is only ever set for the sections in staff_access.RULES; accounts, settings, deletes etc. are not in them
    if cu.get("role", "admin") != "admin" and not cu.get("access_grant"):
        raise HTTPException(403, "This section is restricted to Admin accounts")
    return cu

# Not signup-able and not the old Super Admin console -- a role that only ever gets granted
# by hand (UPDATE users SET role='platform_owner' ...) to one specific, already-existing
# account. Logs in through the exact same plain username/password form as everyone else, no
# separate flow -- the previous multi-tenant attempt's "company code" login field is exactly
# what confused people, so this deliberately doesn't reintroduce anything like it. A
# platform_owner's own token has no company_id (see /platform/* routes below, which take an
# explicit company_id instead of relying on the automatic per-request scoping).
async def platform_owner_only(cu: dict = Depends(get_current_user)):
    if cu.get("role") != "platform_owner":
        raise HTTPException(403, "This section is restricted to the platform owner")
    return cu

def stock_aging(purchase_date_str: str) -> dict:
    try:
        s = str(purchase_date_str)
        d = datetime.fromisoformat(s.replace('Z', '+00:00')) if 'T' in s else datetime.strptime(s, '%Y-%m-%d').replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - d).days
    except:
        days = 0
    if days <= 30:   return {"days": days, "category": "fresh",  "label": "Fresh Stock"}
    elif days <= 45: return {"days": days, "category": "normal", "label": "Normal"}
    elif days <= 60: return {"days": days, "category": "slow",   "label": "Slow Moving"}
    else:            return {"days": days, "category": "dead",   "label": "Dead Stock Alert"}

# Front desk stock can record purchase price at intake and manage expenses,
# but must never see the numbers that reveal profit on existing stock. They do see
# minimum_selling_price, though — they need the negotiation floor to work a sale.
FRONT_DESK_HIDDEN_VEHICLE_FIELDS = {
    "purchase_price", "total_investment", "expected_profit", "profit_margin",
    "low_margin", "accessories_cost", "sanakhat_cost",
}

# Parts department doesn't handle pricing or sales at all, so on top of the front-desk-hidden
# fields they also never see the selling price or minimum selling price.
PARTS_HIDDEN_VEHICLE_FIELDS = FRONT_DESK_HIDDEN_VEHICLE_FIELDS | {"selling_price", "minimum_selling_price"}

# Social Media only handles listings and photos -- no pricing, and no expense/job-card costs.
SOCIAL_MEDIA_HIDDEN_VEHICLE_FIELDS = FRONT_DESK_HIDDEN_VEHICLE_FIELDS | {"minimum_selling_price","total_expenses", "expenses", "job_cards", "service_history", "sanakhat_total", "resanakhat_total"}

# Reserved vehicles carry their active booking so the admin app can show who booked it and
# the deposit. The deposit is money, so (like pricing) it's only for admin; every role that
# can see the vehicle still sees that it's booked, by whom, and when.
async def _attach_active_bookings(vehicles: list, role: str):
    reserved_ids = [v["id"] for v in vehicles if v.get("status") == "reserved"]
    if not reserved_ids:
        return
    bookings = await db.bookings.find({"vehicle_id": {"$in": reserved_ids}, "status": "active"}, {"_id": 0}).to_list(len(reserved_ids) * 3)
    cids = list({b["customer_id"] for b in bookings if b.get("customer_id")})
    customers = {c["id"]: c for c in await db.customers.find({"id": {"$in": cids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(cids))} if cids else {}
    by_vehicle = {b["vehicle_id"]: b for b in bookings}
    for v in vehicles:
        b = by_vehicle.get(v["id"])
        if not b:
            continue
        v["booking"] = {
            "id": b["id"], "customer_name": (customers.get(b.get("customer_id")) or {}).get("name"),
            "booking_date": b.get("booking_date"), "expected_sale_date": b.get("expected_sale_date"),
            **({"booking_amount": b.get("booking_amount")} if role in ("admin", "stock_supervisor") else {}),
        }

def _hide_financials_for_role(v: dict, role: str) -> dict:
    if role == "parts_supervisor":
        for f in PARTS_HIDDEN_VEHICLE_FIELDS:
            v.pop(f, None)
    elif role == "social_media":
        for f in SOCIAL_MEDIA_HIDDEN_VEHICLE_FIELDS:
            v.pop(f, None)
    return v

# A job card's contribution to vehicle cost — what its listed parts add up to. Only an
# older job with no parts falls back to its stored actual_cost / estimated_cost.
# A paid service on a sold vehicle after its warranty (after_sale, not is_warranty) is billed
# to the customer, so it isn't a cost of the vehicle at all.
def _job_card_cost(jc: dict) -> float:
    if jc.get("after_sale") and not jc.get("is_warranty"):
        return 0
    parts_total = sum((p.get("quantity") or 0) * (p.get("unit_cost") or 0) for p in jc.get("parts") or [])
    if parts_total > 0:
        base = parts_total
    else:
        ac = jc.get("actual_cost")
        base = ac if ac is not None else jc.get("estimated_cost", 0)
    return base + (jc.get("sanakhat_cost") or 0) + (jc.get("resanakhat_cost") or 0)

# The vehicle's own Sanaakhat cost (entered on the vehicle) counts as an expense of it, next to
# its hand-added expenses and its job cards' parts.
def _vehicle_sanakhat(v: dict) -> float:
    return v.get("sanakhat_cost") or 0

# A returned vehicle starts a fresh cost cycle: expenses and job cards created before its last
# return belong to the earlier (returned) sale and must not count against the new entry.
async def _cycle_cutoffs(vehicle_ids: list) -> dict:
    if not vehicle_ids:
        return {}
    rows = await db.sales.find({"vehicle_id": {"$in": vehicle_ids}, "returned": True}, {"_id": 0, "vehicle_id": 1, "returned_at": 1}).to_list(20000)
    out: dict = {}
    for r in rows:
        if (r.get("returned_at") or "") > out.get(r["vehicle_id"], ""):
            out[r["vehicle_id"]] = r["returned_at"]
    return out

def _since(items: list, lower: str = "", upper: str = "") -> list:
    return [i for i in items if (not lower or (i.get("created_at") or "") >= lower)
            and (not upper or (i.get("created_at") or "") <= upper)]

async def enrich_vehicle(v: dict) -> dict:
    cutoffs, exps, jobs = await asyncio.gather(  # independent reads, asked at the same time
        _cycle_cutoffs([v["id"]]),
        db.expenses.find({"vehicle_id": v["id"]}, {"_id": 0}).to_list(200),
        db.job_cards.find({"vehicle_id": v["id"]}, {"_id": 0}).to_list(200),
    )
    cutoff = cutoffs.get(v["id"], "")
    return _apply_vehicle_costs(v, _since(exps, cutoff), _since(jobs, cutoff))

def _apply_vehicle_costs(v: dict, exps: list, jobs: list) -> dict:
    """The arithmetic half of enrich_vehicle: aging, total expenses, investment and margin from the vehicle's already-loaded
    expenses and job cards (of its current cycle)."""
    v["aging"] = stock_aging(v.get("purchase_date", ""))
    total_exp = sum(e["amount"] for e in exps) + sum(_job_card_cost(j) for j in jobs) + _vehicle_sanakhat(v)
    v["total_expenses"] = total_exp
    v["total_investment"] = v.get("purchase_price", 0) + total_exp + v.get("accessories_cost", 0)
    sp = v.get("selling_price") or 0
    if sp > 0:
        v["expected_profit"] = sp - v["total_investment"]
        v["profit_margin"] = round((v["expected_profit"] / sp) * 100, 2)
        v["low_margin"] = v["profit_margin"] < 8
    else:
        v["expected_profit"] = None; v["profit_margin"] = None; v["low_margin"] = False
    return v

# Sold vehicles carry a warranty — a job card can still be opened against one after sale
# (labour free, parts charged) while it's active. Its length is the company default from
# Settings (warranty_days_default, falling back to VEHICLE_WARRANTY_DAYS), unless an admin
# set a per-vehicle override (vehicles.warranty_days). Servicing the vehicle anywhere other
# than this shop voids it — front desk records that from the Warranty tracker.
VEHICLE_WARRANTY_DAYS = 182  # ~6 months

def _job_day(j: dict) -> str:
    return (j.get("job_date") or j.get("created_at") or "")[:10]

# Job cards opened on a vehicle after its (latest) sale, oldest first: the 1st service, 2nd
# service and so on. Warranty jobs (is_warranty) and paid post-warranty jobs (after_sale) are
# only ever created while the vehicle is Sold; the date check drops ones from an earlier sale
# if the vehicle was returned and sold again.
def _post_sale_jobs(vehicle: dict, jobs: list) -> list:
    sold = str(vehicle.get("sold_date") or "")[:10]
    if vehicle.get("status") != "sold" or not sold:
        return []
    return sorted((j for j in jobs if (j.get("is_warranty") or j.get("after_sale")) and _job_day(j) >= sold), key=_job_day)

def _service_numbers(vehicle: dict, jobs: list) -> dict:
    return {j["id"]: i + 1 for i, j in enumerate(_post_sale_jobs(vehicle, jobs))}

# Compact per-vehicle job card history for the Sold Stock cards: every job, newest first, with
# its sanakhat / re-sanakhat cost and, for jobs after the sale, its service number.
def _service_history(vehicle: dict, jobs: list) -> list:
    nums = _service_numbers(vehicle, jobs)
    out = [{"id": j.get("id"), "job_number": j.get("job_number"), "job_date": _job_day(j),
            "work_description": j.get("work_description"), "status": j.get("status"),
            "is_warranty": bool(j.get("is_warranty")), "service_no": nums.get(j.get("id")),
            "sanakhat_cost": j.get("sanakhat_cost") or 0, "resanakhat_cost": j.get("resanakhat_cost") or 0} for j in jobs]
    return sorted(out, key=lambda j: j["job_date"] or "", reverse=True)

def _attach_service_history(v: dict, jobs: list, default_days: int) -> None:
    v["warranty"] = _warranty_info(v, default_days, jobs)
    v["service_history"] = _service_history(v, jobs)
    v["sanakhat_total"] = sum(j["sanakhat_cost"] for j in v["service_history"])
    v["resanakhat_total"] = sum(j["resanakhat_cost"] for j in v["service_history"])

async def _nothing():
    return None

async def _no_rows():
    return []

async def _default_warranty_days() -> int:
    s = await db.settings.find_one({}, {"_id": 0, "warranty_days_default": 1})
    return int((s or {}).get("warranty_days_default") or VEHICLE_WARRANTY_DAYS)

def _warranty_info(vehicle: dict, default_days: int, jobs: list) -> dict:
    """status: "awaiting" (sold, no service at the shop yet) | "active" (1st service done) |
    "expired" | "void" | "none" (not sold / no sold_date). The window always runs from the sale
    date; it only turns active once the vehicle comes in for its 1st service after the sale."""
    days = int(vehicle.get("warranty_days") or default_days)
    services = len(_post_sale_jobs(vehicle, jobs))
    info = {"days": days, "start": None, "end": None, "days_left": None, "status": "none",
            "services": services, "custom_length": bool(vehicle.get("warranty_days")),
            "void_reason": vehicle.get("warranty_void_reason"),
            "voided_at": vehicle.get("warranty_voided_at"), "voided_by": vehicle.get("warranty_voided_by")}
    sold_date = vehicle.get("sold_date")
    if vehicle.get("status") != "sold" or not sold_date:
        return info
    try:
        start = datetime.strptime(str(sold_date)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return info
    end = start + timedelta(days=days)
    info.update(start=start.isoformat(), end=end.isoformat(),
                days_left=(end - datetime.now(timezone.utc).date()).days)
    if vehicle.get("warranty_void"):
        info["status"] = "void"
    elif info["days_left"] < 0:
        info["status"] = "expired"
    else:
        info["status"] = "active" if services else "awaiting"
    return info

# ── Helper: compute total investment for a vehicle ────────────────────
async def _vehicle_investment(vehicle_id: str, vehicle: dict, sale: Optional[dict] = None) -> float:
    """Returns purchase_price + accessories + the expenses and job card costs of the current
    cycle for a vehicle (or, given a sale, of that sale's own cycle)."""
    if sale and sale.get("returned") and sale.get("cost_at_return") is not None:
        return sale["cost_at_return"]
    return _investment_from(vehicle, sale, await _investment_inputs(vehicle_id))

async def _investment_inputs(vehicle_id: str):
    """The three reads behind _vehicle_investment (the vehicle's returned sales, expenses and job cards), asked together."""
    return await asyncio.gather(
        db.sales.find({"vehicle_id": vehicle_id, "returned": True}, {"_id": 0, "returned_at": 1}).to_list(20000),
        db.expenses.find({"vehicle_id": vehicle_id}, {"_id": 0}).to_list(200),
        db.job_cards.find({"vehicle_id": vehicle_id}, {"_id": 0}).to_list(200),
    )

def _investment_from(vehicle: dict, sale: Optional[dict], inputs) -> float:
    """The arithmetic half of _vehicle_investment, from what _investment_inputs read."""
    returned_rows, all_exps, all_jobs = inputs
    if sale and sale.get("returned") and sale.get("cost_at_return") is not None:
        return sale["cost_at_return"]
    if sale:
        lower = max((r["returned_at"] for r in returned_rows if r.get("returned_at") and r["returned_at"] <= (sale.get("created_at") or "")), default="")
        upper = (sale.get("returned_at") or "") if sale.get("returned") else ""
    else:
        lower, upper = max((r.get("returned_at") or "" for r in returned_rows), default=""), ""
    exps = _since(all_exps, lower, upper)
    jobs = _since(all_jobs, lower, upper)
    return (vehicle.get("purchase_price", 0) + vehicle.get("accessories_cost", 0) + _vehicle_sanakhat(vehicle)
            + sum(e["amount"] for e in exps) + sum(_job_card_cost(j) for j in jobs))

# Job card cost for a sale's Extra Expenses card — display only. Warranty job cards
# (opened after the sale) are excluded, same reasoning as investment: that's free
# post-sale service, not a cost of the sale itself. This number is NOT part of
# expenses_total/total_amount/due_amount — see _strip_job_card_extra_expenses — so it
# never changes what the customer is billed; it only tells the shop what to expect the
# vehicle's job cards to cost against margin.
async def _job_card_cost_total(vehicle_id: str, sale: Optional[dict] = None) -> float:
    if sale:
        jobs, returns = await asyncio.gather(
            db.job_cards.find({"vehicle_id": vehicle_id, "is_warranty": {"$ne": True}}, {"_id": 0}).to_list(200),
            db.sales.find({"vehicle_id": vehicle_id, "returned": True}, {"_id": 0, "returned_at": 1}).to_list(200),
        )
        return _sale_job_card_cost(sale, jobs, [r.get("returned_at") for r in returns])
    jobs = await db.job_cards.find({"vehicle_id": vehicle_id, "is_warranty": {"$ne": True}}, {"_id": 0}).to_list(200)
    return sum(_job_card_cost(j) for j in jobs)

# A vehicle that was returned and put back on sale starts a fresh cycle: job cards opened
# before its last return belong to the earlier sale and must not show up as the new sale's
# extra expenses. A returned sale itself only owns cards up to its own return.
def _sale_job_card_cost(sale: dict, jobs: list, returned_ats: list) -> float:
    created = sale.get("created_at") or ""
    cutoff = max((r for r in returned_ats if r and r <= created), default="")
    upper = (sale.get("returned_at") or "") if sale.get("returned") else ""
    total = 0.0
    for j in jobs:
        opened = j.get("created_at") or _job_day(j)
        if cutoff and opened < cutoff: continue
        if upper and opened > upper: continue
        total += _job_card_cost(j)
    return total

# For a sale returned via POST /vehicles/{vid}/return, only the retained (unrefunded) portion
# is real revenue — the rest went back to the customer. Every revenue/profit aggregate should
# read a sale's amount through this instead of "total_amount" directly.
#
# Deliberately uses "sale_price", not "total_amount": total_amount also folds in extra_expenses
# like registration transfer or insurance transfer — fees the shop collects from the buyer
# purely to forward to a third party (RTO, insurer...), not markup on the vehicle. Counting
# those as revenue would inflate profit/margin with no matching cost on the other side.
#
# Job card costs are NEVER added to a sale's extra_expenses (see _strip_job_card_extra_expenses) —
# they reduce margin purely by being counted in _vehicle_investment, without ever touching
# what the customer is billed. So sale_price alone is always the right revenue figure here.
def _sale_revenue(s: dict) -> float:
    return s.get("retained_amount", 0) if s.get("returned") else s.get("sale_price", 0)

# A vehicle can be tied to a vendor two ways: the legacy vendor_id field, or the
# newer linked_contact_type/id (set via the Customer/Vendor picker on the stock form).
# Vendor aggregates (list page, ledger, payables) must count both, or a vehicle linked
# only through the picker silently vanishes from that vendor's numbers.
def _vendor_vehicle_filter(vendor_id: str) -> dict:
    return {"$or": [{"vendor_id": vendor_id}, {"linked_contact_type": "vendor", "linked_contact_id": vendor_id}]}

# Per-vehicle commission for a registered vendor (vendors.commission_amount, set from
# Ledger -> Vendors -> Commission). It is NOT part of what we owe the vendor: when a vehicle is
# bought from such a vendor it is booked as a "commissions" expense on that vehicle instead
# (see _sync_vendor_commission_expense), so it lands in the vehicle's cost and profit.
# 0/None = no commission.
def _commission_per_vehicle(vendor: dict) -> float:
    try:
        return max(0.0, float(vendor.get("commission_amount") or 0))
    except (TypeError, ValueError):
        return 0.0

VENDOR_COMMISSION_NOTE = "Vendor commission"

async def _sync_vendor_commission_expense(vehicle: dict) -> None:
    """Keeps the auto-added vendor-commission expense on a vehicle in line with its current vendor:
    drops any previous auto entry, then books the vendor's commission (if they have one) dated at
    the purchase date. The amount is fixed at booking time, so changing a vendor's rate later
    doesn't rewrite old vehicles."""
    vid = vehicle.get("vendor_id") or (vehicle.get("linked_contact_id") if vehicle.get("linked_contact_type") == "vendor" else None)
    amount, name = 0.0, ""
    if vid:
        vendor = await db.vendors.find_one({"id": vid}, {"_id": 0, "name": 1, "commission_amount": 1})
        if vendor:
            amount, name = _commission_per_vehicle(vendor), vendor.get("name") or ""
    existing = await db.expenses.find({"vehicle_id": vehicle["id"], "category": "commissions"}, {"_id": 0, "id": 1, "description": 1}).to_list(50)
    auto = [e for e in existing if (e.get("description") or "").startswith(VENDOR_COMMISSION_NOTE)]
    if auto and amount > 0:
        # Same vendor still attached -> keep the booked amount untouched.
        if any(f"{VENDOR_COMMISSION_NOTE} – {name}" == e.get("description") for e in auto):
            return
    for e in auto:
        await db.expenses.delete_one({"id": e["id"]})
    if amount > 0:
        await db.expenses.insert_one({
            "id": str(uuid.uuid4()), "vehicle_id": vehicle["id"], "category": "commissions", "amount": amount,
            "description": f"{VENDOR_COMMISSION_NOTE} – {name}",
            "date": vehicle.get("purchase_date") or datetime.now(timezone.utc).date().isoformat(),
            "added_by": "system", "created_at": datetime.now(timezone.utc).isoformat(),
        })

# What was bought from the vendor on a spare part — NOT what's left on the shelf. A part's
# `quantity` drops every time it's used on a job card or sold, but the bill from the vendor
# doesn't, so the amount owed is worked out from stock on hand plus everything issued from it
# (its stock-out / job-card transactions). Parts sent back to the supplier are left out of that
# add-back, so they do reduce what's owed. A Set's component stock is tracked separately from the
# set's own quantity (its transactions are labelled "<set> — <component>"), so it's skipped.
def _part_bought_qty(part: dict, txns: list) -> int:
    issued = 0
    for t in txns:
        if " — " in (t.get("part_name") or ""):
            continue
        if t.get("reason") in ("Return to Supplier", "Return"):
            continue
        issued += (t.get("quantity") or 0) if t.get("type") == "out" else -(t.get("quantity") or 0)
    return max(0, (part.get("quantity") or 0) + issued)

async def _attach_bought_qty(parts: list) -> None:
    """Sets part["bought_qty"] on each part (see _part_bought_qty)."""
    part_ids = [p["id"] for p in parts]
    txns_by_part: dict = {}
    if part_ids:
        txns = await db.part_transactions.find(
            {"part_id": {"$in": part_ids}},
            {"_id": 0, "part_id": 1, "type": 1, "quantity": 1, "reason": 1, "part_name": 1},
        ).to_list(200000)
        for t in txns:
            txns_by_part.setdefault(t["part_id"], []).append(t)
    for p in parts:
        p["bought_qty"] = _part_bought_qty(p, txns_by_part.get(p["id"], []))

def _parts_owed(parts: list) -> float:
    return sum((p.get("bought_qty") or 0) * (p.get("unit_cost") or 0) for p in parts)

# ── Helper: compute total amount owed to a vendor (payable) ──────────
async def _vendor_payable(vendor_id: str) -> float:
    """Returns max(0, total_purchased - total_paid) for a vendor."""
    veh = await db.vehicles.find(_vendor_vehicle_filter(vendor_id), {"_id": 0}).to_list(200)
    owed = sum(v.get("purchase_price", 0) for v in veh)
    pmts = await db.vendor_payments.find({"vendor_id": vendor_id}, {"_id": 0}).to_list(200)
    paid = sum(p["amount"] for p in pmts)
    return max(0.0, owed - paid)

# ── Batched variants of the above — same results, one round-trip per list
# instead of one per item. Used by endpoints that loop over many vehicles/
# vendors (dashboard, accounting summary) where per-item queries add up to
# a very visible delay once the DB isn't in the same region as the backend.
async def _batch_vehicle_investment(vehicles: list) -> dict:
    vehicle_ids = [v["id"] for v in vehicles]
    if not vehicle_ids:
        return {}
    return _batch_investment_from(vehicles, await _batch_investment_inputs(vehicle_ids))

async def _batch_investment_inputs(vehicle_ids: list):
    """The three reads behind _batch_vehicle_investment, asked together. They need only the vehicle ids, so a caller that
    is also reading the vehicles themselves can ask for these at the same moment."""
    return await asyncio.gather(
        _cycle_cutoffs(vehicle_ids),
        db.expenses.find({"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0, "vehicle_id": 1, "amount": 1, "created_at": 1}).to_list(20000),
        db.job_cards.find({"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0, "vehicle_id": 1, "created_at": 1, "after_sale": 1, "is_warranty": 1, "parts": 1,
                                                                   "actual_cost": 1, "estimated_cost": 1, "sanakhat_cost": 1, "resanakhat_cost": 1}).to_list(20000),
    )

def _batch_investment_from(vehicles: list, inputs) -> dict:
    cutoffs, all_exps, all_jobs = inputs
    exps_by_vehicle: dict = {}
    for e in all_exps:
        if _since([e], cutoffs.get(e["vehicle_id"], "")):
            exps_by_vehicle.setdefault(e["vehicle_id"], []).append(e)
    job_cost_by_vehicle: dict = {}
    for j in all_jobs:
        if not _since([j], cutoffs.get(j["vehicle_id"], "")):
            continue
        job_cost_by_vehicle[j["vehicle_id"]] = job_cost_by_vehicle.get(j["vehicle_id"], 0) + _job_card_cost(j)
    return {
        v["id"]: v.get("purchase_price", 0) + v.get("accessories_cost", 0) + _vehicle_sanakhat(v)
        + sum(e["amount"] for e in exps_by_vehicle.get(v["id"], []))
        + job_cost_by_vehicle.get(v["id"], 0)
        for v in vehicles
    }

async def _batch_vendor_payable(vendor_ids: list) -> dict:
    if not vendor_ids:
        return {}
    veh, parts, pmts = await asyncio.gather(
        db.vehicles.find(
            {"$or": [{"vendor_id": {"$in": vendor_ids}}, {"linked_contact_type": "vendor", "linked_contact_id": {"$in": vendor_ids}}]},
            {"_id": 0, "vendor_id": 1, "linked_contact_type": 1, "linked_contact_id": 1, "purchase_price": 1},
        ).to_list(20000),
        db.spare_parts.find({"vendor_id": {"$in": vendor_ids}}, {"_id": 0, "id": 1, "vendor_id": 1, "quantity": 1, "unit_cost": 1}).to_list(20000),
        db.vendor_payments.find({"vendor_id": {"$in": vendor_ids}}, {"_id": 0}).to_list(20000),
    )
    owed: dict = {}
    for v in veh:
        vid = v.get("vendor_id") or (v.get("linked_contact_id") if v.get("linked_contact_type") == "vendor" else None)
        if vid:
            owed[vid] = owed.get(vid, 0) + v.get("purchase_price", 0)
    await _attach_bought_qty(parts)
    for p in parts:
        owed[p["vendor_id"]] = owed.get(p["vendor_id"], 0) + _parts_owed([p])
    paid: dict = {}
    for p in pmts:
        paid[p["vendor_id"]] = paid.get(p["vendor_id"], 0) + p["amount"]
    return {vid: max(0.0, owed.get(vid, 0) - paid.get(vid, 0)) for vid in vendor_ids}

# ── Helper: compute total remaining balance for an EMI record ─────────
async def _emi_remaining(emi_id: str, loan_amount: float) -> float:
    pmts = await db.emi_payments.find({"emi_id": emi_id}, {"_id": 0}).to_list(200)
    paid = sum(p["amount"] for p in pmts)
    return max(0.0, loan_amount - paid)

async def _batch_emi_remaining(emis: list) -> dict:
    emi_ids = [e["id"] for e in emis]
    if not emi_ids:
        return {}
    all_pmts = await db.emi_payments.find({"emi_id": {"$in": emi_ids}}, {"_id": 0}).to_list(20000)
    paid_by_emi: dict = {}
    for p in all_pmts:
        paid_by_emi[p["emi_id"]] = paid_by_emi.get(p["emi_id"], 0) + p["amount"]
    return {e["id"]: max(0.0, e.get("loan_amount", 0) - paid_by_emi.get(e["id"], 0)) for e in emis}

# ── Helper: classify aging counts for a list of available vehicles ────
# The only vehicle columns the investment arithmetic reads (see _batch_investment_from); reports that need nothing else
# from a vehicle ask for just these instead of whole rows.
_INVESTMENT_FIELDS = {"_id": 0, "id": 1, "purchase_price": 1, "accessories_cost": 1, "sanakhat_cost": 1}

def _aging_counts(vehicles: list) -> dict:
    counts = {"fresh": 0, "normal": 0, "slow": 0, "dead": 0}
    for v in vehicles:
        cat = stock_aging(v.get("purchase_date", ""))["category"]
        counts[cat] = counts.get(cat, 0) + 1
    return counts

# ── Helper: build ai_suggestions context data by type ────────────────
async def _build_suggestions_context(context_type: str) -> dict:
    if context_type == "inventory":
        vehicles = await db.vehicles.find({"status": "available"}, {"_id": 0}).to_list(50)
        slow_list = []
        for v in vehicles:
            ag = stock_aging(v.get("purchase_date", ""))
            if ag["category"] in ["slow", "dead"]:
                exps = await db.expenses.find({"vehicle_id": v["id"]}, {"_id": 0}).to_list(50)
                slow_list.append({
                    "brand": v.get("brand"), "model": v.get("model"),
                    "days": ag["days"], "category": ag["category"],
                    "purchase_price": v.get("purchase_price"), "selling_price": v.get("selling_price"),
                    "total_investment": v.get("purchase_price", 0) + sum(e["amount"] for e in exps)
                })
        return {"available_count": len(vehicles), "slow_and_dead_stock": slow_list[:6]}
    if context_type == "finance":
        avail = await db.vehicles.find({"status": "available"}, {"_id": 0}).to_list(500)
        locked = sum(v.get("purchase_price", 0) for v in avail)
        return {
            "locked_capital_NPR": locked,
            "total_vehicles": await db.vehicles.count_documents({}),
            "sold_vehicles": await db.vehicles.count_documents({"status": "sold"})
        }
    if context_type == "customer":
        custs = await db.customers.find({}, {"_id": 0}).to_list(20)
        return {"total_customers": len(custs), "customers": [{"name": c["name"], "contact": c.get("contact_number")} for c in custs[:8]]}
    if context_type == "festival":
        avail = await db.vehicles.find({"status": "available"}, {"_id": 0}).to_list(50)
        return {"available_stock": len(avail), "vehicles": [{"brand": v.get("brand"), "model": v.get("model"), "price": v.get("selling_price")} for v in avail[:10]]}
    if context_type == "vendor":
        vendors = await db.vendors.find({}, {"_id": 0}).to_list(20)
        return {"total_vendors": len(vendors), "vendors_with_due": sum(1 for _ in vendors)}
    return {}

# ── AI Assistant (Gemini-powered) ──────────────────────────────────────
class AIChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None

class AIVehicleInput(BaseModel):
    brand: str; model: str; year: int
    engine_cc: Optional[int] = None
    fuel_type: Optional[str] = "Petrol"
    condition: Optional[str] = "Good"
    ownership_number: Optional[int] = 1
    kilometer_run: Optional[int] = None
    purchase_price: Optional[float] = None

class AIPriceRequest(BaseModel):
    vehicle: AIVehicleInput

class AISuggestionsRequest(BaseModel):
    context_type: str
    additional_context: Optional[str] = None

MARKDOWN_NOTE = 'Format your reply as plain text with **bold** for emphasis and "- " for bullet points only — no headers, links, or tables.'

async def _ai_text(system: str, contents, max_tokens: int = 1024, json_mode: bool = False) -> str:
    if not ai_client:
        raise HTTPException(503, "AI Assistant is not configured. Set GEMINI_API_KEY on the server.")
    try:
        resp = await ai_client.aio.models.generate_content(
            model=AI_MODEL, contents=contents,
            config=genai_types.GenerateContentConfig(
                system_instruction=system, max_output_tokens=max_tokens,
                response_mime_type="application/json" if json_mode else None,
            ),
        )
    except genai_errors.APIError as e:
        # Previously unhandled — any Gemini-side error (rate limit, transient outage,
        # quota) crashed through as a bare 500 with no JSON body, which is why the
        # frontend fell back to a generic "Sorry, I couldn't connect" with no real
        # cause. Surfacing the actual code/message here lets the UI show something
        # the user can act on (e.g. "rate limited, try again shortly").
        logger.warning(f"Gemini API error {e.code}: {e.message}", exc_info=True)
        if e.code == 429:
            raise HTTPException(429, "The AI is getting a lot of requests right now (Gemini rate limit) — please wait a few seconds and try again.")
        raise HTTPException(502, f"AI Assistant couldn't reach Gemini right now ({e.message or f'error {e.code}'}). Please try again.")
    return resp.text or ""

# Builds a comprehensive, read-only snapshot of live business data for the AI assistant's
# context — recomputed fresh on every chat message so it can answer virtually any factual
# question (inventory, sales/dues, customers, vendors, parts, EMI) without a separate
# tool-calling round trip. Every collection is bulk-fetched once and aggregated in Python
# (no N+1 per-record queries), so this stays fast even as the business grows.
async def _build_ai_business_snapshot() -> str:
    all_vehicles = await db.vehicles.find({}, {"_id": 0}).to_list(3000)
    active_vehicles = [v for v in all_vehicles if v.get("status") != "sold"]
    sold_vehicles = [v for v in all_vehicles if v.get("status") == "sold"]
    active_ids = [v["id"] for v in active_vehicles]
    photo_ids = set(await db.vehicle_photos.distinct("vehicle_id", {"vehicle_id": {"$in": active_ids}}))

    by_status: dict = {}
    for v in active_vehicles:
        by_status[v.get("status", "?")] = by_status.get(v.get("status", "?"), 0) + 1
    avail = [v for v in active_vehicles if v.get("status") == "available"]
    no_photo = [v for v in active_vehicles if v["id"] not in photo_ids]
    no_price = [v for v in active_vehicles if not v.get("selling_price") and v.get("status") != "scrap"]

    def _vline(v):
        bits = [
            f"{v.get('brand')} {v.get('model')} {v.get('year')}", v.get("status", "?"),
            f"{v.get('kilometer_run') or '?'}km",
            f"Rs. {v['selling_price']}" if v.get("selling_price") else "no price set",
        ]
        if v.get("registration_number"): bits.append(f"reg {v['registration_number']}")
        if v["id"] not in photo_ids: bits.append("NO PHOTO")
        return "- " + " · ".join(bits)
    vehicle_lines = "\n".join(_vline(v) for v in active_vehicles[:250]) or "(none)"

    all_sales = await db.sales.find({}, {"_id": 0}).sort("sale_date", -1).to_list(3000)
    total_revenue = round(sum(_sale_revenue(s) for s in all_sales), 2)
    due_sales = [s for s in all_sales if s.get("due_amount", 0) > 0]
    total_due = round(sum(s.get("due_amount", 0) for s in all_sales), 2)
    today_iso = datetime.now(timezone.utc).date().isoformat()
    overdue_sales = [s for s in due_sales if s.get("due_date") and s.get("due_date") < today_iso]
    overdue_ids = {s["id"] for s in overdue_sales}
    due_lines = "\n".join(
        f"- {s.get('customer_name') or 'Walk-in'} · {s.get('vehicle_info')} · owes Rs. {s.get('due_amount')}"
        + (f" (OVERDUE, was due {s['due_date']})" if s["id"] in overdue_ids else (f" (due {s['due_date']})" if s.get("due_date") else ""))
        for s in due_sales[:100]
    ) or "(none)"

    customers = await db.customers.find({}, {"_id": 0}).to_list(3000)
    due_by_customer: dict = {}
    for s in all_sales:
        if s.get("customer_id") and s.get("due_amount", 0) > 0:
            due_by_customer[s["customer_id"]] = due_by_customer.get(s["customer_id"], 0) + s["due_amount"]
    customers_with_due = [
        f"- {c.get('name')} ({c.get('contact_number') or 'no phone'}) owes Rs. {round(due_by_customer[c['id']], 2)}"
        for c in customers if c.get("id") in due_by_customer
    ]
    customers_due_lines = "\n".join(customers_with_due[:100])
    if len(customers_with_due) > 100: customers_due_lines += f"\n(+{len(customers_with_due) - 100} more not listed)"

    vendors = await db.vendors.find({}, {"_id": 0}).to_list(500)
    all_parts = await db.spare_parts.find({}, {"_id": 0}).to_list(3000)
    all_vendor_payments = await db.vendor_payments.find({}, {"_id": 0}).to_list(3000)
    owed_by_vendor: dict = {}
    for v in all_vehicles:  # payable doesn't disappear once a vehicle sells
        vid = v.get("vendor_id") or (v.get("linked_contact_id") if v.get("linked_contact_type") == "vendor" else None)
        if vid: owed_by_vendor[vid] = owed_by_vendor.get(vid, 0) + v.get("purchase_price", 0)
    await _attach_bought_qty(all_parts)
    for p in all_parts:
        if p.get("vendor_id"):
            owed_by_vendor[p["vendor_id"]] = owed_by_vendor.get(p["vendor_id"], 0) + _parts_owed([p])
    paid_by_vendor: dict = {}
    for p in all_vendor_payments:
        paid_by_vendor[p["vendor_id"]] = paid_by_vendor.get(p["vendor_id"], 0) + p["amount"]
    vendors_with_due = []
    for v in vendors:
        due = max(0.0, owed_by_vendor.get(v["id"], 0) - paid_by_vendor.get(v["id"], 0))
        if due > 0: vendors_with_due.append(f"- {v.get('name')} ({v.get('phone') or 'no phone'}) — we owe Rs. {round(due, 2)}")
    vendor_due_lines = "\n".join(vendors_with_due[:100]) or "(none)"
    if len(vendors_with_due) > 100: vendor_due_lines += f"\n(+{len(vendors_with_due) - 100} more not listed)"

    low_stock = [p for p in all_parts if p.get("quantity", 0) <= p.get("min_stock_alert", 2)]
    low_stock_lines = "\n".join(
        f"- {p.get('name')} ({p.get('category') or '?'}): {p.get('quantity', 0)} left, alert at {p.get('min_stock_alert', 2)}"
        for p in low_stock[:80]
    ) or "(none)"

    emi_records = await db.emi_records.find({}, {"_id": 0}).to_list(1000)
    emi_payments = await db.emi_payments.find({}, {"_id": 0}).to_list(5000)
    paid_by_emi: dict = {}
    for p in emi_payments:
        paid_by_emi[p["emi_id"]] = paid_by_emi.get(p["emi_id"], 0) + p["amount"]
    for e in emi_records:
        e["remaining_balance"] = max(0, e.get("loan_amount", 0) - paid_by_emi.get(e["id"], 0))
    active_emis = [e for e in emi_records if e["remaining_balance"] > 0]
    emi_receivable = round(sum(e["remaining_balance"] for e in active_emis), 2)

    return f"""=== LIVE BUSINESS DATA (fetched fresh for this message — answer directly from this, never say you lack backend access) ===

INVENTORY — {len(active_vehicles)} active vehicles ({', '.join(f'{k}: {n}' for k, n in by_status.items()) or 'none'}), {len(sold_vehicles)} sold historically.
{len(avail)} currently listed available for sale. {len(no_photo)} have NO photo uploaded. {len(no_price)} have no selling price set.
Vehicle list:
{vehicle_lines}

SALES — {len(all_sales)} total sales, Rs. {total_revenue} total revenue.
{len(due_sales)} sale(s) have an outstanding due, Rs. {total_due} total due, {len(overdue_sales)} of those are overdue.
Sales with dues:
{due_lines}

CUSTOMERS — {len(customers)} total. {len(customers_with_due)} currently owe money:
{customers_due_lines or '(none)'}

VENDORS — {len(vendors)} total. We currently owe {len(vendors_with_due)} of them money:
{vendor_due_lines}

SPARE PARTS — {len(all_parts)} parts tracked. {len(low_stock)} at or below their low-stock threshold:
{low_stock_lines}

EMI / FINANCING — {len(emi_records)} plans total, {len(active_emis)} still active, Rs. {emi_receivable} still receivable.
=== END LIVE DATA ==="""

@api_router.post("/ai/chatbot")
async def ai_chatbot(req: AIChatRequest, cu: dict = Depends(admin_only)):
    session_id = req.session_id or str(uuid.uuid4())
    session = await db.ai_chat_sessions.find_one({"id": session_id}, {"_id": 0})
    history = session["messages"] if session else []  # stored as [{"role": "user"|"assistant", "text": "..."}]

    settings = await db.settings.find_one({}, {"_id": 0}) or {}
    business_snapshot = await _build_ai_business_snapshot()

    system = (
        f"You are the AI assistant for {settings.get('business_name', 'this dealership')}, "
        "a used motorbike/scooter dealership in Nepal. You're used both internally by dealership staff "
        "(who can ask about anything in the live data below — inventory, photos, prices, sales, dues, "
        "customers, vendors, parts stock, EMI) and to answer prospective-customer questions about "
        "available vehicles, prices, and financing. Prices are in NPR. Be warm, concise, and helpful, "
        "and answer directly from the data given — never claim you lack backend access, it's provided "
        "below. If something genuinely isn't in the data, say so honestly rather than guessing. "
        "Politely decline only requests entirely unrelated to this dealership (e.g. general trivia, "
        "coding help, other businesses).\n\n"
        f"{business_snapshot}\n\n{MARKDOWN_NOTE}"
    )
    messages = history + [{"role": "user", "text": req.message}]
    # Gemini's role name for assistant turns is "model", not "assistant".
    contents = [
        genai_types.Content(role="model" if m["role"] == "assistant" else "user", parts=[genai_types.Part.from_text(text=m["text"])])
        for m in messages
    ]
    # Higher cap than the other AI endpoints — with full business-data access, replies can
    # legitimately need to enumerate dozens of vehicles/customers/parts, and the default
    # 1024 was cutting long list answers off mid-sentence.
    reply = await _ai_text(system, contents, max_tokens=4096)
    messages.append({"role": "assistant", "text": reply})

    await db.ai_chat_sessions.update_one(
        {"id": session_id},
        {"$set": {"messages": messages[-20:], "updated_at": datetime.now(timezone.utc).isoformat()}},
        upsert=True,
    )
    return {"reply": reply, "session_id": session_id}

@api_router.post("/ai/price-suggestion")
async def ai_price_suggestion(req: AIPriceRequest, cu: dict = Depends(admin_only)):
    v = req.vehicle
    similar = await db.vehicles.find(
        {"status": "sold", "brand": {"$regex": f"^{v.brand}$", "$options": "i"}, "model": {"$regex": f"^{v.model}$", "$options": "i"}},
        {"_id": 0, "year": 1, "selling_price": 1, "kilometer_run": 1, "condition": 1, "sold_date": 1},
    ).sort("sold_date", -1).to_list(10)

    history_lines = "\n".join(
        f"- {s.get('year')} · {s.get('kilometer_run') or '?'}km · {s.get('condition') or '?'} condition · sold for Rs. {s.get('selling_price')}"
        for s in similar
    ) or "No sold-history records for this brand/model in this dealership."

    system = (
        "You are a pricing analyst for a Nepali used-motorbike dealership. Recommend a selling price range in NPR "
        "for the vehicle described, reasoning from the sold-history comparables given and the general Nepal used-bike market. "
        f"{MARKDOWN_NOTE}"
    )
    # ownership_number > 90 encodes a transcript (bluebook lost/damaged, duplicate copy
    # issued): TRANSCRIPT_BASE(90) + issue count — mirrors TRANSCRIPT_BASE in helpers.js.
    def _ordinal(n): return f"{n}{'st' if n == 1 else 'nd' if n == 2 else 'rd' if n == 3 else 'th'}"
    ownership_desc = f"on its {_ordinal(v.ownership_number - 90)} transcript bluebook (original lost/damaged)" if v.ownership_number > 90 \
        else f"{_ordinal(v.ownership_number)} owner"
    prompt = (
        f"Vehicle to price: {v.brand} {v.model} {v.year}, {v.engine_cc or '?'}cc {v.fuel_type}, "
        f"{ownership_desc}, {v.kilometer_run or '?'}km, "
        f"condition: {v.condition}, purchase price: Rs. {v.purchase_price or 'unknown'}.\n\n"
        f"Similar sold vehicles from this dealership's history:\n{history_lines}\n\n"
        "Give a recommended selling price range and a brief justification."
    )
    suggestion = await _ai_text(system, prompt)
    return {"suggestion": suggestion, "sold_history_count": len(similar)}

# ── Share portal: social-media captions ───────────────────────────────
class ShareCaptionRequest(BaseModel):
    vehicle_ids: List[str] = Field(..., min_length=1, max_length=20)
    style: str = Field("facebook_sales", max_length=40)
    language: str = Field("english", max_length=40)
    extra: Optional[str] = Field(None, max_length=500)

SHARE_STYLES = {
    "facebook_sales": "an eye-catching Facebook Marketplace-style sales post: attention-grabbing headline, short bullet list of the key specs, a clear call to action",
    "short": "a short, punchy post of 3-4 lines, suitable for an Instagram or WhatsApp status",
    "detailed": "a detailed, trustworthy post that walks through condition, ownership, documents and why it is a good buy",
    "friendly": "a warm, conversational post, like a salesperson recommending the vehicle to a friend",
}
SHARE_LANGUAGES = {
    "english": "English",
    "nepali": "Nepali (Devanagari script)",
    "mixed": "a natural mix of Nepali (Roman script) and English, the way Nepali dealers write on Facebook",
}

@api_router.get("/share/profile")
async def share_profile(cu: dict = Depends(require("vehicles", "view"))):
    """Business name / phone / address for the Share page. /settings itself is admin-only, but
    every role that can open Share needs these to sign off a post. `storefront_url` lets the
    page link each caption to the vehicle's public page (whose Open Graph tags give Facebook
    and WhatsApp a photo card); only the company that owns the storefront has such pages."""
    s = await db.settings.find_one({}, {"_id": 0}) or {}
    out = {k: s.get(k) for k in ("business_name", "contact_phone", "address")}
    out["storefront_url"] = STOREFRONT_URL if cu.get("company_id") == await _default_company_id() else None
    return out

def _client_base(request: Request) -> str:
    """scheme://host as the client sees it (see _public_photo_url for why request.base_url isn't used)."""
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{scheme}://{host}"

def _share_sig(vid: str, show_price: str) -> str:
    # Keyed off JWT_SECRET but through a different derived key, so a share link can never be
    # replayed as (or confused with) a login token.
    key = hashlib.sha256(f"{JWT_SECRET}:share".encode()).digest()
    return hmac.new(key, f"{vid}:{show_price}".encode(), hashlib.sha256).hexdigest()[:20]

@api_router.get("/share/link/{vid}")
async def share_link(vid: str, request: Request, cu: dict = Depends(require("vehicles", "view"))):
    """Public link to a vehicle's share page. Facebook's share dialog only takes a URL and builds
    the post preview (photo, title, description) from that page's Open Graph tags, so each
    vehicle needs a public page. The link is signed so the price flag can't be flipped by
    editing the URL (roles without pricing access get a price-free page)."""
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0, "id": 1})
    if not v: raise HTTPException(404, "Vehicle not found")
    p = "0" if cu.get("role") == "parts_supervisor" else "1"
    return {"url": f"{_client_base(request)}/api/public/share/{vid}?p={p}&s={_share_sig(vid, p)}"}

@api_router.get("/public/share/{vid}", response_class=HTMLResponse)
async def public_share_page(vid: str, request: Request, p: str = "0", s: str = ""):
    """The page Facebook (or anyone with the link) opens. Unauthenticated and unscoped, looked
    up by the vehicle's unguessable id like get_vehicle_qr; shows only the customer-facing
    allowlist from _public_vehicle_fields, and only while the vehicle is still available."""
    if p not in ("0", "1") or not hmac.compare_digest(s, _share_sig(vid, p)):
        raise HTTPException(404, "Not found")
    v = await db.vehicles.find_one({"id": vid, "status": "available"}, {"_id": 0})
    if not v: raise HTTPException(404, "This vehicle is no longer available")
    await portal_bridge.enforce_feature(request.url.path, v.get("company_id"))
    st = await db.settings.find_one({"company_id": v.get("company_id")}, {"_id": 0}) or {}
    photos = await db.vehicle_photos.find({"vehicle_id": vid}, {"_id": 0, "id": 1, "uploaded_at": 1}).sort(PHOTO_ORDER).to_list(20)
    base = _client_base(request)
    photo_urls = [f"{base}/api/vehicle-photos/{ph['id']}/file" for ph in photos]
    f = _public_vehicle_fields(v)
    price = f"NPR {int(f['price']):,}" if p == "1" and f.get("price") else None
    e = html.escape
    specs = [x for x in (
        f.get("year") and str(f["year"]),
        f.get("kilometer_run") is not None and f"{int(f['kilometer_run']):,} km",
        f.get("engine_cc") and f"{f['engine_cc']}cc",
        f.get("fuel_type"), f.get("color"),
        f.get("ownership_number") and (f"Owner #{f['ownership_number']}" if f["ownership_number"] <= 90 else "Transcript"),
        f.get("condition"),
    ) if x]
    contact = " · ".join(x for x in (st.get("business_name"), st.get("contact_phone")) if x)
    title = f["title"] + (f" - {price}" if price else "")
    desc = " · ".join(specs + ([contact] if contact else []))
    page_url = str(request.url)
    og = [("og:type", "website"), ("og:title", title), ("og:description", desc), ("og:url", page_url)]
    if photo_urls: og.append(("og:image", photo_urls[0]))
    meta = "".join(f'<meta property="{k}" content="{e(val)}">' for k, val in og)
    gallery = "".join(f'<img src="{e(u)}" alt="">' for u in photo_urls)
    body = (
        f"<h1>{e(f['title'])}</h1>" + (f'<p class="price">{e(price)}</p>' if price else "")
        + f"<p>{e(' · '.join(specs))}</p>" + (f'<p class="contact">{e(contact)}</p>' if contact else "")
        + (f"<p>{e(st['address'])}</p>" if st.get("address") else "") + gallery
    )
    return HTMLResponse(
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{e(title)}</title>{meta}"
        "<style>body{font-family:system-ui,sans-serif;max-width:640px;margin:0 auto;padding:16px;color:#0f172a}"
        "img{width:100%;border-radius:12px;margin:8px 0}.price{font-size:1.5rem;font-weight:700;color:#15803d}"
        ".contact{font-weight:600}</style></head><body>" + body + "</body></html>",
        headers={"Cache-Control": "public, max-age=300"},
    )

@api_router.post("/share/captions")
async def share_captions(req: ShareCaptionRequest, cu: dict = Depends(require("vehicles", "view"))):
    """AI-written social-media captions, one per vehicle. Only an allowlist of customer-facing
    fields ever reaches the model (same spirit as _public_vehicle_fields) -- never purchase
    price, vendor, chassis/engine numbers or notes -- and selling price is dropped for roles
    that aren't allowed to see pricing."""
    style = SHARE_STYLES.get(req.style)
    language = SHARE_LANGUAGES.get(req.language)
    if not style or not language:
        raise HTTPException(400, "Unknown caption style or language")
    ids = list(dict.fromkeys(req.vehicle_ids))
    vehicles = await db.vehicles.find({"id": {"$in": ids}}, {"_id": 0}).to_list(len(ids))
    if not vehicles:
        raise HTTPException(404, "No matching vehicles")
    role = cu.get("role", "admin")
    s = await db.settings.find_one({}, {"_id": 0}) or {}
    facts = []
    for v in vehicles:
        v = _hide_financials_for_role(dict(v), role)
        item = _public_vehicle_fields(v)
        item["bluebook"] = v.get("bluebook_status")
        item["tax_clearance"] = v.get("tax_clearance_status")
        item["insurance"] = v.get("insurance_status")
        if not v.get("selling_price"):
            item.pop("price", None)
        facts.append({k: val for k, val in item.items() if val not in (None, "", [])
                      and k not in ("status", "created_at")})
    contact = {k: s.get(k) for k in ("business_name", "contact_phone", "address") if s.get(k)}
    system = (
        "You write social-media posts for a used-vehicle dealership in Nepal. "
        f"Write each post as {style}, in {language}. Use a few fitting emojis and relevant hashtags. "
        "Highlight what a buyer cares about most: price, year, kilometres run, ownership (a bluebook/ownership "
        "number above 90 means a transcript copy; mention it plainly if relevant), engine, condition, and document "
        "status (only claim a document is clear when its value is 'ok'; never mention pending or missing ones). "
        "Use ONLY the facts given; never invent specs, prices, offers or warranties. If no price is given, say to "
        "call for price. Finish with the dealership's contact details when provided. Prices are in NPR. "
        "Reply with JSON only: {\"captions\": [{\"id\": \"<vehicle id>\", \"caption\": \"<post text>\"}]}, "
        "one entry per vehicle, with the same ids as given."
    )
    prompt = f"Dealership contact: {json.dumps(contact, ensure_ascii=False)}\nVehicles: {json.dumps(facts, ensure_ascii=False)}"
    if req.extra:
        prompt += f"\nExtra instructions from the dealer: {req.extra}"
    raw = await _ai_text(system, prompt, max_tokens=800 * len(vehicles) + 400, json_mode=True)
    try:
        items = json.loads(raw)["captions"]
        out = {i["id"]: i["caption"] for i in items if i.get("id") in ids and isinstance(i.get("caption"), str)}
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "The AI returned an unreadable reply. Please try again.")
    if not out:
        raise HTTPException(502, "The AI returned no captions. Please try again.")
    return {"captions": out}

# ── FACEBOOK PAGE POSTING ───────────────────────────────────────────────
# Lets the Share tab publish photos + caption straight to the company's Facebook Page from any
# device -- desktop browsers and the Android app's WebView can't hand photo files to the
# Facebook app the way a phone's share sheet can. Facebook only allows this for Pages (never
# personal profiles, groups or Marketplace). Optional like Resend: with FB_APP_ID/FB_APP_SECRET
# unset the Share tab just doesn't offer it. The Page token lives in its own table, never in
# settings -- settings rows get dumped into AI prompts and the public storefront.
FB_APP_ID = os.environ.get("FB_APP_ID")
FB_APP_SECRET = os.environ.get("FB_APP_SECRET")
FB_GRAPH = "https://graph.facebook.com/v23.0"
# Goes through the frontend's /api rewrite to this backend (see vercel.json), so it needs no
# separate backend URL. Must exactly match a Valid OAuth Redirect URI in the Meta app.
FB_REDIRECT_URI = os.environ.get("FB_REDIRECT_URI") or f"{FRONTEND_URL}/api/facebook/callback"
FB_SCOPES = "pages_show_list,pages_manage_posts,pages_read_engagement"
# Pages waiting for the admin to pick one after connecting an account that manages several.
# In-memory is fine: single worker, and an entry only lives for the few seconds of the pick.
_FB_PENDING: dict = {}

class FacebookPageSelect(BaseModel):
    nonce: str = Field(..., max_length=64)
    page_id: str = Field(..., max_length=64)

class FacebookPostRequest(BaseModel):
    vehicle_id: str = Field(..., max_length=64)
    message: str = Field(..., min_length=1, max_length=5000)

def _fb_error(resp: httpx.Response, action: str) -> HTTPException:
    try:
        err = resp.json().get("error", {})
    except ValueError:
        err = {}
    logger.warning("Facebook %s failed: %s %s", action, resp.status_code, err or resp.text[:300])
    if err.get("code") in (102, 190, 200, 10):
        return HTTPException(400, "Facebook connection expired or lost permission. Reconnect the Page on the Share tab.")
    return HTTPException(502, f"Facebook couldn't {action}: {err.get('message') or 'unknown error'}")

async def _fb_save_page(page: dict, username: Optional[str]):
    await db.facebook_pages.delete_many({})
    await db.facebook_pages.insert_one({
        "id": str(uuid.uuid4()), "page_id": page["id"], "page_name": page["name"],
        "access_token": page["access_token"], "connected_by": username,
        "connected_at": datetime.now(timezone.utc).isoformat()})

@api_router.get("/facebook/status")
async def facebook_status(cu: dict = Depends(require("vehicles", "view"))):
    page = await db.facebook_pages.find_one({}, {"_id": 0, "page_id": 1, "page_name": 1})
    return {"configured": bool(FB_APP_ID and FB_APP_SECRET), "page": page}

@api_router.get("/facebook/connect")
async def facebook_connect(cu: dict = Depends(admin_only)):
    if not (FB_APP_ID and FB_APP_SECRET):
        raise HTTPException(400, "Facebook posting isn't set up on the server yet")
    state = jwt.encode({"purpose": "fb_connect", "company_id": cu["company_id"], "username": cu.get("username"),
                        "exp": datetime.now(timezone.utc) + timedelta(minutes=15)}, JWT_SECRET, algorithm="HS256")
    q = httpx.QueryParams({"client_id": FB_APP_ID, "redirect_uri": FB_REDIRECT_URI, "state": state,
                           "scope": FB_SCOPES, "response_type": "code"})
    return {"url": f"https://www.facebook.com/v23.0/dialog/oauth?{q}"}

@api_router.get("/facebook/callback")
async def facebook_callback(state: str = "", code: str = "", error: str = ""):
    """Facebook redirects the browser here after the admin approves (or cancels). A redirect
    carries no bearer token, so the signed state carries the company instead."""
    def back(result: str):
        return RedirectResponse(f"{FRONTEND_URL}/share?fb={result}")
    try:
        st = jwt.decode(state, JWT_SECRET, algorithms=["HS256"])
        if st.get("purpose") != "fb_connect":
            raise jwt.InvalidTokenError()
    except jwt.InvalidTokenError:
        return back("expired")
    if error or not code:
        return back("cancelled")
    current_company_id.set(st["company_id"])
    try:
        await portal_bridge.enforce_feature("/facebook/callback", st["company_id"])
    except HTTPException:
        return back("disabled")
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.get(f"{FB_GRAPH}/oauth/access_token", params={
                "client_id": FB_APP_ID, "client_secret": FB_APP_SECRET, "redirect_uri": FB_REDIRECT_URI, "code": code})
            if r.status_code >= 400: raise _fb_error(r, "connect")
            # Page tokens fetched with a long-lived user token never expire, so exchange first.
            r = await http.get(f"{FB_GRAPH}/oauth/access_token", params={
                "grant_type": "fb_exchange_token", "client_id": FB_APP_ID, "client_secret": FB_APP_SECRET,
                "fb_exchange_token": r.json()["access_token"]})
            if r.status_code >= 400: raise _fb_error(r, "connect")
            r = await http.get(f"{FB_GRAPH}/me/accounts", params={
                "fields": "id,name,access_token,tasks", "limit": 100, "access_token": r.json()["access_token"]})
            if r.status_code >= 400: raise _fb_error(r, "list your Pages")
    except (HTTPException, httpx.HTTPError):
        return back("failed")
    pages = [p for p in r.json().get("data", []) if "CREATE_CONTENT" in (p.get("tasks") or ["CREATE_CONTENT"])]
    if not pages:
        return back("nopages")
    if len(pages) == 1:
        await _fb_save_page(pages[0], st.get("username"))
        return back("connected")
    nonce = secrets.token_urlsafe(16)
    _FB_PENDING[nonce] = {"company_id": st["company_id"], "username": st.get("username"), "pages": pages,
                          "expires": datetime.now(timezone.utc) + timedelta(minutes=15)}
    return back(f"pick&nonce={nonce}")

def _fb_pending(nonce: str, cu: dict) -> dict:
    now = datetime.now(timezone.utc)
    for k in [k for k, v in _FB_PENDING.items() if v["expires"] < now]:
        _FB_PENDING.pop(k, None)
    p = _FB_PENDING.get(nonce)
    if not p or p["company_id"] != cu.get("company_id"):
        raise HTTPException(404, "That Facebook sign-in expired. Connect again.")
    return p

@api_router.get("/facebook/pending/{nonce}")
async def facebook_pending(nonce: str, cu: dict = Depends(admin_only)):
    return [{"id": p["id"], "name": p["name"]} for p in _fb_pending(nonce, cu)["pages"]]

@api_router.post("/facebook/select")
async def facebook_select(req: FacebookPageSelect, cu: dict = Depends(admin_only)):
    pending = _fb_pending(req.nonce, cu)
    page = next((p for p in pending["pages"] if p["id"] == req.page_id), None)
    if not page:
        raise HTTPException(404, "Page not found")
    await _fb_save_page(page, pending["username"])
    _FB_PENDING.pop(req.nonce, None)
    return {"page_id": page["id"], "page_name": page["name"]}

@api_router.delete("/facebook/page")
async def facebook_disconnect(cu: dict = Depends(admin_only)):
    await db.facebook_pages.delete_many({})
    return {"message": "Disconnected"}

@api_router.post("/facebook/post")
async def facebook_post(req: FacebookPostRequest, cu: dict = Depends(require("vehicle_photos", "create"))):
    """Publishes one vehicle as a single Page post: its photos (up to 10, in gallery order)
    uploaded unpublished, then attached to one feed post carrying the caption."""
    page = await db.facebook_pages.find_one({}, {"_id": 0})
    if not page:
        raise HTTPException(400, "No Facebook Page connected")
    if not await db.vehicles.find_one({"id": req.vehicle_id}, {"_id": 0, "id": 1}):
        raise HTTPException(404, "Vehicle not found")
    photos = await db.vehicle_photos.find({"vehicle_id": req.vehicle_id}, {"_id": 0, "id": 1}).sort(PHOTO_ORDER).to_list(10)
    token, pid = page["access_token"], page["page_id"]
    try:
        async with httpx.AsyncClient(timeout=120) as http:
            async def upload(photo_id):
                content, ctype = await _get_photo_bytes({"id": photo_id})
                r = await http.post(f"{FB_GRAPH}/{pid}/photos", data={"published": "false", "access_token": token},
                                    files={"source": (f"{photo_id}.jpg", content, ctype)})
                if r.status_code >= 400: raise _fb_error(r, "upload a photo")
                return r.json()["id"]
            media = await asyncio.gather(*(upload(p["id"]) for p in photos))
            data = {"message": req.message, "access_token": token}
            for i, m in enumerate(media):
                data[f"attached_media[{i}]"] = json.dumps({"media_fbid": m})
            r = await http.post(f"{FB_GRAPH}/{pid}/feed", data=data)
            if r.status_code >= 400: raise _fb_error(r, "publish the post")
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach Facebook. Please try again.")
    post_id = r.json()["id"]
    return {"post_id": post_id, "url": f"https://www.facebook.com/{post_id}", "photos": len(media),
            "page_name": page["page_name"]}

@api_router.get("/ai/festival-intelligence")
async def ai_festival_intelligence(cu: dict = Depends(admin_only)):
    avail = await db.vehicles.find({"status": "available"}, {"_id": 0, "brand": 1}).to_list(1000)
    stock_snapshot: dict = {}
    for v in avail:
        b = v.get("brand") or "Other"
        stock_snapshot[b] = stock_snapshot.get(b, 0) + 1

    today = datetime.now(timezone.utc).date().isoformat()
    system = (
        "You are a business intelligence advisor for a Nepali used-motorbike dealership. Nepali festivals "
        "(Dashain, Tihar, etc.) fall on the lunar Bikram Sambat calendar and shift each Gregorian year — give "
        f"approximate timing and say so explicitly rather than exact dates. {MARKDOWN_NOTE}"
    )
    prompt = (
        f"Today's date: {today}. Current available stock by brand: {json.dumps(stock_snapshot)}.\n\n"
        "Identify the nearest major upcoming Nepali festival(s) and give stock and pricing strategy advice for "
        "a used-bike dealership heading into that season — which brands/segments to push, and any pricing moves."
    )
    intelligence = await _ai_text(system, prompt)
    return {"intelligence": intelligence, "stock_snapshot": stock_snapshot}

@api_router.post("/ai/suggestions")
async def ai_suggestions(req: AISuggestionsRequest, cu: dict = Depends(admin_only)):
    context = await _build_suggestions_context(req.context_type)
    system = (
        "You are a business advisor for a Nepali used-motorbike dealership. Give concrete, actionable "
        f"recommendations grounded only in the data provided — do not invent numbers not given. {MARKDOWN_NOTE}"
    )
    prompt = f"Context ({req.context_type}): {json.dumps(context)}\n"
    if req.additional_context:
        prompt += f"\nAdditional note from the owner: {req.additional_context}\n"
    prompt += "\nGive your recommendations."
    suggestions = await _ai_text(system, prompt)
    return {"suggestions": suggestions}


class LoginRequest(BaseModel):
    username: str; password: str

class RegisterRequest(BaseModel):
    # Same reasoning as SignUpRequest.email: stored in the `username` column, so this only
    # affects newly-created accounts -- existing plain-username staff accounts are unaffected.
    email: EmailStr; password: str = Field(min_length=8); name: str
    role: str = "sales_staff"

class SignUpRequest(BaseModel):
    # Email, not a free-text username: email is naturally globally unique (unlike everyone
    # wanting "admin"), and is what a real password-reset flow needs to send a link to.
    # Stored in the same `username` column existing accounts already use (plain usernames
    # like "admin" keep logging in unchanged) -- this only changes what NEW signups collect.
    name: str; company_name: str
    email: EmailStr; password: str = Field(min_length=8)

class ChangePasswordRequest(BaseModel):
    current_password: str; new_password: str = Field(min_length=8)

class ResendVerificationRequest(BaseModel):
    email: EmailStr

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str; new_password: str = Field(min_length=8)

class UserUpdate(BaseModel):
    name: str; role: str
    password: Optional[str] = Field(default=None, min_length=8)

class VehicleCreate(BaseModel):
    brand: str; model: str
    variant: Optional[str] = None
    year: int; engine_cc: int
    fuel_type: str = "Petrol"
    vehicle_type: str = "bike"  # "bike" | "scooter" — drives hamroauto.com.np's type filter
    ownership_number: Optional[int] = None  # may not be known yet at initial stock entry (bluebook not on hand) — filled in later via edit
    chassis_number: Optional[str] = None
    engine_number: Optional[str] = None
    kilometer_run: Optional[int] = None
    condition: str = "Good"
    condition_rating: int = 7
    color: Optional[str] = None
    registration_number: str
    # Required for every role except social_media (enforced in create_vehicle), which adds
    # stock with basic details only and leaves purchase info for an admin to fill in later.
    purchase_price: Optional[float] = None
    accessories_cost: float = 0
    purchase_date: Optional[str] = None
    purchase_source: Optional[str] = None
    vendor_id: Optional[str] = None
    purchase_from: Optional[str] = None
    # Optional link to an existing/newly-created Customer or Vendor record, independent of
    # vendor_id/purchase_from above — lets stock entry reference a customer (e.g. a trade-in
    # / exchange source) as well as a vendor, picked via the Customer/Vendor combobox on the form.
    linked_contact_type: Optional[str] = None  # "customer" | "vendor"
    linked_contact_id: Optional[str] = None
    linked_contact_name: Optional[str] = None
    selling_price: Optional[float] = None
    minimum_selling_price: Optional[float] = None
    notes: Optional[str] = None
    status: str = "available"
    bluebook_status: str = "pending"
    insurance_status: str = "pending"
    tax_clearance_status: str = "pending"
    transfer_status: str = "pending"
    ownership_termination_status: str = "pending"
    # Post-sale name-transfer to the buyer, tracked on the Sold Stock screens. Deliberately
    # separate from transfer_status above (which is the transfer-paperwork doc status while
    # the vehicle is still in inventory) — different thing, different lifecycle stage.
    ownership_transfer_status: str = "pending"
    # Post-sale sanakhat (ownership verification) — "pending" or "done", tracked from the
    # Sales list. Its cost is entered on the sale, as "Sanakhat" / "Re-Sanakhat" extra_expenses lines.
    sanakhat_status: str = "pending"
    # Sanaakhat (ownership termination) — the date it reaches the shop, set by hand, and what it cost.
    sanakhat_date: Optional[str] = None; sanakhat_cost: Optional[float] = None
    # Part of purchase_price still owed to the seller (purchase not paid in full at once).
    purchase_due: Optional[float] = None
    # Which of the shop's stores the vehicle stands in ("Store 1", "Store 2"); empty when not set.
    store: Optional[str] = Field(None, max_length=50)
    # True once the user has confirmed, via the duplicate-registration prompt, that reusing a
    # sold/scrapped vehicle's plate on this new record is intentional (a buyback/trade-in) and
    # not a fat-fingered re-entry of the same vehicle. Never persisted — see create_vehicle.
    confirm_reused_registration: bool = False

class VehicleUpdate(BaseModel):
    brand: Optional[str] = None; model: Optional[str] = None
    variant: Optional[str] = None; year: Optional[int] = None
    engine_cc: Optional[int] = None; fuel_type: Optional[str] = None
    vehicle_type: Optional[str] = None
    ownership_number: Optional[int] = None
    chassis_number: Optional[str] = None; engine_number: Optional[str] = None
    kilometer_run: Optional[int] = None
    condition: Optional[str] = None; condition_rating: Optional[int] = None
    color: Optional[str] = None; registration_number: Optional[str] = None
    purchase_price: Optional[float] = None; accessories_cost: Optional[float] = None
    purchase_date: Optional[str] = None; purchase_source: Optional[str] = None
    vendor_id: Optional[str] = None; purchase_from: Optional[str] = None
    linked_contact_type: Optional[str] = None; linked_contact_id: Optional[str] = None
    linked_contact_name: Optional[str] = None
    selling_price: Optional[float] = None; minimum_selling_price: Optional[float] = None
    notes: Optional[str] = None; status: Optional[str] = None
    sold_date: Optional[str] = None; customer_id: Optional[str] = None
    salesperson_id: Optional[str] = None; salesperson_name: Optional[str] = None
    discount: Optional[float] = None
    bluebook_status: Optional[str] = None; insurance_status: Optional[str] = None
    tax_clearance_status: Optional[str] = None; transfer_status: Optional[str] = None
    ownership_termination_status: Optional[str] = None
    ownership_transfer_status: Optional[str] = None
    sanakhat_status: Optional[Literal["pending", "done"]] = None
    sanakhat_date: Optional[str] = None; sanakhat_cost: Optional[float] = None
    purchase_due: Optional[float] = None
    store: Optional[str] = Field(None, max_length=50)
    confirm_reused_registration: bool = False

class VehicleStatusUpdate(BaseModel):
    status: str

class VehicleReturnRequest(BaseModel):
    refund_amount: float  # NPR amount of the sale's total_amount handed back to the customer, after condition assessment
    new_status: str = "available"  # where the vehicle re-enters stock: available / unlisted / reserved / scrap / in_repair
    notes: Optional[str] = None

class ExpenseCreate(BaseModel):
    vehicle_id: str; category: str; amount: float
    description: Optional[str] = None; date: Optional[str] = None

class JobCardCreate(BaseModel):
    vehicle_id: Optional[str] = None; is_external: bool = False
    # Only used when is_external is True — a walk-in repair vehicle we don't own,
    # so there's no inventory record to pull these from.
    vehicle_brand: Optional[str] = None; vehicle_model: Optional[str] = None
    vehicle_year: Optional[int] = None; registration_number: Optional[str] = None
    customer_name: Optional[str] = None; customer_contact: Optional[str] = None
    work_description: str
    mechanic_id: Optional[str] = None; mechanic_name: str
    estimated_cost: float = 0; notes: Optional[str] = None
    # Sanakhat / re-sanakhat aren't job card work — they're entered on the sale as extra expenses.
    coupon_no: int; job_date: str
    parts: List[dict] = []

class JobCardUpdate(BaseModel):
    work_description: Optional[str] = None; mechanic_name: Optional[str] = None
    estimated_cost: Optional[float] = None; actual_cost: Optional[float] = None
    status: Optional[str] = None; notes: Optional[str] = None
    parts: Optional[List[dict]] = None

class PartStockOut(BaseModel):
    quantity: int
    reason: str  # Sale | Used in Job Card | Damaged | Return
    date: Optional[str] = None
    job_id: Optional[str] = None
    notes: Optional[str] = None

class BookingCreate(BaseModel):
    vehicle_id: str
    customer_id: str
    booking_amount: float = 0  # deposit taken now (0 until it is entered); counted as the sale's advance payment on conversion
    payment_method: str = "Cash"
    booking_date: Optional[str] = None
    expected_sale_date: Optional[str] = None
    agreed_price: Optional[float] = None
    notes: Optional[str] = None

class BookingUpdate(BaseModel):
    vehicle_id: Optional[str] = None
    customer_id: Optional[str] = None
    booking_amount: Optional[float] = None
    payment_method: Optional[str] = None
    booking_date: Optional[str] = None
    expected_sale_date: Optional[str] = None
    agreed_price: Optional[float] = None
    notes: Optional[str] = None

class BookingCancel(BaseModel):
    refund_amount: float  # handed back to the customer; the rest of the deposit is retained
    notes: Optional[str] = None

# Generic stock items for shops that sell things, not vehicles (Prompt 4). One row per product with a count in `quantity`;
# an item with a serial_number is a single unit. Vehicles keep their own table untouched.
ITEMS_DDL = """CREATE TABLE IF NOT EXISTS items (
  id VARCHAR(36) NOT NULL PRIMARY KEY,
  company_id VARCHAR(36) NOT NULL,
  INDEX idx_items_company_id (company_id),
  name VARCHAR(255),
  sku VARCHAR(100),
  category VARCHAR(100),
  serial_number VARCHAR(100),
  cost DOUBLE,
  price DOUBLE,
  quantity INT,
  status VARCHAR(20) DEFAULT 'available',
  notes TEXT,
  vendor_id VARCHAR(36),
  created_by VARCHAR(100),
  created_at VARCHAR(40),
  updated_at VARCHAR(40),
  INDEX idx_items_status (status),
  INDEX idx_items_sku (sku),
  CONSTRAINT fk_items_vendor FOREIGN KEY (vendor_id) REFERENCES vendors(id) ON DELETE SET NULL,
  CONSTRAINT fk_items_company FOREIGN KEY (company_id) REFERENCES companies(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

BOOKINGS_DDL = """CREATE TABLE IF NOT EXISTS bookings (
  id VARCHAR(36) NOT NULL PRIMARY KEY,
  company_id VARCHAR(36) NOT NULL,
  vehicle_id VARCHAR(36),
  customer_id VARCHAR(36),
  receipt_no INT,
  booking_amount DOUBLE,
  payment_method VARCHAR(50),
  booking_date VARCHAR(20),
  expected_sale_date VARCHAR(20),
  agreed_price DOUBLE,
  status VARCHAR(20) DEFAULT 'active',
  notes TEXT,
  sale_id VARCHAR(36),
  cancelled_at VARCHAR(40),
  refund_amount DOUBLE,
  retained_amount DOUBLE,
  cancel_notes TEXT,
  created_by VARCHAR(100),
  created_at VARCHAR(40),
  updated_at VARCHAR(40),
  INDEX idx_bookings_company_id (company_id),
  INDEX idx_bookings_vehicle_id (vehicle_id),
  INDEX idx_bookings_status (status),
  CONSTRAINT fk_bookings_vehicle FOREIGN KEY (vehicle_id) REFERENCES vehicles(id) ON DELETE CASCADE,
  CONSTRAINT fk_bookings_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL,
  CONSTRAINT fk_bookings_company FOREIGN KEY (company_id) REFERENCES companies(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

class SaleCreate(BaseModel):
    vehicle_id: str
    booking_id: Optional[str] = None  # set when this sale completes a booking
    customer_id: Optional[str] = None
    sale_price: float
    extra_expenses: List[dict] = []  # [{name: str, amount: float}]
    payment_method: str = "Cash"
    paid_cash: float = 0
    paid_bank: float = 0
    advance_payment: float = 0  # booking / token amount, counted toward what's paid
    due_amount: Optional[float] = None  # explicit override; None → auto (grand total − paid)
    due_date: Optional[str] = None
    sale_date: Optional[str] = None
    ownership_transfer_date: Optional[str] = None  # BS date the vehicle "passes" to the buyer's name
    notes: Optional[str] = None
    # Sale-deed witness block — all four optional.
    witness_name: Optional[str] = None
    witness_address: Optional[str] = None
    witness_phone: Optional[str] = None
    witness_id_number: Optional[str] = None
    sold_by_id: Optional[str] = None  # the Team member who sold it (checked and named by crm.resolve_sold_by)
    # How the buyer found the shop (one of CRM_SOURCES; lead_note is the detail for "other"), and separately who
    # referred them: a customer (referred_by_id) or a name typed in (referred_by_name). Checked by crm.lead_for_sale.
    lead_source: Optional[str] = None
    lead_note: Optional[str] = Field(None, max_length=255)
    referred_by_id: Optional[str] = None
    referred_by_name: Optional[str] = Field(None, max_length=255)
    # Exchange: the customer's old vehicle taken in part payment. Its valuation counts as paid.
    exchange_valuation: float = 0
    exchange_brand: Optional[str] = None
    exchange_model: Optional[str] = None
    exchange_reg_no: Optional[str] = None
    exchange_year: Optional[str] = None

class SaleUpdate(BaseModel):
    vehicle_id: str
    customer_id: Optional[str] = None
    sale_price: float
    extra_expenses: List[dict] = []  # [{name: str, amount: float}]
    payment_method: str = "Cash"
    paid_cash: float = 0
    paid_bank: float = 0
    advance_payment: float = 0
    due_amount: Optional[float] = None
    due_date: Optional[str] = None
    sale_date: Optional[str] = None
    ownership_transfer_date: Optional[str] = None
    notes: Optional[str] = None
    sold_by_id: Optional[str] = None  # only changed when the form sends it
    # Lead and referrer, as on SaleCreate. Replaced whole when the form sends any of them (an empty one clears it).
    lead_source: Optional[str] = None
    lead_note: Optional[str] = Field(None, max_length=255)
    referred_by_id: Optional[str] = None
    referred_by_name: Optional[str] = Field(None, max_length=255)
    # The witness and the exchange, as on SaleCreate. Each group is only changed when the form sends any of it (an empty
    # value clears it). Changing the exchange also changes the old vehicle's Inventory entry: see _plan_exchange_change.
    witness_name: Optional[str] = None
    witness_address: Optional[str] = None
    witness_phone: Optional[str] = None
    witness_id_number: Optional[str] = None
    exchange_valuation: Optional[float] = None
    exchange_brand: Optional[str] = None
    exchange_model: Optional[str] = None
    exchange_reg_no: Optional[str] = None
    exchange_year: Optional[str] = None

class CustomerCreate(BaseModel):
    name: str; contact_number: str
    address: Optional[str] = None
    id_number: Optional[str] = None  # driving licence / citizenship no.
    occupation: Optional[str] = None
    budget_min: Optional[float] = None
    budget_max: Optional[float] = None
    interested_brands: Optional[str] = None
    notes: Optional[str] = None
    # CRM -- how the customer found the shop (one of CRM_SOURCES). referred_by_id (another customer)
    # only goes with "referral"; source_note is free text ("TikTok", "signboard", "Ram's friend").
    source: Optional[str] = None
    source_note: Optional[str] = Field(None, max_length=255)
    referred_by_id: Optional[str] = None
    # CRM -- where the lead stands (new | contacted | interested | lost; Converted follows the sales), the vehicle
    # they asked about, and the Team member handling them (the name is filled in from the Team list).
    lead_status: Optional[str] = None
    interested_vehicle: Optional[str] = Field(None, max_length=255)
    assigned_to_id: Optional[str] = None

class TeamMemberCreate(BaseModel):
    name: str; role: str
    contact: Optional[str] = None
    specialization: Optional[str] = None
    commission_rate: Optional[float] = None
    joining_date: Optional[str] = None

class PartnerCreate(BaseModel):
    name: str; capital_contribution: float
    stake_percentage: float; contact: Optional[str] = None

class VendorCreate(BaseModel):
    name: str; phone: str
    address: Optional[str] = None
    notes: Optional[str] = None
    vendor_type: Optional[str] = "both"

class VendorPaymentCreate(BaseModel):
    vendor_id: str; amount: float
    vehicle_id: Optional[str] = None
    payment_date: Optional[str] = None
    notes: Optional[str] = None

class EMICreate(BaseModel):
    customer_id: str; vehicle_id: str
    loan_amount: float; down_payment: float
    interest_rate: float; tenure_months: int
    start_date: str
    financer_name: Optional[str] = None
    notes: Optional[str] = None

class EMIPaymentCreate(BaseModel):
    emi_id: str; amount: float
    payment_date: Optional[str] = None
    notes: Optional[str] = None

class LeadCreate(BaseModel):
    type: str  # "sell" | "exchange" | "service"
    name: str; phone: str
    email: Optional[str] = None
    address: Optional[str] = None
    message: Optional[str] = None
    images: Optional[List[str]] = None
    requested_service: Optional[str] = None  # "service" leads: e.g. "Oil Change"
    vehicle_type: Optional[str] = None  # "service" leads: e.g. "Bike - Pulsar 150"
    preferred_date: Optional[str] = None  # "service" leads: preferred servicing date

# Storefront "Offers" tab (Dashain Spin & Win) -- see the OFFERS section below.
OFFERS_DDL = [
    """CREATE TABLE IF NOT EXISTS offer_prizes (
  id VARCHAR(36) NOT NULL PRIMARY KEY,
  company_id VARCHAR(36) NOT NULL,
  INDEX idx_offer_prizes_company_id (company_id),
  name VARCHAR(100),
  weight INT DEFAULT 0,
  stock INT DEFAULT 0,
  sort_order INT DEFAULT 0,
  created_at VARCHAR(40),
  CONSTRAINT fk_offer_prizes_company FOREIGN KEY (company_id) REFERENCES companies(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS offer_codes (
  id VARCHAR(36) NOT NULL PRIMARY KEY,
  company_id VARCHAR(36) NOT NULL,
  code VARCHAR(20) NOT NULL,
  UNIQUE KEY uq_offer_codes_company_code (company_id, code),
  status VARCHAR(10) DEFAULT 'NEW',
  customer_name VARCHAR(255),
  phone VARCHAR(50),
  prize VARCHAR(100),
  created_by VARCHAR(100),
  created_at VARCHAR(40),
  used_at VARCHAR(40),
  CONSTRAINT fk_offer_codes_company FOREIGN KEY (company_id) REFERENCES companies(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]

# CRM follow-ups and contact history (see crm.py). Both go when their customer goes.
CRM_DDL = [
    """CREATE TABLE IF NOT EXISTS crm_followups (
  id VARCHAR(36) NOT NULL PRIMARY KEY,
  company_id VARCHAR(36) NOT NULL,
  INDEX idx_crm_followups_company_id (company_id),
  customer_id VARCHAR(36) NOT NULL,
  INDEX idx_crm_followups_customer_id (customer_id),
  due_at VARCHAR(40),
  purpose VARCHAR(255),
  notes TEXT,
  status VARCHAR(12) DEFAULT 'pending',
  INDEX idx_crm_followups_status_due (status, due_at),
  completed_at VARCHAR(40),
  outcome TEXT,
  created_by VARCHAR(100),
  created_at VARCHAR(40),
  updated_at VARCHAR(40),
  CONSTRAINT fk_crm_followups_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
  CONSTRAINT fk_crm_followups_company FOREIGN KEY (company_id) REFERENCES companies(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS crm_interactions (
  id VARCHAR(36) NOT NULL PRIMARY KEY,
  company_id VARCHAR(36) NOT NULL,
  INDEX idx_crm_interactions_company_id (company_id),
  customer_id VARCHAR(36) NOT NULL,
  INDEX idx_crm_interactions_customer_id (customer_id),
  kind VARCHAR(12),
  summary TEXT,
  occurred_at VARCHAR(40),
  created_by VARCHAR(100),
  created_at VARCHAR(40),
  CONSTRAINT fk_crm_interactions_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
  CONSTRAINT fk_crm_interactions_company FOREIGN KEY (company_id) REFERENCES companies(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]

# Storefront visit tracking -- see the VISITS section below.
PAGE_VIEWS_DDL = """CREATE TABLE IF NOT EXISTS page_views (
  id VARCHAR(36) NOT NULL PRIMARY KEY,
  company_id VARCHAR(36) NOT NULL,
  INDEX idx_page_views_company_id (company_id),
  visitor_id VARCHAR(64),
  path VARCHAR(300),
  referrer VARCHAR(100),
  device VARCHAR(10),
  created_at VARCHAR(40),
  INDEX idx_page_views_created_at (created_at),
  CONSTRAINT fk_page_views_company FOREIGN KEY (company_id) REFERENCES companies(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

class OfferPrizeIn(BaseModel):
    id: Optional[str] = None  # missing = a new prize
    name: str
    weight: int = 0  # relative chance; 0 keeps it on the wheel but never wins
    stock: int = 0

class OfferPrizesUpdate(BaseModel):
    prizes: List[OfferPrizeIn]

# `code` is the number plate of the bike the customer bought (the wire name predates that --
# the storefront's relay already sends it as `code`). One spin is allowed per bike.
class OfferCodeCheck(BaseModel):
    code: str = Field(max_length=40)

class OfferSpin(BaseModel):
    code: str = Field(max_length=40)
    name: str = Field(max_length=200)
    phone: str = Field(max_length=40)

class LeadReject(BaseModel):
    remark: str  # why the lead is turned down: required

class LeadsSeen(BaseModel):
    ids: List[str] = Field(default_factory=list, max_length=1000)  # the leads that were on screen

class SettingsUpdate(BaseModel):
    logo_url: Optional[str] = None
    business_name: Optional[str] = None
    contact_phone: Optional[str] = None
    contact_email: Optional[str] = None
    address: Optional[str] = None
    hero_image_url: Optional[str] = None
    service_image_url: Optional[str] = None
    warranty_days_default: Optional[int] = Field(None, ge=1, le=3650)
    # Website connection (see shop_sync.py): what the company sells, where its site is, and the key its site's receiver checks.
    business_type: Optional[str] = Field(None, pattern="^(dealership|shop)$")
    site_url: Optional[str] = Field(None, max_length=300)
    site_sync_url: Optional[str] = Field(None, max_length=300)
    site_sync_key: Optional[str] = Field(None, max_length=120)

class WarrantyVoid(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)

class WarrantyLength(BaseModel):
    warranty_days: Optional[int] = Field(None, ge=1, le=3650)  # None = back to the company default

# ── AUTH ──────────────────────────────────────────────────────────────
@api_router.post("/auth/signup")
@limiter.limit("3/hour")
async def signup(request: Request, req: SignUpRequest):
    """Public, unauthenticated — anyone can create their own company here. They become
    that company's sole Admin; everything they create from here on (vehicles, customers,
    employee accounts, ...) is automatically isolated to this company_id, enforced at the
    db access layer (see _ScopedCollection) rather than per-endpoint. Login identifiers are
    deliberately kept GLOBALLY unique (not per-company) -- the previous multi-tenant attempt
    required a separate "company code" field on login to disambiguate duplicates across
    companies, which is exactly the UX that confused people before. Using email rather than
    a free-text username sidesteps the "everyone wants to type admin" collision on top of
    that, and is what a real password-reset-by-email flow needs -- see /auth/forgot-password
    below. Email verification is no longer required: a new account is signed in straight away
    (the response carries the same token /auth/login returns). /auth/verify-email and
    /auth/resend-verification still exist for links already sent."""
    email = req.email.lower()
    existing = await db.users.find_one({"username": email})
    if existing:
        raise HTTPException(400, "An account with this email already exists")
    company_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    await db.companies.insert_one({"id": company_id, "name": req.company_name, "created_at": now})
    user = {"id": str(uuid.uuid4()), "username": email,
            "password_hash": await hash_pw_async(req.password), "name": req.name, "role": "admin",
            "company_id": company_id, "email_verified_at": now, "created_at": now}
    await db.users.insert_one(user)
    # A settings row is looked up purely by company_id (see get_settings/update_settings) --
    # "id" here is just an arbitrary row id, not a lookup key.
    await db.settings.insert_one({"id": str(uuid.uuid4()), "company_id": company_id,
                                   "business_name": req.company_name})
    token = create_token(user["id"], email, "admin", company_id)
    return {"message": "Account created.", "email": email, "token": token, "username": email,
            "name": req.name, "role": "admin", "company_name": req.company_name}

@api_router.post("/auth/login")
@limiter.limit("5/minute")
async def login(request: Request, req: LoginRequest):
    user = await db.users.find_one({"username": req.username})
    if not user or not await verify_pw_async(req.password, user["password_hash"]):
        raise HTTPException(401, "Invalid credentials")
    if await staff_access.is_paused(db, user):
        raise HTTPException(403, "Your access is paused. Ask your admin.")
    token = create_token(user.get("id", ""), user["username"], user.get("role", "admin"), user.get("company_id"))
    company = await db.companies.find_one({"id": user.get("company_id")}, {"_id": 0, "name": 1}) if user.get("company_id") else None
    return {"token": token, "username": user["username"], "name": user.get("name", user["username"]),
            "role": user.get("role", "admin"), "company_name": company["name"] if company else None}

@api_router.get("/auth/verify-email")
@limiter.limit("10/minute")
async def verify_email(request: Request, token: str):
    rec = await _consume_auth_token(token, "verify_email")
    if not rec:
        raise HTTPException(400, "This verification link is invalid or has expired — request a new one.")
    await db.users.update_one({"id": rec["user_id"]}, {"$set": {"email_verified_at": datetime.now(timezone.utc).isoformat()}})
    return {"message": "Email verified — you can now sign in."}

@api_router.post("/auth/resend-verification")
@limiter.limit("3/hour")
async def resend_verification(request: Request, req: ResendVerificationRequest):
    # Always returns the same generic message regardless of whether the account exists or
    # is already verified -- otherwise this endpoint could be used to enumerate registered
    # emails (try an address, see if the response differs).
    user = await db.users.find_one({"username": req.email.lower()})
    if user and not user.get("email_verified_at"):
        verify_token = await _create_auth_token(user["id"], "verify_email", ttl_minutes=24 * 60)
        link = f"{FRONTEND_URL}/verify-email?token={verify_token}"
        await _send_email(user["username"], "Verify your email — Auto Stock Manager",
                           f"<p>Click below to verify your email:</p><p><a href='{link}'>{link}</a></p>"
                           f"<p>This link expires in 24 hours.</p>")
    return {"message": "If that email has a pending account, a new verification link has been sent."}

@api_router.post("/auth/forgot-password")
@limiter.limit("3/hour")
async def forgot_password(request: Request, req: ForgotPasswordRequest):
    user = await db.users.find_one({"username": req.email.lower()})  # same enumeration reasoning as resend_verification
    if user:
        reset_token = await _create_auth_token(user["id"], "reset_password", ttl_minutes=60)
        link = f"{FRONTEND_URL}/reset-password?token={reset_token}"
        await _send_email(user["username"], "Reset your password — Auto Stock Manager",
                           f"<p>Click below to choose a new password:</p><p><a href='{link}'>{link}</a></p>"
                           f"<p>This link expires in 1 hour. If you didn't request this, you can ignore this email.</p>")
    return {"message": "If that email exists, a password reset link has been sent."}

@api_router.post("/auth/reset-password")
@limiter.limit("5/hour")
async def reset_password(request: Request, req: ResetPasswordRequest):
    rec = await _consume_auth_token(req.token, "reset_password")
    if not rec:
        raise HTTPException(400, "This reset link is invalid or has expired — request a new one.")
    await db.users.update_one({"id": rec["user_id"]}, {"$set": {"password_hash": await hash_pw_async(req.new_password)}})
    return {"message": "Password reset — you can now sign in with your new password."}

# The stock photo every fresh install used to get as its "logo". It is no longer seeded, and where it is
# still stored it counts as no logo at all.
_PLACEHOLDER_LOGO = "https://images.unsplash.com/photo-1777288411485-1eb05bd4a289"
# The original company's own logo, shipped with the web app (frontend/public/brand/).
DEFAULT_COMPANY_LOGO = "/brand/default-logo.png"

@api_router.get("/brand")
async def get_brand(cu: dict = Depends(get_current_user)):
    """The signed-in company's name and logo for the side panel. Any role may read it (the full /settings
    is admin-only) and it is read live, so a rename or a new logo shows without signing in again.
    Logo: the company's own (Settings -> Logo Image URL) if it set a real one; otherwise the original company
    gets the shipped default logo, and every other company gets none (the panel shows its initials tile)."""
    if not cu.get("company_id"):
        return {"company_name": None, "logo_url": None}
    company, settings = await asyncio.gather(  # independent, asked at the same time (every page load asks for this)
        db.companies.find_one({"id": cu["company_id"]}, {"_id": 0, "name": 1}),
        db.settings.find_one({}, {"_id": 0, "logo_url": 1}),
    )
    logo = ((settings or {}).get("logo_url") or "").strip()
    if not logo or logo.startswith(_PLACEHOLDER_LOGO):
        logo = DEFAULT_COMPANY_LOGO if cu["company_id"] == await _default_company_id() else None
    return {"company_name": company["name"] if company else None, "logo_url": logo}

@api_router.get("/auth/me")
async def me(cu: dict = Depends(get_current_user)):
    user = await db.users.find_one({"username": cu["username"]}, {"_id": 0, "password_hash": 0})
    return user

# ── Live presence ────────────────────────────────────────────────────
# Ephemeral "who's online" for the dashboard. The frontend pings /presence/heartbeat on
# a timer while someone has the app open; /presence/online reports how many distinct
# devices in the caller's own company pinged within PRESENCE_WINDOW. Kept in process memory
# rather than the DB on purpose: this is a single-worker server (see hash_pw_async note
# above), presence is inherently short-lived, it works identically on both the Mongo and
# MySQL backends with no schema change, and a restart just means everyone re-registers on
# their next ping a few seconds later. Keyed per device (a stable id the browser sends in
# X-Device-Id, one per browser/profile) so the same account open on a phone and a laptop
# counts as two, and filtered by company_id so one tenant never sees another's headcount.
# We keep only the count and the role mix -- no device details, user-agent or IP are stored or exposed.
PRESENCE_WINDOW = timedelta(seconds=90)
_presence: dict = {}  # (user_id, device_id) -> {"company_id": str, "last_seen": datetime}

def _prune_presence():
    cutoff = datetime.now(timezone.utc) - PRESENCE_WINDOW
    for key in [k for k, p in _presence.items() if p["last_seen"] < cutoff]:
        _presence.pop(key, None)

@api_router.post("/presence/heartbeat")
async def presence_heartbeat(request: Request, cu: dict = Depends(get_current_user)):
    uid = cu.get("user_id")
    if uid:
        # Fall back to the user_id when the client sends no device id -- worst case the
        # account's sessions collapse to one, the pre-per-device behaviour.
        device_id = (request.headers.get("x-device-id") or "").strip()[:64] or uid
        _presence[(uid, device_id)] = {
            "company_id": cu.get("company_id"),
            "role": cu.get("role", "admin"),
            "last_seen": datetime.now(timezone.utc),
        }
    _prune_presence()
    return {"ok": True}

@api_router.get("/presence/online")
async def presence_online(cu: dict = Depends(get_current_user)):
    _prune_presence()
    cid = cu.get("company_id")
    mine = [p for p in _presence.values() if p.get("company_id") == cid]
    # Role -> number of online devices. Roles only, never names or accounts.
    roles: dict = {}
    for p in mine:
        r = p.get("role") or "admin"
        roles[r] = roles.get(r, 0) + 1
    return {"count": len(mine), "roles": roles}

@api_router.post("/auth/change-password")
async def change_password(req: ChangePasswordRequest, cu: dict = Depends(get_current_user)):
    lookup = {"username": cu["username"]}
    user = await db.users.find_one(lookup)
    if not user or not await verify_pw_async(req.current_password, user["password_hash"]):
        raise HTTPException(400, "Current password incorrect")
    await db.users.update_one(lookup, {"$set": {"password_hash": await hash_pw_async(req.new_password)}})
    return {"message": "Password changed successfully"}

@api_router.get("/auth/users")
async def list_users(cu: dict = Depends(get_current_user)):
    users = await db.users.find(company_scope(cu), {"_id": 0, "password_hash": 0}).to_list(100)
    return users

@api_router.post("/auth/register")
async def register(req: RegisterRequest, cu: dict = Depends(get_current_user)):
    if cu.get("role") != "admin":
        raise HTTPException(403, "Only admin can register users")
    email = req.email.lower()
    existing = await db.users.find_one({"username": email})  # globally unique, see /auth/signup
    if existing:
        raise HTTPException(400, "An account with this email already exists")
    now = datetime.now(timezone.utc).isoformat()
    user = {"id": str(uuid.uuid4()), "username": email,
            "password_hash": await hash_pw_async(req.password), "name": req.name, "role": req.role,
            "company_id": cu.get("company_id"),
            # Pre-verified: an already-authenticated admin is vouching for this email by
            # creating the account, unlike anonymous /auth/signup -- see its docstring.
            "email_verified_at": now, "created_at": now}
    await db.users.insert_one(user)
    user.pop("_id", None); user.pop("password_hash", None)
    return user

@api_router.put("/auth/users/{uid}")
async def update_user(uid: str, req: UserUpdate, cu: dict = Depends(admin_only)):
    target = await db.users.find_one({"id": uid, **company_scope(cu)})
    if not target:
        raise HTTPException(404, "Account not found")
    if target.get("role") == "admin" and req.role != "admin":
        remaining_admins = await db.users.count_documents({"role": "admin", "id": {"$ne": uid}, **company_scope(cu)})
        if remaining_admins == 0:
            raise HTTPException(400, "Cannot change role: at least one Admin account must remain")
    update = {"name": req.name, "role": req.role}
    if req.password:
        update["password_hash"] = await hash_pw_async(req.password)
    await db.users.update_one({"id": uid, **company_scope(cu)}, {"$set": update})
    return await db.users.find_one({"id": uid, **company_scope(cu)}, {"_id": 0, "password_hash": 0})

@api_router.delete("/auth/users/{uid}")
async def delete_user(uid: str, cu: dict = Depends(admin_only)):
    if uid == cu.get("user_id"):
        raise HTTPException(400, "You cannot delete your own account")
    target = await db.users.find_one({"id": uid, **company_scope(cu)})
    if not target:
        raise HTTPException(404, "Account not found")
    if target.get("role") == "admin":
        remaining_admins = await db.users.count_documents({"role": "admin", "id": {"$ne": uid}, **company_scope(cu)})
        if remaining_admins == 0:
            raise HTTPException(400, "Cannot delete the only remaining Admin account")
    await db.users.delete_one({"id": uid, **company_scope(cu)})
    if staff_access.ready:  # a token they already hold must stop working too
        try:
            gone = {"access": "{}", "status": "removed", "updated_at": datetime.now(timezone.utc).isoformat()}
            if staff_access.portal_email_ready:
                gone["portal_email"] = None  # free the address for a new account
            if await db.staff_access.find_one({"id": uid}, {"_id": 0, "id": 1}):
                await db.staff_access.update_one({"id": uid}, {"$set": gone})
            else:
                await db.staff_access.insert_one({"id": uid, **gone})
            staff_access.forget(uid)
        except Exception:
            logger.warning("Could not mark the removed login's access", exc_info=True)
    return {"message": "Account deleted"}

# ── PLATFORM (platform_owner only) ──────────────────────────────────────
# Read-only visibility across every company that's signed up -- not a management console,
# just what used to require going into phpMyAdmin by hand.
@api_router.get("/platform/companies")
async def platform_list_companies(cu: dict = Depends(platform_owner_only)):
    companies = await db.companies.find({}, {"_id": 0}).sort("created_at", 1).to_list(1000)
    out = []
    for c in companies:
        cid = c["id"]
        # Storage: same reasoning as /admin/storage-usage -- vehicle_photos and
        # legal_documents are the only two collections holding binary file data
        # (base64, not disk); `size` is the decoded byte size recorded at upload time.
        photos = await db.vehicle_photos.find({"company_id": cid}, {"_id": 0, "size": 1}).to_list(100000)
        docs = await db.legal_documents.find({"company_id": cid}, {"_id": 0, "size": 1}).to_list(100000)
        storage_bytes = sum((p.get("size") or 0) for p in photos) + sum((d.get("size") or 0) for d in docs)
        out.append({
            **c,
            "vehicle_count": await db.vehicles.count_documents({"company_id": cid}),
            "customer_count": await db.customers.count_documents({"company_id": cid}),
            "user_count": await db.users.count_documents({"company_id": cid}),
            "storage_bytes": storage_bytes,
        })
    return out

@api_router.get("/platform/companies/{company_id}/users")
async def platform_list_company_users(company_id: str, cu: dict = Depends(platform_owner_only)):
    if not await db.companies.find_one({"id": company_id}, {"_id": 0, "id": 1}):
        raise HTTPException(404, "Company not found")
    return await db.users.find({"company_id": company_id}, {"_id": 0, "password_hash": 0}).sort("username", 1).to_list(500)

@api_router.delete("/platform/companies/{company_id}")
async def platform_delete_company(company_id: str, cu: dict = Depends(platform_owner_only)):
    """Hard delete -- irreversible. Cascades across every tenant-scoped collection (same
    list _ScopedDB uses for automatic scoping) plus that company's users, not just the
    company row itself, so nothing is left orphaned under a company_id that no longer
    resolves to anything."""
    company = await db.companies.find_one({"id": company_id}, {"_id": 0})
    if not company:
        raise HTTPException(404, "Company not found")
    for name in TENANT_COLLECTIONS:
        try:
            await getattr(db, name).delete_many({"company_id": company_id})
        except Exception as e:
            # The finance tables only exist once migration_add_finance_books.sql has been run by hand;
            # until then there is nothing of theirs to delete.
            if name.startswith("fin_") and ("1146" in str(e) or "doesn't exist" in str(e)):
                continue
            raise
    await db.users.delete_many({"company_id": company_id})
    await db.companies.delete_one({"id": company_id})
    return {"message": f"{company['name']} and all its data have been permanently deleted"}

# ── VEHICLES ──────────────────────────────────────────────────────────
@api_router.get("/vehicles")
async def get_vehicles(status: Optional[str] = None, brand: Optional[str] = None, exclude_status: Optional[str] = None, cu: dict = Depends(require("vehicles", "view"))):
    q = {}
    if status and status != "all":
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        q["status"] = {"$in": statuses} if len(statuses) > 1 else statuses[0]
    elif exclude_status:
        # Everything except one status (a vehicle with no status counts too). With `status=<that one>` it splits the
        # list into two exact halves, so a screen can load the half it shows first and the rest afterwards.
        q["status"] = {"$ne": exclude_status.strip()}
    if brand and brand != "all": q["brand"] = brand
    vehicles = await db.vehicles.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)
    if not vehicles:
        return []
    vehicle_ids = [v["id"] for v in vehicles]
    role = cu.get("role", "admin")
    # None of these questions needs another's answer, so they are asked at the same time. The database is in another city
    # (about 45 ms per round trip), and asking them one after another made this screen wait for each in turn.
    # Expenses and job cards are batch-loaded (avoids N+1); a vehicle's job cards count toward its expense total the same
    # way a plain expense does (see _job_card_cost). Photos are only ever ids, never the base64 `data` field (same
    # projection as /public/vehicles), so the inventory card can show a few thumbnails and filter for missing/insufficient
    # photos without an N+1 fetch of /vehicles/{id}/photos per row, and without inflating this response with image bytes
    # that the browser could otherwise cache via a stable URL (see _public_photo_url).
    cutoffs, all_exps, all_jobs, photo_docs, default_days, _ = await asyncio.gather(
        _cycle_cutoffs(vehicle_ids),
        db.expenses.find({"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0}).to_list(10000),
        db.job_cards.find({"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0}).to_list(10000),
        db.vehicle_photos.find(
            {"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0, "id": 1, "vehicle_id": 1, "uploaded_at": 1}
        ).sort(PHOTO_ORDER).to_list(10000),
        _default_warranty_days() if any(v.get("status") == "sold" for v in vehicles) else _nothing(),
        _attach_active_bookings(vehicles, role),
    )
    exps_by_vehicle: dict = {}
    for e in all_exps:
        if _since([e], cutoffs.get(e["vehicle_id"], "")):
            exps_by_vehicle.setdefault(e["vehicle_id"], []).append(e)
    jobs_by_vehicle: dict = {}
    for j in all_jobs:
        if _since([j], cutoffs.get(j["vehicle_id"], "")):
            jobs_by_vehicle.setdefault(j["vehicle_id"], []).append(j)
    photos_by_vehicle: dict = {}
    for p in photo_docs:
        photos_by_vehicle.setdefault(p["vehicle_id"], []).append(p)
    # Enrich each vehicle using pre-loaded expenses + job cards
    def enrich_with_expenses(v: dict, exps: list, jobs: list) -> dict:
        v["aging"] = stock_aging(v.get("purchase_date", ""))
        total_exp = sum(e["amount"] for e in exps) + sum(_job_card_cost(j) for j in jobs) + _vehicle_sanakhat(v)
        v["total_expenses"] = total_exp
        v["total_investment"] = v.get("purchase_price", 0) + total_exp + v.get("accessories_cost", 0)
        sp = v.get("selling_price") or 0
        if sp > 0:
            v["expected_profit"] = sp - v["total_investment"]
            v["profit_margin"] = round((v["expected_profit"] / sp) * 100, 2)
            v["low_margin"] = v["profit_margin"] < 8
        else:
            v["expected_profit"] = None; v["profit_margin"] = None; v["low_margin"] = False
        vehicle_photos = photos_by_vehicle.get(v["id"], [])
        v["photo_count"] = len(vehicle_photos)
        v["has_photo"] = v["photo_count"] > 0
        # Card only shows a handful of thumbnails — cap it so the list payload doesn't
        # balloon for vehicles with a large photo library. Real URLs (not embedded base64)
        # so the browser can cache each photo instead of re-downloading it on every load.
        # Relative (not absolute via _public_photo_url) since this endpoint is only ever
        # consumed by our own frontend — a relative path resolves against whichever origin
        # served the page (Vercel's proxy rewrite, or the VPS mirror directly), so the
        # browser never has to open a direct connection to the VPS's sslip.io hostname.
        # Deliberately /vehicle-photos/{id}/file, NOT /public/vehicles/*/photos/* — the
        # latter is scoped to one storefront company via _scope_to_default_company and
        # would 404 every thumbnail here for any tenant other than that one company.
        v["thumb_photos"] = [
            {"id": p["id"], "url": f"/api/vehicle-photos/{p['id']}/file",
             "thumb": f"/api/vehicle-photos/{p['id']}/file?w=240"}
            for p in vehicle_photos[:3]
        ]
        return v
    if default_days is not None:
        for v in vehicles:
            if v.get("status") == "sold":
                _attach_service_history(v, jobs_by_vehicle.get(v["id"], []), default_days)
    return [_hide_financials_for_role(enrich_with_expenses(v, exps_by_vehicle.get(v["id"], []), jobs_by_vehicle.get(v["id"], [])), role) for v in vehicles]

@api_router.get("/vehicles/attention")
async def get_vehicles_attention(cu: dict = Depends(require("vehicles", "view"))):
    """What the sidebar bell needs from the vehicle list: each unsold vehicle's name, plate and how many photos it has, so the
    app can flag a missing plate number or too few photos. The bell asks on every page load and every few minutes, and the
    full list (/vehicles) is about 1 MB of prices, expenses and job cards that the bell never shows. Same vehicles, order and
    cap as /vehicles; the app decides what counts as "missing"."""
    vehicles, photo_rows = await asyncio.gather(  # independent, asked at the same time
        db.vehicles.find({}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "status": 1, "registration_number": 1}).sort("created_at", -1).to_list(1000),
        db.vehicle_photos.find({}, {"_id": 0, "vehicle_id": 1}).to_list(100000),
    )
    photos_per_vehicle: dict = {}
    for p in photo_rows:
        photos_per_vehicle[p["vehicle_id"]] = photos_per_vehicle.get(p["vehicle_id"], 0) + 1
    out = []
    for v in vehicles:
        if v.get("status") in ("sold", "scrap"):
            continue
        n = photos_per_vehicle.get(v["id"], 0)
        out.append({**v, "photo_count": n, "has_photo": n > 0})
    return out

# A vehicle sold more than 30 days ago that comes back is entered as brand-new stock under
# its same plate — its old sold record no longer counts as a duplicate anywhere.
def _sold_over_30_days(v: dict) -> bool:
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=30)).isoformat()
    return v.get("status") == "sold" and bool(v.get("sold_date")) and str(v["sold_date"])[:10] < cutoff

async def _vehicle_holding_plate(registration_number: str) -> Optional[dict]:
    """The vehicle already in the books under this plate (case-insensitive), or None. One sold
    more than 30 days ago no longer holds it."""
    matches = await db.vehicles.find(
        {"registration_number": {"$regex": f"^{re.escape(registration_number.strip())}$", "$options": "i"}},
        {"_id": 0, "id": 1, "status": 1, "brand": 1, "model": 1, "year": 1, "sold_date": 1},
    ).to_list(100)
    return next((m for m in matches if not _sold_over_30_days(m)), None)

@api_router.post("/vehicles")
async def create_vehicle(vehicle: VehicleCreate, cu: dict = Depends(require_any("vehicles", {"create", "create_basic"}))):
    role = cu.get("role", "admin")
    basic_only = role != "admin" and "create" not in ROLE_PERMISSIONS.get(role, {}).get("vehicles", set())
    if basic_only:
        # Rebuild from defaults so nothing outside the allowed basic fields can be smuggled in.
        allowed = PARTS_VEHICLE_FIELDS if role == "parts_supervisor" else SOCIAL_MEDIA_VEHICLE_FIELDS
        vehicle = VehicleCreate(**vehicle.model_dump(include=allowed))
        vehicle.purchase_price = 0
        vehicle.purchase_date = vehicle.purchase_date or datetime.now(timezone.utc).date().isoformat()
        vehicle.purchase_source = ""
        vehicle.status = "unlisted"  # hidden from the storefront until an admin prices it
    elif vehicle.purchase_price is None or not vehicle.purchase_date or not vehicle.purchase_source:
        raise HTTPException(422, "Purchase price, purchase date and purchase source are required")
    if role != "admin":
        vehicle.minimum_selling_price = None  # only an admin sets the lowest price, the same as on edit (update_vehicle)
    if role == "stock_supervisor" and not cu.get("access_grant"):
        vehicle.selling_price = None  # Admin sets the offered price; until then the vehicle waits as Unlisted
    if vehicle.status == "available" and not vehicle.selling_price:
        vehicle.status = "unlisted"  # no price yet — adding one later relists it (see update_vehicle)
    existing = await _vehicle_holding_plate(vehicle.registration_number)
    if existing:
        if existing.get("status") not in ("sold", "scrap"):
            # Still actively in stock under this plate — always a mistake, never bypassable.
            raise HTTPException(400, f"Registration number '{vehicle.registration_number}' is already in stock")
        if not vehicle.confirm_reused_registration:
            # Closed out (sold/scrapped), so the plate is free to reuse for a genuine
            # buyback/trade-in — but reg-number reuse is rare enough that a fat-fingered
            # re-entry of the same vehicle is just as likely a cause. Ask before creating a
            # second record under this plate instead of silently allowing or blocking it.
            when = f" on {existing['sold_date']}" if existing.get("sold_date") else ""
            raise HTTPException(409, {
                "code": "duplicate_registration_closed",
                "message": f"'{vehicle.registration_number}' already exists as {existing.get('brand', '')} {existing.get('model', '')} {existing.get('year', '')} — marked {existing['status']}{when}. Add it anyway as a new stock entry (e.g. bought back)?",
            })
    v = vehicle.model_dump(exclude={"confirm_reused_registration"})
    v["id"] = str(uuid.uuid4())
    v["created_at"] = datetime.now(timezone.utc).isoformat()
    v["updated_at"] = datetime.now(timezone.utc).isoformat()
    v["sold_date"] = None; v["customer_id"] = None
    v["salesperson_id"] = None; v["salesperson_name"] = None; v["discount"] = 0
    v["created_by"] = cu["username"]
    # Audit log
    await db.audit_logs.insert_one({"action": "vehicle_created", "vehicle_id": v["id"],
        "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": f"Added {v['brand']} {v['model']} {v['year'] or ''}".strip()})
    await db.vehicles.insert_one(v)
    await _sync_vendor_commission_expense(v)
    v.pop("_id", None)
    asyncio.create_task(_notify_storefront())
    return _hide_financials_for_role(v, role)

# ── Bulk Import (xlsx/csv) ─────────────────────────────────────────────
IMPORT_REQUIRED_FIELDS = ["brand", "model", "purchase_price", "purchase_date", "purchase_source", "registration_number"]

def _import_cell_str(record: dict, key: str) -> Optional[str]:
    val = record.get(key)
    if val is None: return None
    s = str(val).strip()
    return s if s else None

def _import_cell_num(record: dict, key: str):
    val = record.get(key)
    if val is None or str(val).strip() == "": return None
    return float(val)

_IMPORT_DATE_FORMATS = [
    "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d",
    "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y",
    "%m-%d-%Y", "%m/%d/%Y",
    "%d-%b-%Y", "%d %b %Y", "%d %B %Y",
    "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y",
    "%d-%m-%y", "%d/%m/%y",
]

def _parse_flexible_date(val) -> str:
    """Best-effort parse of a free-format date value into YYYY-MM-DD. Falls back to the raw trimmed string if unrecognized."""
    if isinstance(val, datetime):
        return val.date().isoformat()
    s = str(val).strip()
    # Nepali (BS) dates: a year this far ahead can't be an AD purchase date (today is ~BS 2083),
    # so convert it rather than saving 2083-06-26 as a future AD date. Sheets are typically
    # typed M/D/YYYY (Excel's default order) or YYYY/M/D; a leading part > 12 means D/M/YYYY.
    m = re.fullmatch(r"(\d{1,4})[/\-.](\d{1,2})[/\-.](\d{1,4})", s)
    if m:
        a, b, c = (int(g) for g in m.groups())
        if 2040 <= c <= 2100:
            y, mo, d = (c, b, a) if a > 12 else (c, a, b)
        elif 2040 <= a <= 2100:
            y, mo, d = a, b, c
        else:
            y = None
        if y:
            try:
                import nepali_datetime
                return nepali_datetime.date(y, mo, d).to_datetime_date().isoformat()
            except Exception:
                pass
    for fmt in _IMPORT_DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return s

def _parse_vehicle_import_rows(content: bytes, filename: str, created_by: str):
    filename = (filename or "").lower()
    rows: List[list] = []

    if filename.endswith(".csv"):
        import csv, io
        text = content.decode("utf-8-sig", errors="ignore")
        # Sheets saved from Excel/Google as "tab-separated" (or ";" in some locales) are common,
        # so pick the delimiter from the header line instead of assuming commas.
        first = text.split("\n", 1)[0]
        delim = max([",", "\t", ";"], key=first.count)
        rows = [row for row in csv.reader(io.StringIO(text), delimiter=delim)]
    elif filename.endswith(".xlsx"):
        import openpyxl, io
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
        except Exception:
            raise HTTPException(400, "Could not read file. Make sure it's a valid .xlsx sheet.")
        ws = wb.active
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    else:
        raise HTTPException(400, "Unsupported file type. Use .xlsx or .csv")

    if len(rows) < 2:
        raise HTTPException(400, "The sheet needs a header row plus at least one data row.")

    header_row = rows[0]
    headers = []
    for i, h in enumerate(header_row):
        h = str(h).strip() if h is not None else ""
        headers.append(h.lower().replace(" ", "_") if h else f"column_{i}")

    docs = []
    errors = []
    row_results = []
    total_data_rows = 0
    for sheet_row_num, row in enumerate(rows[1:], start=2):
        if all(c is None or str(c).strip() == "" for c in row):
            continue
        total_data_rows += 1
        row = list(row) + [None] * (len(headers) - len(row))
        record = dict(zip(headers, row))
        summary = f"{_import_cell_str(record, 'brand') or ''} {_import_cell_str(record, 'model') or ''}".strip() or "(unnamed)"
        missing = [f for f in IMPORT_REQUIRED_FIELDS if _import_cell_str(record, f) is None]
        if missing:
            reason = f"Missing required field(s): {', '.join(missing)}"
            errors.append({"row": sheet_row_num, "reason": reason})
            row_results.append({"row": sheet_row_num, "vehicle": summary, "status": "error", "reason": reason})
            continue
        try:
            purchase_date = _parse_flexible_date(record.get("purchase_date"))
            selling_price = _import_cell_num(record, "selling_price")
            min_selling_price = _import_cell_num(record, "minimum_selling_price")
            km_run = _import_cell_num(record, "kilometer_run")
            status_val = (_import_cell_str(record, "status") or "available").lower()
            if status_val == "hidden":
                status_val = "unlisted"  # legacy alias, pre-rename data
            if status_val not in ("available", "reserved", "sold", "unlisted", "scrap", "in_repair"):
                status_val = "available"
            if status_val == "available" and not selling_price:
                status_val = "unlisted"  # same rule as create_vehicle: no price, not on the storefront
            doc = {
                "id": str(uuid.uuid4()),
                "brand": _import_cell_str(record, "brand"),
                "model": _import_cell_str(record, "model"),
                "variant": _import_cell_str(record, "variant"),
                "year": int(float(record.get("year"))) if _import_cell_str(record, "year") else None,
                "engine_cc": int(float(record.get("engine_cc"))) if _import_cell_str(record, "engine_cc") else 0,
                "fuel_type": _import_cell_str(record, "fuel_type") or "Petrol",
                "ownership_number": int(float(record.get("ownership_number"))) if _import_cell_str(record, "ownership_number") else 1,
                "chassis_number": _import_cell_str(record, "chassis_number"),
                "engine_number": _import_cell_str(record, "engine_number"),
                "kilometer_run": int(km_run) if km_run is not None else None,
                "condition": _import_cell_str(record, "condition") or "Good",
                "condition_rating": int(float(record.get("condition_rating"))) if _import_cell_str(record, "condition_rating") else 7,
                "color": _import_cell_str(record, "color"),
                "registration_number": _import_cell_str(record, "registration_number"),
                "purchase_price": float(record.get("purchase_price")),
                "accessories_cost": _import_cell_num(record, "accessories_cost") or 0,
                "purchase_date": purchase_date,
                "purchase_source": _import_cell_str(record, "purchase_source"),
                "vendor_id": None,
                "purchase_from": _import_cell_str(record, "purchase_from"),
                "selling_price": selling_price,
                "minimum_selling_price": min_selling_price,
                "notes": _import_cell_str(record, "notes"),
                "status": status_val,
                "bluebook_status": "pending", "insurance_status": "pending",
                "tax_clearance_status": "pending", "transfer_status": "pending",
                "ownership_termination_status": "pending", "ownership_transfer_status": "pending",
                "sold_date": None, "customer_id": None,
                "salesperson_id": None, "salesperson_name": None, "discount": 0,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "created_by": created_by,
            }
            docs.append(doc)
            row_results.append({"row": sheet_row_num, "vehicle": summary, "status": "ok", "reason": None})
        except (ValueError, TypeError) as e:
            reason = f"Invalid value: {e}"
            errors.append({"row": sheet_row_num, "reason": reason})
            row_results.append({"row": sheet_row_num, "vehicle": summary, "status": "error", "reason": reason})

    return docs, errors, row_results, total_data_rows


@api_router.post("/vehicles/import")
async def import_vehicles(file: UploadFile = File(...), confirm: bool = False, cu: dict = Depends(admin_only)):
    content = await file.read()
    docs, errors, row_results, total_data_rows = _parse_vehicle_import_rows(content, file.filename, cu["username"])

    # Duplicate registration_number check — both within the sheet itself and against
    # vehicles already in stock (case-insensitive, since dealers key inventory off this number).
    # Unlike the single-vehicle create/update endpoints, this always blocks on ANY existing
    # match (even sold/scrapped) — a batch import has no per-row human to ask "is this a
    # genuine buyback or a typo?", so the safe default is to make them fix/remove the row and
    # re-upload; a real buyback can still be added individually through the Add Vehicle form,
    # which does prompt for confirmation. Vehicles sold 30+ days ago don't count (see
    # _sold_over_30_days).
    ok_indices = [i for i, r in enumerate(row_results) if r["status"] == "ok"]
    existing_regs_lower = {d["registration_number"].strip().lower() for d in await db.vehicles.find({}, {"_id": 0, "registration_number": 1, "status": 1, "sold_date": 1}).to_list(100000) if d.get("registration_number") and not _sold_over_30_days(d)}
    seen_in_sheet = {}
    kept_docs = []
    already_in_stock = 0
    for doc, ri in zip(docs, ok_indices):
        row = row_results[ri]
        reg = (doc.get("registration_number") or "").strip()
        reg_lower = reg.lower()
        if reg_lower in existing_regs_lower:
            # The same running sheet gets re-uploaded as new stock is appended, so rows that
            # are already in stock are quietly skipped rather than failing the whole file.
            already_in_stock += 1
            row_results[ri] = {**row, "status": "skipped", "reason": f"Already in stock — '{reg}' skipped"}
            continue
        elif reg_lower in seen_in_sheet:
            reason = f"Duplicate registration number '{reg}' (also on row {seen_in_sheet[reg_lower]})"
        else:
            reason = None
        if reason:
            errors.append({"row": row["row"], "reason": reason})
            row_results[ri] = {**row, "status": "error", "reason": reason}
        else:
            seen_in_sheet[reg_lower] = row["row"]
            kept_docs.append(doc)
    docs = kept_docs

    if errors:
        return {
            "committed": False,
            "all_success": False,
            "inserted": 0,
            "skipped": len(errors),
            "total_rows": total_data_rows,
            "already_in_stock": already_in_stock,
            "rows": row_results,
            "errors": errors[:200],
            "message": f"{len(errors)} of {total_data_rows} row(s) failed validation. Fix them and re-upload — nothing was imported.",
        }

    if not confirm:
        return {
            "committed": False,
            "all_success": True,
            "inserted": 0,
            "skipped": 0,
            "total_rows": total_data_rows,
            "already_in_stock": already_in_stock,
            "rows": row_results,
            "errors": [],
            "message": f"{len(docs)} new row(s) validated successfully" + (f" ({already_in_stock} already in stock, skipped)" if already_in_stock else "") + ". Confirm to import.",
        }

    # A row imported with status=Sold bypasses both the Sales form and the Inventory
    # quick-status-edit path, so it needs the same auto-create-a-sale-record treatment
    # `update_vehicle` already does for a direct Sold edit (see there for the pattern).
    sold_docs = [d for d in docs if d.get("status") == "sold"]
    for d in sold_docs:
        sale_price = d.get("selling_price") or d.get("purchase_price", 0)
        d["sold_date"] = d.get("purchase_date") or datetime.now(timezone.utc).date().isoformat()
        if not d.get("selling_price"):
            d["selling_price"] = sale_price

    inserted = 0
    for i in range(0, len(docs), 500):
        batch = docs[i:i + 500]
        result = await db.vehicles.insert_many(batch)
        inserted += len(result.inserted_ids)

    if sold_docs:
        now_iso = datetime.now(timezone.utc).isoformat()
        await db.sales.insert_many([{
            "id": str(uuid.uuid4()),
            "vehicle_id": d["id"],
            "customer_id": None,
            "sale_price": d["selling_price"],
            "extra_expenses": [],
            "expenses_total": 0,
            "total_amount": d["selling_price"],
            "payment_method": "Due",
            "paid_cash": 0,
            "paid_bank": 0,
            "due_amount": d["selling_price"],
            "due_date": None,
            "payment_status": "Unpaid",
            "sale_date": d["sold_date"],
            "notes": "Auto-created: vehicle imported with status=Sold — review customer/payment details.",
            "created_by": cu.get("username"),
            "created_at": now_iso,
        } for d in sold_docs])

    await db.audit_logs.insert_one({"action": "vehicles_bulk_imported",
        "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": f"Imported {inserted} vehicles via bulk import from {file.filename}" + (f", {len(sold_docs)} auto-recorded as sales" if sold_docs else "")})

    return {
        "committed": True,
        "all_success": True,
        "inserted": inserted,
        "skipped": 0,
        "total_rows": total_data_rows,
            "already_in_stock": already_in_stock,
        "rows": row_results,
        "errors": [],
        "message": f"Imported {inserted} vehicle{'s' if inserted != 1 else ''} successfully." + (f" {already_in_stock} already in stock, skipped." if already_in_stock else "") + (f" {len(sold_docs)} marked Sold were added to the Sales tab too." if sold_docs else ""),
    }

# ── Sales spreadsheet import ──────────────────────────────────────────
# Ingests the shop's own "Sales Record 20XX" workbook (one sheet per BS month, 19
# columns). Each row is matched to a vehicle already in Inventory by registration
# number; unmatched rows and rows whose vehicle already has a sale are skipped, not
# failed — so the same file can be re-uploaded any time and only picks up new rows.

_SALES_IMPORT_HEADERS = {
    "date": ("date", " date", "sale date", "date sold"),
    "bike": ("bike/scuty", "bike / scuty", "bike", "bike model / name", "bike/scuty "),
    "customer": ("customer name", " customer name", "customer"),
    "pass_date": ("pass date",),
    "helmet": ("helmat", "helmet"),
    "advance": ("advances", "advance"),
    "received": ("received amt", "received", "received amount"),
    "due": ("due amt", "due", "due amount", "remaining due"),
    "total": ("total  amt", "total amt", "total amount", "selling price"),
    "status": ("status",),
    "remark": ("remark", "remarks"),
    "source": ("sources", "source"),
    "term": ("transcation term", "transaction term", "term"),
    "witness_relation": ("relations", "relation"),
}

def _norm_reg(s) -> str:
    """Normalise a registration number for matching: drop spaces/case and leading
    zeros on each side of the slash, so '40/3593' and '040/3593' are the same."""
    if s is None:
        return ""
    t = str(s).strip().lower().replace(" ", "")
    if "/" in t:
        parts = t.split("/")
        return "/".join((p.lstrip("0") or "0") for p in parts)
    return t

def _bs_to_ad_iso(val) -> Optional[str]:
    """BS date (datetime with BS year, or 'YYYY/MM/DD' / 'YYYY-MM-DD' string) → AD 'YYYY-MM-DD'."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    try:
        import nepali_datetime
        if isinstance(val, datetime):
            y, m, d = val.year, val.month, val.day
        else:
            parts = re.split(r"[/\-.]", str(val).strip())
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        if y < 1975 or y > 2100:  # not a plausible BS year — assume it's already AD
            return val.date().isoformat() if isinstance(val, datetime) else str(val).strip()
        return nepali_datetime.date(y, m, d).to_datetime_date().isoformat()
    except Exception:
        return None

def _import_money(val):
    """Returns (amount: float, cleared: bool, is_return: bool). Handles '-', '20000(Paid)',
    '100,000  (Paid)', '25000(Clear)', 'RETURN', bare numbers."""
    if val is None:
        return 0.0, False, False
    s = str(val).strip()
    if s in ("", "-"):
        return 0.0, False, False
    if re.search(r"return", s, re.I):
        return 0.0, False, True
    cleared = bool(re.search(r"pai?d|clear", s, re.I))
    num = re.sub(r"[^\d.]", "", s)
    try:
        return (float(num) if num else 0.0), cleared, False
    except ValueError:
        return 0.0, False, False

def _import_refund_from_remark(remark, fallback_total: float) -> float:
    """Pull a refund figure out of a free-text remark like 'Refund Amt 110K' /
    'Return Amt: 107,000.' / 'REFUND AMT 78200'. 'K' means thousands."""
    if not remark:
        return 0.0
    m = re.search(r"(?:refund|return)[^\d]{0,12}?([\d,]+)\s*(k)?", str(remark), re.I)
    if not m:
        return 0.0
    try:
        n = float(m.group(1).replace(",", ""))
        if m.group(2) or (n < 2000 and n > 0):  # '40K' or a bare '40' both mean 40,000 here
            n *= 1000
        return round(min(n, fallback_total) if fallback_total else n, 2)
    except ValueError:
        return 0.0

def _parse_sales_import_rows(content: bytes, filename: str):
    fn = (filename or "").lower()
    sheets: dict = {}
    if fn.endswith(".csv"):
        import csv, io
        text = content.decode("utf-8-sig", errors="ignore")
        sheets["Sheet1"] = [list(r) for r in csv.reader(io.StringIO(text))]
    elif fn.endswith(".xlsx"):
        import openpyxl, io
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
        except Exception:
            raise HTTPException(400, "Could not read file. Make sure it's a valid .xlsx sheet.")
        for name in wb.sheetnames:
            sheets[name] = [list(r) for r in wb[name].iter_rows(values_only=True)]
    else:
        raise HTTPException(400, "Unsupported file type. Use .xlsx or .csv")

    parsed = []
    for sheet_name, rows in sheets.items():
        # Find the header row (first row containing 'bike' and 'customer'-ish cells).
        header_idx = None
        for idx, row in enumerate(rows[:6]):
            cells = [str(c).strip().lower() for c in row if c is not None]
            if any("bike" in c for c in cells) and any("customer" in c or "date" in c for c in cells):
                header_idx = idx
                break
        if header_idx is None:
            continue
        raw_headers = [str(h).strip().lower() if h is not None else "" for h in rows[header_idx]]
        col = {}
        for key, names in _SALES_IMPORT_HEADERS.items():
            for i, h in enumerate(raw_headers):
                if h in names:
                    col.setdefault(key, i)  # first match
        # Customer phone = the first 'contact number' column; witness block = the bare
        # 'name' + the 'contact number' that comes after it (the "Extra Details" section).
        contact_cols = [i for i, h in enumerate(raw_headers) if h in ("contact number", "customer phone", "phone")]
        if contact_cols:
            col["phone"] = contact_cols[0]
        for i, h in enumerate(raw_headers):
            if h == "name":
                col["witness_name"] = i
                break
        wn = col.get("witness_name")
        if wn is not None:
            after = [i for i in contact_cols if i > wn]
            if after:
                col["witness_phone"] = after[0]

        def g(row, key):
            i = col.get(key)
            if i is None or i >= len(row):
                return None
            return row[i]

        for sheet_row_num, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
            if all(c is None or str(c).strip() == "" for c in row):
                continue
            bike = g(row, "bike")
            if not bike or not str(bike).strip():
                continue
            if str(g(row, "date") or "").strip().upper() in ("TOTAL", "LEGEND:"):
                continue
            bike_s = str(bike).strip()
            # reg number = the last whitespace-separated token (the plate always sits at the
            # end: 'Dio 40/3593', '150 Pulsar 57/739', 'Pleasure AAA9399'). Parens stripped.
            toks = bike_s.replace("(", " ").replace(")", " ").split()
            if toks and re.search(r"\d", toks[-1]):
                reg = toks[-1]
                model_name = " ".join(toks[:-1]) or reg
            else:
                reg, model_name = None, bike_s

            adv_amt, _, _ = _import_money(g(row, "advance"))
            recv_amt, _, _ = _import_money(g(row, "received"))
            due_amt, due_cleared, due_return = _import_money(g(row, "due"))
            total_amt, _, total_return = _import_money(g(row, "total"))
            is_return = due_return or total_return or bool(re.search(r"return|refund", str(g(row, "remark") or ""), re.I))

            total_given = total_amt > 0
            sale_price = total_amt or round(adv_amt + recv_amt + due_amt, 2)
            due_final = 0.0 if (due_cleared or is_return) else due_amt
            refund = _import_refund_from_remark(g(row, "remark"), sale_price) if is_return else 0.0

            # Things the admin should eyeball after import (row still imports).
            review = []
            if reg and "/" not in reg:
                review.append(f"unusual reg. no. '{reg}'")
            if is_return and not refund:
                review.append("returned, but no refund amount in the remark")
            if not total_given:
                review.append("sale price was blank, derived from advance + received + due")
            if not is_return and total_given and abs(round(sale_price - (adv_amt + recv_amt + due_amt), 2)) > 1:
                review.append("advance + received + due doesn't equal the total")
            if sale_price <= 0:
                review.append("sale price is zero")
            term = str(g(row, "term") or "")
            is_cash = "cash" in term.lower() and "online" not in term.lower()

            cust = str(g(row, "customer") or "").strip()
            walk_in = (not cust) or cust.lower() in ("walk-in", "walk in", "walkin")

            parsed.append({
                "sheet": sheet_name,
                "row": sheet_row_num,
                "reg_raw": reg,
                "reg_norm": _norm_reg(reg) if reg else "",
                "model_name": model_name,
                "sale_date": _bs_to_ad_iso(g(row, "date")),
                "pass_date": _bs_to_ad_iso(g(row, "pass_date")),
                "customer_name": None if walk_in else cust,
                "customer_phone": None if walk_in else (str(g(row, "phone")).strip() if g(row, "phone") is not None else None),
                "helmet_given": bool(re.search(r"yes", str(g(row, "helmet") or ""), re.I)),
                "advance_payment": adv_amt,
                "paid_cash": recv_amt if is_cash else 0.0,
                "paid_bank": 0.0 if is_cash else recv_amt,
                "sale_price": sale_price,
                "due_amount": due_final,
                "transfer_status": "done" if re.search(r"^pass", str(g(row, "status") or "").strip(), re.I) else "pending",
                "notes": " | ".join(filter(None, [
                    str(g(row, "remark")).strip() if g(row, "remark") else None,
                    f"Source: {str(g(row, 'source')).strip()}" if g(row, "source") else None,
                    f"Terms: {term.strip()}" if term.strip() else None,
                ])) or None,
                "witness_name": str(g(row, "witness_name")).strip() if g(row, "witness_name") else None,
                "witness_phone": str(g(row, "witness_phone")).strip() if g(row, "witness_phone") is not None else None,
                "witness_relation": str(g(row, "witness_relation")).strip() if g(row, "witness_relation") else None,
                "is_return": is_return,
                "refund_amount": refund,
                "review_note": "; ".join(review) or None,
            })
    return parsed


@api_router.post("/sales/import")
async def import_sales(file: UploadFile = File(...), confirm: bool = False, cu: dict = Depends(admin_only)):
    content = await file.read()
    parsed = _parse_sales_import_rows(content, file.filename)
    if not parsed:
        raise HTTPException(400, "No sales rows found. Expected a 'Bike/scuty' column with a header row.")

    # Index inventory by normalised registration number, and note which vehicles
    # already have a sale so those rows are skipped rather than duplicated.
    all_v = await db.vehicles.find({}, {"_id": 0, "id": 1, "registration_number": 1, "status": 1, "brand": 1, "model": 1}).to_list(100000)
    inv_by_reg: dict = {}
    for v in all_v:
        if v.get("registration_number"):
            inv_by_reg.setdefault(_norm_reg(v["registration_number"]), v)
    veh_with_sale = {s["vehicle_id"] for s in await db.sales.find({}, {"_id": 0, "vehicle_id": 1}).to_list(100000) if s.get("vehicle_id")}

    # Every row falls into exactly one bucket. Rows we can't parse (no reg#, no date)
    # are skipped like unmatched rows — a bulk historical import shouldn't be blocked
    # by one messy cell out of hundreds.
    to_import, skipped_no_match, skipped_recorded, skipped_bad = [], [], [], []
    seen_regs = set()
    for p in parsed:
        label = f"{p['model_name']} {p['reg_raw'] or ''}".strip()
        base = {"sheet": p["sheet"], "row": p["row"], "sale": label}
        if not p["reg_norm"]:
            skipped_bad.append({**base, "reason": "Couldn't read a registration number"})
            continue
        if not p["sale_date"]:
            skipped_bad.append({**base, "reason": "Couldn't read the sale date"})
            continue
        v = inv_by_reg.get(p["reg_norm"])
        if not v:
            skipped_no_match.append({**base, "reason": "Not in Inventory"})
            continue
        if v["id"] in veh_with_sale or p["reg_norm"] in seen_regs:
            skipped_recorded.append({**base, "reason": "A sale already exists for this vehicle"})
            continue
        seen_regs.add(p["reg_norm"])
        to_import.append({**p, "vehicle_id": v["id"], "vehicle_status": v["status"], "sale": label})

    flagged = sum(1 for r in to_import if r.get("review_note"))
    summary = {
        "total_rows": len(parsed),
        "to_import": len(to_import),
        "flagged_for_review": flagged,
        "skipped_not_in_inventory": len(skipped_no_match),
        "skipped_already_recorded": len(skipped_recorded),
        "errors": len(skipped_bad),
    }

    if not confirm:
        return {
            "committed": False, "inserted": 0, **summary,
            "sample_import": [{"sheet": r["sheet"], "row": r["row"], "sale": r["sale"], "date": r["sale_date"],
                               "price": r["sale_price"], "due": r["due_amount"], "customer": r["customer_name"] or "Walk-in",
                               "returned": r["is_return"], "review_note": r.get("review_note")} for r in to_import[:80]],
            "not_in_inventory": skipped_no_match[:100],
            "already_recorded": skipped_recorded[:60],
            "row_errors": skipped_bad[:60],
            "message": (f"{len(to_import)} sale(s) ready to import"
                        + (f" ({flagged} flagged 'might need attention')" if flagged else "") + ". "
                        f"{len(skipped_no_match)} not in Inventory, "
                        f"{len(skipped_recorded)} already recorded, {len(skipped_bad)} unreadable — all skipped. "
                        "Nothing imported yet — confirm to proceed."),
        }

    now_iso = datetime.now(timezone.utc).isoformat()
    # Reuse customers by (name, phone); create the rest.
    existing_cust = {}
    for c in await db.customers.find({}, {"_id": 0, "id": 1, "name": 1, "contact_number": 1}).to_list(100000):
        existing_cust[(str(c.get("name") or "").strip().lower(), str(c.get("contact_number") or "").strip())] = c["id"]

    inserted = 0
    for r in to_import:
        customer_id = None
        if r["customer_name"]:
            key = (r["customer_name"].strip().lower(), (r["customer_phone"] or "").strip())
            customer_id = existing_cust.get(key)
            if not customer_id:
                customer_id = str(uuid.uuid4())
                await db.customers.insert_one({
                    "id": customer_id, "name": r["customer_name"],
                    "contact_number": r["customer_phone"] or "", "address": None, "id_number": None,
                    "created_at": now_iso, "last_purchase_date": r["sale_date"],
                })
                existing_cust[key] = customer_id

        paid_total = r["advance_payment"] + r["paid_cash"] + r["paid_bank"]
        pm_parts = []
        if r["paid_cash"] > 0: pm_parts.append("Cash")
        if r["paid_bank"] > 0: pm_parts.append("Bank Transfer")
        if r["advance_payment"] > 0: pm_parts.append("Advance")
        sale_doc = {
            "id": str(uuid.uuid4()), "vehicle_id": r["vehicle_id"], "customer_id": customer_id,
            "sale_price": r["sale_price"], "extra_expenses": [], "expenses_total": 0,
            "total_amount": r["sale_price"],
            "payment_method": " + ".join(pm_parts) if pm_parts else "Due",
            "paid_cash": r["paid_cash"], "paid_bank": r["paid_bank"], "advance_payment": r["advance_payment"],
            "due_amount": r["due_amount"],
            "due_date": None,
            "payment_status": "Paid" if r["due_amount"] <= 0 else ("Partial" if paid_total > 0 else "Unpaid"),
            "sale_date": r["sale_date"],
            "ownership_transfer_date": r["pass_date"],
            "helmet_given": r["helmet_given"],
            "notes": r["notes"],
            "witness_name": r["witness_name"], "witness_address": None,
            "witness_phone": r["witness_phone"], "witness_id_number": None,
            "witness_relation": r["witness_relation"],
            "created_by": cu.get("username"), "created_at": now_iso,
            "imported": True,
            "needs_review": bool(r.get("review_note")),
            "review_note": r.get("review_note"),
        }
        if r["is_return"]:
            refund = round(r["refund_amount"], 2)
            sale_doc.update({
                "returned": True, "returned_at": now_iso,
                "returned_status": "available",
                "refund_amount": refund,
                "retained_amount": round(r["sale_price"] - refund, 2),
                "return_notes": "Imported as returned",
                "due_amount": 0,
            })
        await db.sales.insert_one(sale_doc)
        # Flip the vehicle to Sold (or leave it out of stock as the return implies).
        veh_update = {"updated_at": now_iso, "ownership_transfer_status": r["transfer_status"]}
        if r["is_return"]:
            veh_update.update({"status": "available", "sold_date": None, "customer_id": None})
        else:
            veh_update.update({"status": "sold", "sold_date": r["sale_date"],
                               "selling_price": r["sale_price"], "customer_id": customer_id})
        await db.vehicles.update_one({"id": r["vehicle_id"]}, {"$set": veh_update})
        inserted += 1

    await db.audit_logs.insert_one({"action": "sales_bulk_imported", "user": cu["username"],
        "timestamp": now_iso, "details": f"Imported {inserted} sales from {file.filename}"})

    return {"committed": True, **summary, "inserted": inserted,
            "message": f"Imported {inserted} sale{'s' if inserted != 1 else ''}"
                       + (f", {flagged} flagged for review" if flagged else "") + ". "
                       f"{len(skipped_no_match)} skipped (not in Inventory), {len(skipped_recorded)} already recorded."}


@api_router.get("/vehicles/{vid}")
async def get_vehicle(vid: str, cu: dict = Depends(require("vehicles", "view"))):
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    if not v: raise HTTPException(404, "Vehicle not found")
    # Everything else needs only the vehicle, not each other, so it is read in one go (this screen used to wait for nine
    # reads in a row, three of them the same ones twice).
    cutoffs, exps, jobs, default_days, _ = await asyncio.gather(
        _cycle_cutoffs([vid]),
        db.expenses.find({"vehicle_id": vid}, {"_id": 0}).to_list(200),
        db.job_cards.find({"vehicle_id": vid}, {"_id": 0}).to_list(200),
        _default_warranty_days() if v.get("status") == "sold" else _nothing(),
        _attach_active_bookings([v], cu.get("role", "admin")),
    )
    cutoff = cutoffs.get(vid, "")
    _apply_vehicle_costs(v, _since(exps, cutoff), _since(jobs, cutoff))
    v["expenses"] = _since(exps, cutoff)
    v["job_cards"] = _since(jobs[:100], cutoff)
    if default_days is not None:
        _attach_service_history(v, v["job_cards"], default_days)
    return _hide_financials_for_role(v, cu.get("role", "admin"))

class SaleStatusesUpdate(BaseModel):
    ownership_transfer_status: Optional[Literal["pending", "in_progress", "done"]] = None
    sanakhat_status: Optional[Literal["pending", "done"]] = None
    sanakhat_date: Optional[str] = Field(None, pattern=r"^(\d{4}-\d{2}-\d{2})?$")  # "" clears it

@api_router.patch("/vehicles/{vid}/sale-statuses")
async def update_sale_statuses(vid: str, body: SaleStatusesUpdate, cu: dict = Depends(require("sale_statuses", "edit"))):
    """Name-transfer and sanakhat progress on a sold vehicle. Separate from update_vehicle so
    front desk can keep these current without getting general vehicle edit access."""
    upd = {k: val for k, val in body.model_dump().items() if val is not None}
    if not upd:
        raise HTTPException(400, "Nothing to update")
    res = await db.vehicles.update_one({"id": vid}, {"$set": {**upd, "updated_at": datetime.now(timezone.utc).isoformat()}})
    if not res.matched_count:
        raise HTTPException(404, "Vehicle not found")
    return upd

# ── SANAKHAT DESK ─────────────────────────────────────────────────────
# One screen for whoever handles Sanaakhat (ownership termination) cases: every vehicle in the company, whatever its
# stock status, with only the fields needed to find it and its Sanaakhat progress. No prices, purchase details or sales.
SANAKHAT_DESK_FIELDS = {"_id": 0, "id": 1, "brand": 1, "model": 1, "year": 1, "type": 1, "registration_number": 1, "color": 1,
                        "status": 1, "ownership_termination_status": 1, "sanakhat_date": 1, "created_at": 1}

@api_router.get("/sanakhat/vehicles")
async def sanakhat_vehicles(cu: dict = Depends(require("sanakhat", "view"))):
    rows = await db.vehicles.find({}, SANAKHAT_DESK_FIELDS).to_list(5000)
    for v in rows:
        v["ownership_termination_status"] = v.get("ownership_termination_status") if v.get("ownership_termination_status") in ("yes", "no") else "pending"
    rows.sort(key=lambda v: v.get("created_at") or "", reverse=True)
    return rows

class SanakhatUpdate(BaseModel):
    ownership_termination_status: Optional[Literal["yes", "no", "pending"]] = None
    sanakhat_date: Optional[str] = None  # YYYY-MM-DD; "" clears it

@api_router.patch("/sanakhat/vehicles/{vid}")
async def sanakhat_update(vid: str, body: SanakhatUpdate, cu: dict = Depends(require("sanakhat", "edit"))):
    upd = {}
    if body.ownership_termination_status is not None:
        upd["ownership_termination_status"] = body.ownership_termination_status
    if body.sanakhat_date is not None:
        d = body.sanakhat_date.strip()
        if d and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            raise HTTPException(400, "Date must look like 2026-11-06")
        upd["sanakhat_date"] = d or None
    if not upd:
        raise HTTPException(400, "Nothing to update")
    res = await db.vehicles.update_one({"id": vid}, {"$set": {**upd, "updated_at": datetime.now(timezone.utc).isoformat()}})
    if not res.matched_count:
        raise HTTPException(404, "Vehicle not found")
    return upd

@api_router.put("/vehicles/{vid}")
async def update_vehicle(vid: str, vehicle: VehicleUpdate, cu: dict = Depends(require_any("vehicles", {"edit", "edit_basic"}))):
    existing = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    if not existing: raise HTTPException(404, "Vehicle not found")
    confirm_reused_registration = vehicle.confirm_reused_registration
    upd = {k: val for k, val in vehicle.model_dump(exclude={"confirm_reused_registration"}).items() if val is not None}
    if cu.get("role") != "admin":
        upd.pop("minimum_selling_price", None)  # otherwise anyone who can edit a vehicle could lower the floor
    role = cu.get("role", "admin")
    if role == "stock_supervisor" and not cu.get("access_grant"):
        upd.pop("selling_price", None)
    if role == "parts_supervisor" and not cu.get("access_grant"):
        upd = {k: val for k, val in upd.items() if k in PARTS_VEHICLE_FIELDS}
    if upd.get("registration_number") and upd["registration_number"].strip().lower() != (existing.get("registration_number") or "").strip().lower():
        # Same "ask before reusing a closed-out plate" rule as create_vehicle.
        dup_matches = await db.vehicles.find(
            {"id": {"$ne": vid}, "registration_number": {"$regex": f"^{re.escape(upd['registration_number'].strip())}$", "$options": "i"}},
            {"_id": 0, "id": 1, "status": 1, "brand": 1, "model": 1, "year": 1, "sold_date": 1},
        ).to_list(100)
        dup = next((m for m in dup_matches if not _sold_over_30_days(m)), None)
        if dup:
            if dup.get("status") not in ("sold", "scrap"):
                raise HTTPException(400, f"Registration number '{upd['registration_number']}' is already in stock")
            if not confirm_reused_registration:
                when = f" on {dup['sold_date']}" if dup.get("sold_date") else ""
                raise HTTPException(409, {
                    "code": "duplicate_registration_closed",
                    "message": f"'{upd['registration_number']}' already exists as {dup.get('brand', '')} {dup.get('model', '')} {dup.get('year', '')} — marked {dup['status']}{when}. Reuse it on this vehicle anyway?",
                })
    await _assert_not_booked(vid, upd.get("status"))
    upd["updated_at"] = datetime.now(timezone.utc).isoformat()
    # Same pre_repair_status bookkeeping as PATCH /vehicles/{vid}/status — keep the edit form
    # and the quick status control in sync so a completed job card knows where to send the
    # vehicle back to (see update_job).
    _new_status = upd.get("status", existing.get("status"))
    if _new_status == "in_repair" and existing.get("status") != "in_repair":
        upd["pre_repair_status"] = existing.get("status")
    elif _new_status != "in_repair" and existing.get("status") == "in_repair":
        upd["pre_repair_status"] = None
    if upd.get("status") == "sold" and "sold_date" not in upd:
        # Preserve the original sale date if this vehicle was sold before — otherwise
        # re-marking Sold (e.g. after a warranty repair stint) resets the sale date
        # and the warranty clock to today.
        upd["sold_date"] = existing.get("sold_date") or datetime.now(timezone.utc).date().isoformat()

    # Marking a vehicle Sold directly (Inventory/Edit/quick-status) bypasses the Sales form —
    # auto-create the matching sale record so it still shows up in the Sales tab.
    became_sold = upd.get("status") == "sold" and existing.get("status") != "sold"
    sale_price = upd.get("selling_price", existing.get("selling_price")) or existing.get("purchase_price", 0)
    if became_sold and not existing.get("selling_price") and "selling_price" not in upd:
        upd["selling_price"] = sale_price

    # Unlisted vehicles are hidden from the storefront specifically because they had
    # no price yet ("Move ... With No Price To Unlisted" in Inventory) — the moment a
    # price is added, it's ready to sell, so relist it automatically instead of making
    # someone remember to flip the status separately. The edit form always re-submits
    # the current status (even when untouched), so this checks the resulting status
    # rather than requiring it be absent from the payload — an explicit status change
    # to something other than "unlisted" in the same request still wins.
    if (upd.get("status", existing.get("status")) == "unlisted"
            and not existing.get("selling_price") and upd.get("selling_price")):
        upd["status"] = "available"

    new_sale = became_sold and not await db.sales.find_one({"vehicle_id": vid, "returned": {"$ne": True}})
    if new_sale:
        _check_min_price({**existing, **upd}, sale_price)

    r = await db.vehicles.update_one({"id": vid}, {"$set": upd})
    if r.matched_count == 0: raise HTTPException(404, "Vehicle not found")
    if any(k in upd for k in ("vendor_id", "linked_contact_type", "linked_contact_id")):
        await _sync_vendor_commission_expense({**existing, **upd})

    if new_sale:
        sale_date = upd.get("sold_date", existing.get("sold_date")) or datetime.now(timezone.utc).date().isoformat()
        await db.sales.insert_one({
            "id": str(uuid.uuid4()),
            "vehicle_id": vid,
            "customer_id": upd.get("customer_id", existing.get("customer_id")),
            "sale_price": sale_price,
            "list_price": existing.get("selling_price") or sale_price,
            "extra_expenses": [],
            "expenses_total": 0,
            "total_amount": sale_price,
            "payment_method": "Due",
            "paid_cash": 0,
            "paid_bank": 0,
            "due_amount": sale_price,
            "due_date": None,
            "payment_status": "Unpaid",
            "sale_date": sale_date,
            "notes": "Auto-created: vehicle marked Sold directly from Inventory",
            "created_by": cu.get("username"),
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

    await db.audit_logs.insert_one({"action": "vehicle_updated", "vehicle_id": vid,
        "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": f"Updated fields: {list(upd.keys())}"})
    asyncio.create_task(_notify_storefront())
    return _hide_financials_for_role(await db.vehicles.find_one({"id": vid}, {"_id": 0}), role)

VEHICLE_STATUSES = {"available", "reserved", "sold", "unlisted", "scrap", "in_repair"}

async def _assert_not_booked(vid: str, new_status: Optional[str]):
    """A vehicle held by an active booking can only leave Reserved through that booking
    (record the sale, or withdraw it) — otherwise the deposit would be orphaned."""
    if new_status and new_status != "reserved" and await db.bookings.find_one({"vehicle_id": vid, "status": "active"}, {"_id": 0, "id": 1}):
        raise HTTPException(400, "This vehicle has an active booking — record the sale or withdraw the booking first")

# Status-only update, separate from the full PUT /vehicles/{vid} above: this is what lets
# parts_supervisor (edit_status only, not full edit — see ROLE_PERMISSIONS) move a vehicle
# through the repair pipeline without exposing the rest of the vehicle record to editing.
@api_router.patch("/vehicles/{vid}/status")
async def update_vehicle_status(vid: str, body: VehicleStatusUpdate, cu: dict = Depends(require_any("vehicles", {"edit", "edit_status"}))):
    if body.status not in VEHICLE_STATUSES:
        raise HTTPException(400, f"Invalid status '{body.status}'")

    role = cu.get("role", "admin")
    has_full_edit = role == "admin" or "edit" in ROLE_PERMISSIONS.get(role, {}).get("vehicles", set())

    existing = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    if not existing: raise HTTPException(404, "Vehicle not found")
    await _assert_not_booked(vid, body.status)

    if not has_full_edit:
        # Scoped-access roles (e.g. parts_supervisor) may only move a vehicle between the
        # statuses their permission covers — never touch Sold/Reserved/Unlisted vehicles.
        if existing.get("status") not in PARTS_ALLOWED_STATUSES or body.status not in PARTS_ALLOWED_STATUSES:
            raise HTTPException(403, "You do not have permission to set this vehicle status")

    upd = {"status": body.status, "updated_at": datetime.now(timezone.utc).isoformat()}
    # Remember where the vehicle came from when it enters Repair, so a completed job card can
    # send it back there (see update_job); clear it once it leaves Repair by any route.
    if body.status == "in_repair" and existing.get("status") != "in_repair":
        upd["pre_repair_status"] = existing.get("status")
    elif body.status != "in_repair" and existing.get("status") == "in_repair":
        upd["pre_repair_status"] = None
    if body.status == "sold":
        # Preserve the original sale date if this vehicle was sold before (e.g. it was
        # flipped to In Repair for a warranty return and is now being flipped back) —
        # otherwise this would reset the sale date and the warranty clock to today.
        upd["sold_date"] = existing.get("sold_date") or datetime.now(timezone.utc).date().isoformat()

    became_sold = body.status == "sold" and existing.get("status") != "sold"
    sale_price = existing.get("selling_price") or existing.get("purchase_price", 0)
    if became_sold and not existing.get("selling_price"):
        upd["selling_price"] = sale_price

    new_sale = became_sold and not await db.sales.find_one({"vehicle_id": vid, "returned": {"$ne": True}})
    if new_sale:
        _check_min_price(existing, sale_price)

    r = await db.vehicles.update_one({"id": vid}, {"$set": upd})
    if r.matched_count == 0: raise HTTPException(404, "Vehicle not found")

    if new_sale:
        await db.sales.insert_one({
            "id": str(uuid.uuid4()),
            "vehicle_id": vid,
            "customer_id": existing.get("customer_id"),
            "sale_price": sale_price,
            "list_price": existing.get("selling_price") or sale_price,
            "extra_expenses": [],
            "expenses_total": 0,
            "total_amount": sale_price,
            "payment_method": "Due",
            "paid_cash": 0,
            "paid_bank": 0,
            "due_amount": sale_price,
            "due_date": None,
            "payment_status": "Unpaid",
            "sale_date": upd["sold_date"],
            "notes": "Auto-created: vehicle marked Sold directly from Inventory",
            "created_by": cu.get("username"),
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

    await db.audit_logs.insert_one({"action": "vehicle_status_updated", "vehicle_id": vid,
        "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": f"Status changed from {existing.get('status')} to {body.status}"})
    asyncio.create_task(_notify_storefront())
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    return _hide_financials_for_role(v, role)

# Lets Vehicle Detail / Sold Stock show the refund-preview numbers before opening the return
# modal, without the caller having to know which sale record is currently active for this
# vehicle — there's no time limit on this (unlike the warranty window), a vehicle sold years
# ago can still be returned, so this just looks for whichever sale hasn't been returned yet.
@api_router.get("/vehicles/{vid}/active-sale")
async def get_active_sale(vid: str, cu: dict = Depends(require("sales", "edit"))):
    sale = await db.sales.find_one({"vehicle_id": vid, "returned": {"$ne": True}}, {"_id": 0}, sort=[("created_at", -1)])
    if not sale:
        raise HTTPException(404, "No active sale found for this vehicle")
    return sale

# Recondition-house return: unlike the plain status dropdown above (which the /sales/reconcile
# ribbon is specifically meant to catch if someone bypasses proper channels), this is the one
# sanctioned path for taking a sold vehicle back. The shop assesses the vehicle's condition and
# refunds only part of what the customer paid, keeping the rest — so the sale record is
# tagged "returned" (not deleted) with that split preserved, and the vehicle re-enters stock at
# whatever status the assessment calls for. There is no time limit — a vehicle can come back
# for return long after its warranty window has closed.
@api_router.post("/vehicles/{vid}/return")
async def return_vehicle(vid: str, body: VehicleReturnRequest, cu: dict = Depends(admin_only)):
    existing = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    if not existing: raise HTTPException(404, "Vehicle not found")
    if existing.get("status") != "sold":
        raise HTTPException(400, f"Vehicle is not currently marked Sold (status: {existing.get('status')})")

    sale = await db.sales.find_one({"vehicle_id": vid, "returned": {"$ne": True}}, sort=[("created_at", -1)])
    if not sale:
        raise HTTPException(404, "No active sale found for this vehicle")

    total_amount = sale.get("total_amount", 0)
    if not (0 <= body.refund_amount <= total_amount):
        raise HTTPException(400, f"Refund amount must be between 0 and the sale total ({total_amount})")
    if body.new_status not in VEHICLE_STATUSES or body.new_status == "sold":
        raise HTTPException(400, f"Invalid return status '{body.new_status}'")

    refund_amount = round(body.refund_amount, 2)
    retained_amount = round(total_amount - refund_amount, 2)
    now_iso = datetime.now(timezone.utc).isoformat()

    # Freeze this sale's cost (before the vehicle is reset) so its profit stays what it was.
    # A vendor-linked vehicle keeps its purchase price: the shop still owes the vendor for it.
    vendor_linked = bool(existing.get("vendor_id") or existing.get("linked_contact_type") == "vendor")
    fresh = {"accessories_cost": 0, "sanakhat_cost": 0, "purchase_date": now_iso[:10]}
    if not vendor_linked:
        fresh["purchase_price"] = refund_amount  # what the shop paid to take it back
    # Net cost this sale absorbs = its full cost minus what the vehicle is worth on re-entry, so
    # (retained revenue - cost_at_return) is the sale's true profit.
    cost_at_return = 0.0  # a return's profit is what we kept (retained_amount)

    await db.sales.update_one({"id": sale["id"]}, {"$set": {
        "cost_at_return": cost_at_return,
        "prev_purchase_price": existing.get("purchase_price"), "prev_purchase_date": existing.get("purchase_date"),
        "prev_accessories_cost": existing.get("accessories_cost"), "prev_sanakhat_cost": existing.get("sanakhat_cost"),
        "returned": True,
        "returned_at": now_iso,
        "returned_status": body.new_status,
        "refund_amount": refund_amount,
        "retained_amount": retained_amount,
        "return_notes": body.notes,
        "due_amount": 0,
    }})

    await db.vehicles.update_one({"id": vid}, {"$set": {
        "status": body.new_status,
        "sold_date": None,
        "customer_id": None,
        "updated_at": now_iso,
        **fresh,
    }})

    await db.audit_logs.insert_one({"action": "vehicle_returned", "vehicle_id": vid,
        "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": f"Sale {sale['id']} returned with {refund_amount} refunded, vehicle set to {body.new_status}"})

    await _sale_to_finance(sale["id"])  # the customer now owes only what the shop kept
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    return {"vehicle": v, "refund_amount": refund_amount, "retained_amount": retained_amount}

@api_router.post("/sales/{sid}/undo-return")
async def undo_sale_return(sid: str, cu: dict = Depends(admin_only)):
    """Reverse a return that shouldn't have happened: the sale goes back to a normal sale
    and the vehicle back to Sold. Only works if the vehicle hasn't since been resold."""
    s = await db.sales.find_one({"id": sid}, {"_id": 0})
    if not s: raise HTTPException(404, "Sale not found")
    if not s.get("returned"): raise HTTPException(400, "This sale is not marked returned")
    other = await db.sales.find_one({"vehicle_id": s["vehicle_id"], "returned": {"$ne": True}, "id": {"$ne": sid}})
    if other:
        raise HTTPException(400, "That vehicle has another active sale — can't undo this return")
    paid_total = (s.get("paid_cash") or 0) + (s.get("paid_bank") or 0) + (s.get("advance_payment") or 0)
    due_amount = max(round((s.get("total_amount") or 0) - paid_total, 2), 0)
    payment_status = "Paid" if due_amount <= 0 else ("Partial" if paid_total > 0 else "Unpaid")
    await db.sales.update_one({"id": sid}, {"$set": {
        "returned": False, "due_amount": due_amount, "payment_status": payment_status,
        "returned_at": None, "returned_status": None, "refund_amount": None,
        "retained_amount": None, "return_notes": None, "cost_at_return": None,
        "prev_purchase_price": None, "prev_purchase_date": None,
        "prev_accessories_cost": None, "prev_sanakhat_cost": None,
    }})
    await db.vehicles.update_one({"id": s["vehicle_id"]}, {"$set": {
        "status": "sold", "sold_date": s.get("sale_date"), "customer_id": s.get("customer_id"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        # Put back the cost fields the return reset (absent on returns made before that existed).
        **({"purchase_price": s["prev_purchase_price"], "purchase_date": s.get("prev_purchase_date"),
            "accessories_cost": s.get("prev_accessories_cost") or 0, "sanakhat_cost": s.get("prev_sanakhat_cost") or 0}
           if s.get("prev_purchase_price") is not None else {}),
    }})
    await db.audit_logs.insert_one({"action": "vehicle_return_undone", "vehicle_id": s["vehicle_id"],
        "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
        "details": f"Return on sale {sid} reversed — vehicle back to Sold"})
    await _sale_to_finance(sid)  # the bill goes back to the full amount
    return {"message": "Return reversed — vehicle back to Sold"}

@api_router.delete("/vehicles/{vid}")
async def delete_vehicle(vid: str, cu: dict = Depends(admin_only)):
    r = await db.vehicles.delete_one({"id": vid})
    if r.deleted_count == 0: raise HTTPException(404, "Vehicle not found")
    await db.expenses.delete_many({"vehicle_id": vid})
    await db.job_cards.delete_many({"vehicle_id": vid})
    # Otherwise a sale record survives with no vehicle to resolve — it still counts in the
    # Sales tab total but can never show up in Sold Stock, silently desyncing the two counts.
    await db.sales.delete_many({"vehicle_id": vid})
    await db.bookings.delete_many({"vehicle_id": vid})
    asyncio.create_task(_notify_storefront())
    return {"message": "Deleted"}

@api_router.get("/vehicles/{vid}/qr-data")
async def get_vehicle_qr(vid: str, request: Request):
    # Unauthenticated -- current_company_id is never set here, so db.vehicles.find_one runs
    # unscoped (see _ScopedCollection._scoped: it only adds a company_id filter when one is
    # set). The "contact" field below must therefore look up THIS vehicle's own company
    # explicitly by id, not rely on request-scoping -- otherwise every tenant's QR code
    # would show whichever company happened to be scoped in some other unrelated request.
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    if not v: raise HTTPException(404, "Not found")
    await portal_bridge.enforce_feature(request.url.path, v.get("company_id"))
    settings = await db.settings.find_one({"company_id": v.get("company_id")}, {"_id": 0}) or {}
    contact = settings.get("business_name") or "Auto Stock Manager"
    if settings.get("contact_phone"):
        contact += f" · {settings['contact_phone']}"
    return {"id": v["id"], "brand": v.get("brand"), "model": v.get("model"),
            "variant": v.get("variant"), "year": v.get("year"),
            "engine_cc": v.get("engine_cc"), "fuel_type": v.get("fuel_type"),
            "color": v.get("color"), "ownership_number": v.get("ownership_number"),
            "kilometer_run": v.get("kilometer_run"), "condition": v.get("condition"),
            "selling_price": v.get("selling_price"), "minimum_selling_price": v.get("minimum_selling_price"),
            "registration_number": v.get("registration_number"), "status": v.get("status"),
            "contact": contact}

# ── EXPENSES ──────────────────────────────────────────────────────────
@api_router.get("/vehicles/{vid}/expenses")
async def get_expenses(vid: str, cu: dict = Depends(require("expenses", "view"))):
    return _since(await db.expenses.find({"vehicle_id": vid}, {"_id": 0}).to_list(200), (await _cycle_cutoffs([vid])).get(vid, ""))

@api_router.post("/expenses")
async def create_expense(exp: ExpenseCreate, cu: dict = Depends(require("expenses", "create"))):
    if not await db.vehicles.find_one({"id": exp.vehicle_id}, {"_id": 0, "id": 1}):
        raise HTTPException(404, "Vehicle not found")
    e = exp.model_dump()
    e["id"] = str(uuid.uuid4())
    e["date"] = e.get("date") or datetime.now(timezone.utc).date().isoformat()
    e["added_by"] = cu["username"]
    e["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.expenses.insert_one(e)
    e.pop("_id", None)
    return e

@api_router.delete("/expenses/{eid}")
async def delete_expense(eid: str, cu: dict = Depends(require("expenses", "delete"))):
    r = await db.expenses.delete_one({"id": eid})
    if r.deleted_count == 0: raise HTTPException(404, "Expense not found")
    return {"message": "Deleted"}

# ── JOB CARDS ─────────────────────────────────────────────────────────
@api_router.get("/jobs")
async def get_jobs(status: Optional[str] = None, vehicle_id: Optional[str] = None, vehicle_status: Optional[str] = None, cu: dict = Depends(require("jobs", "view"))):
    q = {}
    if status and status != "all": q["status"] = status
    if vehicle_id: q["vehicle_id"] = vehicle_id
    jobs = await db.job_cards.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)
    if not jobs:
        return []
    # Batch-load current vehicle status in one query (avoids N+1) so the frontend can show/filter
    # by the vehicle's live pipeline stage (available/sold/in_repair/...) alongside the job's own status.
    ids = list({j["vehicle_id"] for j in jobs if j.get("vehicle_id")})
    status_by_vehicle: dict = {}
    service_no: dict = {}
    if ids:
        # The vehicles and their job cards are read at the same time (only the sold vehicles' cards are used, picked out below).
        vs, all_cards = await asyncio.gather(
            db.vehicles.find({"id": {"$in": ids}}, {"_id": 0, "id": 1, "status": 1, "sold_date": 1}).to_list(10000),
            db.job_cards.find({"vehicle_id": {"$in": ids}},
                              {"_id": 0, "id": 1, "vehicle_id": 1, "job_date": 1, "created_at": 1, "is_warranty": 1, "after_sale": 1}).to_list(20000),
        )
        status_by_vehicle = {v["id"]: v.get("status") for v in vs}
        # 1st / 2nd / ... service after the sale, numbered over all of the vehicle's job cards
        # (not just this filtered page) so the number doesn't shift with the filter.
        sold = [v for v in vs if v.get("status") == "sold"]
        if sold:
            sold_jobs: dict = {}
            for j in all_cards:
                sold_jobs.setdefault(j["vehicle_id"], []).append(j)
            for v in sold:
                service_no.update(_service_numbers(v, sold_jobs.get(v["id"], [])))
    for j in jobs:
        j["vehicle_status"] = status_by_vehicle.get(j.get("vehicle_id"))
        j["service_no"] = service_no.get(j["id"])
    if vehicle_status and vehicle_status != "all":
        jobs = [j for j in jobs if j.get("vehicle_status") == vehicle_status]
    return jobs

async def _job_part_current_stock(part_id: str, component_name: Optional[str]):
    """Looks up the current usable stock for a job-card part row — either a plain part's own
    `quantity`, or (when component_name is set) one named item inside a Set's checklist, which
    is tracked independently of the set's own whole-set quantity. Returns (current, label) or
    (None, None) if the part/component no longer exists."""
    if component_name:
        pp = await db.spare_parts.find_one({"id": part_id}, {"_id": 0, "name": 1, "set_components": 1})
        if not pp: return None, None
        comp = next((c for c in pp.get("set_components", []) if c.get("name") == component_name), None)
        if not comp: return None, None
        return comp.get("stock", 0), f"{pp.get('name')} — {component_name}"
    pp = await db.spare_parts.find_one({"id": part_id}, {"_id": 0, "name": 1, "quantity": 1})
    if not pp: return None, None
    return pp.get("quantity", 0), pp.get("name")

async def _job_part_set_stock(part_id: str, component_name: Optional[str], new_value: int):
    if component_name:
        await db.spare_parts.update_one({"id": part_id, "set_components.name": component_name}, {"$set": {"set_components.$.stock": new_value}})
    else:
        await db.spare_parts.update_one({"id": part_id}, {"$set": {"quantity": new_value}})

@api_router.post("/jobs")
async def create_job(job: JobCardCreate, cu: dict = Depends(require("jobs", "create"))):
    count = await db.job_cards.count_documents({})
    jc = job.model_dump()
    jc["id"] = str(uuid.uuid4())
    jc["job_number"] = f"JC-{datetime.now(timezone.utc).year}-{str(count + 1).zfill(3)}"
    jc["status"] = "pending"; jc["actual_cost"] = None
    jc["created_at"] = datetime.now(timezone.utc).isoformat()
    jc["completed_at"] = None; jc["created_by"] = cu["username"]
    if job.is_external:
        jc["vehicle_id"] = None
        if not job.vehicle_brand or not job.vehicle_model or not job.registration_number:
            raise HTTPException(400, "Brand, model and registration number are required for external vehicles")
    else:
        if not job.vehicle_id: raise HTTPException(400, "vehicle_id is required")
        v = await db.vehicles.find_one({"id": job.vehicle_id}, {"_id": 0})
        if not v: raise HTTPException(404, "Vehicle not found")
        if v.get("status") == "sold":
            # Every job card after the sale is tracked as the vehicle's next service. While the
            # warranty is awaiting its 1st service or active it's a warranty job (labour free,
            # parts charged); once it has expired or been voided it's a normal paid service.
            prior = await db.job_cards.find({"vehicle_id": v["id"]}, {"_id": 0}).to_list(200)
            w = _warranty_info(v, await _default_warranty_days(), prior)
            jc["after_sale"] = True
            if w["status"] in ("awaiting", "active"):
                jc["is_warranty"] = True
                jc["labour_charge"] = 0
        # A Reserved (booked) vehicle still gets prepared for delivery; it stays Reserved so the booking is untouched.
        elif v.get("status") not in ("available", "in_repair", "reserved"):
            raise HTTPException(400, "Job cards can only be created for Available, Reserved, In Repair or Sold vehicles")
        jc["vehicle_brand"] = v.get("brand"); jc["vehicle_model"] = v.get("model")
        jc["vehicle_year"] = v.get("year"); jc["registration_number"] = v.get("registration_number")
    await db.job_cards.insert_one(jc)
    jc.pop("_id", None)
    # Opening a job card moves the vehicle into the Repair stage automatically. Skipped for
    # warranty jobs (the vehicle stays Sold) and external vehicles (no inventory record).
    # pre_repair_status records where it came from so it can be flipped back once every job
    # card on it is completed (see update_job).
    if jc.get("vehicle_id") and not jc.get("is_warranty") and v.get("status") == "available":
        await db.vehicles.update_one(
            {"id": jc["vehicle_id"]},
            {"$set": {"status": "in_repair", "pre_repair_status": "available",
                      "updated_at": datetime.now(timezone.utc).isoformat()}},
        )
        await db.audit_logs.insert_one({"action": "vehicle_status_updated", "vehicle_id": jc["vehicle_id"],
            "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": f"Status changed from available to in_repair (job card {jc['job_number']} opened)"})
        asyncio.create_task(_notify_storefront())
    # Deduct parts (or, for a Set, one specific component within it) from spare parts inventory and log transactions
    for part in jc.get("parts", []):
        part_id = part.get("part_id")
        component_name = part.get("component_name")
        qty = int(part.get("quantity", 0))
        if part_id and qty > 0:
            current, part_label = await _job_part_current_stock(part_id, component_name)
            if current is not None:
                await _job_part_set_stock(part_id, component_name, max(0, current - qty))
                txn = {
                    "id": str(uuid.uuid4()), "part_id": part_id, "part_name": part_label,
                    "type": "out", "quantity": qty, "reason": "Used in Job Card",
                    "date": datetime.now(timezone.utc).isoformat()[:10],
                    "job_id": jc["id"], "notes": f"Job {jc['job_number']}",
                    "created_by": cu.get("username"), "created_at": datetime.now(timezone.utc).isoformat(),
                }
                await db.part_transactions.insert_one(txn)
    return jc

@api_router.put("/jobs/{jid}")
async def update_job(jid: str, job: JobCardUpdate, cu: dict = Depends(require("jobs", "edit"))):
    existing = await db.job_cards.find_one({"id": jid}, {"_id": 0})
    if not existing: raise HTTPException(404, "Job not found")
    upd = {k: v for k, v in job.model_dump().items() if v is not None}
    if upd.get("status") == "completed":
        upd["completed_at"] = datetime.now(timezone.utc).isoformat()
    upd["updated_at"] = datetime.now(timezone.utc).isoformat()

    if "parts" in upd:
        old_parts = existing.get("parts", []) or []
        new_parts = upd["parts"] or []
        old_sig = {(p.get("part_id"), p.get("part_name"), int(p.get("quantity", 0))) for p in old_parts}
        new_sig = {(p.get("part_id"), p.get("part_name"), int(p.get("quantity", 0))) for p in new_parts}
        # A completed job that gets its parts list changed (e.g. another item added)
        # wasn't actually finished — reopen it, unless the caller already set a status
        # explicitly in this same request. Keeps every other field untouched.
        if old_sig != new_sig and existing.get("status") == "completed" and "status" not in upd:
            upd["status"] = "in_progress"
            upd["completed_at"] = None

        # Keyed by (part_id, component_name) — a plain part's key has component_name=None, a
        # specific item used out of a Set is keyed separately per item so two different items
        # from the same set (or a component alongside the same set's other components) each
        # diff independently instead of colliding on a shared part_id.
        old_qtys, new_qtys = {}, {}
        for p in old_parts:
            if p.get("part_id"):
                key = (p["part_id"], p.get("component_name"))
                old_qtys[key] = old_qtys.get(key, 0) + int(p.get("quantity", 0))
        for p in new_parts:
            if p.get("part_id"):
                key = (p["part_id"], p.get("component_name"))
                new_qtys[key] = new_qtys.get(key, 0) + int(p.get("quantity", 0))
        diffs = {}
        stock_info = {}
        for key in set(old_qtys) | set(new_qtys):
            diff = new_qtys.get(key, 0) - old_qtys.get(key, 0)
            if diff == 0: continue
            part_id, component_name = key
            current, part_label = await _job_part_current_stock(part_id, component_name)
            if current is None: continue
            if diff > 0 and current < diff:
                raise HTTPException(400, f"Not enough stock for {part_label}: only {current} left")
            diffs[key] = diff
            stock_info[key] = (current, part_label)
        for key, diff in diffs.items():
            part_id, component_name = key
            current, part_label = stock_info[key]
            await _job_part_set_stock(part_id, component_name, max(0, current - diff))
            txn = {
                "id": str(uuid.uuid4()), "part_id": part_id, "part_name": part_label,
                "type": "out" if diff > 0 else "in", "quantity": abs(diff),
                "reason": "Used in Job Card" if diff > 0 else "Removed from Job Card",
                "date": datetime.now(timezone.utc).date().isoformat(),
                "job_id": jid, "notes": f"Job {existing.get('job_number')} updated",
                "created_by": cu.get("username"), "created_at": datetime.now(timezone.utc).isoformat(),
            }
            await db.part_transactions.insert_one(txn)

    r = await db.job_cards.update_one({"id": jid}, {"$set": upd})
    if r.matched_count == 0: raise HTTPException(404, "Job not found")
    result = await db.job_cards.find_one({"id": jid}, {"_id": 0})

    # Completing the last open job card on a vehicle takes it back out of the Repair stage.
    # If pre_repair_status is on record (it was moved into repair from another stage), flip
    # straight back to that. If it isn't (the vehicle was entered directly as In Repair),
    # leave it put and tell the client to prompt the user for where it should go.
    became_completed = upd.get("status") == "completed" and existing.get("status") != "completed"
    if became_completed and existing.get("vehicle_id") and not existing.get("is_warranty"):
        veh = await db.vehicles.find_one({"id": existing["vehicle_id"]}, {"_id": 0})
        if veh and veh.get("status") == "in_repair":
            other_open = await db.job_cards.count_documents({
                "vehicle_id": existing["vehicle_id"],
                "id": {"$ne": jid},
                "status": {"$in": ["pending", "in_progress"]},
            })
            if other_open == 0:
                prev = veh.get("pre_repair_status")
                # "sold" goes through the prompt too — re-selling needs a human (and a sale record).
                if prev and prev not in ("in_repair", "sold"):
                    await db.vehicles.update_one(
                        {"id": existing["vehicle_id"]},
                        {"$set": {"status": prev, "pre_repair_status": None,
                                  "updated_at": datetime.now(timezone.utc).isoformat()}},
                    )
                    await db.audit_logs.insert_one({"action": "vehicle_status_updated", "vehicle_id": existing["vehicle_id"],
                        "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
                        "details": f"Status changed from in_repair to {prev} (job card {existing.get('job_number')} completed)"})
                    asyncio.create_task(_notify_storefront())
                    result["vehicle_status_change"] = {"flipped_to": prev, "vehicle_id": existing["vehicle_id"]}
                else:
                    result["vehicle_status_change"] = {"needs_choice": True, "vehicle_id": existing["vehicle_id"]}

    return result

@api_router.delete("/jobs/{jid}")
async def delete_job(jid: str, cu: dict = Depends(require("jobs", "delete"))):
    r = await db.job_cards.delete_one({"id": jid})
    if r.deleted_count == 0: raise HTTPException(404, "Job not found")
    return {"message": "Deleted"}

# ── WARRANTY TRACKER ──────────────────────────────────────────────────
@api_router.get("/warranties")
async def get_warranties(cu: dict = Depends(require("warranty", "view"))):
    """Every sold vehicle with its warranty window, the buyer's contact, and its in-shop
    warranty service history (warranty job cards), so front desk can follow up."""
    # Independent reads are asked at the same time (the database is in another city): the company's warranty length with the
    # sold vehicles, then the buyers with the job cards.
    default_days, vehicles = await asyncio.gather(
        _default_warranty_days(),
        db.vehicles.find(
            {"status": "sold"},
            {"_id": 0, "id": 1, "brand": 1, "model": 1, "variant": 1, "year": 1, "registration_number": 1,
             "status": 1, "sold_date": 1, "customer_id": 1, "warranty_days": 1, "warranty_void": 1,
             "warranty_void_reason": 1, "warranty_voided_at": 1, "warranty_voided_by": 1},
        ).to_list(5000),
    )
    if not vehicles:
        return {"default_days": default_days, "warranties": []}
    ids = [v["id"] for v in vehicles]
    cust_ids = list({v["customer_id"] for v in vehicles if v.get("customer_id")})
    customer_rows, job_rows = await asyncio.gather(
        db.customers.find({"id": {"$in": cust_ids}}, {"_id": 0, "id": 1, "name": 1, "contact_number": 1}).to_list(5000) if cust_ids else _no_rows(),
        db.job_cards.find(
            {"vehicle_id": {"$in": ids}},
            {"_id": 0, "id": 1, "vehicle_id": 1, "job_number": 1, "job_date": 1, "created_at": 1, "status": 1,
             "work_description": 1, "is_warranty": 1, "after_sale": 1}).to_list(20000),
    )
    customers = {c["id"]: c for c in customer_rows}
    jobs_by_vehicle: dict = {}
    for j in job_rows:
        jobs_by_vehicle.setdefault(j["vehicle_id"], []).append(j)
    out = []
    for v in vehicles:
        jobs = jobs_by_vehicle.get(v["id"], [])
        w = _warranty_info(v, default_days, jobs)
        if w["status"] == "none":
            continue
        c = customers.get(v.get("customer_id")) or {}
        # Every service at the shop since the sale, newest first, numbered 1st, 2nd, ...
        services = [{**j, "service_no": i + 1, "is_warranty": bool(j.get("is_warranty"))}
                    for i, j in enumerate(_post_sale_jobs(v, jobs))][::-1]
        out.append({
            "vehicle_id": v["id"], "brand": v.get("brand"), "model": v.get("model"), "variant": v.get("variant"),
            "year": v.get("year"), "registration_number": v.get("registration_number"), "sold_date": v.get("sold_date"),
            "customer_name": c.get("name"), "customer_contact": c.get("contact_number"),
            "warranty": w, "services": services,
        })
    # Active, then awaiting 1st service (soonest to expire on top), then expired and void (most recent first).
    order = {"active": 0, "awaiting": 1, "expired": 2, "void": 3}
    out.sort(key=lambda r: (order[r["warranty"]["status"]],
                            r["warranty"]["days_left"] if r["warranty"]["status"] in ("active", "awaiting") else -r["warranty"]["days_left"]))
    return {"default_days": default_days, "warranties": out}

async def _sold_vehicle_or_404(vid: str) -> dict:
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0})
    if not v: raise HTTPException(404, "Vehicle not found")
    if v.get("status") != "sold": raise HTTPException(400, "Only sold vehicles have a warranty")
    return v

async def _warranty_audit(vid: str, cu: dict, details: str):
    await db.audit_logs.insert_one({"action": "warranty_updated", "vehicle_id": vid, "user": cu["username"],
        "timestamp": datetime.now(timezone.utc).isoformat(), "details": details})

@api_router.post("/warranties/{vid}/void")
async def void_warranty(vid: str, body: WarrantyVoid, cu: dict = Depends(require("warranty", "edit"))):
    """Front desk records that the customer had the vehicle serviced outside the shop."""
    await _sold_vehicle_or_404(vid)
    now = datetime.now(timezone.utc).isoformat()
    await db.vehicles.update_one({"id": vid}, {"$set": {
        "warranty_void": True, "warranty_void_reason": body.reason.strip(),
        "warranty_voided_at": now, "warranty_voided_by": cu["username"], "updated_at": now}})
    await _warranty_audit(vid, cu, f"Warranty voided: {body.reason.strip()}")
    return {"message": "Warranty voided"}

@api_router.post("/warranties/{vid}/restore")
async def restore_warranty(vid: str, cu: dict = Depends(admin_only)):
    await _sold_vehicle_or_404(vid)
    await db.vehicles.update_one({"id": vid}, {"$set": {
        "warranty_void": False, "warranty_void_reason": None, "warranty_voided_at": None,
        "warranty_voided_by": None, "updated_at": datetime.now(timezone.utc).isoformat()}})
    await _warranty_audit(vid, cu, "Warranty restored")
    return {"message": "Warranty restored"}

@api_router.put("/warranties/{vid}/length")
async def set_warranty_length(vid: str, body: WarrantyLength, cu: dict = Depends(admin_only)):
    await _sold_vehicle_or_404(vid)
    await db.vehicles.update_one({"id": vid}, {"$set": {
        "warranty_days": body.warranty_days, "updated_at": datetime.now(timezone.utc).isoformat()}})
    await _warranty_audit(vid, cu, f"Warranty length set to {body.warranty_days} days" if body.warranty_days else "Warranty length reset to company default")
    return {"message": "Warranty length updated"}

# ── CUSTOMERS ─────────────────────────────────────────────────────────
@api_router.get("/customers")
async def get_customers(cu: dict = Depends(require("customers", "view"))):
    customers = await db.customers.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)
    customer_ids = [c["id"] for c in customers]
    sales_by_customer: dict = {}
    if customer_ids:
        all_sales = await db.sales.find(
            {"customer_id": {"$in": customer_ids}}, {"_id": 0, "customer_id": 1, "due_amount": 1, "due_date": 1, "returned": 1}
        ).to_list(20000)
        for s in all_sales:
            sales_by_customer.setdefault(s["customer_id"], []).append(s)
    today_iso2 = datetime.now(timezone.utc).date().isoformat()
    for c in customers:
        cust_sales = sales_by_customer.get(c["id"], [])
        active_cust_sales = [cs for cs in cust_sales if not cs.get("returned")]
        c["purchase_count"] = len(active_cust_sales); c["is_repeat_customer"] = len(active_cust_sales) > 1
        c["total_due"] = round(sum(cs.get("due_amount", 0) for cs in cust_sales), 2)
        c["has_overdue"] = any((cs.get("due_amount", 0) > 0 and cs.get("due_date") and cs.get("due_date") < today_iso2) for cs in cust_sales)
    return customers

@api_router.post("/customers")
async def create_customer(cust: CustomerCreate, strict: bool = False, cu: dict = Depends(require("customers", "create"))):
    # strict (the CRM forms): the phone must be a real one and must not already belong to another customer.
    c = cust.model_dump()
    c.update(await crm.clean_customer_source(c, None))
    c.update(await crm.clean_customer_crm(c))
    if strict: await crm.check_phone(c.get("contact_number"), None)
    c["id"] = str(uuid.uuid4())
    c["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.customers.insert_one(c)
    c.pop("_id", None)
    return c

@api_router.get("/customers/{cid}")
async def get_customer(cid: str, cu: dict = Depends(require("customers", "view"))):
    c = await db.customers.find_one({"id": cid}, {"_id": 0})
    if not c: raise HTTPException(404, "Not found")
    sales = await db.sales.find({"customer_id": cid}, {"_id": 0}).sort("sale_date", -1).to_list(200)
    vehicle_ids = list({s["vehicle_id"] for s in sales if s.get("vehicle_id")})
    vehicles_by_id = {}
    if vehicle_ids:
        vs = await db.vehicles.find({"id": {"$in": vehicle_ids}}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "year": 1, "registration_number": 1}).to_list(len(vehicle_ids))
        vehicles_by_id = {v["id"]: v for v in vs}
    for s in sales:
        v = vehicles_by_id.get(s.get("vehicle_id"))
        s["vehicle_info"] = f"{v['brand']} {v['model']} {v.get('year','')}" + (f" ({v['registration_number']})" if v.get("registration_number") else "") if v else "Vehicle removed"
    c["sales"] = sales
    active_sales = [s for s in sales if not s.get("returned")]
    c["purchase_count"] = len(active_sales)
    c["is_repeat_customer"] = len(active_sales) > 1
    return c

@api_router.put("/customers/{cid}")
async def update_customer(cid: str, cust: CustomerCreate, strict: bool = False, cu: dict = Depends(require("customers", "edit"))):
    # Only the fields the form actually sent: a form that doesn't show the ID number, the source or the lead
    # details (the Ledger edit form) must not blank what is already saved.
    data = cust.model_dump(exclude_unset=True)
    if crm.CUSTOMER_SOURCE_FIELDS & cust.model_fields_set:
        data.update(await crm.clean_customer_source(data, cid))
    if crm.CUSTOMER_CRM_FIELDS & cust.model_fields_set:
        data.update(await crm.clean_customer_crm(data))
    if strict: await crm.check_phone(data.get("contact_number"), cid)
    r = await db.customers.update_one({"id": cid}, {"$set": data})
    if r.matched_count == 0: raise HTTPException(404, "Not found")
    return await db.customers.find_one({"id": cid}, {"_id": 0})

@api_router.delete("/customers/{cid}")
async def delete_customer(cid: str, cu: dict = Depends(require("customers", "delete"))):
    r = await db.customers.delete_one({"id": cid})
    if r.deleted_count == 0: raise HTTPException(404, "Not found")
    # Anyone they referred keeps their source, but no longer points at a customer that is gone.
    await db.customers.update_many({"referred_by_id": cid}, {"$set": {"referred_by_id": None}})
    await crm.cleanup_customer(cid)
    return {"message": "Deleted"}

# The CRM (lead status, follow-ups, history, import, summary) lives in crm.py; see register() at the bottom.

# ── SALES ─────────────────────────────────────────────────────────────
@api_router.get("/sales")
async def get_sales(start_date: Optional[str] = None, end_date: Optional[str] = None, returned: Optional[bool] = None, cu: dict = Depends(require("sales", "view"))):
    """start_date/end_date (both required together) filter by sale_date server-side —
    lets callers like the Dashboard's sales ribbon fetch just "today" or "this week"
    instead of the full history. `returned` lets callers like the Sold Stock page's
    Returned tab fetch just the sales that were later returned. Vehicle/customer lookups
    are batched with $in instead of one query per sale, which is what made this endpoint
    slow to begin with."""
    query = {}
    if start_date and end_date:
        query["sale_date"] = {"$gte": start_date, "$lte": end_date}
    if returned is not None:
        query["returned"] = True if returned else {"$ne": True}
    sales = await db.sales.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)

    # Clean up any sale a now-removed code path already added job-card cost to — see
    # _strip_job_card_extra_expenses. No-ops (no extra query/write) for anything unaffected.
    to_clean = [s for s in sales if any(str(e.get("name", "")).startswith("Job Card ") for e in s.get("extra_expenses", []))]
    if to_clean:
        await asyncio.gather(*(_strip_job_card_extra_expenses(s) for s in to_clean))
        sales = await db.sales.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)

    vehicle_ids = list({s["vehicle_id"] for s in sales if s.get("vehicle_id")})
    customer_ids = list({s["customer_id"] for s in sales if s.get("customer_id")})
    # Margin/profit reveal what the shop paid for the vehicle — restricted to Admin,
    # same as get_sale (single). Only fetched for admins so the query is skipped
    # entirely for roles that would never see the result anyway.
    with_profit = cu.get("role", "admin") in SEES_COST and bool(vehicle_ids)
    # None of these needs another's answer, so they are asked at the same time (the database is in another city).
    vs, cs, all_jobs, rets, full_vehicles, batch_inputs = await asyncio.gather(
        db.vehicles.find({"id": {"$in": vehicle_ids}}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "year": 1, "registration_number": 1}).to_list(len(vehicle_ids)) if vehicle_ids else _no_rows(),
        db.customers.find({"id": {"$in": customer_ids}}, {"_id": 0, "id": 1, "name": 1, "contact_number": 1}).to_list(len(customer_ids)) if customer_ids else _no_rows(),
        db.job_cards.find({"vehicle_id": {"$in": vehicle_ids}, "is_warranty": {"$ne": True}}, {"_id": 0}).to_list(20000) if vehicle_ids else _no_rows(),
        db.sales.find({"vehicle_id": {"$in": vehicle_ids}, "returned": True}, {"_id": 0, "vehicle_id": 1, "returned_at": 1}).to_list(20000) if vehicle_ids else _no_rows(),
        db.vehicles.find({"id": {"$in": vehicle_ids}}, {"_id": 0, "id": 1, "purchase_price": 1, "accessories_cost": 1, "sanakhat_cost": 1}).to_list(len(vehicle_ids)) if with_profit else _no_rows(),
        _batch_investment_inputs(vehicle_ids) if with_profit else _nothing(),
    )
    vehicles_by_id = {v["id"]: v for v in vs}
    customers_by_id = {c["id"]: c for c in cs}
    jobs_by_vehicle: dict = {}
    returns_by_vehicle: dict = {}
    for j in all_jobs:
        jobs_by_vehicle.setdefault(j["vehicle_id"], []).append(j)
    for r in rets:
        returns_by_vehicle.setdefault(r["vehicle_id"], []).append(r.get("returned_at"))
    investment_by_vehicle: dict = {}
    purchase_price_by_vehicle: dict = {}
    if with_profit:
        investment_by_vehicle = _batch_investment_from(full_vehicles, batch_inputs) if full_vehicles else {}
        purchase_price_by_vehicle = {v["id"]: v.get("purchase_price", 0) for v in full_vehicles}

    item_ids = list({s["item_id"] for s in sales if s.get("item_id")})
    items_by_id = {i["id"]: i for i in await db.items.find({"id": {"$in": item_ids}}, {"_id": 0, "id": 1, "name": 1, "sku": 1}).to_list(len(item_ids))} if item_ids else {}
    for s in sales:
        v = vehicles_by_id.get(s.get("vehicle_id"))
        it = items_by_id.get(s.get("item_id")) if s.get("item_id") else None
        if it:  # an item sale: name it like a vehicle sale is named, and give it profit from the cost kept on the sale
            s["item_info"] = it.get("name") or ""
            s["vehicle_info"] = f"{it.get('name') or ''}" + (f" ×{s.get('quantity')}" if (s.get("quantity") or 1) > 1 else "")
            s["sku"] = it.get("sku")
            if cu.get("role", "admin") in SEES_COST:
                revenue = _sale_revenue(s)
                s["total_investment"] = s.get("cost_at_sale") or 0
                s["profit"] = revenue - s["total_investment"]
                s["profit_margin"] = round(s["profit"] / revenue * 100, 2) if revenue else None
        if v:
            s["vehicle_info"] = f"{v['brand']} {v['model']} {v.get('year','')}" + (f" ({v['registration_number']})" if v.get("registration_number") else "")
            s["vehicle_brand"] = v.get("brand"); s["vehicle_model"] = v.get("model")
            s["vehicle_year"] = v.get("year"); s["registration_number"] = v.get("registration_number")
        c = customers_by_id.get(s.get("customer_id"))
        s["customer_name"] = c["name"] if c else "Walk-in Customer"
        s["customer_contact"] = c.get("contact_number") if c else None
        s["job_card_cost"] = _sale_job_card_cost(s, jobs_by_vehicle.get(s.get("vehicle_id"), []), returns_by_vehicle.get(s.get("vehicle_id"), []))
        if s.get("vehicle_id") in investment_by_vehicle:
            investment = investment_by_vehicle[s["vehicle_id"]]
            if s.get("returned") and s.get("cost_at_return") is not None:
                investment = s["cost_at_return"]
            revenue = _sale_revenue(s)
            purchase_price = purchase_price_by_vehicle.get(s["vehicle_id"], 0)
            s["total_investment"] = investment
            s["purchase_price"] = purchase_price
            # Everything spent on top of the purchase price (accessories + repair
            # expenses + job cards) — powers the per-vehicle bill in the Net Profit popup.
            s["extra_investment"] = round(investment - purchase_price, 2)
            s["profit"] = revenue - investment
            s["profit_margin"] = round((revenue - investment) / revenue * 100, 2) if revenue else None
    return sales

async def _exchange_vehicle_for_sale(sale: Union[SaleCreate, SaleUpdate], sold: dict, sale_date: str, exchange_valuation: float, cu: dict) -> Optional[dict]:
    """The inventory record for the old vehicle a customer hands over in part payment, ready to insert, so it can
    be resold without anyone re-keying it into Inventory. It costs the shop its valuation and stays unlisted until
    it is priced. None when the sale has no exchange. Writes nothing: a plate already in stock raises here,
    before the sale is saved."""
    brand, model = (sale.exchange_brand or "").strip(), (sale.exchange_model or "").strip()
    reg_no, year = (sale.exchange_reg_no or "").strip(), (sale.exchange_year or "").strip()
    if not (exchange_valuation > 0 or brand or model or reg_no or year):
        return None
    if reg_no:
        holder = await _vehicle_holding_plate(reg_no)
        # A plate closed out as sold/scrap is free to reuse: a customer trading in a bike this shop sold is a buyback.
        if holder and holder.get("status") not in ("sold", "scrap"):
            raise HTTPException(400, f"Exchange vehicle '{reg_no}' is already in stock")
    customer = await db.customers.find_one({"id": sale.customer_id}, {"_id": 0, "name": 1}) if sale.customer_id else None
    sold_label = f"{sold.get('brand', '')} {sold.get('model', '')} {sold.get('year') or ''}".strip()
    now = datetime.now(timezone.utc).isoformat()
    # Built through VehicleCreate so it gets the same defaults as a vehicle added from Inventory. Year and engine
    # size are unknown (the sale form never asks for the cc): the year is set below and the cc stays 0, as in a
    # bulk import.
    v = VehicleCreate(
        brand=brand or "Unknown", model=model or "Unknown", year=0, engine_cc=0, registration_number=reg_no,
        purchase_price=exchange_valuation, purchase_date=sale_date, purchase_source="Exchange",
        purchase_from=customer["name"] if customer else None,
        linked_contact_type="customer" if customer else None,
        linked_contact_id=sale.customer_id if customer else None,
        linked_contact_name=customer["name"] if customer else None,
        notes=f"Taken in exchange on the sale of {sold_label} on {sale_date}.",
        status="unlisted",
    ).model_dump(exclude={"confirm_reused_registration"})
    v.update({
        "id": str(uuid.uuid4()),
        "year": int(year) if year.isdigit() else None,
        "created_at": now, "updated_at": now,
        "sold_date": None, "customer_id": None,
        "salesperson_id": None, "salesperson_name": None, "discount": 0,
        "created_by": cu.get("username"),
    })
    return v

SALE_WITNESS_FIELDS = {"witness_name", "witness_address", "witness_phone", "witness_id_number"}
SALE_EXCHANGE_FIELDS = {"exchange_valuation", "exchange_brand", "exchange_model", "exchange_reg_no", "exchange_year"}

async def _exchange_entry(sale_doc: dict):
    """The Inventory entry made for a sale's exchange vehicle, and whether it is still just that: unlisted (so never
    priced) with no expense or job card on it. Only an untouched entry may follow the sale when it is edited or deleted;
    once it has been priced, sold or worked on it is real stock. Returns (entry or None, untouched)."""
    vid = sale_doc.get("exchange_vehicle_id")
    entry = await db.vehicles.find_one({"id": vid}, {"_id": 0}) if vid else None
    if not entry:
        return None, False
    worked_on = await db.expenses.find_one({"vehicle_id": vid}, {"_id": 0, "id": 1}) or await db.job_cards.find_one({"vehicle_id": vid}, {"_id": 0, "id": 1})
    return entry, entry.get("status") == "unlisted" and not worked_on

async def _plan_exchange_change(existing: dict, sale: SaleUpdate, sold: dict, sale_date: str, valuation: float, cu: dict) -> dict:
    """What editing the exchange on a recorded sale does to the old vehicle's Inventory entry, worked out before
    anything is written (a plate already in stock raises here). Returns {"insert": a new entry, "update": (id, fields),
    "delete": id, "link": the sale's exchange_vehicle_id afterwards, "note": a sentence for the user or None}.
    - an untouched entry follows the edit: its details and cost are changed, or it is removed if the exchange is gone;
    - one that has been priced or worked on is left as it is (the sale's own exchange record still changes);
    - a sale that had no exchange gets an entry, as a new sale does."""
    brand, model = (sale.exchange_brand or "").strip(), (sale.exchange_model or "").strip()
    reg_no, year = (sale.exchange_reg_no or "").strip(), (sale.exchange_year or "").strip()
    has_exchange = valuation > 0 or bool(brand or model or reg_no or year)
    entry, untouched = await _exchange_entry(existing)
    plan = {"insert": None, "update": None, "delete": None, "link": entry["id"] if entry else None, "note": None}
    if not has_exchange:
        if entry and untouched:
            plan["delete"], plan["link"] = entry["id"], None
        elif entry:
            plan["note"] = "The exchange vehicle stays in Inventory: it has been priced or worked on."
        return plan
    if entry:
        if not untouched:
            plan["note"] = "The exchange vehicle in Inventory was left as it is: it has been priced or worked on."
            return plan
        if reg_no and reg_no.lower() != (entry.get("registration_number") or "").strip().lower():
            holder = await _vehicle_holding_plate(reg_no)
            if holder and holder.get("id") != entry["id"] and holder.get("status") not in ("sold", "scrap"):
                raise HTTPException(400, f"Exchange vehicle '{reg_no}' is already in stock")
        plan["update"] = (entry["id"], {
            "brand": brand or "Unknown", "model": model or "Unknown", "year": int(year) if year.isdigit() else None,
            "registration_number": reg_no, "purchase_price": valuation,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        return plan
    plan["insert"] = await _exchange_vehicle_for_sale(sale, sold, sale_date, valuation, cu)
    plan["link"] = plan["insert"]["id"]
    return plan

async def _finance_context(customer_id, vehicle_id):
    """The customer and the vehicle's label ("Honda Shine 2020 (78/4613)") a Finance entry is written with."""
    c = await db.customers.find_one({"id": customer_id}, {"_id": 0}) if customer_id else None
    v = await db.vehicles.find_one({"id": vehicle_id}, {"_id": 0, "brand": 1, "model": 1, "year": 1, "registration_number": 1}) if vehicle_id else None
    label = ""
    if v:
        label = f"{v.get('brand') or ''} {v.get('model') or ''} {v.get('year') or ''}".strip()
        if v.get("registration_number"):
            label += f" ({v['registration_number']})"
    return c, label

async def _sale_to_finance(sale_id: str) -> str:
    """Keep the sale's Sale bill in the Finance books (and so on its customer's Finance Ledger) in step with the sale: made
    when the sale is recorded, changed when it is edited or returned, removed when it is deleted. See
    finance_books.sync_sale_bill. Never raises: the sale itself has already been saved. Returns "posted", "nothing" or
    "failed: <why>", which the save's response carries as "finance" so the page can tell the user."""
    try:
        s = await db.sales.find_one({"id": sale_id}, {"_id": 0})
        if not s:
            await finance_books.remove_sale_bill(db, sale_id)
            return "nothing"
        c, label = await _finance_context(s.get("customer_id"), s.get("vehicle_id"))
        return await finance_books.sync_sale_bill(db, s, c, label)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not update the Finance books for sale %s", sale_id, exc_info=True)
        return finance_books._why(e)

async def _booking_to_finance(booking_id: str) -> str:
    """Keep a booking's deposit (and, once cancelled, its refund and the amount kept) on the customer's Finance Ledger in step
    with the booking: made when it is booked, changed when it is edited or cancelled, removed when it is deleted. See
    finance_books.sync_booking_entries. Never raises: the booking itself has already been saved. Returns "posted", "nothing"
    or "failed: <why>", which the save's response carries as "finance" so the page can tell the user."""
    try:
        b = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        if not b:
            await finance_books.remove_booking_entries(db, booking_id)
            return "nothing"
        c, label = await _finance_context(b.get("customer_id"), b.get("vehicle_id"))
        return await finance_books.sync_booking_entries(db, b, c, label)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not update the Finance books for booking %s", booking_id, exc_info=True)
        return finance_books._why(e)

@api_router.post("/sales")
async def create_sale(sale: SaleCreate, cu: dict = Depends(require("sales", "create"))):
    v = await db.vehicles.find_one({"id": sale.vehicle_id}, {"_id": 0})
    if not v: raise HTTPException(404, "Vehicle not found")
    booking = None
    if sale.booking_id:
        booking = await db.bookings.find_one({"id": sale.booking_id}, {"_id": 0})
        if not booking: raise HTTPException(404, "Booking not found")
        if booking.get("status") != "active": raise HTTPException(400, f"Booking is already {booking.get('status')}")
        if booking.get("vehicle_id") != sale.vehicle_id: raise HTTPException(400, "Booking is for a different vehicle")
    elif v.get("status") == "reserved" and await db.bookings.find_one({"vehicle_id": sale.vehicle_id, "status": "active"}, {"_id": 0, "id": 1}):
        raise HTTPException(400, "Vehicle is booked — record the sale from its booking")
    if v.get("status") != ("reserved" if booking else "available"): raise HTTPException(400, f"Vehicle is already {v.get('status')}")
    _check_min_price(v, sale.sale_price)
    # Sale-deed witness block — captured with the buyer when a new customer is entered
    # on the form. It is optional everywhere (the form does not require it either, for a
    # sale or a booking); a sale against an already-recorded customer sends nothing.
    _witness = {
        "witness_name": (sale.witness_name or "").strip() or None,
        "witness_address": (sale.witness_address or "").strip() or None,
        "witness_phone": (sale.witness_phone or "").strip() or None,
        "witness_id_number": (sale.witness_id_number or "").strip() or None,
    }
    expenses_total = sum(float(e.get("amount", 0)) for e in sale.extra_expenses)
    total_amount = sale.sale_price + expenses_total
    exchange_valuation = max(sale.exchange_valuation or 0, 0)
    paid_total = (sale.paid_cash or 0) + (sale.paid_bank or 0) + (sale.advance_payment or 0) + exchange_valuation
    # Due amount: use the explicit value the form sent if any, otherwise auto (total − paid).
    due_amount = round(sale.due_amount, 2) if sale.due_amount is not None else max(round(total_amount - paid_total, 2), 0)
    payment_status = "Paid" if due_amount <= 0 else ("Partial" if paid_total > 0 else "Unpaid")
    sale_date = sale.sale_date or datetime.now(timezone.utc).date().isoformat()
    exchange_vehicle = await _exchange_vehicle_for_sale(sale, v, sale_date, exchange_valuation, cu)
    doc = {
        "id": str(uuid.uuid4()),
        "vehicle_id": sale.vehicle_id,
        "customer_id": sale.customer_id,
        "sale_price": sale.sale_price,
        "list_price": v.get("selling_price"),  # the maximum price at the time: the discount is list_price - sale_price
        "extra_expenses": sale.extra_expenses,
        "expenses_total": expenses_total,
        "total_amount": total_amount,
        "payment_method": sale.payment_method,
        "paid_cash": sale.paid_cash or 0,
        "paid_bank": sale.paid_bank or 0,
        "advance_payment": sale.advance_payment or 0,
        "due_amount": due_amount,
        "due_date": sale.due_date,
        "payment_status": payment_status,
        "sale_date": sale_date,
        "ownership_transfer_date": sale.ownership_transfer_date,
        "notes": sale.notes,
        "exchange_valuation": exchange_valuation,
        "exchange_brand": (sale.exchange_brand or "").strip() or None,
        "exchange_model": (sale.exchange_model or "").strip() or None,
        "exchange_reg_no": (sale.exchange_reg_no or "").strip() or None,
        "exchange_year": (sale.exchange_year or "").strip() or None,
        "exchange_vehicle_id": exchange_vehicle["id"] if exchange_vehicle else None,
        **_witness,
        # The seller picked on the form, else the salesperson assigned to the customer; a sale with neither never touches the sold_by columns.
        **await crm.seller_for_sale(sale.sold_by_id, sale.customer_id),
        **await crm.lead_for_sale(sale.model_dump()),
        "created_by": cu.get("username"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if exchange_vehicle:
        await db.vehicles.insert_one(exchange_vehicle)
    try:
        await db.sales.insert_one(doc)
    except Exception:
        # Otherwise a retry would trip over the half-made entry's own plate ("already in stock").
        if exchange_vehicle:
            await db.vehicles.delete_one({"id": exchange_vehicle["id"]})
        raise
    if exchange_vehicle:
        await db.audit_logs.insert_one({"action": "vehicle_created", "vehicle_id": exchange_vehicle["id"],
            "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": f"Added {exchange_vehicle['brand']} {exchange_vehicle['model']} {exchange_vehicle['year'] or ''}".strip() + " (taken in exchange)"})
    if booking:
        await db.bookings.update_one({"id": booking["id"]}, {"$set": {
            "status": "converted", "sale_id": doc["id"], "updated_at": datetime.now(timezone.utc).isoformat(),
        }})
    # Defense in depth: strip out any "Job Card " item the client sent — job card cost must
    # never be billed to the customer, see _strip_job_card_extra_expenses.
    cleaned = await _strip_job_card_extra_expenses(doc)
    if cleaned:
        doc.update(cleaned)
    doc.pop("_id", None)
    # Mark vehicle as sold
    await db.vehicles.update_one({"id": sale.vehicle_id}, {"$set": {
        "status": "sold",
        "selling_price": sale.sale_price,
        "sold_date": sale_date,
        "customer_id": sale.customer_id,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }})
    # Update customer purchase history
    if sale.customer_id:
        await db.customers.update_one({"id": sale.customer_id}, {"$set": {"last_purchase_date": sale_date}})
    return {**doc, "finance": await _sale_to_finance(doc["id"])}  # the Sale bill on the customer's Finance Ledger

@api_router.get("/sales/summary")
async def get_sales_summary(cu: dict = Depends(require("sales", "view"))):
    sales = await db.sales.find({}, {"_id": 0}).to_list(1000)
    total_revenue = sum(_sale_revenue(s) for s in sales)
    this_month = datetime.now(timezone.utc).strftime("%Y-%m")
    monthly = [s for s in sales if s.get("sale_date", "").startswith(this_month)]
    avg = total_revenue / len(sales) if sales else 0
    total_due = round(sum(s.get("due_amount", 0) for s in sales), 2)
    today_iso = datetime.now(timezone.utc).date().isoformat()
    due_count = sum(1 for s in sales if s.get("due_amount", 0) > 0)
    overdue_count = sum(1 for s in sales if s.get("due_amount", 0) > 0 and s.get("due_date") and s.get("due_date") < today_iso)
    return {"total_sales": len(sales), "total_revenue": total_revenue, "this_month_sales": len(monthly), "this_month_revenue": sum(_sale_revenue(s) for s in monthly), "avg_sale_price": round(avg, 2), "total_due": total_due, "due_count": due_count, "overdue_count": overdue_count}

@api_router.get("/sales/reconcile")
async def reconcile_sales(cu: dict = Depends(admin_only)):
    """Diagnostic: finds sales whose linked vehicle no longer has status "sold" — the
    usual cause of the Sales-tab total drifting from the Sold Stock count. Happens when
    a sold vehicle's status gets changed (or the vehicle deleted) directly from Inventory
    instead of through "Delete Sale", which is the only path that keeps both in sync.

    Two legitimate exceptions are excluded from this check, both from PATCH /vehicles/{vid}/status:
    - "in_repair": the warranty-repair cycle, where a sold vehicle is temporarily brought
      back into the recondition pipeline and later flipped back to "sold" with its original
      sold_date preserved. The sale stays active throughout.
    - sales flagged "returned": a recondition-house return, where the vehicle is handed
      back and re-enters stock (e.g. flipped to "available") instead of going through
      "Delete Sale". The sale is intentionally kept (with its "returned" flag set) for
      history/revenue instead of deleted, so it's excluded here entirely — its vehicle's
      current status (and even later deletion) no longer implies a desync.
    Only genuine mismatches (deleted vehicle, or any other unflagged status drift) surface here.

    This only catches sales drifting away from their vehicle. The opposite drift — a vehicle
    sitting at status "sold" (so it counts in Sold Stock) with no active sale record backing it
    (so it doesn't count in Sales) — happens when a vehicle's status is set to "sold" by a path
    that skips the auto-create-sale logic (e.g. bulk import, or a direct DB edit), and is checked
    separately below."""
    sales = await db.sales.find({}, {"_id": 0}).to_list(1000)
    # One lookup for every vehicle these sales point at (and one for "which vehicles have an active sale"), instead of one
    # database round trip per sale: with a database that is not on this machine that was ~700 trips and over a minute.
    vehicle_ids = list({s.get("vehicle_id") for s in sales if not s.get("returned") and s.get("vehicle_id")})
    vehicles_by_id = {v["id"]: v for v in await db.vehicles.find({"id": {"$in": vehicle_ids}}, {"_id": 0}).to_list(None)} if vehicle_ids else {}
    mismatches = []
    for s in sales:
        if s.get("returned") or (s.get("item_id") and not s.get("vehicle_id")):
            continue  # an item sale has no vehicle to drift away from
        v = vehicles_by_id.get(s.get("vehicle_id"))
        if not v:
            mismatches.append({
                "sale_id": s["id"], "vehicle_id": s.get("vehicle_id"), "issue": "vehicle_deleted",
                "vehicle_info": None, "vehicle_status": None,
                "sale_date": s.get("sale_date"), "total_amount": s.get("total_amount"),
            })
        elif v.get("status") != "sold" and v.get("status") != "in_repair":
            mismatches.append({
                "sale_id": s["id"], "vehicle_id": s.get("vehicle_id"), "issue": "vehicle_status_mismatch",
                "vehicle_info": f"{v.get('brand','')} {v.get('model','')} {v.get('year','')}".strip(),
                "vehicle_status": v.get("status"),
                "sale_date": s.get("sale_date"), "total_amount": s.get("total_amount"),
            })

    sold_vehicles = await db.vehicles.find({"status": "sold"}, {"_id": 0}).to_list(1000)
    has_active_sale = {x.get("vehicle_id") for x in await db.sales.find({"returned": {"$ne": True}}, {"_id": 0, "vehicle_id": 1}).to_list(None)}
    for v in sold_vehicles:
        if v["id"] not in has_active_sale:
            mismatches.append({
                "sale_id": None, "vehicle_id": v["id"], "issue": "orphan_sold_vehicle",
                "vehicle_info": f"{v.get('brand','')} {v.get('model','')} {v.get('year','')}".strip(),
                "vehicle_status": v.get("status"),
                "sale_date": v.get("sold_date"), "total_amount": v.get("selling_price"),
            })
    return {"count": len(mismatches), "mismatches": mismatches}

# Job card cost must never be billed to the customer — it reduces margin purely by being
# counted in _vehicle_investment (see enrich_vehicle / _vehicle_investment), the same way a
# recon expense does. It must NOT also appear as a Sale "extra expense" line item: that field
# feeds total_amount/due_amount — what the customer actually owes — so adding it there raises
# the price they're billed instead of just lowering the margin the shop reports internally.
#
# An earlier version of this code briefly did add job cards to extra_expenses, which live
# sale records may still carry. This strips any such line item back out and recomputes the
# sale's totals, so an already-affected sale self-heals the next time it's read.
async def _strip_job_card_extra_expenses(s: dict) -> Optional[dict]:
    if s.get("returned"):
        return None
    kept = [e for e in s.get("extra_expenses", []) if not str(e.get("name", "")).startswith("Job Card ")]
    if kept == s.get("extra_expenses", []):
        return None
    expenses_total = round(sum(e.get("amount", 0) for e in kept), 2)
    total_amount = round(s.get("sale_price", 0) + expenses_total, 2)
    paid_total = (s.get("paid_cash", 0) or 0) + (s.get("paid_bank", 0) or 0)
    due_amount = max(round(total_amount - paid_total, 2), 0)
    payment_status = "Paid" if due_amount <= 0 else ("Partial" if paid_total > 0 else "Unpaid")
    update = {
        "extra_expenses": kept, "expenses_total": expenses_total,
        "total_amount": total_amount, "due_amount": due_amount, "payment_status": payment_status,
    }
    await db.sales.update_one({"id": s["id"]}, {"$set": update})
    s.update(update)
    return update

@api_router.get("/sales/{sid}")
async def get_sale(sid: str, cu: dict = Depends(require("sales", "view"))):
    s = await db.sales.find_one({"id": sid}, {"_id": 0})
    if not s: raise HTTPException(404, "Not found")
    # Self-heal: strip out any job-card item a now-removed code path already billed onto
    # this sale — see _strip_job_card_extra_expenses.
    await _strip_job_card_extra_expenses(s)
    is_admin = cu.get("role", "admin") in SEES_COST
    # The vehicle, the customer, the job-card cost and the investment inputs only need the sale, not each other, so they
    # are read at the same time (this used to be nine reads in a row, the same returned-sales read three times).
    v, job_card_cost, c, investment_inputs = await asyncio.gather(
        db.vehicles.find_one({"id": s.get("vehicle_id")}, {"_id": 0}),
        _job_card_cost_total(s["vehicle_id"], s) if s.get("vehicle_id") else _nothing(),
        db.customers.find_one({"id": s.get("customer_id")}, {"_id": 0}) if s.get("customer_id") else _nothing(),
        _investment_inputs(s["vehicle_id"]) if (is_admin and s.get("vehicle_id") and not (s.get("returned") and s.get("cost_at_return") is not None)) else _nothing(),
    )
    if v:
        s["vehicle_info"] = f"{v.get('brand','')} {v.get('model','')} {v.get('year','')}".strip()
        s["vehicle_brand"] = v.get("brand"); s["vehicle_model"] = v.get("model")
        s["vehicle_year"] = v.get("year"); s["registration_number"] = v.get("registration_number")
        s["engine_cc"] = v.get("engine_cc"); s["fuel_type"] = v.get("fuel_type")
        s["vehicle_status"] = v.get("status")
    s["job_card_cost"] = job_card_cost if s.get("vehicle_id") else 0
    if s.get("item_id") and not s.get("vehicle_id"):
        it = await db.items.find_one({"id": s["item_id"]}, {"_id": 0, "name": 1, "sku": 1, "serial_number": 1})
        s["item_info"] = (it or {}).get("name") or "Deleted item"
        s["vehicle_info"] = s["item_info"]
        s["sku"], s["serial_number"] = (it or {}).get("sku"), (it or {}).get("serial_number")
        if is_admin:
            revenue = _sale_revenue(s)
            s["total_investment"] = s.get("cost_at_sale") or 0
            s["profit"] = revenue - s["total_investment"]
            s["profit_margin"] = round(s["profit"] / revenue * 100, 2) if revenue else None
    s["customer_name"] = c["name"] if c else "Walk-in Customer"
    s["customer_contact"] = c.get("contact_number") if c else None
    s["customer_address"] = c.get("address") if c else None
    s["customer_id_number"] = c.get("id_number") if c else None
    # Margin/profit reveal what the shop paid for the vehicle — restricted to Admin
    # to keep that number away from front desk, same as the vehicle-level fields.
    if is_admin and v:
        if s.get("returned") and s.get("cost_at_return") is not None:
            investment = s["cost_at_return"]
        else:
            investment = _investment_from(v, s, investment_inputs if investment_inputs is not None else await _investment_inputs(s["vehicle_id"]))
        total = _sale_revenue(s)
        s["total_investment"] = investment
        s["profit"] = total - investment
        s["profit_margin"] = round(((total - investment) / total) * 100, 2) if total else None
    return s

@api_router.put("/sales/{sid}")
async def update_sale(sid: str, sale: SaleUpdate, cu: dict = Depends(require("sales", "edit"))):
    existing = await db.sales.find_one({"id": sid}, {"_id": 0})
    if not existing: raise HTTPException(404, "Not found")
    v = await db.vehicles.find_one({"id": sale.vehicle_id}, {"_id": 0})
    if not v: raise HTTPException(404, "Vehicle not found")
    changed_vehicle = sale.vehicle_id != existing.get("vehicle_id")
    if changed_vehicle or sale.sale_price != existing.get("sale_price"):
        _check_min_price(v, sale.sale_price)
    expenses_total = sum(float(e.get("amount", 0)) for e in sale.extra_expenses)
    total_amount = sale.sale_price + expenses_total
    # The exchange counts as paid at the valuation the form sends, or at the saved one when it does not send it.
    exchange_sent = bool(sale.model_fields_set & SALE_EXCHANGE_FIELDS)
    exchange_valuation = max(sale.exchange_valuation or 0, 0) if exchange_sent else (existing.get("exchange_valuation") or 0)
    paid_total = (sale.paid_cash or 0) + (sale.paid_bank or 0) + (sale.advance_payment or 0) + exchange_valuation
    due_amount = round(sale.due_amount, 2) if sale.due_amount is not None else max(round(total_amount - paid_total, 2), 0)
    payment_status = "Paid" if due_amount <= 0 else ("Partial" if paid_total > 0 else "Unpaid")
    sale_date = sale.sale_date or existing.get("sale_date")
    exchange_plan = await _plan_exchange_change(existing, sale, v, sale_date, exchange_valuation, cu) if exchange_sent else None
    update_doc = {
        "vehicle_id": sale.vehicle_id,
        "customer_id": sale.customer_id,
        "sale_price": sale.sale_price,
        "extra_expenses": sale.extra_expenses,
        "expenses_total": expenses_total,
        "total_amount": total_amount,
        "payment_method": sale.payment_method,
        "paid_cash": sale.paid_cash or 0,
        "paid_bank": sale.paid_bank or 0,
        "advance_payment": sale.advance_payment or 0,
        "due_amount": due_amount,
        "due_date": sale.due_date,
        "payment_status": payment_status,
        "sale_date": sale_date,
        "ownership_transfer_date": sale.ownership_transfer_date,
        "notes": sale.notes,
        "updated_by": cu.get("username"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if changed_vehicle:
        update_doc["list_price"] = v.get("selling_price")
    if sale.model_fields_set & SALE_WITNESS_FIELDS:
        update_doc.update({k: (getattr(sale, k) or "").strip() or None for k in SALE_WITNESS_FIELDS})
    if exchange_plan:
        update_doc.update({
            "exchange_valuation": exchange_valuation,
            "exchange_brand": (sale.exchange_brand or "").strip() or None,
            "exchange_model": (sale.exchange_model or "").strip() or None,
            "exchange_reg_no": (sale.exchange_reg_no or "").strip() or None,
            "exchange_year": (sale.exchange_year or "").strip() or None,
            "exchange_vehicle_id": exchange_plan["link"],
        })
    # A form that does not show the seller must not clear it; and nothing is written when there is no seller
    # before or after, so an ordinary edit leaves the sold_by columns alone.
    if "sold_by_id" in sale.model_fields_set and (sale.sold_by_id or existing.get("sold_by_id")):
        update_doc.update(await crm.resolve_sold_by(sale.sold_by_id))
    # Same for the lead and referrer: a form that does not show them leaves them alone, and nothing is written when
    # there is none before or after.
    if sale.model_fields_set & crm.SALE_LEAD_FIELDS:
        lead = await crm.lead_for_sale(sale.model_dump(), replace=True)
        if any(lead.values()) or any(existing.get(k) for k in lead):
            update_doc.update(lead)
    if exchange_plan and exchange_plan["insert"]:
        await db.vehicles.insert_one(exchange_plan["insert"])
    try:
        await db.sales.update_one({"id": sid}, {"$set": update_doc})
    except Exception:
        # Otherwise a retry would trip over the half-made entry's own plate ("already in stock").
        if exchange_plan and exchange_plan["insert"]:
            await db.vehicles.delete_one({"id": exchange_plan["insert"]["id"]})
        raise
    if exchange_plan:
        if exchange_plan["update"]:
            await db.vehicles.update_one({"id": exchange_plan["update"][0]}, {"$set": exchange_plan["update"][1]})
        if exchange_plan["delete"]:
            await db.vehicles.delete_one({"id": exchange_plan["delete"]})
        if exchange_plan["insert"]:
            ins = exchange_plan["insert"]
            await db.audit_logs.insert_one({"action": "vehicle_created", "vehicle_id": ins["id"],
                "user": cu["username"], "timestamp": datetime.now(timezone.utc).isoformat(),
                "details": f"Added {ins['brand']} {ins['model']} {ins['year'] or ''}".strip() + " (taken in exchange)"})
    # Keep vehicle record in sync (price/date/customer may have changed). Re-saving an active
    # sale also re-asserts status "sold", so a vehicle that drifted out of Sold Stock (e.g.
    # status edited from Inventory) is repaired by simply saving its sale again.
    veh_set = {
        "selling_price": sale.sale_price,
        "sold_date": sale_date,
        "customer_id": sale.customer_id,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if not existing.get("returned") and v.get("status") not in ("sold", "in_repair"):
        veh_set["status"] = "sold"
    await db.vehicles.update_one({"id": sale.vehicle_id}, {"$set": veh_set})
    if sale.customer_id:
        await db.customers.update_one({"id": sale.customer_id}, {"$set": {"last_purchase_date": sale_date}})
    finance = await _sale_to_finance(sid)  # price, date or customer may have changed
    updated = await db.sales.find_one({"id": sid}, {"_id": 0})
    updated["finance"] = finance  # not saved: just tells the page whether the Finance ledger was updated
    if exchange_plan and exchange_plan["note"]:
        updated["exchange_note"] = exchange_plan["note"]  # not saved: just tells the form what happened to the Inventory entry
    return updated

@api_router.post("/sales/{sid}/resync-vehicle")
async def resync_sale_vehicle(sid: str, cu: dict = Depends(admin_only)):
    """Repair a "vehicle_status_mismatch": the sale is active but its vehicle isn't "sold",
    so it never shows in Sold Stock. Flips the vehicle back to sold using the sale's data."""
    s = await db.sales.find_one({"id": sid}, {"_id": 0})
    if not s: raise HTTPException(404, "Not found")
    if s.get("returned"): raise HTTPException(400, "Sale was returned; vehicle is meant to be in stock")
    v = await db.vehicles.find_one({"id": s.get("vehicle_id")}, {"_id": 0})
    if not v: raise HTTPException(404, "Vehicle not found")
    await db.vehicles.update_one({"id": v["id"]}, {"$set": {
        "status": "sold", "selling_price": s.get("sale_price"), "sold_date": s.get("sale_date"),
        "customer_id": s.get("customer_id"), "pre_repair_status": None,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }})
    asyncio.create_task(_notify_storefront())
    return {"message": "Vehicle marked sold"}

@api_router.delete("/sales/{sid}")
async def delete_sale(sid: str, cu: dict = Depends(get_current_user)):
    if cu.get("role") != "admin":
        raise HTTPException(403, "Only admin accounts can delete sales records")
    s = await db.sales.find_one({"id": sid}, {"_id": 0})
    if not s: raise HTTPException(404, "Not found")
    await db.sales.delete_one({"id": sid})
    await _sale_to_finance(sid)  # takes its Sale bill out of the Finance books
    if s.get("item_id") and not s.get("vehicle_id"):
        # An item sale: the units go back on the shelf.
        await db.items.update_one({"id": s["item_id"]}, {"$inc": {"quantity": s.get("quantity") or 1},
                                  "$set": {"status": "available", "updated_at": datetime.now(timezone.utc).isoformat()}})
        return {"message": "Sale deleted, the items are back in stock"}
    # Restore vehicle to available
    await db.vehicles.update_one({"id": s["vehicle_id"]}, {"$set": {
        "status": "available", "sold_date": None, "customer_id": None,
        **({"selling_price": s["list_price"]} if s.get("list_price") else {}),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }})
    message = "Sale deleted, vehicle restored to available"
    exchange, untouched = await _exchange_entry(s)
    if exchange:
        # The old vehicle was only taken in because of this sale. Still unlisted with no spend on it, it goes too; once
        # it has been priced, sold or worked on it is real stock and stays.
        if untouched:
            await db.vehicles.delete_one({"id": exchange["id"]})
            message += ", and the exchange vehicle removed from inventory"
        else:
            message += ". The exchange vehicle stays in inventory"
    return {"message": message}

@api_router.patch("/sales/{sid}/review")
async def set_sale_review(sid: str, body: dict, cu: dict = Depends(admin_only)):
    """Toggle the 'might need attention' flag on an imported sale — the admin clears it
    once they've checked the row (or re-flags it)."""
    s = await db.sales.find_one({"id": sid}, {"_id": 0})
    if not s: raise HTTPException(404, "Not found")
    needs = bool(body.get("needs_review"))
    await db.sales.update_one({"id": sid}, {"$set": {
        "needs_review": needs,
        "reviewed_by": None if needs else cu.get("username"),
        "reviewed_at": None if needs else datetime.now(timezone.utc).isoformat(),
    }})
    return {"needs_review": needs}

# ── TEAM ──────────────────────────────────────────────────────────────
@api_router.get("/team")
async def get_team(cu: dict = Depends(require("team", "view"))):
    members = await db.team_members.find({}, {"_id": 0}).to_list(100)
    mechanic_ids = [m["id"] for m in members if m.get("role") == "mechanic"]
    total_by_mechanic: dict = {}
    done_by_mechanic: dict = {}
    if mechanic_ids:  # one read for everyone (two database round trips per mechanic before)
        for j in await db.job_cards.find({"mechanic_id": {"$in": mechanic_ids}}, {"_id": 0, "mechanic_id": 1, "status": 1}).to_list(200000):
            total_by_mechanic[j["mechanic_id"]] = total_by_mechanic.get(j["mechanic_id"], 0) + 1
            if j.get("status") == "completed":
                done_by_mechanic[j["mechanic_id"]] = done_by_mechanic.get(j["mechanic_id"], 0) + 1
    for m in members:
        if m.get("role") == "mechanic":
            m["total_jobs"] = total_by_mechanic.get(m["id"], 0)
            m["completed_jobs"] = done_by_mechanic.get(m["id"], 0)
            m["completion_rate"] = round(m["completed_jobs"] / m["total_jobs"] * 100) if m["total_jobs"] > 0 else 0
    return members

# ── BOOKINGS ──────────────────────────────────────────────────────────
# A booking is a customer's deposit on a vehicle before the sale. It is NOT a sale: nothing
# here counts toward sales/revenue. The vehicle sits at "reserved" while the booking is active;
# the booking then ends one of two ways — "Sale Vehicle" (POST /sales with booking_id, which
# marks it converted and the deposit rides along as the sale's advance payment) or a
# withdrawal (cancel below, which frees the vehicle and records how much deposit was refunded).
async def _enrich_bookings(bookings: list) -> list:
    vids = list({b["vehicle_id"] for b in bookings if b.get("vehicle_id")})
    cids = list({b["customer_id"] for b in bookings if b.get("customer_id")})
    vs = {v["id"]: v for v in await db.vehicles.find({"id": {"$in": vids}}, {"_id": 0}).to_list(len(vids))} if vids else {}
    cs = {c["id"]: c for c in await db.customers.find({"id": {"$in": cids}}, {"_id": 0}).to_list(len(cids))} if cids else {}
    for b in bookings:
        v = vs.get(b.get("vehicle_id")); c = cs.get(b.get("customer_id"))
        if v:
            b["vehicle_info"] = f"{v.get('brand','')} {v.get('model','')} {v.get('year','')}".strip() + (f" ({v['registration_number']})" if v.get("registration_number") else "")
            b["vehicle_selling_price"] = v.get("selling_price")
        b["customer_name"] = c["name"] if c else "—"
        b["customer_contact"] = c.get("contact_number") if c else None
    return bookings

_booking_receipt_lock = asyncio.Lock()

async def _backfill_booking_receipt_numbers():
    """Bookings made before receipt numbers were saved have none. Number them in the order they were made, continuing
    each company's own series, so every booking receipt can print its Receipt No. Only bookings without a number are
    touched, so this is safe to run at every start-up (it does nothing once they all have one)."""
    rows = await db.bookings.find({}, {"_id": 0, "id": 1, "company_id": 1, "receipt_no": 1, "created_at": 1}).to_list(100000)
    by_company = {}
    for b in rows:
        by_company.setdefault(b.get("company_id"), []).append(b)
    done = 0
    for items in by_company.values():
        top = max([b["receipt_no"] for b in items if b.get("receipt_no")] or [0])
        for b in sorted((b for b in items if not b.get("receipt_no")), key=lambda b: (b.get("created_at") or "", b["id"])):
            top += 1
            await db.bookings.update_one({"id": b["id"]}, {"$set": {"receipt_no": top}})
            done += 1
    if done:
        logger.info(f"Gave {done} earlier booking(s) a receipt number")

@api_router.get("/bookings")
async def get_bookings(status: Optional[str] = None, cu: dict = Depends(require("sales", "view"))):
    q = {"status": status} if status else {}
    bookings = await db.bookings.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return await _enrich_bookings(bookings)

@api_router.post("/bookings")
async def create_booking(body: BookingCreate, cu: dict = Depends(require("sales", "create"))):
    v = await db.vehicles.find_one({"id": body.vehicle_id}, {"_id": 0})
    if not v: raise HTTPException(404, "Vehicle not found")
    if v.get("status") != "available": raise HTTPException(400, f"Vehicle is {v.get('status')} — only available vehicles can be booked")
    if not await db.customers.find_one({"id": body.customer_id}, {"_id": 0, "id": 1}): raise HTTPException(404, "Customer not found")
    if body.booking_amount < 0: raise HTTPException(400, "Booking amount can't be negative")
    _check_min_price(v, body.agreed_price)
    now = datetime.now(timezone.utc).isoformat()
    # The receipt number is the next one in this company's own series (1, 2, 3 ...). Reading the last number and saving
    # the booking happen under one lock so two bookings made at the same moment can never get the same number.
    async with _booking_receipt_lock:
        last = await db.bookings.find({}, {"_id": 0, "receipt_no": 1}).sort("receipt_no", -1).to_list(1)
        doc = {
            "id": str(uuid.uuid4()), "vehicle_id": body.vehicle_id, "customer_id": body.customer_id,
            "receipt_no": ((last[0].get("receipt_no") or 0) if last else 0) + 1,
            "booking_amount": round(body.booking_amount, 2), "payment_method": body.payment_method,
            "booking_date": body.booking_date or datetime.now(timezone.utc).date().isoformat(),
            "expected_sale_date": body.expected_sale_date, "agreed_price": body.agreed_price,
            "status": "active", "notes": body.notes, "created_by": cu.get("username"), "created_at": now,
        }
        await db.bookings.insert_one(doc)
    doc.pop("_id", None)
    await db.vehicles.update_one({"id": body.vehicle_id}, {"$set": {"status": "reserved", "updated_at": now}})
    await db.audit_logs.insert_one({"action": "booking_created", "vehicle_id": body.vehicle_id, "user": cu["username"],
        "timestamp": now, "details": f"Booking {doc['id']} — deposit {doc['booking_amount']}"})
    asyncio.create_task(_notify_storefront())
    finance = await _booking_to_finance(doc["id"])  # the deposit, as a Received entry on the customer's Finance Ledger
    return {**(await _enrich_bookings([doc]))[0], "finance": finance}

@api_router.put("/bookings/{bid}")
async def update_booking(bid: str, body: BookingUpdate, cu: dict = Depends(require("sales", "create"))):
    b = await db.bookings.find_one({"id": bid}, {"_id": 0})
    if not b: raise HTTPException(404, "Booking not found")
    if b.get("status") != "active": raise HTTPException(400, f"Booking is already {b.get('status')}")
    upd = {k: val for k, val in body.model_dump().items() if val is not None}
    if "booking_amount" in upd:
        if upd["booking_amount"] < 0: raise HTTPException(400, "Booking amount can't be negative")
        upd["booking_amount"] = round(upd["booking_amount"], 2)
    if "customer_id" in upd and not await db.customers.find_one({"id": upd["customer_id"]}, {"_id": 0, "id": 1}):
        raise HTTPException(404, "Customer not found")
    upd["updated_at"] = datetime.now(timezone.utc).isoformat()
    swap = upd.get("vehicle_id") and upd["vehicle_id"] != b["vehicle_id"]
    price = upd.get("agreed_price", b.get("agreed_price"))
    if swap or price != b.get("agreed_price"):
        _check_min_price(await db.vehicles.find_one({"id": upd.get("vehicle_id") or b["vehicle_id"]}, {"_id": 0}) or {}, price)
    if swap:
        nv = await db.vehicles.find_one({"id": upd["vehicle_id"]}, {"_id": 0, "status": 1})
        if not nv: raise HTTPException(404, "Vehicle not found")
        if nv.get("status") != "available": raise HTTPException(400, f"Vehicle is {nv.get('status')} — only available vehicles can be booked")
        await db.vehicles.update_one({"id": b["vehicle_id"]}, {"$set": {"status": "available", "updated_at": upd["updated_at"]}})
        await db.vehicles.update_one({"id": upd["vehicle_id"]}, {"$set": {"status": "reserved", "updated_at": upd["updated_at"]}})
    await db.bookings.update_one({"id": bid}, {"$set": upd})
    if swap: asyncio.create_task(_notify_storefront())
    finance = await _booking_to_finance(bid)  # amount, date, customer or vehicle may have changed
    return {**(await _enrich_bookings([await db.bookings.find_one({"id": bid}, {"_id": 0})]))[0], "finance": finance}

@api_router.post("/bookings/{bid}/cancel")
async def cancel_booking(bid: str, body: BookingCancel, cu: dict = Depends(require("sales", "edit"))):
    """Customer withdraws: the vehicle goes back to available and the deposit is split into
    what's refunded and what the shop keeps (0 <= refund <= deposit)."""
    b = await db.bookings.find_one({"id": bid}, {"_id": 0})
    if not b: raise HTTPException(404, "Booking not found")
    if b.get("status") != "active": raise HTTPException(400, f"Booking is already {b.get('status')}")
    deposit = b.get("booking_amount") or 0
    if not (0 <= body.refund_amount <= deposit):
        raise HTTPException(400, f"Refund must be between 0 and the deposit ({deposit})")
    now = datetime.now(timezone.utc).isoformat()
    refund = round(body.refund_amount, 2)
    await db.bookings.update_one({"id": bid}, {"$set": {
        "status": "cancelled", "cancelled_at": now, "refund_amount": refund,
        "retained_amount": round(deposit - refund, 2), "cancel_notes": body.notes, "updated_at": now,
    }})
    await db.vehicles.update_one({"id": b["vehicle_id"]}, {"$set": {"status": "available", "updated_at": now}})
    await db.audit_logs.insert_one({"action": "booking_cancelled", "vehicle_id": b["vehicle_id"], "user": cu["username"],
        "timestamp": now, "details": f"Booking {bid} withdrawn — {refund} refunded, {round(deposit - refund, 2)} retained"})
    asyncio.create_task(_notify_storefront())
    finance = await _booking_to_finance(bid)  # the refund paid back, and the amount kept as income
    return {**(await _enrich_bookings([await db.bookings.find_one({"id": bid}, {"_id": 0})]))[0], "finance": finance}

@api_router.delete("/bookings/{bid}")
async def delete_booking(bid: str, cu: dict = Depends(admin_only)):
    """Remove a booking entered by mistake. An active one frees its vehicle."""
    b = await db.bookings.find_one({"id": bid}, {"_id": 0})
    if not b: raise HTTPException(404, "Booking not found")
    if b.get("status") == "converted": raise HTTPException(400, "This booking became a sale — delete the sale instead")
    await db.bookings.delete_one({"id": bid})
    await _booking_to_finance(bid)  # takes its entries out of the Finance books
    if b.get("status") == "active":
        await db.vehicles.update_one({"id": b["vehicle_id"], "status": "reserved"}, {"$set": {"status": "available", "updated_at": datetime.now(timezone.utc).isoformat()}})
        asyncio.create_task(_notify_storefront())
    return {"message": "Booking deleted"}

@api_router.get("/team/leaderboard")
async def get_leaderboard(cu: dict = Depends(require("team", "view"))):
    sales_staff = await db.team_members.find({"role": "sales"}, {"_id": 0}).to_list(50)
    sales_ids = [s["id"] for s in sales_staff]
    sold_by_salesperson: dict = {}
    if sales_ids:
        sold = await db.vehicles.find({"salesperson_id": {"$in": sales_ids}}, {"_id": 0, "salesperson_id": 1, "selling_price": 1}).to_list(20000)
        for v in sold:
            sold_by_salesperson.setdefault(v["salesperson_id"], []).append(v)
    sales_board = []
    for s in sales_staff:
        sold_vehicles = sold_by_salesperson.get(s["id"], [])
        revenue = sum((v.get("selling_price") or 0) for v in sold_vehicles)
        sales_board.append({**s, "vehicles_sold": len(sold_vehicles), "revenue_generated": revenue})
    sales_board.sort(key=lambda x: x["vehicles_sold"], reverse=True)

    mechanics = await db.team_members.find({"role": "mechanic"}, {"_id": 0}).to_list(50)
    mech_ids = [m["id"] for m in mechanics]
    jobs_by_mechanic: dict = {}
    if mech_ids:
        jobs = await db.job_cards.find({"mechanic_id": {"$in": mech_ids}}, {"_id": 0, "mechanic_id": 1, "status": 1}).to_list(20000)
        for j in jobs:
            jobs_by_mechanic.setdefault(j["mechanic_id"], []).append(j)
    mech_board = []
    for m in mechanics:
        jobs = jobs_by_mechanic.get(m["id"], [])
        total = len(jobs)
        done = sum(1 for j in jobs if j.get("status") == "completed")
        mech_board.append({**m, "total_jobs": total, "completed_jobs": done,
                           "completion_rate": round(done/total*100) if total > 0 else 0})
    mech_board.sort(key=lambda x: x["completed_jobs"], reverse=True)
    return {"sales_leaderboard": sales_board, "mechanics_leaderboard": mech_board}

@api_router.post("/team")
async def create_team_member(member: TeamMemberCreate, cu: dict = Depends(require("team", "create"))):
    m = member.model_dump()
    m["id"] = str(uuid.uuid4()); m["is_active"] = True
    m["joining_date"] = m.get("joining_date") or datetime.now(timezone.utc).date().isoformat()
    m["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.team_members.insert_one(m)
    m.pop("_id", None)
    return m

@api_router.put("/team/{mid}")
async def update_team_member(mid: str, member: TeamMemberCreate, cu: dict = Depends(require("team", "edit"))):
    r = await db.team_members.update_one({"id": mid}, {"$set": member.model_dump()})
    if r.matched_count == 0: raise HTTPException(404, "Not found")
    return await db.team_members.find_one({"id": mid}, {"_id": 0})

@api_router.delete("/team/{mid}")
async def delete_team_member(mid: str, cu: dict = Depends(require("team", "delete"))):
    r = await db.team_members.delete_one({"id": mid})
    if r.deleted_count == 0: raise HTTPException(404, "Not found")
    return {"message": "Deleted"}

# ── PARTNERS ──────────────────────────────────────────────────────────
@api_router.get("/partners")
async def get_partners(cu: dict = Depends(admin_only)):
    return await db.partners.find({}, {"_id": 0}).to_list(100)

@api_router.post("/partners")
async def create_partner(partner: PartnerCreate, cu: dict = Depends(admin_only)):
    p = partner.model_dump()
    p["id"] = str(uuid.uuid4()); p["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.partners.insert_one(p)
    p.pop("_id", None)
    return p

@api_router.put("/partners/{pid}")
async def update_partner(pid: str, partner: PartnerCreate, cu: dict = Depends(admin_only)):
    r = await db.partners.update_one({"id": pid}, {"$set": partner.model_dump()})
    if r.matched_count == 0: raise HTTPException(404, "Not found")
    return await db.partners.find_one({"id": pid}, {"_id": 0})

@api_router.delete("/partners/{pid}")
async def delete_partner(pid: str, cu: dict = Depends(admin_only)):
    r = await db.partners.delete_one({"id": pid})
    if r.deleted_count == 0: raise HTTPException(404, "Not found")
    return {"message": "Deleted"}

# ── VENDORS ───────────────────────────────────────────────────────────
@api_router.get("/vendors")
async def get_vendors(cu: dict = Depends(require("vendors", "view"))):
    # The vendors, their vehicles, parts and payments are all read at the same time (the database is in another city). The
    # others are read for every vendor and sorted out below by vendor id, which gives the same totals as asking for the listed
    # vendors only; and only the columns the totals use are read, not whole rows.
    vendors, all_vehicles, all_parts, all_payments = await asyncio.gather(
        db.vendors.find({}, {"_id": 0}).to_list(200),
        db.vehicles.find({"$or": [{"vendor_id": {"$exists": True}}, {"linked_contact_type": "vendor"}]},
                         {"_id": 0, "vendor_id": 1, "linked_contact_type": 1, "linked_contact_id": 1, "purchase_price": 1}).to_list(20000),
        db.spare_parts.find({"vendor_id": {"$exists": True}}, {"_id": 0, "id": 1, "vendor_id": 1, "quantity": 1, "unit_cost": 1}).to_list(20000),
        db.vendor_payments.find({}, {"_id": 0, "vendor_id": 1, "amount": 1}).to_list(20000),
    )
    vendor_ids = [v["id"] for v in vendors]
    listed = set(vendor_ids)

    vehicles_by_vendor, parts_by_vendor, payments_by_vendor = {}, {}, {}
    if vendor_ids:
        for vh in all_vehicles:
            vid = vh.get("vendor_id") or (vh.get("linked_contact_id") if vh.get("linked_contact_type") == "vendor" else None)
            if vid in listed: vehicles_by_vendor.setdefault(vid, []).append(vh)

        all_parts = [p for p in all_parts if p["vendor_id"] in listed]
        await _attach_bought_qty(all_parts)
        for p in all_parts:
            parts_by_vendor.setdefault(p["vendor_id"], []).append(p)

        for p in all_payments:
            if p["vendor_id"] in listed: payments_by_vendor.setdefault(p["vendor_id"], []).append(p)

    for v in vendors:
        vehicles = vehicles_by_vendor.get(v["id"], [])
        parts = parts_by_vendor.get(v["id"], [])
        vehicle_owed = sum(vh.get("purchase_price", 0) for vh in vehicles)
        parts_owed = _parts_owed(parts)
        total_owed = vehicle_owed + parts_owed
        v["commission_amount"] = _commission_per_vehicle(v)
        payments = payments_by_vendor.get(v["id"], [])
        total_paid = sum(p["amount"] for p in payments)
        v["total_purchased"] = total_owed; v["total_paid"] = total_paid
        v["remaining_due"] = max(0, total_owed - total_paid)
        v["vehicle_count"] = len(vehicles)
        v["parts_count"] = len(parts)
        v["parts_purchased"] = parts_owed
        v["overdue"] = v["remaining_due"] > 0
    return vendors

@api_router.post("/vendors")
async def create_vendor(vendor: VendorCreate, cu: dict = Depends(require("vendor_lookup", "create"))):
    v = vendor.model_dump()
    v["id"] = str(uuid.uuid4()); v["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.vendors.insert_one(v)
    v.pop("_id", None)
    return v

@api_router.put("/vendors/{vid}")
async def update_vendor(vid: str, vendor: VendorCreate, cu: dict = Depends(require("vendors", "edit"))):
    r = await db.vendors.update_one({"id": vid}, {"$set": vendor.model_dump()})
    if r.matched_count == 0: raise HTTPException(404, "Not found")
    return await db.vendors.find_one({"id": vid}, {"_id": 0})

class VendorCommission(BaseModel):
    amount: float

@api_router.put("/vendors/{vid}/commission")
async def set_vendor_commission(vid: str, body: VendorCommission, cu: dict = Depends(require("vendors", "edit"))):
    """Sets the flat commission booked as a vehicle expense for every vehicle bought from this
    (already registered) vendor from now on. Amount 0 turns it off."""
    if body.amount < 0:
        raise HTTPException(400, "Commission can't be negative")
    r = await db.vendors.update_one({"id": vid}, {"$set": {"commission_amount": body.amount}})
    if r.matched_count == 0: raise HTTPException(404, "Vendor not found")
    return await db.vendors.find_one({"id": vid}, {"_id": 0})

@api_router.delete("/vendors/{vid}")
async def delete_vendor(vid: str, cu: dict = Depends(require("vendors", "delete"))):
    r = await db.vendors.delete_one({"id": vid})
    if r.deleted_count == 0: raise HTTPException(404, "Not found")
    return {"message": "Deleted"}

@api_router.get("/vendors/search")
async def search_vendors(q: str = "", vendor_type: Optional[str] = None, cu: dict = Depends(require("vendor_lookup", "view"))):
    """Fast vendor name search for autocomplete."""
    vendors = await db.vendors.find({}, {"_id": 0, "id": 1, "name": 1, "phone": 1, "vendor_type": 1}).to_list(200)
    if vendor_type:
        vendors = [v for v in vendors if v.get("vendor_type", "both") in (vendor_type, "both")]
    if q:
        q_lower = q.lower()
        vendors = [v for v in vendors if q_lower in v.get("name", "").lower()]
    return vendors[:8] if q else vendors

@api_router.get("/vendors/{vid}/payments")
async def get_vendor_payments(vid: str, cu: dict = Depends(require("vendors", "view"))):
    payments = await db.vendor_payments.find({"vendor_id": vid}, {"_id": 0}).sort("payment_date", -1).to_list(500)
    vehicles = await db.vehicles.find(_vendor_vehicle_filter(vid), {"_id": 0}).to_list(200)
    parts = await db.spare_parts.find({"vendor_id": vid}, {"_id": 0}).to_list(1000)
    await _attach_bought_qty(parts)
    vehicle_owed = sum(v.get("purchase_price", 0) for v in vehicles)
    parts_owed = _parts_owed(parts)
    total_owed = vehicle_owed + parts_owed
    total_paid = sum(p["amount"] for p in payments)
    bills = {}
    for p in parts:
        key = p.get("bill_no") or "No Bill No."
        b = bills.setdefault(key, {"bill_no": key, "entry_date": p.get("entry_date") or (p.get("created_at", "")[:10]), "items": [], "total": 0})
        b["items"].append(p)
        b["total"] += _parts_owed([p])
    parts_bills = sorted(bills.values(), key=lambda b: b["entry_date"] or "", reverse=True)
    return {"payments": payments, "total_paid": total_paid,
            "total_owed": total_owed, "remaining_due": max(0, total_owed - total_paid),
            "vehicles": vehicles, "parts_bills": parts_bills}

@api_router.get("/reports/vendor-dues")
async def vendor_dues(cu: dict = Depends(require("vendors", "view"))):
    """What is owed to vendors and what was paid to them, as dated events (kind "owed": a vehicle or spare part bought from the
    vendor; kind "paid": a payment made to them), so the Dashboard can show To Pay and Paid for any period. Same sums as
    GET /vendors (vehicle purchase price + parts cost, less payments), one row per purchase / payment."""
    vendors, vehicles, parts, payments = await asyncio.gather(
        db.vendors.find({}, {"_id": 0, "id": 1}).to_list(200),
        db.vehicles.find({"$or": [{"vendor_id": {"$exists": True}}, {"linked_contact_type": "vendor"}]},
                         {"_id": 0, "vendor_id": 1, "linked_contact_type": 1, "linked_contact_id": 1, "purchase_price": 1, "purchase_date": 1}).to_list(20000),
        db.spare_parts.find({"vendor_id": {"$exists": True}}, {"_id": 0, "id": 1, "vendor_id": 1, "quantity": 1, "unit_cost": 1, "entry_date": 1, "created_at": 1}).to_list(20000),
        db.vendor_payments.find({}, {"_id": 0, "vendor_id": 1, "amount": 1, "payment_date": 1}).to_list(20000),
    )
    listed = {v["id"] for v in vendors}
    parts = [p for p in parts if p.get("vendor_id") in listed]
    await _attach_bought_qty(parts)
    events = []
    for vh in vehicles:
        vid = vh.get("vendor_id") or (vh.get("linked_contact_id") if vh.get("linked_contact_type") == "vendor" else None)
        if vid in listed and vh.get("purchase_price"):
            events.append({"vendor_id": vid, "date": vh.get("purchase_date") or "", "amount": vh["purchase_price"], "kind": "owed"})
    for p in parts:
        amount = _parts_owed([p])
        if amount:
            events.append({"vendor_id": p["vendor_id"], "date": p.get("entry_date") or (p.get("created_at") or "")[:10], "amount": amount, "kind": "owed"})
    for p in payments:
        if p.get("vendor_id") in listed:
            events.append({"vendor_id": p["vendor_id"], "date": p.get("payment_date") or "", "amount": p.get("amount", 0), "kind": "paid"})
    return {"events": events}

@api_router.post("/vendor-payments")
async def create_vendor_payment(payment: VendorPaymentCreate, cu: dict = Depends(require("vendors", "manage_payments"))):
    if not await db.vendors.find_one({"id": payment.vendor_id}, {"_id": 0, "id": 1}):
        raise HTTPException(404, "Vendor not found")
    p = payment.model_dump()
    p["id"] = str(uuid.uuid4())
    p["payment_date"] = p.get("payment_date") or datetime.now(timezone.utc).date().isoformat()
    p["recorded_by"] = cu["username"]
    p["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.vendor_payments.insert_one(p)
    p.pop("_id", None)
    return p

@api_router.delete("/vendor-payments/{pid}")
async def delete_vendor_payment(pid: str, cu: dict = Depends(require("vendors", "manage_payments"))):
    r = await db.vendor_payments.delete_one({"id": pid})
    if r.deleted_count == 0: raise HTTPException(404, "Not found")
    return {"message": "Deleted"}

# ── EMI ───────────────────────────────────────────────────────────────
@api_router.get("/emi")
async def get_emi_list(cu: dict = Depends(admin_only)):
    emis = await db.emi_records.find({}, {"_id": 0}).to_list(500)
    for e in emis:
        payments = await db.emi_payments.find({"emi_id": e["id"]}, {"_id": 0}).to_list(200)
        paid = sum(p["amount"] for p in payments)
        e["total_paid"] = paid
        e["remaining_balance"] = max(0, e.get("loan_amount", 0) - paid)
        e["payments_made"] = len(payments)
        e["is_active"] = e["remaining_balance"] > 0
    return emis

@api_router.post("/emi")
async def create_emi(emi: EMICreate, cu: dict = Depends(admin_only)):
    e = emi.model_dump()
    e["id"] = str(uuid.uuid4())
    # Calculate monthly installment: EMI = P * r * (1+r)^n / ((1+r)^n - 1)
    p_val = e["loan_amount"]
    r = e["interest_rate"] / 100 / 12
    n = e["tenure_months"]
    if r > 0:
        monthly = p_val * r * ((1 + r) ** n) / (((1 + r) ** n) - 1)
    else:
        monthly = p_val / n
    e["monthly_installment"] = round(monthly, 2)
    e["total_payable"] = round(monthly * n, 2)
    e["total_interest"] = round(monthly * n - p_val, 2)
    e["status"] = "active"
    e["created_at"] = datetime.now(timezone.utc).isoformat()
    # Get customer info
    customer = await db.customers.find_one({"id": emi.customer_id}, {"_id": 0})
    if customer:
        e["customer_name"] = customer.get("name")
        e["customer_phone"] = customer.get("contact_number")
    # Get vehicle info
    vehicle = await db.vehicles.find_one({"id": emi.vehicle_id}, {"_id": 0})
    if vehicle:
        e["vehicle_name"] = f"{vehicle.get('brand')} {vehicle.get('model')} {vehicle.get('year')}"
    await db.emi_records.insert_one(e)
    e.pop("_id", None)
    return e

@api_router.post("/emi-payments")
async def add_emi_payment(payment: EMIPaymentCreate, cu: dict = Depends(admin_only)):
    if not await db.emi_records.find_one({"id": payment.emi_id}, {"_id": 0, "id": 1}):
        raise HTTPException(404, "EMI record not found")
    p = payment.model_dump()
    p["id"] = str(uuid.uuid4())
    p["payment_date"] = p.get("payment_date") or datetime.now(timezone.utc).date().isoformat()
    p["recorded_by"] = cu["username"]
    p["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.emi_payments.insert_one(p)
    p.pop("_id", None)
    return p

async def _items_in_stock() -> tuple:
    """(how many item lines are on the shelf, what they cost the shop): listed items with units left, at cost x quantity."""
    try:
        rows = await db.items.find({"status": "available"}, {"_id": 0, "cost": 1, "quantity": 1}).to_list(50000)
    except Exception:
        # The items table comes from backend/supabase/schema.sql (Postgres, run by hand) or start-up (MySQL). Until it exists the
        # Dashboard and Finance summary must still load, just without items; this is what blanked the Dashboard once.
        logger.warning("Could not read the items table; counting no items in stock", exc_info=True)
        return 0, 0.0
    return len(rows), round(sum((r.get("cost") or 0) * (r.get("quantity") or 0) for r in rows), 2)

def _item_cogs(sales: list) -> float:
    """What the items sold in these (not returned) sales cost, from the cost kept on each sale."""
    return round(sum(s.get("cost_at_sale") or 0 for s in sales if s.get("item_id") and not s.get("vehicle_id") and not s.get("returned")), 2)

# ── FINANCE ───────────────────────────────────────────────────────────
@api_router.get("/finance/summary")
async def finance_summary(cu: dict = Depends(require("finance", "manage"))):
    # Five pieces of work that do not depend on each other, run at the same time (the database is in another city, so
    # one after another this waited for every step in turn).
    async def stock_value():  # inventory value (available vehicles, plus stock items at cost)
        avail = await db.vehicles.find({"status": "available"}, _INVESTMENT_FIELDS).to_list(1000)
        _, item_value = await _items_in_stock()
        return avail, sum((await _batch_vehicle_investment(avail)).values()) + item_value

    async def sales_and_cogs():  # revenue & COGS from the Sales table (single source of truth)
        sales_records = await db.sales.find({}, {"_id": 0}).to_list(1000)
        # Dedupe: a vehicle sold, returned, then resold appears in two sales rows but its
        # investment (purchase price + expenses) should only count once toward COGS.
        sold_vehicle_ids = list({s["vehicle_id"] for s in sales_records if s.get("vehicle_id")})
        sold_vehicles = (
            await db.vehicles.find({"id": {"$in": sold_vehicle_ids}}, _INVESTMENT_FIELDS).to_list(5000)
            if sold_vehicle_ids else []
        )
        return sales_records, sum((await _batch_vehicle_investment(sold_vehicles)).values()) + _item_cogs(sales_records)

    async def vendor_payables_total():
        vendors = await db.vendors.find({}, {"_id": 0}).to_list(100)
        return sum((await _batch_vendor_payable([v["id"] for v in vendors])).values())

    async def emi_receivables_total():
        emis = await db.emi_records.find({"status": "active"}, {"_id": 0}).to_list(200)
        return sum((await _batch_emi_remaining(emis)).values())

    async def partner_capital():
        partners = await db.partners.find({}, {"_id": 0}).to_list(100)
        return sum(p.get("capital_contribution", 0) for p in partners)

    ((avail, inventory_value), (sales_records, total_cogs), vendor_payables, emi_receivables, total_capital) = await asyncio.gather(
        stock_value(), sales_and_cogs(), vendor_payables_total(), emi_receivables_total(), partner_capital())
    total_revenue = sum(_sale_revenue(s) for s in sales_records)
    gross_profit = total_revenue - total_cogs

    return {
        "inventory_value": inventory_value,
        "total_revenue": total_revenue,
        "total_cogs": total_cogs,
        "gross_profit": gross_profit,
        "profit_margin_pct": round((gross_profit / total_revenue * 100), 2) if total_revenue > 0 else 0,
        "vendor_payables": vendor_payables,
        "emi_receivables": emi_receivables,
        "total_partner_capital": total_capital,
        "vehicles_in_stock": len(avail),
        "vehicles_sold": len(sales_records),
    }

# ── ASSISTANT (read-only; for the Hanuman voice assistant) ─────────────
@api_router.get("/assistant/briefing")
@limiter.limit("60/minute")
async def assistant_briefing(request: Request):
    """The owner's numbers (today's and this month's sales, dues, profit, stock) for the phone assistant.

    Authenticated by a per-company key in the X-Assistant-Key header, not by a user login: either an
    entry in the ASSISTANT_KEYS env or the key derived from JWT_SECRET (see assistant_api.py and
    /assistant/key). It reads this one summary for that one company and nothing else; there is no
    write route behind it."""
    presented = request.headers.get("x-assistant-key", "")
    cid = (assistant_api.company_for_key(presented, os.environ.get("ASSISTANT_KEYS", ""))
           or assistant_api.company_for_derived_key(presented, JWT_SECRET))
    if not cid:
        raise HTTPException(401, "Invalid assistant key")
    current_company_id.set(cid)          # every db.<collection> call below is now scoped to this company
    await portal_bridge.enforce_feature(request.url.path, cid)
    finance = await finance_summary({"role": "admin"})
    sales = await db.sales.find({}, {"_id": 0}).to_list(50000)
    today, month = assistant_api.nepal_today()
    # Customers, the CRM's lead stages, follow-ups due and the team, counted as the CRM page counts them.
    customers = await db.customers.find({}, {"_id": 0, "id": 1, "created_at": 1, "lead_status": 1}).to_list(50000)
    followups = await db.crm_followups.find({"status": "pending"}, {"_id": 0, "due_at": 1}).to_list(50000)
    team = await db.team_members.find({}, {"_id": 0, "role": 1, "is_active": 1}).to_list(500)
    people = assistant_api.people_briefing(
        customers, sales, followups, team, datetime.fromisoformat(today).date(),
        crm.effective_status, crm.npt_date)
    return assistant_api.build_briefing(sales, finance, today, month, _sale_revenue, people=people)

@api_router.get("/assistant/key")
@limiter.limit("10/minute")
async def assistant_key(request: Request, cu: dict = Depends(admin_only)):
    """The assistant key for the signed-in admin's own company, to hand to the Hanuman voice assistant.

    Admin-only. The key is derived from JWT_SECRET (nothing is stored) and can only read /assistant/briefing."""
    cid = cu.get("company_id")
    if not cid:
        raise HTTPException(400, "This account has no company")
    return {"company_id": cid, "key": assistant_api.derive_key(JWT_SECRET, cid)}

class AssistantLookup(BaseModel):
    name: str = Field(max_length=20)
    args: dict = Field(default_factory=dict)

@api_router.post("/assistant/lookup")
@limiter.limit("60/minute")
async def assistant_lookup(request: Request, body: AssistantLookup):
    """One named, read-only lookup for the phone assistant (customer, dues, sales, vehicle): see assistant_api.run_lookup.

    Same X-Assistant-Key as /assistant/briefing, so it only ever reads one company's data. It runs a fixed list
    of lookups with a few options each, never free-form queries, and every result is small."""
    presented = request.headers.get("x-assistant-key", "")
    cid = (assistant_api.company_for_key(presented, os.environ.get("ASSISTANT_KEYS", ""))
           or assistant_api.company_for_derived_key(presented, JWT_SECRET))
    if not cid:
        raise HTTPException(401, "Invalid assistant key")
    current_company_id.set(cid)
    await portal_bridge.enforce_feature(request.url.path, cid)
    data = {}
    if body.name in ("customer", "dues", "sales"):
        data["sales"] = await db.sales.find({}, {"_id": 0}).to_list(50000)
    if body.name in ("customer", "dues"):
        data["customers"] = await db.customers.find({}, {"_id": 0, "id": 1, "name": 1, "contact_number": 1}).to_list(50000)
    if body.name in ("sales", "vehicle"):
        data["vehicles"] = await db.vehicles.find({}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "variant": 1, "year": 1, "color": 1,
                                                       "registration_number": 1, "status": 1, "selling_price": 1, "purchase_price": 1,
                                                       "kilometer_run": 1}).to_list(50000)
    today = datetime.fromisoformat(assistant_api.nepal_today()[0]).date()
    return assistant_api.run_lookup(body.name, body.args, data, today, _sale_revenue)

# ── REPORTS ───────────────────────────────────────────────────────────
@api_router.get("/reports/dashboard")
async def dashboard_stats(cu: dict = Depends(admin_only)):
    # The figures come from four pieces of work that do not depend on each other, so they run at the same time:
    # the database is in another city (about 45 ms per round trip) and one after another this screen waited for
    # every step in turn.
    async def counts():
        return await asyncio.gather(
            db.vehicles.count_documents({}),
            db.vehicles.count_documents({"status": "available"}),
            db.vehicles.count_documents({"status": "reserved"}),
            db.vehicles.count_documents({"status": "in_repair"}),
            db.job_cards.count_documents({"status": "pending"}),
            db.job_cards.count_documents({"status": "in_progress"}),
            db.customers.count_documents({}),
            db.vendors.count_documents({}),
        )

    async def stock_for_sale():
        avail_v = await db.vehicles.find({"status": "available"}, {**_INVESTMENT_FIELDS, "purchase_date": 1}).to_list(1000)
        return avail_v, await _batch_vehicle_investment(avail_v)

    async def sales_and_their_vehicles():
        # Use Sales table as single source of truth for sold count & profit
        sales_records = await db.sales.find({}, {"_id": 0}).to_list(1000)
        # Sold vehicles' investment feeds both the profit loop below and total_cogs —
        # fetch + batch-compute once instead of once per sale/vehicle.
        sold_vehicle_ids = list({s["vehicle_id"] for s in sales_records if s.get("vehicle_id")})
        sold_vehicles = (
            await db.vehicles.find({"id": {"$in": sold_vehicle_ids}}, _INVESTMENT_FIELDS).to_list(5000)
            if sold_vehicle_ids else []
        )
        return sales_records, sold_vehicles, await _batch_vehicle_investment(sold_vehicles)

    async def vendor_dues():
        vendors = await db.vendors.find({}, {"_id": 0}).to_list(100)
        return await _batch_vendor_payable([v["id"] for v in vendors])

    ((total, available, reserved, in_repair, pending_jobs, in_progress_jobs, total_customers, total_vendors),
     (avail_v, investment_by_vehicle),
     (sales_records, sold_vehicles, sold_investment_by_vehicle),
     payable_by_vendor) = await asyncio.gather(counts(), stock_for_sale(), sales_and_their_vehicles(), vendor_dues())

    item_lines, item_value = await _items_in_stock()  # stock items count toward what is on the shelf, at cost
    locked_capital = sum(investment_by_vehicle.values()) + item_value
    aging = _aging_counts(avail_v)
    sold = len(sales_records)
    sold_vehicle_ids_existing = {v["id"] for v in sold_vehicles}

    total_profit = 0
    for s in sales_records:
        if s.get("returned"):
            # The vehicle re-enters stock as a fresh entry, so this sale carries its own cost
            # (cost_at_return, net of the vehicle's new starting value). Returns made before
            # that snapshot existed have none and count only the retained fee, as before.
            total_profit += _sale_revenue(s) - (s.get("cost_at_return") or 0)
            continue
        if s.get("vehicle_id") in sold_vehicle_ids_existing:
            total_profit += _sale_revenue(s) - sold_investment_by_vehicle.get(s["vehicle_id"], 0)
        elif s.get("item_id") and not s.get("vehicle_id"):
            total_profit += _sale_revenue(s) - (s.get("cost_at_sale") or 0)  # an item sale: cost kept on the sale

    total_revenue = sum(_sale_revenue(s) for s in sales_records)
    # Dedupe: a vehicle sold, returned, then resold appears in two sales rows but its
    # investment (purchase price + expenses) should only count once toward COGS.
    total_cogs = sum(sold_investment_by_vehicle.values()) + _item_cogs(sales_records)

    total_vendor_due = sum(payable_by_vendor.values())

    return {
        "total_vehicles": total, "available": available, "sold": sold,
        "reserved": reserved, "in_repair": in_repair,
        "locked_capital": locked_capital, "total_realized_profit": total_profit,
        "dead_stock_count": aging["dead"], "slow_moving_count": aging["slow"],
        "normal_count": aging["normal"], "fresh_count": aging["fresh"],
        "pending_jobs": pending_jobs,
        "in_progress_jobs": in_progress_jobs,
        "total_customers": total_customers,
        "total_vendor_due": total_vendor_due,
        "total_vendors": total_vendors,
        "total_revenue": total_revenue, "inventory_value": locked_capital,
        "total_cogs": total_cogs,
        "item_lines_in_stock": item_lines, "items_value": item_value,
    }

@api_router.get("/reports/inventory")
async def inventory_report(cu: dict = Depends(admin_only)):
    vehicles = await db.vehicles.find({}, {"_id": 0}).to_list(1000)
    report = {"by_brand": {}, "by_status": {}, "by_aging": {"fresh": 0, "normal": 0, "slow": 0, "dead": 0},
              "by_source": {}, "slow_moving": [], "dead_stock": [], "by_fuel": {}}
    for v in vehicles:
        brand = v.get("brand", "Unknown")
        report["by_brand"][brand] = report["by_brand"].get(brand, 0) + 1
        st = v.get("status", "available")
        report["by_status"][st] = report["by_status"].get(st, 0) + 1
        src = v.get("purchase_source", "Unknown")
        if src not in report["by_source"]: report["by_source"][src] = {"count": 0}
        report["by_source"][src]["count"] += 1
        fuel = v.get("fuel_type", "Petrol")
        report["by_fuel"][fuel] = report["by_fuel"].get(fuel, 0) + 1
        if v.get("status") == "available":
            ag = stock_aging(v.get("purchase_date", ""))
            cat = ag["category"]
            if cat in report["by_aging"]: report["by_aging"][cat] += 1
            item = {"id": v["id"], "brand": v.get("brand"), "model": v.get("model"),
                    "year": v.get("year"), "days": ag["days"],
                    "purchase_price": v.get("purchase_price"), "selling_price": v.get("selling_price")}
            if cat == "slow": report["slow_moving"].append(item)
            elif cat == "dead": report["dead_stock"].append(item)
    return report

@api_router.get("/reports/financial")
async def financial_report(cu: dict = Depends(admin_only)):
    sold = await db.vehicles.find({"status": "sold"}, {**_INVESTMENT_FIELDS, "sold_date": 1, "updated_at": 1, "selling_price": 1}).to_list(1000)
    investment_by_vehicle, partners = await asyncio.gather(  # independent, asked at the same time
        _batch_vehicle_investment(sold), db.partners.find({}, {"_id": 0}).to_list(100))
    monthly = {}
    for v in sold:
        sd = v.get("sold_date") or v.get("updated_at", "")
        month = sd[:7] if sd else "unknown"
        if month not in monthly: monthly[month] = {"revenue": 0, "investment": 0, "profit": 0, "count": 0}
        inv = investment_by_vehicle.get(v["id"], 0)
        sp = v.get("selling_price") or 0
        monthly[month]["revenue"] += sp
        monthly[month]["investment"] += inv
        monthly[month]["profit"] += sp - inv
        monthly[month]["count"] += 1
    # item sales (no vehicle): cost was kept on the sale
    item_sales = await db.sales.find({"item_id": {"$exists": True}, "returned": {"$ne": True}},
                                     {"_id": 0, "vehicle_id": 1, "sale_date": 1, "created_at": 1, "sale_price": 1, "cost_at_sale": 1}).to_list(20000)
    for s in item_sales:
        if s.get("vehicle_id"): continue
        month = (s.get("sale_date") or s.get("created_at") or "")[:7] or "unknown"
        m = monthly.setdefault(month, {"revenue": 0, "investment": 0, "profit": 0, "count": 0})
        sp, cost = s.get("sale_price") or 0, s.get("cost_at_sale") or 0
        m["revenue"] += sp; m["investment"] += cost; m["profit"] += sp - cost; m["count"] += 1
    total_profit = sum(m["profit"] for m in monthly.values())
    partner_shares = [{"name": p["name"], "stake": p["stake_percentage"],
                       "capital": p["capital_contribution"],
                       "profit_share": round(total_profit * p["stake_percentage"] / 100, 2)} for p in partners]
    return {"monthly_breakdown": monthly, "total_profit": total_profit, "partner_shares": partner_shares}

# Sale rows enriched with everything the Finance tab's Monthly Breakdown (grouped into
# real BS months client-side, since all BS/AD conversion already lives in the frontend —
# see nepali-date.js) and its per-month closing-report export need. "extra_expense" here
# means repair/prep cost only (vehicle_photos... no — db.expenses + non-warranty job cards),
# deliberately excluding purchase_price: that split matches the approved Excel template's
# own definition ("not part of what the customer owes"), not the broader "investment"
# figure (purchase price + accessories + repair cost) used for profit elsewhere.
async def _enriched_sales_for_closing(start_date: Optional[str] = None, end_date: Optional[str] = None):
    query = {}
    if start_date and end_date:
        query["sale_date"] = {"$gte": start_date, "$lte": end_date}
    # Only the columns this report reads are fetched (whole sale and vehicle rows are mostly text it never looks at), and
    # everything that needs only the sales' ids is read at the same time (the database is in another city).
    sales = await db.sales.find(query, {"_id": 0, "id": 1, "sale_date": 1, "sale_price": 1, "due_amount": 1, "returned": 1, "retained_amount": 1,
                                        "vehicle_id": 1, "customer_id": 1, "created_at": 1, "returned_at": 1, "cost_at_return": 1,
                                        "item_id": 1, "quantity": 1, "cost_at_sale": 1}).sort("sale_date", 1).to_list(5000)
    item_ids = list({s["item_id"] for s in sales if s.get("item_id")})
    item_names = {i["id"]: i.get("name") for i in await db.items.find({"id": {"$in": item_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(item_ids))} if item_ids else {}
    vehicle_ids = list({s["vehicle_id"] for s in sales if s.get("vehicle_id")})
    customer_ids = list({s["customer_id"] for s in sales if s.get("customer_id")})
    vs, cs, returned_rows, all_exps, all_jobs = await asyncio.gather(
        db.vehicles.find({"id": {"$in": vehicle_ids}}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "year": 1, "registration_number": 1,
                                                         "purchase_price": 1, "accessories_cost": 1, "sanakhat_cost": 1}).to_list(len(vehicle_ids)) if vehicle_ids else _no_rows(),
        db.customers.find({"id": {"$in": customer_ids}}, {"_id": 0, "id": 1, "name": 1, "contact_number": 1}).to_list(len(customer_ids)) if customer_ids else _no_rows(),
        db.sales.find({"vehicle_id": {"$in": vehicle_ids}, "returned": True}, {"_id": 0, "vehicle_id": 1, "returned_at": 1}).to_list(20000) if vehicle_ids else _no_rows(),
        db.expenses.find({"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0, "vehicle_id": 1, "amount": 1, "created_at": 1}).to_list(20000) if vehicle_ids else _no_rows(),
        db.job_cards.find({"vehicle_id": {"$in": vehicle_ids}, "is_warranty": {"$ne": True}}, {"_id": 0, "vehicle_id": 1, "created_at": 1, "after_sale": 1, "is_warranty": 1,
                                                                                               "parts": 1, "actual_cost": 1, "estimated_cost": 1, "sanakhat_cost": 1, "resanakhat_cost": 1}).to_list(20000) if vehicle_ids else _no_rows(),
    )
    vehicles_by_id = {v["id"]: v for v in vs}
    customers_by_id = {c["id"]: c for c in cs}
    exps_by_vehicle: dict = {}
    jobs_by_vehicle: dict = {}
    returned_by_vehicle: dict = {}
    for r in returned_rows:
        if r.get("returned_at"):
            returned_by_vehicle.setdefault(r["vehicle_id"], []).append(r["returned_at"])
    for e in all_exps:
        exps_by_vehicle.setdefault(e["vehicle_id"], []).append(e)
    for j in all_jobs:
        jobs_by_vehicle.setdefault(j["vehicle_id"], []).append(j)

    out = []
    for s in sales:
        v = vehicles_by_id.get(s.get("vehicle_id"))
        c = customers_by_id.get(s.get("customer_id"))
        lower = max((r for r in returned_by_vehicle.get(s.get("vehicle_id"), []) if r <= (s.get("created_at") or "")), default="")
        upper = (s.get("returned_at") or "") if s.get("returned") else ""
        repair_cost = (sum(e.get("amount", 0) for e in _since(exps_by_vehicle.get(s.get("vehicle_id"), []), lower, upper))
                       + sum(_job_card_cost(j) for j in _since(jobs_by_vehicle.get(s.get("vehicle_id"), []), lower, upper)))
        investment = (v.get("purchase_price", 0) + v.get("accessories_cost", 0) + _vehicle_sanakhat(v) + repair_cost) if v else 0
        if s.get("returned") and s.get("cost_at_return") is not None:
            investment = s["cost_at_return"]
        vehicle_label = "Vehicle removed"
        if s.get("item_id") and not s.get("vehicle_id"):  # an item sale: its cost was kept on the sale
            vehicle_label = (item_names.get(s["item_id"]) or "Item removed") + (f" ×{s['quantity']}" if (s.get("quantity") or 1) > 1 else "")
            investment = s.get("cost_at_sale") or 0
        if v:
            parts = [v["brand"], v["model"]]
            if v.get("year"): parts.append(str(v["year"]))
            vehicle_label = " ".join(parts) + (f" ({v['registration_number']})" if v.get("registration_number") else "")
        out.append({
            "id": s["id"], "sale_date": s.get("sale_date"),
            "sale_price": s.get("sale_price", 0) or 0,
            "due_amount": s.get("due_amount", 0) or 0,
            "returned": bool(s.get("returned")),
            "retained_amount": s.get("retained_amount"),
            "vehicle_label": vehicle_label,
            "customer_name": c["name"] if c else "Walk-in",
            "customer_contact": c.get("contact_number") if c else None,
            "extra_expense": round(repair_cost, 2),
            "investment": round(investment, 2),
        })
    return out

@api_router.get("/reports/monthly-breakdown-bs")
async def monthly_breakdown_bs(cu: dict = Depends(admin_only)):
    """All sales, enriched — the frontend buckets these into real Bikram Sambat months
    (see Finance.jsx) instead of the Gregorian-month grouping /reports/financial uses."""
    return await _enriched_sales_for_closing()

# Mirrors EXPENSE_CATEGORIES in frontend/src/utils/helpers.js — kept in sync by hand
# since the report is the only backend consumer of the human-readable label.
_EXPENSE_CATEGORY_LABELS = {
    "denting_paint": "Denting/Paint", "servicing": "Servicing", "parts": "Parts Replacement",
    "labor": "Labor Cost", "transport": "Transport", "commissions": "Commissions", "other": "Other",
}

# Cash-basis supplements to the Sales Closing sheet: money actually spent/collected in the
# period, independent of which vehicle a sale is against. Deliberately separate queries
# (not reusing _enriched_sales_for_closing) since these are dated by expense/payment date,
# not sale_date, and cover vehicles that haven't sold yet this month.
async def _expenses_for_closing(start_date: str, end_date: str):
    q = {"date": {"$gte": start_date, "$lte": end_date}}
    exps = await db.expenses.find(q, {"_id": 0}).sort("date", 1).to_list(5000)
    vehicle_ids = list({e["vehicle_id"] for e in exps if e.get("vehicle_id")})
    vehicles_by_id = {}
    if vehicle_ids:
        vs = await db.vehicles.find({"id": {"$in": vehicle_ids}}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "year": 1, "registration_number": 1}).to_list(len(vehicle_ids))
        vehicles_by_id = {v["id"]: v for v in vs}
    out = []
    for e in exps:
        v = vehicles_by_id.get(e.get("vehicle_id"))
        vehicle_label = "Vehicle removed"
        if v:
            parts = [v["brand"], v["model"]]
            if v.get("year"): parts.append(str(v["year"]))
            vehicle_label = " ".join(parts) + (f" ({v['registration_number']})" if v.get("registration_number") else "")
        out.append({
            "date": e.get("date"), "vehicle_label": vehicle_label,
            "category_label": _EXPENSE_CATEGORY_LABELS.get(e.get("category"), e.get("category") or "Other"),
            "description": e.get("description") or "", "amount": e.get("amount", 0) or 0,
        })
    return out

async def _vendor_payments_for_closing(start_date: str, end_date: str):
    q = {"payment_date": {"$gte": start_date, "$lte": end_date}}
    pmts = await db.vendor_payments.find(q, {"_id": 0}).sort("payment_date", 1).to_list(5000)
    vendor_ids = list({p["vendor_id"] for p in pmts if p.get("vendor_id")})
    vendors_by_id = {}
    if vendor_ids:
        vs = await db.vendors.find({"id": {"$in": vendor_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(vendor_ids))
        vendors_by_id = {v["id"]: v for v in vs}
    out = []
    for p in pmts:
        out.append({
            "date": p.get("payment_date"), "vendor_name": vendors_by_id.get(p.get("vendor_id"), {}).get("name", "Vendor removed"),
            "notes": p.get("notes") or "", "amount": p.get("amount", 0) or 0,
        })
    return out

async def _emi_payments_for_closing(start_date: str, end_date: str):
    q = {"payment_date": {"$gte": start_date, "$lte": end_date}}
    pmts = await db.emi_payments.find(q, {"_id": 0}).sort("payment_date", 1).to_list(5000)
    emi_ids = list({p["emi_id"] for p in pmts if p.get("emi_id")})
    emis_by_id = {}
    if emi_ids:
        es = await db.emi_records.find({"id": {"$in": emi_ids}}, {"_id": 0, "id": 1, "customer_name": 1, "vehicle_name": 1}).to_list(len(emi_ids))
        emis_by_id = {e["id"]: e for e in es}
    out = []
    for p in pmts:
        emi = emis_by_id.get(p.get("emi_id"), {})
        out.append({
            "date": p.get("payment_date"), "customer_name": emi.get("customer_name") or "—",
            "vehicle_label": emi.get("vehicle_name") or "—", "amount": p.get("amount", 0) or 0,
        })
    return out

# Styling for the extra sheets below matches the Sales Closing template's own look
# (Arial, dark slate #1F2937 headers with white text, #F3F4F6/white row banding) so the
# whole workbook reads as one designed report rather than one styled sheet plus plain ones.
def _closing_sheet_styles():
    from openpyxl.styles import Font, PatternFill, Alignment
    return {
        "title_font": Font(name="Arial", size=16, bold=True, color="FFFFFFFF"),
        "title_fill": PatternFill("solid", fgColor="FF1F2937"),
        "subtitle_font": Font(name="Arial", size=10, color="FFE5E7EB"),
        "subtitle_fill": PatternFill("solid", fgColor="FF1F2937"),
        "header_font": Font(name="Arial", size=10, bold=True, color="FFFFFFFF"),
        "header_fill": PatternFill("solid", fgColor="FF1F2937"),
        "body_font": Font(name="Arial", size=10, color="FF111827"),
        "body_fill_odd": PatternFill("solid", fgColor="FFFFFFFF"),
        "body_fill_even": PatternFill("solid", fgColor="FFF3F4F6"),
        "total_font": Font(name="Arial", size=10, bold=True, color="FF111827"),
        "total_fill": PatternFill("solid", fgColor="FFE5E7EB"),
    }

def _add_ledger_sheet(wb, sheet_name: str, title: str, subtitle: str, headers: list, rows: list,
                       col_widths: list, money_cols: set, total_label: str = "TOTAL"):
    import openpyxl.utils
    from openpyxl.styles import Alignment
    st = _closing_sheet_styles()
    ws = wb.create_sheet(sheet_name)
    ws.sheet_view.showGridLines = False
    n_cols = len(headers)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n_cols)
    ws.cell(row=1, column=1, value=title).font = st["title_font"]
    ws.cell(row=1, column=1).fill = st["title_fill"]
    ws.row_dimensions[1].height = 25.5

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=n_cols)
    ws.cell(row=2, column=1, value=subtitle).font = st["subtitle_font"]
    ws.cell(row=2, column=1).fill = st["subtitle_fill"]
    ws.row_dimensions[2].height = 18

    for col, h in enumerate(headers, start=1):
        c = ws.cell(row=4, column=col, value=h)
        c.font = st["header_font"]; c.fill = st["header_fill"]
        c.alignment = Alignment(vertical="center")
    ws.row_dimensions[4].height = 22
    ws.freeze_panes = "A5"

    totals = [0.0] * n_cols
    row_idx = 5
    if not rows:
        for col in range(1, n_cols + 1):
            c = ws.cell(row=row_idx, column=col, value="No entries this month" if col == 1 else None)
            c.font = st["body_font"]; c.fill = st["body_fill_odd"]
        row_idx += 1
    else:
        for i, r in enumerate(rows):
            fill = st["body_fill_odd"] if i % 2 == 0 else st["body_fill_even"]
            for col, val in enumerate(r, start=1):
                c = ws.cell(row=row_idx, column=col, value=val)
                c.font = st["body_font"]; c.fill = fill
                if col - 1 in money_cols and isinstance(val, (int, float)):
                    c.number_format = "#,##0.00"
                    totals[col - 1] += val
            row_idx += 1

    c = ws.cell(row=row_idx, column=1, value=total_label)
    c.font = st["total_font"]; c.fill = st["total_fill"]
    if n_cols > 1:
        ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=n_cols - len(money_cols) if money_cols else n_cols)
    for col_i in money_cols:
        col = col_i + 1
        c = ws.cell(row=row_idx, column=col, value=round(totals[col_i], 2) if rows else 0)
        c.font = st["total_font"]; c.fill = st["total_fill"]; c.number_format = "#,##0.00"

    for i, w in enumerate(col_widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    return ws

def _add_summary_sheet(wb, title: str, subtitle: str, sections: list):
    """sections: list of (section_title, [(label, value_or_None), ...]) — value None renders
    a spacer row. Values are pre-formatted strings so mixed units (Rs., %, counts) read cleanly."""
    from openpyxl.styles import Font, Alignment
    st = _closing_sheet_styles()
    ws = wb.create_sheet(title[:31] if len(title) <= 31 else "Summary")
    ws.sheet_view.showGridLines = False

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=3)
    ws.cell(row=1, column=1, value=title).font = st["title_font"]
    ws.cell(row=1, column=1).fill = st["title_fill"]
    ws.row_dimensions[1].height = 25.5
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=3)
    ws.cell(row=2, column=1, value=subtitle).font = st["subtitle_font"]
    ws.cell(row=2, column=1).fill = st["subtitle_fill"]
    ws.row_dimensions[2].height = 18

    row = 4
    section_font = Font(name="Arial", size=11, bold=True, color="FF1F2937")
    for section_title, items in sections:
        ws.cell(row=row, column=1, value=section_title).font = section_font
        row += 1
        for label, value in items:
            lc = ws.cell(row=row, column=1, value=label)
            lc.font = st["body_font"]
            vc = ws.cell(row=row, column=2, value=value)
            vc.font = Font(name="Arial", size=10, bold=True, color="FF111827")
            vc.alignment = Alignment(horizontal="right")
            row += 1
        row += 1  # blank spacer between sections

    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 20
    return ws

def _build_closing_report_xlsx(rows: list, month_label: str, prepared_by: str, business_name: str = "Auto Stock Manager",
                                expense_rows: list = None, vendor_payment_rows: list = None, emi_payment_rows: list = None) -> bytes:
    import openpyxl
    from openpyxl.styles import PatternFill

    template_path = ROOT_DIR / "report_templates" / "sales_closing_template.xlsx"
    wb = openpyxl.load_workbook(template_path)
    ws = wb["Sales Closing"]

    def cell_style(row, col):
        c = ws.cell(row=row, column=col)
        return {"font": copy.copy(c.font), "fill": copy.copy(c.fill), "border": copy.copy(c.border),
                "alignment": copy.copy(c.alignment), "number_format": c.number_format}

    # Template rows alternate white/light-gray banding (row 5 white, row 6 gray, ...) —
    # capture both so generated rows keep that banding instead of all coming out white.
    data_row_style_odd = {col: cell_style(5, col) for col in range(1, 11)}
    data_row_style_even = {col: cell_style(6, col) for col in range(1, 11)}
    total_row_style = {col: cell_style(36, col) for col in range(1, 11)}
    legend_header_style = cell_style(38, 1)
    legend_line_styles = [cell_style(39 + i, 1) for i in range(4)]
    legend_texts = [ws.cell(row=39 + i, column=1).value for i in range(4)]
    total_label = ws.cell(row=36, column=1).value

    def apply_style(cell, style):
        cell.font = style["font"]; cell.fill = style["fill"]; cell.border = style["border"]
        cell.alignment = style["alignment"]; cell.number_format = style["number_format"]

    for rng in list(ws.merged_cells.ranges):
        if rng.min_row >= 5:
            ws.unmerge_cells(str(rng))
    for row in ws.iter_rows(min_row=5, max_row=42, max_col=10):
        for c in row:
            c.value = None

    ws["A1"] = f"{business_name} – Closing Report for the Month of {month_label}"
    today = datetime.now(timezone.utc).date().isoformat()
    ws["A2"] = f"Report Month:  {month_label}        Prepared By:  {prepared_by or '________'}        Date Prepared:  {today}"

    RETURNED_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
    FIRST_ROW = 5
    n = max(len(rows), 1)
    last_row = FIRST_ROW + n - 1
    total_row = last_row + 1

    # The template's Status-column conditional formatting (green "Paid" / red "Due") is
    # scoped to its original J5:J35 range — widen it to match however many rows we
    # actually write, or anything past row 35 renders with no color at all. openpyxl's
    # ConditionalFormatting objects are keyed by identity in an internal dict, so the
    # range can't be mutated in place; remove the old entry and re-add the same rules
    # under the new range instead.
    status_cf_rules = []
    for cf in list(ws.conditional_formatting):
        if str(cf.sqref).startswith("J5"):
            status_cf_rules = list(cf.rules)
            del ws.conditional_formatting._cf_rules[cf]
    for rule in status_cf_rules:
        ws.conditional_formatting.add(f"J{FIRST_ROW}:J{last_row}", rule)

    for i in range(n):
        row = FIRST_ROW + i
        s = rows[i] if i < len(rows) else None
        if s:
            is_returned = s["returned"]
            selling_price = float(s["retained_amount"] or 0) if is_returned else float(s["sale_price"] or 0)
            due = 0.0 if is_returned else float(s["due_amount"] or 0)
            values = {
                1: f'=IF(C{row}="","",ROW()-{FIRST_ROW}+1)', 2: s["sale_date"], 3: s["vehicle_label"],
                4: s["customer_name"] or "Walk-in", 5: s["customer_contact"] or "",
                6: selling_price, 7: s["extra_expense"], 8: due,
                9: f'=IF(C{row}="","",F{row}-H{row})',
                10: "Returned" if is_returned else f'=IF(C{row}="","",IF(H{row}=0,"Paid","Due"))',
            }
        else:
            is_returned = False
            values = {1: f'=IF(C{row}="","",ROW()-{FIRST_ROW}+1)', 9: f'=IF(C{row}="","",F{row}-H{row})',
                      10: f'=IF(C{row}="","",IF(H{row}=0,"Paid","Due"))'}
        row_style = data_row_style_odd if i % 2 == 0 else data_row_style_even
        for col in range(1, 11):
            cell = ws.cell(row=row, column=col, value=values.get(col))
            apply_style(cell, row_style[col])
            if is_returned:
                cell.fill = RETURNED_FILL

    ws.cell(row=total_row, column=1, value=total_label)
    ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=5)
    ws.cell(row=total_row, column=6, value=f"=SUM(F{FIRST_ROW}:F{last_row})")
    ws.cell(row=total_row, column=7, value=f"=SUM(G{FIRST_ROW}:G{last_row})")
    ws.cell(row=total_row, column=8, value=f"=SUM(H{FIRST_ROW}:H{last_row})")
    ws.cell(row=total_row, column=9, value=f"=SUM(I{FIRST_ROW}:I{last_row})")
    ws.cell(row=total_row, column=10, value=f'=COUNTIF(C{FIRST_ROW}:C{last_row},"?*")&" bikes"')
    for col in range(1, 11):
        apply_style(ws.cell(row=total_row, column=col), total_row_style[col])

    lr = total_row + 2
    ws.cell(row=lr, column=1, value="Legend:")
    apply_style(ws.cell(row=lr, column=1), legend_header_style)
    ws.merge_cells(start_row=lr, start_column=1, end_row=lr, end_column=10)
    for i, text in enumerate(legend_texts):
        r = lr + 1 + i
        ws.cell(row=r, column=1, value=text)
        apply_style(ws.cell(row=r, column=1), legend_line_styles[i])
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=10)
    note_row = lr + 1 + len(legend_texts)
    ws.cell(row=note_row, column=1,
            value="• Rows highlighted in yellow are sales that were later returned/refunded — Selling Price shown is the amount actually retained, not the original sale price.")
    apply_style(ws.cell(row=note_row, column=1), legend_line_styles[-1])
    ws.cell(row=note_row, column=1).fill = RETURNED_FILL
    ws.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=10)

    subtitle = f"Report Month:  {month_label}        Prepared By:  {prepared_by or '________'}        Date Prepared:  {today}"
    expense_rows = expense_rows or []
    vendor_payment_rows = vendor_payment_rows or []
    emi_payment_rows = emi_payment_rows or []

    _add_ledger_sheet(
        wb, "Expenses", f"{business_name} – Expenses Recorded for the Month of {month_label}", subtitle,
        ["Date", "Vehicle", "Category", "Description", "Amount (Rs.)"],
        [[e["date"], e["vehicle_label"], e["category_label"], e["description"], e["amount"]] for e in expense_rows],
        [13, 32, 20, 32, 16], {4},
    )
    _add_ledger_sheet(
        wb, "Vendor Payments", f"{business_name} – Vendor Payments Made for the Month of {month_label}", subtitle,
        ["Date", "Vendor", "Notes", "Amount (Rs.)"],
        [[p["date"], p["vendor_name"], p["notes"], p["amount"]] for p in vendor_payment_rows],
        [13, 28, 32, 16], {3},
    )
    _add_ledger_sheet(
        wb, "EMI Collections", f"{business_name} – EMI Collections for the Month of {month_label}", subtitle,
        ["Date", "Customer", "Vehicle", "Amount (Rs.)"],
        [[p["date"], p["customer_name"], p["vehicle_label"], p["amount"]] for p in emi_payment_rows],
        [13, 24, 28, 16], {3},
    )

    # Summary ties the other sheets together on a cash/accrual basis kept deliberately
    # separate per line — see the doc comment on _enriched_sales_for_closing for why
    # "investment" (used for Gross Profit here) already folds repair cost into COGS for
    # SOLD vehicles, while the Expenses sheet/total below is broader: every expense dated
    # this month regardless of whether that vehicle has sold yet. Mixing the two into one
    # number would misstate either the vehicle-level margin or the month's actual cash out.
    revenue = sum((s["retained_amount"] or 0) if s["returned"] else s["sale_price"] for s in rows)
    investment = sum(s["investment"] for s in rows)
    gross_profit = revenue - investment
    margin_pct = round((gross_profit / revenue) * 100, 1) if revenue else 0
    outstanding_due = sum((0 if s["returned"] else (s["due_amount"] or 0)) for s in rows)
    total_expenses = sum(e["amount"] for e in expense_rows)
    total_vendor_paid = sum(p["amount"] for p in vendor_payment_rows)
    total_emi_collected = sum(p["amount"] for p in emi_payment_rows)

    _add_summary_sheet(
        wb, f"{business_name} – Closing Summary for the Month of {month_label}", subtitle,
        [
            ("Sales (from Sales Closing sheet)", [
                ("Vehicles Sold", str(sum(1 for s in rows if not s["returned"]))),
                ("Sales Revenue (Realized)", f"Rs. {revenue:,.2f}"),
                ("Cost of Vehicles Sold (Investment)", f"Rs. {investment:,.2f}"),
                ("Gross Profit", f"Rs. {gross_profit:,.2f}"),
                ("Gross Margin", f"{margin_pct}%"),
                ("Outstanding Dues on This Month's Sales", f"Rs. {outstanding_due:,.2f}"),
            ]),
            ("Cash Movement This Month", [
                ("Total Expenses Recorded (see Expenses sheet)", f"Rs. {total_expenses:,.2f}"),
                ("Vendor Payments Made (see Vendor Payments sheet)", f"Rs. {total_vendor_paid:,.2f}"),
                ("EMI Collections Received (see EMI Collections sheet)", f"Rs. {total_emi_collected:,.2f}"),
            ]),
        ],
    )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

@api_router.get("/reports/monthly-closing-export")
async def monthly_closing_export(start_date: str, end_date: str, label: str, cu: dict = Depends(admin_only)):
    rows, expense_rows, vendor_payment_rows, emi_payment_rows = await asyncio.gather(
        _enriched_sales_for_closing(start_date, end_date),
        _expenses_for_closing(start_date, end_date),
        _vendor_payments_for_closing(start_date, end_date),
        _emi_payments_for_closing(start_date, end_date),
    )
    settings = await db.settings.find_one({}, {"_id": 0}) or {}
    business_name = settings.get("business_name") or "Auto Stock Manager"
    xlsx_bytes = _build_closing_report_xlsx(rows, label, cu.get("username", ""), business_name,
                                             expense_rows, vendor_payment_rows, emi_payment_rows)
    safe_label = re.sub(r"[^A-Za-z0-9]+", "_", label).strip("_")
    filename = f"Closing_Report_{safe_label}.xlsx"
    return StreamingResponse(
        io.BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

# Pipeline order mirrors VEHICLE_STATUS_OPTIONS in frontend/src/utils/helpers.js (scrap
# excluded there too — it's a terminal/do-not-disturb stage, not part of the live pipeline).
_INVENTORY_PIPELINE_STATUSES = ["unlisted", "in_repair", "available", "reserved", "sold"]
_INVENTORY_STATUS_LABELS = {"unlisted": "Unlisted", "in_repair": "In Repair", "available": "Available",
                            "reserved": "Reserved", "sold": "Sold"}

def _build_inventory_pipeline_xlsx(vehicles: list, prepared_by: str, business_name: str = "Auto Stock Manager") -> bytes:
    import openpyxl
    template_path = ROOT_DIR / "report_templates" / "inventory_pipeline_template.xlsx"
    wb = openpyxl.load_workbook(template_path)
    ws = wb["Inventory Pipeline"]

    def cell_style(row, col):
        c = ws.cell(row=row, column=col)
        return {"font": copy.copy(c.font), "fill": copy.copy(c.fill), "border": copy.copy(c.border),
                "alignment": copy.copy(c.alignment), "number_format": c.number_format}

    data_row_style_odd = {col: cell_style(5, col) for col in range(1, 10)}
    data_row_style_even = {col: cell_style(6, col) for col in range(1, 10)}

    def apply_style(cell, style):
        cell.font = style["font"]; cell.fill = style["fill"]; cell.border = style["border"]
        cell.alignment = style["alignment"]; cell.number_format = style["number_format"]

    FIRST_ROW = 5
    ORIG_LAST_ROW = 40  # template's built-in range before any extension
    n = max(len(vehicles), 1)
    last_row = FIRST_ROW + n - 1
    extra_rows = max(last_row - ORIG_LAST_ROW, 0)

    # Capture summary/legend styles + text before touching anything below the original range.
    orig_summary_title_row, orig_summary_labels_row, orig_summary_values_row = 42, 43, 44
    orig_legend_header_row = 46
    summary_title_style = cell_style(orig_summary_title_row, 1)
    summary_title_text = ws.cell(row=orig_summary_title_row, column=1).value
    summary_label_styles = [cell_style(orig_summary_labels_row, c) for c in range(1, 7)]
    summary_label_texts = [ws.cell(row=orig_summary_labels_row, column=c).value for c in range(1, 7)]
    summary_value_styles = [cell_style(orig_summary_values_row, c) for c in range(1, 7)]
    legend_header_style = cell_style(orig_legend_header_row, 1)
    legend_line_styles = [cell_style(47 + i, 1) for i in range(5)]
    legend_texts = [ws.cell(row=47 + i, column=1).value for i in range(5)]

    for rng in list(ws.merged_cells.ranges):
        if rng.min_row >= 5:
            ws.unmerge_cells(str(rng))
    for row in ws.iter_rows(min_row=5, max_row=51, max_col=9):
        for c in row:
            c.value = None

    ws["A1"] = f"{business_name} – Vehicle Inventory Pipeline"
    today = datetime.now(timezone.utc).date().isoformat()
    ws["A2"] = f"As of:  {today}        Prepared By:  {prepared_by or '________'}"

    def vehicle_label(v):
        parts = [v["brand"].strip(), v["model"].strip()]
        if v.get("year"): parts.append(str(v["year"]))
        return " ".join(parts)

    for i in range(n):
        row = FIRST_ROW + i
        v = vehicles[i] if i < len(vehicles) else None
        if v:
            reg_or_chassis = v.get("registration_number") or v.get("chassis_number") or ""
            values = {
                1: f'=IF(C{row}="","",ROW()-{FIRST_ROW}+1)',
                2: v.get("purchase_date") or "", 3: vehicle_label(v), 4: reg_or_chassis,
                5: v.get("purchase_price") or 0, 6: _INVENTORY_STATUS_LABELS.get(v["status"], v["status"]),
                7: f'=IF(OR(C{row}="",B{row}=""),"",TODAY()-B{row})',
                8: v.get("selling_price") or 0, 9: v.get("notes") or "",
            }
        else:
            values = {1: f'=IF(C{row}="","",ROW()-{FIRST_ROW}+1)',
                      7: f'=IF(OR(C{row}="",B{row}=""),"",TODAY()-B{row})'}
        row_style = data_row_style_odd if i % 2 == 0 else data_row_style_even
        for col in range(1, 10):
            cell = ws.cell(row=row, column=col, value=values.get(col))
            apply_style(cell, row_style[col])

    # Status dropdown + conditional-formatting range, widened to match however many rows
    # were actually written (template ships scoped to F5:F40 only) — see the identical
    # issue/fix for the Sales Closing template's Status column, above.
    for dv in ws.data_validations.dataValidation:
        if str(dv.sqref).startswith("F5"):
            dv.sqref = f"F{FIRST_ROW}:F{last_row}"
    status_cf_rules = []
    for cf in list(ws.conditional_formatting):
        if str(cf.sqref).startswith("F5"):
            status_cf_rules = list(cf.rules)
            del ws.conditional_formatting._cf_rules[cf]
    for rule in status_cf_rules:
        ws.conditional_formatting.add(f"F{FIRST_ROW}:F{last_row}", rule)

    # ── Summary + legend, shifted down by however many extra rows we needed ────────────
    summary_title_row = orig_summary_title_row + extra_rows
    summary_labels_row = orig_summary_labels_row + extra_rows
    summary_values_row = orig_summary_values_row + extra_rows
    legend_header_row = orig_legend_header_row + extra_rows

    ws.cell(row=summary_title_row, column=1, value=summary_title_text)
    apply_style(ws.cell(row=summary_title_row, column=1), summary_title_style)
    ws.merge_cells(start_row=summary_title_row, start_column=1, end_row=summary_title_row, end_column=9)

    for c in range(1, 7):
        cell = ws.cell(row=summary_labels_row, column=c, value=summary_label_texts[c - 1])
        apply_style(cell, summary_label_styles[c - 1])
    status_formulas = {
        1: f'=COUNTIF(F{FIRST_ROW}:F{last_row},"Available")',
        2: f'=COUNTIF(F{FIRST_ROW}:F{last_row},"Unlisted")',
        3: f'=COUNTIF(F{FIRST_ROW}:F{last_row},"In Repair")',
        4: f'=COUNTIF(F{FIRST_ROW}:F{last_row},"Reserved")',
        5: f'=COUNTIF(F{FIRST_ROW}:F{last_row},"Sold")',
        6: f'=COUNTIF(C{FIRST_ROW}:C{last_row},"?*")-COUNTIF(F{FIRST_ROW}:F{last_row},"Sold")',
    }
    for c in range(1, 7):
        cell = ws.cell(row=summary_values_row, column=c, value=status_formulas[c])
        apply_style(cell, summary_value_styles[c - 1])

    lr = legend_header_row
    ws.cell(row=lr, column=1, value="Legend:")
    apply_style(ws.cell(row=lr, column=1), legend_header_style)
    ws.merge_cells(start_row=lr, start_column=1, end_row=lr, end_column=9)
    for i, text in enumerate(legend_texts):
        r = lr + 1 + i
        ws.cell(row=r, column=1, value=text)
        apply_style(ws.cell(row=r, column=1), legend_line_styles[i])
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=9)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

@api_router.get("/reports/inventory-pipeline-export")
async def inventory_pipeline_export(cu: dict = Depends(require("vehicles", "view"))):
    if cu.get("role") == "social_media":
        raise HTTPException(403, "You do not have permission to perform this action")
    vehicles = await db.vehicles.find({"status": {"$ne": "scrap"}}, {"_id": 0}).to_list(5000)
    order = {s: i for i, s in enumerate(_INVENTORY_PIPELINE_STATUSES)}
    vehicles.sort(key=lambda v: (order.get(v.get("status"), 99), v.get("purchase_date") or ""))
    settings = await db.settings.find_one({}, {"_id": 0}) or {}
    business_name = settings.get("business_name") or "Auto Stock Manager"
    xlsx_bytes = _build_inventory_pipeline_xlsx(vehicles, cu.get("username", ""), business_name)
    today = datetime.now(timezone.utc).date().isoformat()
    return StreamingResponse(
        io.BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Inventory_Pipeline_{today}.xlsx"'},
    )

# ── ACCOUNTING SUMMARY ────────────────────────────────────────────────
@api_router.get("/reports/accounting-summary")
async def accounting_summary(start_date: str, end_date: str, cu: dict = Depends(admin_only)):
    """Returns cost/sales/profit for vehicles purchased/sold within [start_date, end_date]."""
    # The purchases side and the sales side do not depend on each other, so they are worked out at the same time.
    async def purchases_in_period():
        # Vehicles purchased in period (total cost = purchase + expenses)
        purchased = await db.vehicles.find(
            {"purchase_date": {"$gte": start_date, "$lte": end_date}}, _INVESTMENT_FIELDS
        ).to_list(5000)
        return purchased, sum((await _batch_vehicle_investment(purchased)).values())

    async def sales_in_the_period():
        # Sales in period — use Sales table as source of truth
        sales_in_period = await db.sales.find(
            {"sale_date": {"$gte": start_date, "$lte": end_date}}, {"_id": 0}
        ).to_list(5000)
        # Retained refund fee (returned sales) has no cost basis subtracted — the vehicle's
        # investment is still attributed to inventory until it's actually resold. Note this
        # intentionally does NOT dedupe by vehicle_id: if the same vehicle was sold, returned,
        # and resold (all non-returned sales) within the period, its investment is meant to
        # count once per sale here — this mirrors the original per-sale-record calculation.
        non_returned = [s for s in sales_in_period if not s.get("returned")]
        sold_vehicle_ids = list({s["vehicle_id"] for s in non_returned if s.get("vehicle_id")})
        sold_vehicles = (
            await db.vehicles.find({"id": {"$in": sold_vehicle_ids}}, _INVESTMENT_FIELDS).to_list(5000)
            if sold_vehicle_ids else []
        )
        return sales_in_period, non_returned, await _batch_vehicle_investment(sold_vehicles)

    (purchased, total_cost), (sales_in_period, non_returned, investment_by_vehicle) = await asyncio.gather(
        purchases_in_period(), sales_in_the_period())
    purchase_count = len(purchased)
    # Bare purchase price only (no accessories/repairs) — the "Vehicle Purchase Cost"
    # tile shows this; total_cost stays the fuller investment figure for anything
    # that still wants it.
    total_purchase_price = sum(v.get("purchase_price", 0) for v in purchased)
    sold_count = len(sales_in_period)
    total_sales = sum(_sale_revenue(s) for s in sales_in_period)
    total_investment_sold = sum(
        investment_by_vehicle[s["vehicle_id"]] for s in non_returned if s.get("vehicle_id") in investment_by_vehicle
    ) + _item_cogs(non_returned)

    net_profit = total_sales - total_investment_sold
    return {
        "period": {"start": start_date, "end": end_date},
        "total_cost": total_cost,
        "total_purchase_price": total_purchase_price,
        "purchase_count": purchase_count,
        "total_sales": total_sales,
        "sold_count": sold_count,
        "net_profit": net_profit,
        "total_investment_sold": total_investment_sold,
    }

@api_router.get("/reports/purchases")
async def report_purchases(start_date: str, end_date: str, cu: dict = Depends(admin_only)):
    """Vehicles purchased within [start_date, end_date], with the same per-vehicle
    investment breakdown that this endpoint's total_cost above sums up — powers the
    Dashboard's Total Cost popup with a line-item list that reconciles with that tile,
    the same way /sales already powers the Total Sales / Net Profit popups."""
    purchased = await db.vehicles.find(
        {"purchase_date": {"$gte": start_date, "$lte": end_date}},
        {**_INVESTMENT_FIELDS, "brand": 1, "model": 1, "year": 1, "registration_number": 1, "purchase_source": 1, "purchase_date": 1, "status": 1},
    ).to_list(5000)
    if not purchased:
        return []
    investment_by_vehicle = await _batch_vehicle_investment(purchased)
    result = []
    for v in purchased:
        base = v.get("purchase_price", 0) + v.get("accessories_cost", 0)
        total_investment = investment_by_vehicle.get(v["id"], base)
        result.append({
            "id": v["id"],
            "vehicle_info": f"{v.get('brand','')} {v.get('model','')} {v.get('year','')}".strip(),
            "registration_number": v.get("registration_number"),
            "purchase_source": v.get("purchase_source"),
            "purchase_date": v.get("purchase_date"),
            "purchase_price": v.get("purchase_price", 0),
            "extra_costs": round(total_investment - base, 2),
            "total_investment": total_investment,
            "status": v.get("status"),
        })
    result.sort(key=lambda r: r["purchase_date"] or "", reverse=True)
    return result

# ── AUDIT LOGS ────────────────────────────────────────────────────────
@api_router.get("/audit-logs")
async def get_audit_logs(cu: dict = Depends(admin_only)):
    logs = await db.audit_logs.find({}, {"_id": 0}).sort("timestamp", -1).to_list(200)
    return logs

# ── LEADS (storefront Sell / Exchange / Book Service submissions) ─────
_LEAD_VEHICLE_ID = re.compile(r"/inventory/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)

async def _backfill_lead_vehicles():
    """WhatsApp / Call taps recorded before the website sent the bike's id (so they have no vehicle) usually still name it
    in their text: the bike's page address (/inventory/<id>) or its registration number in brackets. Link those taps to the
    bike. Only the same company's vehicles count, a registration number shared by two vehicles is left alone, and a tap that
    names nothing stays as it is. Who tapped (name, phone) was never collected before, so that can't be recovered."""
    leads = await db.leads.find({}, {"_id": 0, "id": 1, "company_id": 1, "type": 1, "message": 1, "vehicle_id": 1}).to_list(100000)
    todo = [l for l in leads if not l.get("vehicle_id") and l.get("type") in ("whatsapp", "call") and l.get("message")]
    if not todo: return
    vehicles = await db.vehicles.find({}, {"_id": 0, "id": 1, "company_id": 1, "registration_number": 1}).to_list(100000)
    ids = {(v.get("company_id"), v["id"].lower()): v["id"] for v in vehicles}
    by_reg = {}
    for v in vehicles:
        reg = (v.get("registration_number") or "").strip().lower()
        if reg: by_reg.setdefault((v.get("company_id"), reg), []).append(v["id"])
    done = 0
    for l in todo:
        vid = None
        m = _LEAD_VEHICLE_ID.search(l["message"])
        if m: vid = ids.get((l.get("company_id"), m.group(1).lower()))
        if not vid:
            for reg in re.findall(r"\(([^()]{3,40})\)", l["message"]):
                found = by_reg.get((l.get("company_id"), reg.strip().lower()))
                if found and len(found) == 1:
                    vid = found[0]
                    break
        if vid:
            await db.leads.update_one({"id": l["id"]}, {"$set": {"vehicle_id": vid}})
            done += 1
    if done: logger.info(f"Linked {done} earlier website tap(s) to the bike they were about")

@api_router.get("/leads")
async def get_leads(request: Request, cu: dict = Depends(require("marketing", "manage"))):
    """Every lead, newest first. A lead from a vehicle's WhatsApp / Call button also carries that vehicle (name, plate,
    price, cover photo and its page on the website), so staff can see which bike the person was looking at."""
    leads = await db.leads.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)
    ids = list({l["vehicle_id"] for l in leads if l.get("vehicle_id")})
    if not ids: return leads
    vehicles = {v["id"]: v for v in await db.vehicles.find({"id": {"$in": ids}}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "year": 1, "registration_number": 1, "selling_price": 1, "status": 1}).to_list(len(ids))}
    cover = {}
    for p in await db.vehicle_photos.find({"vehicle_id": {"$in": ids}}, {"_id": 0, "id": 1, "vehicle_id": 1, "uploaded_at": 1, "storage_path": 1}).sort(PHOTO_ORDER).to_list(20000):
        cover.setdefault(p["vehicle_id"], p)  # sorted earliest first, so the first one seen is the cover
    for l in leads:
        v = vehicles.get(l.get("vehicle_id"))
        l["vehicle"] = None if not v else {
            "id": v["id"], "label": crm.vehicle_label(v), "registration_number": v.get("registration_number") or "", "price": v.get("selling_price") or 0,
            "status": v.get("status"), "website_url": f"{STOREFRONT_URL}/inventory/{v['id']}",
            "photo": _public_photo_url(request, v["id"], cover[v["id"]]["id"], cover[v["id"]].get("storage_path")) if v["id"] in cover else None}
    return leads

@api_router.get("/leads/new-count")
async def get_new_leads_count(cu: dict = Depends(require("marketing", "manage"))):
    """How many website leads are still new and unopened (the sidebar badge), and, apart from them, how many newly registered
    accounts (a signup is not a lead: it is told about in the bell and listed under Leads > Accounts). The sidebar asks every
    minute, so this reads three small columns instead of every lead together with the photos some of them carry (megabytes)."""
    rows = await db.leads.find({"status": "new"}, {"_id": 0, "id": 1, "seen_at": 1, "type": 1}).to_list(100000)
    unseen = [l for l in rows if not l.get("seen_at")]
    accounts = sum(1 for l in unseen if l.get("type") == "signup")
    return {"count": len(unseen) - accounts, "accounts": accounts}

# ── LEADS: every website lead is either accepted or rejected ─────────────
# A new lead is pending (status "new"). Accepting it puts the person in the CRM (source: Website; someone who is already
# a customer, by phone number, is linked instead of added twice). Rejecting it needs a remark saying why. Either way the
# decision is kept on the lead with who made it and when. A lead with no phone (a tap from an older website) can be
# accepted but cannot be added to the CRM.
_lead_decision_lock = asyncio.Lock()

def _lead_email(v) -> Optional[str]:
    e = str(v or "").strip()[:255]
    return e if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e) else None

@api_router.post("/leads/seen")
async def mark_leads_seen(body: LeadsSeen, cu: dict = Depends(require("marketing", "manage"))):
    """The Leads screen was opened with these leads on it: they stop counting as new in the nav badge and the bell.
    Only the ids the screen actually showed are marked, so a lead that arrived a moment later still notifies."""
    if body.ids:
        # seen_by is the first person to open the lead (same username format as decided_by); it is never overwritten.
        await db.leads.update_many({"id": {"$in": body.ids}, "seen_at": {"$exists": False}},
                                   {"$set": {"seen_at": datetime.now(timezone.utc).isoformat(), "seen_by": cu.get("username")}})
    return {"ok": True, "seen_by": cu.get("username")}

@api_router.post("/leads/{lid}/accept")
async def accept_lead(lid: str, cu: dict = Depends(require("marketing", "manage"))):
    async with _lead_decision_lock:
        lead = await db.leads.find_one({"id": lid}, {"_id": 0})
        if not lead: raise HTTPException(404, "Lead not found")
        if lead.get("status") in ("accepted", "rejected"): raise HTTPException(409, f"This lead was already {lead['status']}")
        customer, created = await crm.customer_from_lead(lead)
        await db.leads.update_one({"id": lid}, {"$set": {"status": "accepted", "remark": None, "decided_by": cu.get("username"),
                                                         "decided_at": datetime.now(timezone.utc).isoformat(), "customer_id": customer["id"] if customer else None}})
    return {"lead": await db.leads.find_one({"id": lid}, {"_id": 0}), "customer_id": customer["id"] if customer else None, "customer_created": created}

@api_router.post("/leads/{lid}/reject")
async def reject_lead(lid: str, body: LeadReject, cu: dict = Depends(require("marketing", "manage"))):
    remark = (body.remark or "").strip()[:1000]
    if len(remark) < 3: raise HTTPException(422, "Please write why you are rejecting this lead")
    async with _lead_decision_lock:
        lead = await db.leads.find_one({"id": lid}, {"_id": 0, "status": 1})
        if not lead: raise HTTPException(404, "Lead not found")
        if lead.get("status") in ("accepted", "rejected"): raise HTTPException(409, f"This lead was already {lead['status']}")
        await db.leads.update_one({"id": lid}, {"$set": {"status": "rejected", "remark": remark, "decided_by": cu.get("username"),
                                                         "decided_at": datetime.now(timezone.utc).isoformat()}})
    return await db.leads.find_one({"id": lid}, {"_id": 0})

# There is no delete: a lead is kept for good, and Reject (with a remark) is the only way to put one aside.

# ── OFFERS (storefront "Offers" tab: Dashain Spin & Win) ───────────────
# A customer who buys a vehicle enters their name, mobile number and the bike's number plate
# ("lot no.") on the storefront's Offers tab, leaves a Google review, then spins a prize wheel
# once per bike. A spin is stored as an `offer_codes` row whose `code` is the normalized plate
# (UNIQUE per company, so a bike can only ever spin once). The prize is always picked here,
# never in the browser, from the prizes that still have stock. Staff check the winning screen
# against the sale when handing over the gift.
OFFER_REVIEW_URL = os.environ.get(
    "OFFER_REVIEW_URL", "https://search.google.com/local/writereview?placeid=ChIJcRmLdk4b6zkRI2pToermlUw")
OFFER_DEFAULT_PRIZES = [
    # name, weight (higher = wins more often), stock (how many there are to give away)
    ("Petrol Rs. 500", 30, 50), ("Helmet", 10, 10), ("Induction", 3, 3), ("Gloves", 20, 30),
    ("Rider Bag", 10, 10), ("Rider Jacket", 4, 4), ("Recharge Card", 23, 100),
]

# The big gifts (Induction Stove, Rs. 2000 Cash, Accessories) are only ever given on every Nth spin
# -- the 20th, 40th, 60th ... spin of the wheel -- and never in between. A prize counts as "big" by
# its name, so renaming it in the admin panel keeps the rule working. OFFER_BIG_EVERY=0 turns the
# rule off (every prize can be won on any spin).
OFFER_BIG_EVERY = int(os.environ.get("OFFER_BIG_EVERY", "20"))
_OFFER_BIG_NAME = re.compile(r"induction|accessor|\b2000\b", re.IGNORECASE)
# Held from counting the spins to recording this one, so two phones spinning at the same moment
# can't both be handed the 20th spin's big gift.
_offer_spin_lock = asyncio.Lock()

def _offer_spin_pool(prizes: list, spins_so_far: int) -> list:
    """The prizes this spin is allowed to win: those with a chance and stock left, narrowed to the
    big gifts on every OFFER_BIG_EVERY-th spin and to the everyday ones on all the others. If the big
    gifts are out of stock on their spin, the customer wins an everyday one instead; if the everyday
    ones run out, nothing is handed out early (the caller says the gifts are being restocked)."""
    live = [p for p in prizes if (p.get("weight") or 0) > 0 and (p.get("stock") or 0) > 0]
    if OFFER_BIG_EVERY <= 0:
        return live
    big = [p for p in live if _OFFER_BIG_NAME.search(p.get("name") or "")]
    everyday = [p for p in live if p not in big]
    if (spins_so_far + 1) % OFFER_BIG_EVERY == 0:
        return big or everyday
    return everyday

async def _offer_prizes() -> list:
    """This company's wheel, in display order -- seeded with the defaults the first time."""
    prizes = await db.offer_prizes.find({}, {"_id": 0}).sort([("sort_order", 1), ("created_at", 1)]).to_list(100)
    if not prizes:
        now = datetime.now(timezone.utc).isoformat()
        prizes = [{"id": str(uuid.uuid4()), "name": n, "weight": w, "stock": s, "sort_order": i, "created_at": now}
                  for i, (n, w, s) in enumerate(OFFER_DEFAULT_PRIZES)]
        await db.offer_prizes.insert_many(prizes)
        for p in prizes:
            p.pop("_id", None)
    return prizes

_NEPALI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

def _offer_bike_no(raw: str) -> str:
    """Canonical form of a number plate, so 'Ba 70 Pa 1234', 'BA-70-PA-1234' and 'ba70pa1234'
    are the same bike. Returns "" when it doesn't look like a plate (needs a digit, 4-20 chars)."""
    s = re.sub(r"[^A-Z0-9ऀ-ॿ]", "", (raw or "").translate(_NEPALI_DIGITS).upper())
    return s if 4 <= len(s) <= 20 and re.search(r"\d", s) else ""

@api_router.get("/offers/dashain")
async def get_dashain_offer(cu: dict = Depends(require("marketing", "manage"))):
    prizes = await _offer_prizes()
    spins = await db.offer_codes.find({"status": "USED"}, {"_id": 0}).sort("used_at", -1).to_list(5000)
    return {"prizes": prizes, "spins": spins, "review_url": OFFER_REVIEW_URL,
            "storefront_url": f"{STOREFRONT_URL}/offers"}

@api_router.put("/offers/dashain/prizes")
async def update_dashain_prizes(req: OfferPrizesUpdate, cu: dict = Depends(require("marketing", "manage"))):
    """Saves the wheel exactly as sent: listed prizes are updated/added in this order, and
    any prize left out is removed. Spins already won keep their prize name."""
    current = {p["id"] for p in await _offer_prizes()}
    kept = set()
    now = datetime.now(timezone.utc).isoformat()
    for i, p in enumerate(req.prizes):
        name = p.name.strip()[:100]
        if not name: continue
        fields = {"name": name, "weight": max(0, p.weight), "stock": max(0, p.stock), "sort_order": i}
        if p.id and p.id in current:
            await db.offer_prizes.update_one({"id": p.id}, {"$set": fields})
            kept.add(p.id)
        else:
            await db.offer_prizes.insert_one({"id": str(uuid.uuid4()), **fields, "created_at": now})
    for pid in current - kept:
        await db.offer_prizes.delete_one({"id": pid})
    return await _offer_prizes()

# ── VISITS (storefront traffic: who is visiting hamroauto.com.np) ──────
# The storefront reports each page it shows to POST /public/visit (one tiny beacon, see
# DEPLOYMENT.md). We keep a random per-browser id, the path, the referrer's host and
# mobile/desktop -- no IP address or other personal data. The admin Visits page reads the
# totals back from GET /visits/summary.
def _visit_device(ua: str) -> str:
    return "mobile" if re.search(r"Mobi|Android|iPhone|iPad", ua or "", re.I) else "desktop"

# Optional: read the numbers from Google Analytics 4 instead of our own beacon. Set
# GA4_PROPERTY_ID (the numeric property id) and GA4_CREDENTIALS_JSON (a service-account key,
# raw JSON or a path to the file) after adding that service account's email as a Viewer on the
# GA4 property. Without them the page falls back to the beacon counts above.
GA4_PROPERTY_ID = os.environ.get("GA4_PROPERTY_ID", "").strip()
GA4_CREDENTIALS_JSON = os.environ.get("GA4_CREDENTIALS_JSON", "").strip()

def _ga4_token() -> str:
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request as GoogleRequest
    raw = GA4_CREDENTIALS_JSON
    info = json.loads(raw) if raw.startswith("{") else json.loads(Path(raw).read_text())
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/analytics.readonly"])
    creds.refresh(GoogleRequest())
    return creds.token

_BIKE_PATH = re.compile(r"/inventory/([0-9a-fA-F-]{36})/?")

async def _name_vehicle_pages(summary: dict) -> dict:
    """Swap /inventory/<id> paths in top_pages for the vehicle (brand model year) so the admin
    sees which bike or car was viewed rather than a long id."""
    pat = re.compile(r"/inventory/([0-9a-fA-F-]{36})/?")
    if "top_bikes" not in summary:  # Google Analytics only reports page views, not who the viewers were
        summary["top_bikes"] = [{"id": m.group(1), "path": r["name"], "name": m.group(1), "views": r["views"], "customers": None}
                                for r in summary.get("top_pages", []) if (m := pat.fullmatch(r["name"]))]
    for r in summary.get("top_pages", []): r["path"] = r["name"]
    ids = {m.group(1) for r in summary.get("top_pages", []) if (m := pat.fullmatch(r["name"]))}
    ids |= {b["id"] for b in summary["top_bikes"]}
    for v in summary.get("visit_list", []):
        ids |= {m.group(1) for p in v["paths"] if (m := pat.fullmatch(p))}
        ids |= {m.group(1) for st in v.get("steps", []) if (m := pat.fullmatch(st["path"]))}
    if ids:
        labels = {}
        for v in await db.vehicles.find({"id": {"$in": list(ids)}}, {"_id": 0, "id": 1, "brand": 1, "model": 1, "year": 1}).to_list(len(ids)):
            label = " ".join(str(x) for x in (v.get("brand"), v.get("model"), v.get("year")) if x)
            if label: labels[v["id"]] = label
        name = lambda p: labels.get(m.group(1), p) if (m := pat.fullmatch(p)) else p
        for r in summary.get("top_pages", []): r["name"] = name(r["name"])
        for b in summary["top_bikes"]: b["name"] = labels.get(b["id"], b["name"])
        for v in summary.get("visit_list", []):
            v["paths"] = [name(p) for p in v["paths"]]
            for st in v.get("steps", []): st["label"] = name(st["path"])
    return summary

async def _ga4_summary(days: int, skip: int = 0) -> dict:
    token = await asyncio.to_thread(_ga4_token)
    rng = [{"startDate": f"{days - 1 + skip}daysAgo", "endDate": f"{skip}daysAgo" if skip else "today"}]
    metrics = [{"name": "screenPageViews"}, {"name": "activeUsers"}]
    def rep(dim, limit=25, order=True):
        r = {"dateRanges": rng, "dimensions": [{"name": dim}], "metrics": metrics, "limit": limit}
        if order: r["orderBys"] = [{"metric": {"metricName": "screenPageViews"}, "desc": True}]
        return r
    body = {"requests": [
        {"dateRanges": rng, "metrics": metrics},
        {"dateRanges": rng, "dimensions": [{"name": "date"}], "metrics": metrics, "limit": 400,
         "orderBys": [{"dimension": {"dimensionName": "date"}}]},
        rep("pagePath"), rep("sessionSource"), rep("deviceCategory"),
    ]}
    async with httpx.AsyncClient(timeout=20) as http:
        resp = await http.post(f"https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROPERTY_ID}:batchRunReports",
                               json=body, headers={"Authorization": f"Bearer {token}"})
    if resp.status_code != 200:
        raise HTTPException(502, f"Google Analytics error: {resp.json().get('error', {}).get('message', resp.status_code)}")
    totals, daily_r, pages_r, src_r, dev_r = resp.json().get("reports", [{}] * 5)
    def rows(r): return r.get("rows", [])
    def vals(row): return [int(float(v["value"])) for v in row["metricValues"]]
    by_day = {r["dimensionValues"][0]["value"]: vals(r) for r in rows(daily_r)}
    npt_today = datetime.now(timezone(timedelta(hours=5, minutes=45))).date() - timedelta(days=skip)
    daily = []
    for i in range(days):
        d = npt_today - timedelta(days=days - 1 - i)
        v = by_day.get(d.strftime("%Y%m%d"), [0, 0])
        daily.append({"date": d.isoformat(), "views": v[0], "visitors": v[1]})
    t = vals(rows(totals)[0]) if rows(totals) else [0, 0]
    top = lambda r: [{"name": x["dimensionValues"][0]["value"] or "Direct", "views": vals(x)[0]} for x in rows(r)]
    devices = {"mobile": 0, "desktop": 0}
    for x in rows(dev_r):
        k = "mobile" if x["dimensionValues"][0]["value"] in ("mobile", "tablet") else "desktop"
        devices[k] += vals(x)[0]
    return {"days": days, "total_views": t[0], "unique_visitors": t[1],
            "today_views": daily[-1]["views"], "today_visitors": daily[-1]["visitors"], "daily": daily,
            "top_pages": top(pages_r), "sources": [{"name": "Direct" if s["name"] == "(direct)" else s["name"], "views": s["views"]} for s in top(src_r)],
            "devices": devices, "storefront_url": STOREFRONT_URL, "source": "google_analytics"}

# Optional: Google Search Console -- the searches (keywords) and countries that brought people to
# the storefront from Google. Set GSC_CREDENTIALS_JSON (service-account key, raw JSON or a file
# path; falls back to GA4_CREDENTIALS_JSON) after adding that account's email as a user on the
# Search Console property, and GSC_SITE_URL ("sc-domain:hamroauto.com.np" for a Domain property,
# or the full URL prefix such as "https://hamroauto.com.np/").
GSC_CREDENTIALS_JSON = os.environ.get("GSC_CREDENTIALS_JSON", "").strip() or GA4_CREDENTIALS_JSON
GSC_SITE_URL = os.environ.get("GSC_SITE_URL", "sc-domain:hamroauto.com.np").strip()

def _gsc_token() -> str:
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request as GoogleRequest
    raw = GSC_CREDENTIALS_JSON
    info = json.loads(raw) if raw.startswith("{") else json.loads(Path(raw).read_text())
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/webmasters.readonly"])
    creds.refresh(GoogleRequest())
    return creds.token

@api_router.get("/visits/search")
async def visits_search(days: int = 30, skip: int = 0, cu: dict = Depends(require("marketing", "manage"))):
    days = max(1, min(days, 365)); skip = max(0, min(skip, 30))
    # The Search Console property is the first company's website (GSC_SITE_URL); another company must not see its numbers.
    if not GSC_CREDENTIALS_JSON or cu.get("company_id") != await _default_company_id():
        return {"configured": False}
    try:
        token = await asyncio.to_thread(_gsc_token)
    except Exception as ex:  # bad or missing key, wrong key format, Google refusing the sign-in
        logger.exception("Search Console sign-in failed")
        raise HTTPException(502, f"Could not sign in to Google Search Console ({type(ex).__name__}). Check GSC_CREDENTIALS_JSON on the backend.")
    end = datetime.now(timezone.utc).date() - timedelta(days=skip)
    start = end - timedelta(days=days - 1)
    url = f"https://searchconsole.googleapis.com/webmasters/v3/sites/{quote(GSC_SITE_URL, safe='')}/searchAnalytics/query"
    async def query(dim, limit):
        async with httpx.AsyncClient(timeout=20) as http:
            resp = await http.post(url, headers={"Authorization": f"Bearer {token}"}, json={
                "startDate": start.isoformat(), "endDate": end.isoformat(),
                "dimensions": [dim], "rowLimit": limit})
        if resp.status_code != 200:
            try: why = resp.json().get("error", {}).get("message") or resp.status_code
            except Exception: why = resp.status_code
            raise HTTPException(502, f"Google Search Console error: {why}")
        return [{"name": r["keys"][0], "clicks": int(r["clicks"]), "impressions": int(r["impressions"]),
                 "position": round(r["position"], 1)} for r in resp.json().get("rows", [])]
    try:
        queries, countries, pages, daily = await asyncio.gather(
            query("query", 500), query("country", 100), query("page", 100), query("date", 400))
    except HTTPException:
        raise
    except Exception as ex:  # timeout / network error reaching Google
        logger.exception("Search Console request failed")
        raise HTTPException(502, f"Could not reach Google Search Console ({type(ex).__name__}). Try again in a minute.")
    for p in pages:  # show the path, not the full address
        p["name"] = urlparse(p["name"]).path or "/"
    for p in pages: p["views"] = p["clicks"]  # _name_vehicle_pages reads "views" on every page row (GA/beacon rows have it, Search Console rows don't)
    pages = (await _name_vehicle_pages({"top_pages": pages}))["top_pages"]
    daily = sorted(({"date": d["name"], "clicks": d["clicks"], "impressions": d["impressions"]} for d in daily), key=lambda d: d["date"])
    months = {}
    for d in daily:
        m = months.setdefault(d["date"][:7], {"month": d["date"][:7], "clicks": 0, "impressions": 0})
        m["clicks"] += d["clicks"]; m["impressions"] += d["impressions"]
    return {"configured": True, "days": days, "queries": queries, "countries": countries, "pages": pages,
            "daily": daily, "months": list(months.values()),
            "total_clicks": sum(d["clicks"] for d in daily), "total_impressions": sum(d["impressions"] for d in daily)}

@api_router.get("/visits/summary")
async def visits_summary(days: int = 30, skip: int = 0, cu: dict = Depends(require("marketing", "manage"))):
    days = max(1, min(days, 365)); skip = max(0, min(skip, 30))  # skip = days back from today the range ends (1 = yesterday)
    if GA4_PROPERTY_ID and GA4_CREDENTIALS_JSON and cu.get("company_id") == await _default_company_id():  # GA4 is the first company's site
        return await _name_vehicle_pages(await _ga4_summary(days, skip))
    npt = timezone(timedelta(hours=5, minutes=45))  # Nepal time, so "today" matches the shop's day
    today = datetime.now(npt).date() - timedelta(days=skip)
    start = today - timedelta(days=days - 1)
    since = datetime(start.year, start.month, start.day, tzinfo=npt).astimezone(timezone.utc).isoformat()
    q = {"$gte": since}
    if skip:
        q["$lt"] = (datetime(today.year, today.month, today.day, tzinfo=npt) + timedelta(days=1)).astimezone(timezone.utc).isoformat()
    rows = await db.page_views.find({"created_at": q}, {"_id": 0}).to_list(200000)
    by_day, pages, refs, devices = {}, {}, {}, {"mobile": 0, "desktop": 0}
    visitors, today_views, today_visitors = set(), 0, set()
    stamps = {}  # visitor -> page-view times, to estimate how long each visit lasted
    emails = {r["visitor_id"]: r["email"] for r in sorted(rows, key=lambda x: x["created_at"]) if r.get("email")}  # who each registered visitor is
    for r in rows:
        ts = datetime.fromisoformat(r["created_at"])
        stamps.setdefault(r["visitor_id"], []).append((ts, r))
        d = ts.astimezone(npt).date()
        e = by_day.setdefault(d.isoformat(), {"views": 0, "visitors": set(), "direct": 0, "google": 0, "other": 0})
        e["views"] += 1; e["visitors"].add(r["visitor_id"])
        ref = r.get("referrer") or ""
        e["direct" if not ref else "google" if "google" in ref else "other"] += 1
        visitors.add(r["visitor_id"])
        pages[r["path"]] = pages.get(r["path"], 0) + 1
        refs[r.get("referrer") or "Direct"] = refs.get(r.get("referrer") or "Direct", 0) + 1
        devices[r.get("device") if r.get("device") in devices else "desktop"] += 1
        if d == today: today_views += 1; today_visitors.add(r["visitor_id"])
    daily = []
    for i in range(days):
        k = (start + timedelta(days=i)).isoformat()
        e = by_day.get(k)
        daily.append({"date": k, "views": e["views"] if e else 0, "visitors": len(e["visitors"]) if e else 0,
                      "direct": e["direct"] if e else 0, "google": e["google"] if e else 0, "other": e["other"] if e else 0})
    top = lambda m: [{"name": k, "views": v} for k, v in sorted(m.items(), key=lambda kv: -kv[1])[:25]]
    # A visit = one visitor's page views with no gap over 30 minutes. We only see when a page opens,
    # not when the person leaves, so time on site = first to last page of the visit; a one-page
    # visit has no measurable time and counts as a quick visit.
    # Bikes ranked by how often their page was opened, and by how many different people (browsers) opened it.
    bike_views = {}
    for r in rows:
        if m := _BIKE_PATH.fullmatch(r["path"]):
            e = bike_views.setdefault(m.group(1), {"views": 0, "people": set()})
            e["views"] += 1; e["people"].add(r["visitor_id"])
    top_bikes = [{"id": k, "path": f"/inventory/{k}", "name": k, "views": e["views"], "customers": len(e["people"])}
                 for k, e in sorted(bike_views.items(), key=lambda kv: (-kv[1]["views"], -len(kv[1]["people"])))[:20]]
    site = await _company_site()
    shop = shop_sync.is_shop(site)
    if shop:  # the shop's product pages (/product/<id>, see its tracker) take the bikes' place
        prod_views, base = {}, "/product.php"
        for r in rows:
            if m := _SHOP_PRODUCT_PATH.fullmatch(r["path"]):
                base = m.group(1)
                e = prod_views.setdefault(m.group(2), {"views": 0, "people": set()})
                e["views"] += 1; e["people"].add(r["visitor_id"])
        top_bikes = [{"id": k, "path": f"{base}?id={k}", "name": k, "views": e["views"], "customers": len(e["people"])}
                     for k, e in sorted(prod_views.items(), key=lambda kv: (-kv[1]["views"], -len(kv[1]["people"])))[:20]]
    visits, spans, visit_list = 0, [], []
    def close_visit(vid, pv):
        nonlocal visits
        visits += 1
        secs = (pv[-1][0] - pv[0][0]).total_seconds()
        if len(pv) > 1: spans.append(secs)
        first = pv[0][1]
        visit_list.append({"started": pv[0][0].astimezone(npt).strftime("%Y-%m-%d %H:%M"), "seconds": int(secs),
                           "pages": len(pv), "visitor": vid[:6], "email": emails.get(vid), "device": first.get("device") or "desktop",
                           "source": first.get("referrer") or "Direct", "paths": [p[1]["path"] for p in pv][:8],
                           "steps": [{"path": p[1]["path"], "time": p[0].astimezone(npt).strftime("%H:%M:%S"),
                                      "after": int((p[0] - pv[i - 1][0]).total_seconds()) if i else 0}
                                     for i, p in enumerate(pv[:30])]})
    for vid, pv in stamps.items():
        pv.sort(key=lambda x: x[0]); cur = [pv[0]]
        for item in pv[1:]:
            if (item[0] - cur[-1][0]).total_seconds() <= 1800: cur.append(item)
            else: close_visit(vid, cur); cur = [item]
        close_visit(vid, cur)
    visit_list.sort(key=lambda v: v["started"], reverse=True)
    engagement = {"visits": visits, "multi_page_visits": len(spans),
                  "avg_minutes": round(sum(spans) / len(spans) / 60, 1) if spans else 0,
                  "longest_minutes": round(max(spans) / 60, 1) if spans else 0,
                  "pages_per_visit": round(len(rows) / visits, 1) if visits else 0,
                  "quick_visit_pct": round(100 * (visits - len(spans)) / visits) if visits else 0}
    out = await _name_vehicle_pages({"days": days, "total_views": len(rows), "unique_visitors": len(visitors),
            "today_views": today_views, "today_visitors": len(today_visitors), "daily": daily,
            "top_pages": top(pages), "top_bikes": top_bikes, "sources": top(refs), "devices": devices,
            "storefront_url": (site["site_url"] or STOREFRONT_URL) if shop else STOREFRONT_URL,
            "source": "beacon", "engagement": engagement, "visit_list": visit_list[:200]})
    return _name_shop_products(out, await shop_sync.product_names(site)) if shop else out

_SHOP_PRODUCT_PATH = re.compile(r"(/[^/]*product[^/]*)/(\d+)/?")  # what the tracker sends for a product page: /product.php/29

def _name_shop_products(summary: dict, names: dict) -> dict:
    """The shop's counterpart of _name_vehicle_pages: /product/<id> becomes the product's name, and links to its page."""
    label = lambda p: names.get(m.group(2), f"Product {m.group(2)}") if (m := _SHOP_PRODUCT_PATH.fullmatch(p)) else p
    for r in summary["top_pages"]:
        if m := _SHOP_PRODUCT_PATH.fullmatch(r["path"]): r["path"] = f"{m.group(1)}?id={m.group(2)}"
        r["name"] = label(r["name"])
    for b in summary["top_bikes"]: b["name"] = names.get(b["id"], f"Product {b['id']}")
    for v in summary["visit_list"]:
        v["paths"] = [label(p) for p in v["paths"]]
        for st in v.get("steps", []): st["label"] = label(st["path"])
    return summary

# ── SETTINGS (storefront branding/contact info) ────────────────────────
def _settings_out(row: Optional[dict], request: Request) -> dict:
    """The settings row for the admin screen: the sync key is never sent back (only whether one is set), and the tracker
    address is worked out from this request."""
    out = dict(row or {})
    out["site_sync_key_set"] = bool(out.pop("site_sync_key", None))
    if out.get("site_key"):
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
        host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
        out["tracker_url"] = f"{scheme}://{host}/api/public/tracker/{out['site_key']}.js"
    return out

def _clean_url(v: str, what: str) -> str:
    v = v.strip().rstrip("/")
    if v and not re.fullmatch(r"https?://[^\s/]+(/\S*)?", v):
        raise HTTPException(400, f"{what} must start with https:// (or http://) and be a full address")
    return v

@api_router.get("/settings")
async def get_settings(request: Request, cu: dict = Depends(admin_only)):
    # No "id" filter: settings is looked up purely by the company_id the wrapper scopes
    # this query to -- one row per company, "id" is just an arbitrary row identifier.
    return _settings_out(await db.settings.find_one({}, {"_id": 0}), request)

@api_router.put("/settings")
async def update_settings(request: Request, settings: SettingsUpdate, cu: dict = Depends(admin_only)):
    updates = {k: v for k, v in settings.model_dump().items() if v is not None}
    for field, what in (("site_url", "Website address"), ("site_sync_url", "Receiver address")):
        if field in updates:
            updates[field] = _clean_url(updates[field], what)
    if "site_sync_key" in updates:
        updates["site_sync_key"] = updates["site_sync_key"].strip()
        if updates["site_sync_key"] and len(updates["site_sync_key"]) < 32:
            raise HTTPException(400, "The sync key must be at least 32 characters (use a long random one)")
    row = await db.settings.find_one({}, {"_id": 0})
    if not row:  # a company that never saved settings has no row yet; "id" is the table's primary key
        await db.settings.insert_one({"id": str(uuid.uuid4())})
        row = {}
    if updates.get("site_url") and not row.get("site_key"):
        updates["site_key"] = uuid.uuid4().hex[:24]  # public id for this company's visit tracker
    if updates:
        await db.settings.update_one({}, {"$set": updates})
    asyncio.create_task(_notify_storefront())
    return _settings_out(await db.settings.find_one({}, {"_id": 0}), request)

# ── REAL TIMINGS (see perf_stats.py) ─────────────────────────────────────
class PerfSample(BaseModel):
    p: str = Field(max_length=200)           # the request's path, e.g. /vehicles/<id>
    ms: float                                 # how long it took in the browser, including the trip and the download
    m: Optional[str] = Field(default="GET", max_length=7)
    kb: Optional[float] = None                # size of the answer, if the browser said
    st: Optional[int] = None                  # HTTP status

class PerfBoot(BaseModel):                    # how long the app itself took to open on this device
    ttfb: Optional[float] = None
    dcl: Optional[float] = None
    load: Optional[float] = None
    js_kb: Optional[float] = None
    cached: Optional[bool] = None

class PerfReport(BaseModel):
    samples: List[PerfSample] = Field(default_factory=list, max_length=100)
    boot: Optional[PerfBoot] = None

@api_router.post("/perf/report")
async def perf_report(body: PerfReport, cu: dict = Depends(get_current_user)):
    """Timings as seen from a staff device, sent in small batches by the web app. Nothing about the data itself, only
    which screen and how long it took. Kept in memory only."""
    perf_stats.add_client(body.samples, body.boot)
    return {"ok": True}

@api_router.get("/admin/performance")
async def admin_performance(cu: dict = Depends(admin_only)):
    """Per screen: how long the app took and how many database questions it asked, next to how long staff devices waited."""
    return perf_stats.snapshot()

# ── AUTOMATIC BACKUPS (see auto_backup.py) ───────────────────────────────
async def _backup_admin(cu: dict = Depends(admin_only)):
    """The backup covers the whole database (every company), so only an admin of the main company may see or start it."""
    if cu.get("company_id") != await _default_company_id():
        raise HTTPException(403, "Backups are managed by the main company's admin")
    return cu

@api_router.get("/admin/backups")
async def backups_status(cu: dict = Depends(_backup_admin)):
    return {**auto_backup.snapshot(), "available": DB_BACKEND == "postgres"}

@api_router.post("/admin/backups/run")
async def backups_run_now(cu: dict = Depends(_backup_admin)):
    if DB_BACKEND != "postgres":
        raise HTTPException(409, "Backups need the Supabase database, which the app is not using right now")
    return {"started": auto_backup.start_manual()}   # False: one is already running

# ── STARTUP ───────────────────────────────────────────────────────────
@app.on_event("startup")
async def startup():
    # A database that's unreachable at boot — Hostinger remote-access allowlist drift, a
    # network blip, the DB server still coming up — must NEVER crash-loop the whole backend
    # (which is exactly what took the site fully down on 2026-08-31). Every task below is
    # idempotent bootstrap/maintenance and none of it is required to serve requests, so run
    # it off the request path and keep retrying until the DB answers. The app is already
    # live in the meantime and /api/health reports the real DB state.
    asyncio.create_task(_startup_with_retry())

async def _startup_with_retry():
    delay = 5
    while True:
        try:
            await _run_startup_tasks()
            logger.info("Startup tasks completed")
            if DB_BACKEND == "postgres":
                auto_backup.start_scheduler()   # nightly backup of the Supabase data (auto_backup.py); never raises
            return
        except Exception:
            logger.error("Startup tasks failed (database not ready?) — retrying in %ss", delay, exc_info=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)

async def _run_startup_tasks():
    # Every real deployment already has a company (created via /auth/signup, or via the
    # one-time migration_add_company_id.sql backfill run when multi-tenancy was introduced).
    # A fresh install / CI database has neither, so this bootstraps one -- the
    # admin/frontdesk/parts accounts, seed partners, and default settings row below all need
    # SOME company_id to satisfy the NOT NULL + FOREIGN KEY hardening on those tables (see
    # migration_harden_company_id.sql). Runs every startup but only inserts once: idempotent
    # on the "does any company exist yet" check, same pattern as the accounts below it.
    default_company = await db.companies.find_one({}, {"_id": 0, "id": 1}, sort=[("created_at", 1)])
    if not default_company:
        default_company = {"id": str(uuid.uuid4()), "name": "Default Company",
                            "created_at": datetime.now(timezone.utc).isoformat()}
        await db.companies.insert_one(dict(default_company))
        logger.info("Default company created (fresh install): %s", default_company["id"])
    default_company_id = default_company["id"]

    if not await db.users.find_one({"username": "admin"}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()), "username": "admin", "company_id": default_company_id,
            "password_hash": hash_pw("admin123"), "name": "Admin", "role": "admin",
            "email_verified_at": datetime.now(timezone.utc).isoformat(),
            "created_at": datetime.now(timezone.utc).isoformat()
        })
        logger.info("Default admin created: admin / admin123")
    else:
        # Admin: the original account, unchanged except display name.
        await db.users.update_one({"username": "admin"}, {"$set": {"name": "Admin"}})

    ADDITIONAL_ACCOUNTS = [
        {"username": "frontdesk", "password": "frontdesk123", "name": "Front desk stock", "role": "stock_supervisor"},
        {"username": "parts", "password": "parts123", "name": "Parts department", "role": "parts_supervisor"},
    ]
    for acct in ADDITIONAL_ACCOUNTS:
        if not await db.users.find_one({"username": acct["username"]}):
            await db.users.insert_one({
                "id": str(uuid.uuid4()), "username": acct["username"], "company_id": default_company_id,
                "password_hash": hash_pw(acct["password"]), "name": acct["name"], "role": acct["role"],
                "email_verified_at": datetime.now(timezone.utc).isoformat(),
                "created_at": datetime.now(timezone.utc).isoformat()
            })
            logger.info(f"Default account created: {acct['username']} / {acct['password']}")

    # Email verification (shipped 2026-08-20) only applies to brand-new self-signups going
    # forward -- every account that existed before this feature must never be retroactively
    # locked out of login. Filtered on created_at, not just "$exists: False", because on
    # the MySQL backend a real signup's intentional email_verified_at=NULL (still pending
    # verification) is indistinguishable from "column never set" -- sqldb.py's $exists
    # translates to a plain IS NULL there, so without the created_at bound this would
    # silently re-verify every not-yet-confirmed signup on every server restart. Mongo's
    # $exists doesn't have that ambiguity, but the same filter is correct on both.
    EMAIL_VERIFICATION_CUTOFF = "2026-08-21T00:00:00+00:00"  # feature ship date, end-of-day UTC
    backfilled = await db.users.update_many(
        {"email_verified_at": {"$exists": False}, "created_at": {"$lte": EMAIL_VERIFICATION_CUTOFF}},
        {"$set": {"email_verified_at": datetime.now(timezone.utc).isoformat()}}
    )
    if backfilled.matched_count:
        logger.info(f"Backfilled email_verified_at for {backfilled.matched_count} pre-existing user(s)")
    if await db.partners.count_documents({}) == 0:
        now = datetime.now(timezone.utc).isoformat()
        await db.partners.insert_many([
            {"id": str(uuid.uuid4()), "company_id": default_company_id, "name": "Partner A", "capital_contribution": 500000, "stake_percentage": 33.33, "contact": "", "created_at": now},
            {"id": str(uuid.uuid4()), "company_id": default_company_id, "name": "Partner B", "capital_contribution": 500000, "stake_percentage": 33.33, "contact": "", "created_at": now},
            {"id": str(uuid.uuid4()), "company_id": default_company_id, "name": "You (Owner)", "capital_contribution": 500000, "stake_percentage": 33.34, "contact": "", "created_at": now},
        ])
    await db.kit_components.create_index([("kit_part_id", 1), ("component_part_id", 1)], unique=True)
    await db.kit_components.create_index("component_part_id")

    # Core collections had no indexes at all, so every find() below was a full
    # collection scan — the biggest lever on query latency once the DB is remote
    # (Atlas) from the app host, since scans get worse as data grows while an
    # indexed lookup stays flat. Mirrors the fields these collections are most
    # commonly filtered/joined on across server.py ($in batches, per-record lookups).
    await db.vehicles.create_index("status")
    await db.vehicles.create_index("id")
    await db.vehicles.create_index("vendor_id")
    await db.sales.create_index("sale_date")
    await db.sales.create_index("vehicle_id")
    await db.sales.create_index("customer_id")
    await db.expenses.create_index("vehicle_id")
    await db.customers.create_index("id")
    await db.vendor_payments.create_index("vendor_id")
    await db.job_cards.create_index("status")

    # Sanaakhat (ownership termination) is a plain Yes/No/Pending flag on each vehicle,
    # editable straight from the inventory card. It post-dates the original MySQL schema,
    # so add the column onto an existing table if it's missing (MariaDB 10.5+ / MySQL 8+
    # support ADD COLUMN IF NOT EXISTS; the Mongo backend needs no schema step). Then remap
    # the legacy doc-tracking vocabulary (pending/ok/missing) it briefly used to yes/no —
    # idempotent, only rows still holding "ok"/"missing" match.
    if DB_BACKEND == "mysql":
        for _col in ("ownership_termination_status", "ownership_transfer_status"):
            try:
                await db.execute_raw(
                    f"ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS {_col} VARCHAR(20) DEFAULT 'pending'"
                )
            except Exception:
                logger.warning("Could not ensure vehicles.%s column", _col, exc_info=True)
        # Buyer's ID and the sale-deed witness block post-date the original schema —
        # add them onto the existing tables if missing (same ADD COLUMN IF NOT EXISTS
        # pattern; the Mongo backend needs no schema step).
        # Facebook Page connection (see FACEBOOK PAGE POSTING) post-dates schema.sql too.
        try:
            await db.execute_raw(
                "CREATE TABLE IF NOT EXISTS facebook_pages (id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "company_id VARCHAR(36) NOT NULL, INDEX idx_facebook_pages_company_id (company_id), "
                "page_id VARCHAR(64), page_name VARCHAR(255), access_token TEXT, connected_by VARCHAR(100), "
                "connected_at VARCHAR(40), CONSTRAINT fk_facebook_pages_company FOREIGN KEY (company_id) "
                "REFERENCES companies(id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            )
        except Exception:
            logger.warning("Could not ensure facebook_pages table", exc_info=True)
        _post_schema_cols = [
            ("customers", "id_number", "VARCHAR(100)"),
            ("bookings", "receipt_no", "INT"),
            ("sales", "witness_name", "VARCHAR(255)"),
            ("sales", "witness_address", "VARCHAR(500)"),
            ("sales", "witness_phone", "VARCHAR(50)"),
            ("sales", "witness_id_number", "VARCHAR(100)"),
            ("sales", "advance_payment", "DOUBLE"),
            ("sales", "ownership_transfer_date", "VARCHAR(20)"),
            ("sales", "witness_relation", "VARCHAR(100)"),
            ("sales", "helmet_given", "TINYINT(1)"),
            ("sales", "imported", "TINYINT(1)"),
            ("sales", "needs_review", "TINYINT(1)"),
            ("sales", "review_note", "VARCHAR(500)"),
            ("sales", "reviewed_by", "VARCHAR(100)"),
            ("sales", "reviewed_at", "VARCHAR(40)"),
            ("job_cards", "sanakhat_cost", "DOUBLE"),
            ("job_cards", "labour_charge", "DOUBLE"),
            ("job_cards", "resanakhat_cost", "DOUBLE"),
            ("job_cards", "after_sale", "TINYINT(1) DEFAULT 0"),
            ("vehicles", "warranty_days", "INT"),
            ("vehicles", "warranty_void", "TINYINT(1) DEFAULT 0"),
            ("vehicles", "warranty_void_reason", "VARCHAR(500)"),
            ("vehicles", "warranty_voided_at", "VARCHAR(40)"),
            ("vehicles", "warranty_voided_by", "VARCHAR(100)"),
            ("vehicles", "sanakhat_status", "VARCHAR(20) DEFAULT 'pending'"),
            ("vehicles", "sanakhat_date", "VARCHAR(20)"),
            ("vehicles", "sanakhat_cost", "DOUBLE"),
            ("vehicles", "purchase_due", "DOUBLE"),
            ("settings", "warranty_days_default", "INT"),
            ("settings", "business_type", "VARCHAR(20)"),
            ("settings", "site_url", "VARCHAR(300)"),
            ("settings", "site_sync_url", "VARCHAR(300)"),
            ("settings", "site_sync_key", "VARCHAR(120)"),
            ("settings", "site_key", "VARCHAR(40)"),
            ("vehicle_photos", "sort_order", "INT"),
            ("vehicle_photos", "storage_path", "VARCHAR(500)"),
            ("legal_documents", "storage_path", "VARCHAR(500)"),
            ("vendors", "commission_amount", "DOUBLE"),
            # Snapshot taken when a sale is returned: what the vehicle cost for that sale, and the
            # cost fields it carried, so the vehicle can start fresh (and an undo can restore them).
            ("sales", "cost_at_return", "DOUBLE"),
            ("sales", "prev_purchase_price", "DOUBLE"),
            ("sales", "prev_purchase_date", "VARCHAR(20)"),
            ("sales", "prev_accessories_cost", "DOUBLE"),
            ("sales", "prev_sanakhat_cost", "DOUBLE"),
            # CRM: how a customer found the shop, and who referred them (see the CRM section).
            ("customers", "source", "VARCHAR(20)"),
            ("customers", "source_note", "VARCHAR(255)"),
            ("customers", "referred_by_id", "VARCHAR(36)"),
            # CRM lead tracking (see crm.py).
            ("customers", "lead_status", "VARCHAR(20)"),
            ("customers", "interested_vehicle", "VARCHAR(255)"),
            ("customers", "assigned_to_id", "VARCHAR(36)"),
            ("customers", "assigned_to_name", "VARCHAR(255)"),
            # Website leads: who the visitor is, and what was decided about the lead (Accept / Reject, see LEADS below).
            ("page_views", "email", "VARCHAR(255)"),  # a registered visitor's email, so the Visits page can say who they are
            ("leads", "email", "VARCHAR(255)"),
            ("leads", "address", "VARCHAR(500)"),
            ("leads", "remark", "TEXT"),
            ("leads", "decided_by", "VARCHAR(100)"),
            ("leads", "decided_at", "VARCHAR(40)"),
            ("leads", "customer_id", "VARCHAR(36)"),
            ("leads", "vehicle_id", "VARCHAR(36)"),  # the vehicle the visitor was looking at when they tapped WhatsApp / Call
            ("leads", "seen_at", "VARCHAR(40)"),  # when staff first opened the lead; unseen pending leads drive the nav badge
            ("leads", "seen_by", "VARCHAR(100)"),  # who opened it first
            # Who sold the vehicle (a Team member); the name is kept on the sale so it survives the member being removed.
            ("sales", "sold_by_id", "VARCHAR(36)"),
            ("sales", "sold_by_name", "VARCHAR(255)"),
            # How the buyer found the shop, and who referred them (the name is kept if that customer is deleted).
            ("sales", "lead_source", "VARCHAR(20)"),
            ("sales", "lead_note", "VARCHAR(255)"),
            ("sales", "referred_by_id", "VARCHAR(36)"),
            ("sales", "referred_by_name", "VARCHAR(255)"),
            # Exchange: the old vehicle taken in part payment (valuation counts as paid).
            ("sales", "exchange_valuation", "DOUBLE"),
            ("sales", "exchange_brand", "VARCHAR(100)"),
            ("sales", "exchange_model", "VARCHAR(100)"),
            ("sales", "exchange_reg_no", "VARCHAR(50)"),
            ("sales", "exchange_year", "VARCHAR(10)"),
            ("sales", "exchange_vehicle_id", "VARCHAR(36)"),  # the inventory entry made for that old vehicle
            # Prompt 4: a sale of a stock item instead of a vehicle (nullable; vehicle sales never set them), and item photos.
            ("sales", "item_id", "VARCHAR(36)"),
            ("sales", "quantity", "INT"),
            ("sales", "cost_at_sale", "DOUBLE"),  # what the items cost the shop when sold, so a later cost edit cannot change past profit
            ("vehicle_photos", "item_id", "VARCHAR(36)"),
            ("vehicles", "store", "VARCHAR(50)"),  # which store the vehicle stands in
            ("sales", "list_price", "DOUBLE"),  # the vehicle's maximum price when it was sold
        ]
        for _tbl, _col, _type in _post_schema_cols:
            try:
                await db.execute_raw(f"ALTER TABLE {_tbl} ADD COLUMN IF NOT EXISTS {_col} {_type}")
            except Exception:
                logger.warning("Could not ensure %s.%s column", _tbl, _col, exc_info=True)
    if DB_BACKEND == "mysql":
        try:
            await db.execute_raw(BOOKINGS_DDL)
        except Exception:
            logger.warning("Could not ensure bookings table", exc_info=True)
        try:
            await db.execute_raw(ITEMS_DDL)
        except Exception:
            logger.warning("Could not ensure items table", exc_info=True)
        for _ddl in [*OFFERS_DDL, PAGE_VIEWS_DDL, *CRM_DDL]:
            try:
                await db.execute_raw(_ddl)
            except Exception:
                logger.warning("Could not ensure offers tables", exc_info=True)
        try:
            await finance_books.ensure_schema(db)  # Finance's Rent tables and bill-service columns (never raises)
        except Exception:
            logger.warning("Could not ensure the Finance rent tables", exc_info=True)
    if DB_BACKEND == "postgres":
        # leads.seen_by (who first read a lead) was added after the Supabase schema was loaded: add it here so the Leads screen
        # keeps working without a manual SQL step. If the database user may not alter tables, stop asking for the column
        # instead of failing every Leads query ("column seen_by does not exist").
        try:
            await db.execute_raw('ALTER TABLE leads ADD COLUMN IF NOT EXISTS seen_by varchar(100)')
        except Exception:
            logger.warning("Could not add leads.seen_by; Leads will not show who read a lead", exc_info=True)
            import sqldb
            sqldb.TABLES["leads"]["columns"].discard("seen_by")
        # vehicles.store (which store the vehicle stands in), added after the schema was loaded; dropped from the column list
        # when the column cannot be added, so vehicle reads and writes keep working.
        try:
            await db.execute_raw('ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS store varchar(50)')
        except Exception:
            logger.warning("Could not add vehicles.store; the Store field will not be saved", exc_info=True)
            import sqldb
            sqldb.TABLES["vehicles"]["columns"].discard("store")
        # sales.list_price (the maximum price at the time of sale), the same way
        try:
            await db.execute_raw('ALTER TABLE sales ADD COLUMN IF NOT EXISTS list_price double precision')
        except Exception:
            logger.warning("Could not add sales.list_price; discounts will not be saved", exc_info=True)
            import sqldb
            sqldb.TABLES["sales"]["columns"].discard("list_price")
        # Supabase: the tables and columns come from backend/supabase/schema.sql; this only registers Finance's late-added ones.
        try:
            await finance_books.ensure_schema_postgres(db)
        except Exception:
            logger.warning("Could not check the Finance columns", exc_info=True)
    await staff_access.ensure_schema(db, DB_BACKEND)  # never raises; leaves the feature off if the table cannot be made
    try:
        await _backfill_booking_receipt_numbers()
    except Exception:
        logger.warning("Could not number earlier bookings", exc_info=True)  # never let this stop the app starting
    try:
        await _backfill_lead_vehicles()
    except Exception:
        logger.warning("Could not link earlier website taps to their bikes", exc_info=True)
    await db.vehicles.update_many({"ownership_termination_status": "ok"}, {"$set": {"ownership_termination_status": "yes"}})
    await db.vehicles.update_many({"ownership_termination_status": "missing"}, {"$set": {"ownership_termination_status": "no"}})
    if not await db.settings.find_one({"id": "general"}):
        await db.settings.insert_one({
            "id": "general", "company_id": default_company_id,
            "logo_url": "",
            "business_name": "My Auto Dealership",
            "contact_phone": "98XXXXXXXX",
            "contact_email": "info@example.com",
            "address": "",
            "hero_image_url": "https://images.unsplash.com/photo-1622185135505-2d795003994a?q=80&w=1470&auto=format&fit=crop",
            "service_image_url": "",
        })

    # Run in the background so neither ever delays the app becoming ready — shrinks
    # any vehicle photo or legal document over their 2MB cap left over from before
    # those caps existed, or from a run that got interrupted last time. See
    # _compress_oversized_photos / _compress_oversized_documents.
    asyncio.create_task(_compress_oversized_photos())
    _spawn(_warm_thumbnails())
    _spawn(_move_all_lead_images())
    asyncio.create_task(_compress_oversized_documents())

_cors_origins_raw = os.environ.get('CORS_ORIGINS')
if not _cors_origins_raw:
    logger.warning(
        "CORS_ORIGINS is not set -- defaulting to '*' (any origin). This is fine for local "
        "dev but should never be left unset in production: set it to the frontend's exact "
        "URL(s), comma-separated, in the environment. See DEPLOYMENT.md."
    )
app.add_middleware(CORSMiddleware, allow_credentials=True,
                   allow_origins=(_cors_origins_raw or '*').split(','),
                   allow_methods=["*"], allow_headers=["*"])
# Compresses JSON responses over 1KB (list endpoints especially) before they hit the
# network — no API/behavior change, just a smaller wire payload.
app.add_middleware(GZipMiddleware, minimum_size=1000)
# Outermost (added last): times every /api request, counts its database questions and adds a Server-Timing header (perf_stats.py).
app.add_middleware(perf_stats.PerfMiddleware)


# ══════════════════════════════════════════════════════════════════════
# ── VEHICLE PHOTO UPLOAD ──────────────────────────────────────────────
# Stored as base64 in the DB (db.vehicle_photos), NOT local disk — this predates
# the move to the current VPS, back when the backend ran on a host with an
# ephemeral filesystem that wiped local files on every restart/sleep. Kept since
# the migration because it's still simpler: one backup covers data and media
# together, with no disk state to keep in sync with the DB.
# ══════════════════════════════════════════════════════════════════════
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}

def _upload_type_ok(file: UploadFile, allowed_types: set, allowed_extensions: set) -> bool:
    """True if the upload's content-type OR filename extension is on the allow-list.
    Browsers (Windows Chrome/Edge especially) frequently can't identify HEIC/HEIF —
    e.g. photos extracted from a zip lose the extended-attribute MIME hint — and report
    a generic "application/octet-stream" instead. Falling back to the extension avoids
    rejecting legitimate photos just because the browser guessed wrong; the bytes are
    still decoded (and validated) for real by Pillow at compression time below."""
    if file.content_type in allowed_types:
        return True
    ext = os.path.splitext(file.filename or "")[1].lower()
    return ext in allowed_extensions

_EXT_CONTENT_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
    ".gif": "image/gif", ".heic": "image/heic", ".heif": "image/heif", ".pdf": "application/pdf",
}

def _resolved_content_type(file: UploadFile) -> str:
    """The content-type to actually store. Falls back to a lookup by extension when the
    browser reported a generic/missing type — otherwise the wrong MIME ends up baked into
    the stored `data:` URI and browsers refuse to render or download it correctly."""
    if file.content_type and file.content_type != "application/octet-stream":
        return file.content_type
    ext = os.path.splitext(file.filename or "")[1].lower()
    return _EXT_CONTENT_TYPES.get(ext, file.content_type or "application/octet-stream")

# Photo/document compression decodes untrusted phone-camera files (HEIC in particular,
# via pillow-heif's native libheif binding) — a malformed or unusual file can segfault
# the decoder. asyncio.to_thread alone doesn't protect against that: a thread shares the
# same process memory, so a native crash there takes the entire server down with it (this
# is what was behind the intermittent 502s / PM2 restart-loop on photo uploads). Running
# this work in a real OS subprocess means a crash there only kills that one subprocess —
# concurrent.futures raises BrokenProcessPool in the awaiting request instead of the whole
# server dying, and _run_isolated below replaces the pool so the next upload gets a fresh one.
_compress_pool = ProcessPoolExecutor(max_workers=2)

async def _run_isolated(func, *args):
    global _compress_pool
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(_compress_pool, func, *args)
    except BrokenProcessPool:
        logger.error(f"{func.__name__} crashed its worker process — recreating the pool", exc_info=True)
        _compress_pool.shutdown(wait=False, cancel_futures=True)
        _compress_pool = ProcessPoolExecutor(max_workers=2)
        raise

RAW_UPLOAD_MAX = 25 * 1024 * 1024  # 25 MB cap on the original file straight off a phone camera
PHOTO_MAX_DIMENSION = 1600  # px, longest side
PHOTO_JPEG_QUALITY = 80
PHOTO_MAX_BYTES = 2 * 1024 * 1024  # hard cap — same 2MB ceiling as legal documents

# photo_id -> (raw_bytes, content_type). Shared by every photo-serving endpoint below (both
# get_vehicle_photo_file, the tenant-agnostic authenticated-app route, and public_get_photo,
# the storefront's route) since the underlying bytes are identical either way — one cache,
# not two. Capped by weight rather than photo count so a very large library can't grow this
# unbounded on a small VPS.
_PHOTO_BYTES_CACHE: dict = {}
_PHOTO_BYTES_CACHE_SIZE = 0
PHOTO_CACHE_MAX_BYTES = 300 * 1024 * 1024  # ~300MB

async def _get_photo_bytes(filt: dict) -> tuple[bytes, str]:
    """Fetches one photo's raw bytes + content_type, cached by id — safe because a photo_id's
    bytes never change after upload (no "replace photo" endpoint, only upload-new/delete)."""
    global _PHOTO_BYTES_CACHE_SIZE
    photo_id = filt["id"]
    cached = _PHOTO_BYTES_CACHE.get(photo_id)
    if cached is not None:
        return cached
    p = await db.vehicle_photos.find_one(filt, {"_id": 0})
    if not p:
        raise HTTPException(404, "Photo not found")
    if p.get("storage_path") and media_storage.enabled():  # not enabled here: the original is still in the database
        raw = await media_storage.download(media_storage.PHOTO_BUCKET, p["storage_path"])
    else:
        raw = base64.b64decode(p["data"])
    cached = (raw, p["content_type"])
    if _PHOTO_BYTES_CACHE_SIZE + len(raw) <= PHOTO_CACHE_MAX_BYTES:
        _PHOTO_BYTES_CACHE[photo_id] = cached
        _PHOTO_BYTES_CACHE_SIZE += len(raw)
    return cached

async def _photo_redirect(filt: dict) -> Optional[RedirectResponse]:
    """A photo kept in Supabase Storage (see media_storage.py) is sent from there: the browser is pointed at
    the CDN copy and the bytes never pass through this server. None for one still held in the database."""
    p = await db.vehicle_photos.find_one(filt, {"_id": 0, "id": 1, "storage_path": 1})
    if not p:
        raise HTTPException(404, "Photo not found")
    if not (p.get("storage_path") and media_storage.enabled() and PHOTO_LINKS == "cdn"):
        return None  # app mode: _get_photo_bytes sends it (from Storage if that is where it is)
    return RedirectResponse(media_storage.public_url(media_storage.PHOTO_BUCKET, p["storage_path"]), status_code=302,
                            headers={"Cache-Control": "public, max-age=86400"})

def _evict_photo_cache(photo_id: str):
    global _PHOTO_BYTES_CACHE_SIZE
    cached = _PHOTO_BYTES_CACHE.pop(photo_id, None)
    if cached is not None:
        _PHOTO_BYTES_CACHE_SIZE -= len(cached[0])
    _evict_thumbs(photo_id)

# ── Small photo versions ────────────────────────────────────────────────────
# The inventory cards and table rows show a photo about 44 pixels wide, but used to download the whole ~380 KB picture for it.
# `/vehicle-photos/{id}/file?w=240` returns a ~10-20 KB version instead, made once (from the stored original) and kept both in
# memory and in a folder on this server, so it survives restarts. Only the widths listed are served; any other `w` gets the
# normal full-size photo, and if a small version cannot be made the full photo is sent. The full-size URL is unchanged.
THUMB_WIDTHS = (240, 480)
def _default_thumb_dir() -> Path:
    try:
        return Path.home() / ".asm-thumbs"   # kept across restarts and reboots (the system temp folder is cleared now and then)
    except RuntimeError:                      # no home folder for the user the app runs as
        return Path(tempfile.gettempdir()) / "asm-thumbs"

THUMB_DIR = Path(os.environ.get("THUMB_CACHE_DIR") or _default_thumb_dir())
THUMB_MEM_MAX = 60 * 1024 * 1024
_THUMBS: "OrderedDict[tuple, bytes]" = OrderedDict()
_THUMBS_SIZE = 0

def _make_thumb(content: bytes, width: int) -> bytes:
    """Runs in a worker process (see _run_isolated), like _compress_photo."""
    img = Image.open(io.BytesIO(content))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((width, width), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=72, optimize=True)
    return out.getvalue()

def _remember_thumb(key: tuple, data: bytes):
    global _THUMBS_SIZE
    if key in _THUMBS:
        _THUMBS_SIZE -= len(_THUMBS.pop(key))
    _THUMBS[key] = data
    _THUMBS_SIZE += len(data)
    while _THUMBS_SIZE > THUMB_MEM_MAX and _THUMBS:
        _, old = _THUMBS.popitem(last=False)
        _THUMBS_SIZE -= len(old)

async def _store_thumb(photo_id: str, width: int, data: bytes, keep_in_memory: bool = True) -> None:
    """Saves a small version in THUMB_DIR (and, for ones likely to be asked for soon, in memory). Never raises."""
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        path = THUMB_DIR / f"{photo_id}-{width}.jpg"
        tmp = path.with_suffix(".tmp")
        await asyncio.to_thread(tmp.write_bytes, data)
        os.replace(tmp, path)
    except OSError:
        pass  # a read-only disk only means it is made again next time
    if keep_in_memory:
        _remember_thumb((photo_id, width), data)

async def _make_and_store_thumbs(photo_id: str, raw: bytes, keep_in_memory: bool = True) -> bool:
    """Makes and saves every small version of a photo that is not saved yet. False if the image could not be read."""
    for width in THUMB_WIDTHS:
        if (THUMB_DIR / f"{photo_id}-{width}.jpg").exists():
            continue
        try:
            data = await _run_isolated(_make_thumb, raw, width)
        except Exception:  # noqa: BLE001 - an unreadable or unusual image: it is sent as the original when asked for
            logger.warning("Could not make a small version of photo %s", photo_id, exc_info=True)
            return False
        await _store_thumb(photo_id, width, data, keep_in_memory)
    return True

_bg_tasks: set = set()

def _spawn(coro) -> None:
    """Runs a coroutine in the background, keeping a reference so it is not dropped half-way."""
    task = asyncio.get_running_loop().create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)

_thumb_warmup_started = False

async def _warm_thumbnails():
    """Makes the small versions of every photo that does not have them yet, one photo at a time in the background, newest photos
    first (the vehicles staff look at most), so no one waits for them the first time a vehicle is opened. Skips what is already
    saved, so after the first time it only finds new photos. THUMB_WARMUP=off turns it off; it stays off for a test schema."""
    global _thumb_warmup_started
    mode = os.environ.get("THUMB_WARMUP", "auto").lower()
    if _thumb_warmup_started or mode == "off" or (mode == "auto" and os.environ.get("PG_SCHEMA")):
        return
    _thumb_warmup_started = True
    await asyncio.sleep(float(os.environ.get("THUMB_WARMUP_DELAY", "300")))   # let the app settle after a start
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.info("Small photo versions are not pre-made: %s cannot be written to", THUMB_DIR)
        return
    try:
        photos = await db.vehicle_photos.find({}, {"_id": 0, "id": 1, "storage_path": 1}).sort("uploaded_at", -1).to_list(100000)
        todo = [p for p in photos if not all((THUMB_DIR / f"{p['id']}-{w}.jpg").exists() for w in THUMB_WIDTHS)]
        if not todo:
            return
        logger.info("Making small versions of %d photo(s) in the background...", len(todo))
        made = 0
        for p in todo:
            try:
                if p.get("storage_path") and media_storage.enabled():
                    raw = await media_storage.download(media_storage.PHOTO_BUCKET, p["storage_path"])
                else:
                    row = await db.vehicle_photos.find_one({"id": p["id"]}, {"_id": 0, "data": 1})
                    if not row or not row.get("data"):
                        continue
                    raw = base64.b64decode(row["data"])
                if await _make_and_store_thumbs(p["id"], raw, keep_in_memory=False):
                    made += 1
            except Exception:  # noqa: BLE001 - one bad photo must not stop the rest
                logger.warning("Skipped photo %s while making small versions", p["id"], exc_info=True)
            await asyncio.sleep(0.05)   # a breather, so this never competes with people using the app
        logger.info("Small photo versions ready (%d made).", made)
    except Exception:  # noqa: BLE001
        logger.warning("Making small photo versions stopped early", exc_info=True)

async def _get_thumb_bytes(photo_id: str, width: int) -> Optional[bytes]:
    """The small version, or None if one cannot be made (the caller then sends the full photo)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", photo_id):
        return None  # not a photo id we ever made (it is also used in a file name below)
    key = (photo_id, width)
    hit = _THUMBS.get(key)
    if hit is not None:
        _THUMBS.move_to_end(key)
        return hit
    path = THUMB_DIR / f"{photo_id}-{width}.jpg"
    try:
        data = await asyncio.to_thread(path.read_bytes)
    except OSError:
        raw, _ctype = await _get_photo_bytes({"id": photo_id})  # 404s for a photo that does not exist
        try:
            data = await _run_isolated(_make_thumb, raw, width)
        except Exception:  # noqa: BLE001 - an unreadable or unusual image: just send the original
            logger.warning("Could not make a small version of photo %s", photo_id, exc_info=True)
            return None
        await _store_thumb(photo_id, width, data, keep_in_memory=False)
    _remember_thumb(key, data)
    return data

def _evict_thumbs(photo_id: str):
    global _THUMBS_SIZE
    for w in THUMB_WIDTHS:
        old = _THUMBS.pop((photo_id, w), None)
        if old is not None:
            _THUMBS_SIZE -= len(old)
        try:
            (THUMB_DIR / f"{photo_id}-{w}.jpg").unlink()
        except OSError:
            pass


def _compress_photo(content: bytes) -> tuple[bytes, str]:
    """Downscales and re-encodes an uploaded photo as JPEG. Raw phone-camera
    uploads were routinely 2-3MB+, which meant next/image on the storefront
    had to download the full original from the backend on every cache miss
    just to produce a ~30KB resized thumbnail — this is why the storefront felt
    slow. Compressing once at upload time fixes it for every consumer. Quality
    is stepped down and, if that's still not enough, the image is shrunk
    further in a loop — same approach as _compress_document_image — so no
    photo leaves this function larger than PHOTO_MAX_BYTES."""
    img = Image.open(io.BytesIO(content))
    img = ImageOps.exif_transpose(img)  # respect phone camera orientation before resizing
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((PHOTO_MAX_DIMENSION, PHOTO_MAX_DIMENSION), Image.LANCZOS)

    def encode(quality):
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()

    quality = PHOTO_JPEG_QUALITY
    data = encode(quality)
    while len(data) > PHOTO_MAX_BYTES and quality > 30:
        quality -= 15
        data = encode(quality)
    while len(data) > PHOTO_MAX_BYTES and max(img.size) > 500:
        img.thumbnail((int(img.width * 0.8), int(img.height * 0.8)), Image.LANCZOS)
        data = encode(max(quality, 50))
    return data, "image/jpeg"

def _photo_out(p: dict) -> dict:
    # A real, cacheable URL (see get_vehicle_photo_file) instead of embedding the photo as
    # base64 inline here -- that was ~33% larger than the raw bytes and could never be cached
    # by the browser, so reopening the same vehicle re-sent every photo's full bytes every
    # time, on a single-worker server, blocking every other request for the duration.
    # `thumb` is a ~25 KB version for grid tiles (see _get_thumb_bytes); `url` stays the full-size original for the big preview.
    return {"id": p["id"], "filename": p["filename"], "uploaded_at": p["uploaded_at"],
            "size": p["size"], "content_type": p["content_type"], "url": f"/api/vehicle-photos/{p['id']}/file",
            "thumb": f"/api/vehicle-photos/{p['id']}/file?w=480"}

async def _compress_oversized_photos():
    """Same idea as _compress_oversized_documents (below), for vehicle_photos —
    kicked off once from the startup event, no button. Shrinks every photo
    currently over PHOTO_MAX_BYTES via _compress_photo, so anything uploaded
    before that cap (or before compression existed at all) gets caught too.
    Safe to run every startup — already-small photos are skipped."""
    photos = await db.vehicle_photos.find({}, {"_id": 0, "id": 1, "size": 1, "storage_path": 1}).to_list(100000)
    oversized_ids = [p["id"] for p in photos if (p.get("size") or 0) > PHOTO_MAX_BYTES and not p.get("storage_path")]
    if not oversized_ids:
        return
    logger.info(f"Compressing {len(oversized_ids)} oversized vehicle photo(s)...")
    succeeded = 0
    for photo_id in oversized_ids:
        p = await db.vehicle_photos.find_one({"id": photo_id})
        if not p or not p.get("data"):
            continue
        raw = base64.b64decode(p["data"])
        try:
            # Isolated subprocess, not a thread: this is the actual CPU-bound work (LANCZOS
            # resize + JPEG encode) and must not run inline (would freeze every other request
            # on this single-worker server), and a crash in it must not take the whole
            # process down with it — see _run_isolated.
            compressed, new_content_type = await _run_isolated(_compress_photo, raw)
        except Exception:
            logger.warning(f"Failed to compress vehicle photo {photo_id}", exc_info=True)
            continue
        if len(compressed) >= len(raw):
            continue  # didn't actually help — leave the original in place
        await db.vehicle_photos.update_one(
            {"id": photo_id},
            {"$set": {"data": base64.b64encode(compressed).decode("ascii"),
                      "content_type": new_content_type, "size": len(compressed)}},
        )
        succeeded += 1
    logger.info(f"Photo compression sweep done: {succeeded}/{len(oversized_ids)} shrunk.")

# Photo order is set by staff (drag to reorder on the vehicle page); the first photo is the
# storefront cover. sort_order is NULL on photos never reordered (MySQL sorts NULL first),
# so those keep their upload order, and a new upload is numbered to land after the rest.
PHOTO_ORDER = [("sort_order", 1), ("uploaded_at", 1)]

class PhotoOrder(BaseModel):
    photo_ids: List[str]

@api_router.put("/vehicles/{vid}/photos/order")
async def reorder_vehicle_photos(vid: str, body: PhotoOrder, cu: dict = Depends(require("vehicle_photos", "create"))):
    existing = {p["id"] for p in await db.vehicle_photos.find({"vehicle_id": vid}, {"_id": 0, "id": 1}).to_list(500)}
    if set(body.photo_ids) != existing or len(body.photo_ids) != len(existing):
        raise HTTPException(400, "Photo list is out of date, reload the page and try again")
    for i, pid in enumerate(body.photo_ids):
        await db.vehicle_photos.update_one({"id": pid, "vehicle_id": vid}, {"$set": {"sort_order": i}})
    asyncio.create_task(_notify_storefront())
    return {"message": "Photo order saved"}

@api_router.get("/vehicles/{vid}/photos")
async def get_vehicle_photos(vid: str, cu: dict = Depends(require("vehicle_photos", "view"))):
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0, "id": 1})
    if not v: raise HTTPException(404, "Vehicle not found")
    # The list needs names and sizes only - never every photo's base64 `data`.
    photos = await db.vehicle_photos.find({"vehicle_id": vid}, {"_id": 0, "data": 0}).sort(PHOTO_ORDER).to_list(200)
    return [_photo_out(p) for p in photos]

@api_router.get("/vehicle-photos/{photo_id}/file")
async def get_vehicle_photo_file(photo_id: str, w: Optional[int] = None):
    """Serves one vehicle photo as a real image response (see _photo_out for why). Deliberately
    unauthenticated with no company scoping: photo_id is an unguessable UUID, so this is safe
    for every tenant, unlike /public/vehicles/*/photos/* below, which is intentionally locked
    to one storefront company via _scope_to_default_company and would 404 for anyone else's
    vehicles -- this route exists precisely so the in-app photo tab isn't limited to that."""
    if w in THUMB_WIDTHS:  # a small version for thumbnails (see _get_thumb_bytes); never a redirect to the full photo
        small = await _get_thumb_bytes(photo_id, w)
        if small is not None:
            return Response(content=small, media_type="image/jpeg",
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})
    redirect = await _photo_redirect({"id": photo_id})
    if redirect:
        return redirect
    content, content_type = await _get_photo_bytes({"id": photo_id})
    return Response(content=content, media_type=content_type,
                     headers={"Cache-Control": "public, max-age=31536000, immutable"})

@api_router.post("/vehicles/{vid}/photos")
async def upload_vehicle_photo(vid: str, file: UploadFile = File(...), cu: dict = Depends(require("vehicle_photos", "create"))):
    v = await db.vehicles.find_one({"id": vid})
    if not v: raise HTTPException(404, "Vehicle not found")
    if not _upload_type_ok(file, ALLOWED_IMAGE_TYPES, IMAGE_EXTENSIONS):
        raise HTTPException(400, f"File type {file.content_type} not allowed. Use JPEG/PNG/WebP/HEIC.")
    content = await file.read()
    if len(content) > RAW_UPLOAD_MAX:
        raise HTTPException(400, "File too large. Max 25MB.")
    content_type = _resolved_content_type(file)
    try:
        # Isolated subprocess — same reasoning as hash_pw_async re: not blocking the single
        # worker's event loop, plus crash containment: a native decoder crash on a bad phone
        # photo must not take the whole server down (see _run_isolated).
        content, content_type = await _run_isolated(_compress_photo, content)
    except Exception:
        logger.warning(f"Photo compression failed for upload to vehicle {vid}, storing original", exc_info=True)
    if len(content) > PHOTO_MAX_BYTES:
        # Only reachable if compression above failed and fell back to the raw upload —
        # the compressor itself guarantees output under PHOTO_MAX_BYTES on success.
        raise HTTPException(400, "File too large and could not be compressed. Try a smaller photo.")
    photo_id = str(uuid.uuid4())
    photo = {
        "id": photo_id, "vehicle_id": vid, "filename": file.filename or f"{photo_id}.jpg",
        "content_type": content_type, "data": base64.b64encode(content).decode("ascii"),
        "uploaded_at": datetime.now(timezone.utc).isoformat(), "size": len(content),
        "sort_order": await db.vehicle_photos.count_documents({"vehicle_id": vid}),
    }
    if media_storage.enabled():
        path = media_storage.object_path(v.get("company_id"), vid, photo_id, content_type)
        try:
            await media_storage.upload(media_storage.PHOTO_BUCKET, path, content, content_type)
            photo.update(storage_path=path, data=None)
        except Exception:
            logger.warning(f"Supabase upload failed for a photo of vehicle {vid}, keeping it in the database", exc_info=True)
    await db.vehicle_photos.insert_one(photo)
    _spawn(_make_and_store_thumbs(photo_id, content))   # the small versions, ready before anyone opens the vehicle
    asyncio.create_task(_notify_storefront())
    return _photo_out(photo)

@api_router.delete("/vehicles/{vid}/photos/{photo_id}")
async def delete_vehicle_photo(vid: str, photo_id: str, cu: dict = Depends(require("vehicle_photos", "delete"))):
    p = await db.vehicle_photos.find_one({"id": photo_id, "vehicle_id": vid}, {"_id": 0, "storage_path": 1})
    r = await db.vehicle_photos.delete_one({"id": photo_id, "vehicle_id": vid})
    if r.deleted_count == 0: raise HTTPException(404, "Photo not found")
    if p and p.get("storage_path") and media_storage.enabled():
        await media_storage.remove(media_storage.PHOTO_BUCKET, p["storage_path"])
    _evict_photo_cache(photo_id)
    asyncio.create_task(_notify_storefront())
    return {"message": "Photo deleted"}

# ══════════════════════════════════════════════════════════════════════
# ── STOCK ITEMS (Prompt 4) ────────────────────────────────────────────
# What a shop that is not a vehicle dealer keeps in stock: name, SKU, category, cost, price, a count, optional serial
# number, photos. One table for everyone (see ITEMS_DDL); vehicles stay in their own table and are untouched. An item's
# photos live in vehicle_photos (item_id set, vehicle_id empty), so /vehicle-photos/{id}/file serves them too.
# ══════════════════════════════════════════════════════════════════════
class ItemIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    sku: Optional[str] = Field(None, max_length=100)
    category: Optional[str] = Field(None, max_length=100)
    serial_number: Optional[str] = Field(None, max_length=100)  # set = a single unit, so quantity is 1
    cost: float = Field(0, ge=0)
    price: float = Field(0, ge=0)
    quantity: int = Field(1, ge=0, le=1_000_000)
    notes: Optional[str] = Field(None, max_length=5000)
    vendor_id: Optional[str] = None
    unlisted: bool = False  # kept in the books but not for sale yet

class ItemSale(BaseModel):
    customer_id: Optional[str] = None
    unit_price: float = Field(..., ge=0)
    quantity: int = Field(1, ge=1, le=1_000_000)
    extra_expenses: List[dict] = []
    payment_method: str = "Cash"
    paid_cash: float = 0
    paid_bank: float = 0
    advance_payment: float = 0
    due_amount: Optional[float] = None
    due_date: Optional[str] = None
    sale_date: Optional[str] = None
    notes: Optional[str] = None
    sold_by_id: Optional[str] = None
    lead_source: Optional[str] = None
    lead_note: Optional[str] = Field(None, max_length=255)
    referred_by_id: Optional[str] = None
    referred_by_name: Optional[str] = Field(None, max_length=255)

def _item_status(quantity: int, unlisted: bool) -> str:
    return "unlisted" if unlisted else ("available" if quantity > 0 else "sold")

def _item_doc(body: ItemIn) -> dict:
    qty = 1 if (body.serial_number or "").strip() else body.quantity
    return {"name": body.name.strip(), "sku": (body.sku or "").strip() or None, "category": (body.category or "").strip() or None,
            "serial_number": (body.serial_number or "").strip() or None, "cost": body.cost, "price": body.price, "quantity": qty,
            "status": _item_status(qty, body.unlisted), "notes": body.notes, "vendor_id": body.vendor_id or None}

async def _check_sku_free(sku: Optional[str], except_id: Optional[str] = None):
    if sku and await db.items.find_one({"sku": sku, **({"id": {"$ne": except_id}} if except_id else {})}, {"_id": 0, "id": 1}):
        raise HTTPException(400, f"SKU '{sku}' is already used by another item")

def _item_out(it: dict, role: str, photos: Optional[list] = None) -> dict:
    out = dict(it)
    if role != "admin":
        out.pop("cost", None)  # what the shop paid stays admin-only, as on vehicles
    photos = photos or []
    out["photo_count"] = len(photos)
    out["thumb_photos"] = [{"id": p["id"], "url": f"/api/vehicle-photos/{p['id']}/file", "thumb": f"/api/vehicle-photos/{p['id']}/file?w=240"} for p in photos[:3]]
    return out

async def _company_site(cid=None) -> dict:
    """The current company's website connection (see shop_sync.from_settings), from its settings row."""
    cid = cid or current_company_id.get()
    return shop_sync.from_settings(await db.settings.find_one({}, {"_id": 0}), cid)

async def _shop_sync_item(iid: str):
    """Sends an item's current state to the company's online shop (see shop_sync.py). Runs in the background and never
    raises: a shop outage must not hold up stock work. Unlisted items are taken off the shop; sold-out ones stay, as Out of stock."""
    try:
        cfg = await _company_site()
        it = await db.items.find_one({"id": iid}, {"_id": 0}) if shop_sync.enabled(cfg) else None
        if not it:
            return
        if it.get("status") == "unlisted":
            await shop_sync.remove_item(cfg, iid)
            return
        photos = await db.vehicle_photos.find({"item_id": iid}, {"_id": 0, "id": 1}).sort(PHOTO_ORDER).to_list(shop_sync.MAX_PHOTOS)
        blobs = [(p["id"], (await _get_photo_bytes({"id": p["id"], "item_id": iid}))[0]) for p in photos]
        await shop_sync.push_item(cfg, it, blobs)
    except Exception:
        logger.warning("Shop sync of item %s failed", iid, exc_info=True)

@api_router.get("/items")
async def list_items(status: Optional[str] = None, q: Optional[str] = None, cu: dict = Depends(require("items", "view"))):
    query = {}
    if status and status != "all":
        query["status"] = status
    items = await db.items.find(query, {"_id": 0}).sort("created_at", -1).to_list(5000)
    if q:
        needle = q.strip().lower()
        items = [i for i in items if needle in " ".join(str(i.get(k) or "") for k in ("name", "sku", "category", "serial_number")).lower()]
    ids = [i["id"] for i in items]
    photos = await db.vehicle_photos.find({"item_id": {"$in": ids}}, {"_id": 0, "id": 1, "item_id": 1, "uploaded_at": 1}).sort(PHOTO_ORDER).to_list(20000) if ids else []
    by_item: dict = {}
    for p in photos:
        by_item.setdefault(p["item_id"], []).append(p)
    return [_item_out(i, cu.get("role", "admin"), by_item.get(i["id"])) for i in items]

@api_router.post("/items")
async def create_item(body: ItemIn, cu: dict = Depends(require("items", "create"))):
    doc = _item_doc(body)
    await _check_sku_free(doc["sku"])
    now = datetime.now(timezone.utc).isoformat()
    doc.update({"id": str(uuid.uuid4()), "created_by": cu.get("username"), "created_at": now, "updated_at": now})
    await db.items.insert_one(doc)
    doc.pop("_id", None)
    _spawn(_shop_sync_item(doc["id"]))
    return _item_out(doc, cu.get("role", "admin"))

@api_router.get("/items/categories")
async def item_categories(cu: dict = Depends(require("items", "view"))):
    """The category choices for the Add Item form: those already used by this company's items, plus the ones its website
    takes when it is connected. Declared before /items/{iid}, which would otherwise read "categories" as an item id."""
    used = {(i.get("category") or "").strip() for i in await db.items.find({}, {"_id": 0, "category": 1}).to_list(20000)}
    if shop_sync.enabled(await _company_site()):
        used |= shop_sync.CATEGORIES
    return sorted(c for c in used if c)

@api_router.get("/items/{iid}")
async def get_item(iid: str, cu: dict = Depends(require("items", "view"))):
    it = await db.items.find_one({"id": iid}, {"_id": 0})
    if not it: raise HTTPException(404, "Item not found")
    photos = await db.vehicle_photos.find({"item_id": iid}, {"_id": 0, "id": 1, "uploaded_at": 1}).sort(PHOTO_ORDER).to_list(200)
    return _item_out(it, cu.get("role", "admin"), photos)

@api_router.put("/items/{iid}")
async def update_item(iid: str, body: ItemIn, cu: dict = Depends(require("items", "edit"))):
    if not await db.items.find_one({"id": iid}, {"_id": 0, "id": 1}): raise HTTPException(404, "Item not found")
    doc = _item_doc(body)
    await _check_sku_free(doc["sku"], iid)
    doc["updated_at"] = datetime.now(timezone.utc).isoformat()
    await db.items.update_one({"id": iid}, {"$set": doc})
    _spawn(_shop_sync_item(iid))
    return await get_item(iid, cu)

@api_router.delete("/items/{iid}")
async def delete_item(iid: str, cu: dict = Depends(require("items", "delete"))):
    if await db.sales.find_one({"item_id": iid}, {"_id": 0, "id": 1}):
        # The books keep referring to it; unlist it instead so history stays whole.
        raise HTTPException(400, "This item has sales on record and cannot be deleted. Mark it unlisted instead.")
    photos = await db.vehicle_photos.find({"item_id": iid}, {"_id": 0, "id": 1, "storage_path": 1}).to_list(500)
    r = await db.items.delete_one({"id": iid})
    if r.deleted_count == 0: raise HTTPException(404, "Item not found")
    cfg = await _company_site()
    if shop_sync.enabled(cfg):
        _spawn(shop_sync.remove_item(cfg, iid))
    for p in photos:
        await db.vehicle_photos.delete_one({"id": p["id"]})
        if p.get("storage_path") and media_storage.enabled():
            await media_storage.remove(media_storage.PHOTO_BUCKET, p["storage_path"])
        _evict_photo_cache(p["id"])
    return {"message": "Item deleted"}

@api_router.post("/items/{iid}/sell")
async def sell_item(iid: str, sale: ItemSale, cu: dict = Depends(require("sales", "create"))):
    it = await db.items.find_one({"id": iid}, {"_id": 0})
    if not it: raise HTTPException(404, "Item not found")
    if it.get("status") == "unlisted": raise HTTPException(400, "This item is unlisted, so it cannot be sold yet")
    # Atomic conditional decrement (same as stock_out_part), so two sales cannot both take the last unit.
    updated = await db.items.find_one_and_update(
        {"id": iid, "quantity": {"$gte": sale.quantity}}, {"$inc": {"quantity": -sale.quantity}}, return_document=ReturnDocument.AFTER)
    if not updated:
        raise HTTPException(400, f"Not enough in stock. Available: {it.get('quantity') or 0}")
    now = datetime.now(timezone.utc).isoformat()
    if updated["quantity"] <= 0:
        await db.items.update_one({"id": iid}, {"$set": {"status": "sold", "updated_at": now}})
    sale_price = round(sale.unit_price * sale.quantity, 2)
    expenses_total = sum(float(e.get("amount", 0)) for e in sale.extra_expenses)
    total_amount = sale_price + expenses_total
    paid_total = (sale.paid_cash or 0) + (sale.paid_bank or 0) + (sale.advance_payment or 0)
    due_amount = round(sale.due_amount, 2) if sale.due_amount is not None else max(round(total_amount - paid_total, 2), 0)
    sale_date = sale.sale_date or datetime.now(timezone.utc).date().isoformat()
    try:
        doc = {
            "id": str(uuid.uuid4()), "vehicle_id": None, "item_id": iid, "quantity": sale.quantity,
            "cost_at_sale": round((it.get("cost") or 0) * sale.quantity, 2),
            "customer_id": sale.customer_id, "sale_price": sale_price, "extra_expenses": sale.extra_expenses,
            "expenses_total": expenses_total, "total_amount": total_amount, "payment_method": sale.payment_method,
            "paid_cash": sale.paid_cash or 0, "paid_bank": sale.paid_bank or 0, "advance_payment": sale.advance_payment or 0,
            "due_amount": due_amount, "due_date": sale.due_date,
            "payment_status": "Paid" if due_amount <= 0 else ("Partial" if paid_total > 0 else "Unpaid"),
            "sale_date": sale_date, "notes": sale.notes,
            **await crm.seller_for_sale(sale.sold_by_id, sale.customer_id),
            **await crm.lead_for_sale(sale.model_dump()),
            "created_by": cu.get("username"), "created_at": now,
        }
        await db.sales.insert_one(doc)
    except Exception:
        # Put the count back: no sale was recorded.
        await db.items.update_one({"id": iid}, {"$inc": {"quantity": sale.quantity}, "$set": {"status": _item_status(1, False)}})
        raise
    if sale.customer_id:
        await db.customers.update_one({"id": sale.customer_id}, {"$set": {"last_purchase_date": sale_date}})
    doc.pop("_id", None)
    _spawn(_shop_sync_item(iid))  # the shop shows the new count, or Out of stock
    return doc

@api_router.get("/items/{iid}/photos")
async def get_item_photos(iid: str, cu: dict = Depends(require("items", "view"))):
    if not await db.items.find_one({"id": iid}, {"_id": 0, "id": 1}): raise HTTPException(404, "Item not found")
    photos = await db.vehicle_photos.find({"item_id": iid}, {"_id": 0, "data": 0}).sort(PHOTO_ORDER).to_list(200)
    return [_photo_out(p) for p in photos]

@api_router.post("/items/{iid}/photos")
async def upload_item_photo(iid: str, file: UploadFile = File(...), cu: dict = Depends(require("items", "edit"))):
    it = await db.items.find_one({"id": iid})
    if not it: raise HTTPException(404, "Item not found")
    if not _upload_type_ok(file, ALLOWED_IMAGE_TYPES, IMAGE_EXTENSIONS):
        raise HTTPException(400, f"File type {file.content_type} not allowed. Use JPEG/PNG/WebP/HEIC.")
    content = await file.read()
    if len(content) > RAW_UPLOAD_MAX:
        raise HTTPException(400, "File too large. Max 25MB.")
    photo = await _save_item_photo(it, content, _resolved_content_type(file), file.filename)
    _spawn(_shop_sync_item(iid))
    return _photo_out(photo)

async def _save_item_photo(it: dict, content: bytes, content_type: str, filename: Optional[str]) -> dict:
    """Compresses and stores one photo of an item (database or Supabase Storage) and starts its thumbnails."""
    iid = it["id"]
    try:
        content, content_type = await _run_isolated(_compress_photo, content)
    except Exception:
        logger.warning(f"Photo compression failed for upload to item {iid}, storing original", exc_info=True)
    if len(content) > PHOTO_MAX_BYTES:
        raise HTTPException(400, "File too large and could not be compressed. Try a smaller photo.")
    photo_id = str(uuid.uuid4())
    photo = {"id": photo_id, "vehicle_id": None, "item_id": iid, "filename": filename or f"{photo_id}.jpg",
             "content_type": content_type, "data": base64.b64encode(content).decode("ascii"),
             "uploaded_at": datetime.now(timezone.utc).isoformat(), "size": len(content),
             "sort_order": await db.vehicle_photos.count_documents({"item_id": iid})}
    if media_storage.enabled():
        path = media_storage.object_path(it.get("company_id"), iid, photo_id, content_type)
        try:
            await media_storage.upload(media_storage.PHOTO_BUCKET, path, content, content_type)
            photo.update(storage_path=path, data=None)
        except Exception:
            logger.warning(f"Supabase upload failed for a photo of item {iid}, keeping it in the database", exc_info=True)
    await db.vehicle_photos.insert_one(photo)
    _spawn(_make_and_store_thumbs(photo_id, content))
    return photo

@api_router.delete("/items/{iid}/photos/{photo_id}")
async def delete_item_photo(iid: str, photo_id: str, cu: dict = Depends(require("items", "edit"))):
    p = await db.vehicle_photos.find_one({"id": photo_id, "item_id": iid}, {"_id": 0, "storage_path": 1})
    r = await db.vehicle_photos.delete_one({"id": photo_id, "item_id": iid})
    if r.deleted_count == 0: raise HTTPException(404, "Photo not found")
    if p and p.get("storage_path") and media_storage.enabled():
        await media_storage.remove(media_storage.PHOTO_BUCKET, p["storage_path"])
    _evict_photo_cache(photo_id)
    _spawn(_shop_sync_item(iid))
    return {"message": "Photo deleted"}

async def _sync_items_in_turn(ids: list):
    for iid in ids:  # one at a time: each sends its photos
        await _shop_sync_item(iid)

@api_router.post("/items/import-from-site")
async def import_items_from_site(cu: dict = Depends(require("items", "create"))):
    """One-off: reads the products already on the company's website (its public <site>/api.php?action=products) and creates an
    Item, with its photos, for each name that is not an Item yet. Stock count and price come across; the cost does not (the site
    never had it), so fill that in. The new Items are then sent back to the site, which links each to its existing product."""
    cfg = await _company_site()
    if not cfg["site_url"]:
        raise HTTPException(400, "Add the website address under Settings > Website connection first")
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as http:
            r = await http.get(cfg["site_url"] + "/api.php", params={"action": "products"})
            products = r.json().get("products")
            if not isinstance(products, list):
                raise ValueError("no product list")
            have = {(i.get("name") or "").strip().lower() for i in await db.items.find({}, {"_id": 0, "name": 1}).to_list(20000)}
            created, skipped, photos_failed, new_ids = 0, 0, 0, []
            for pr in products:
                name = str(pr.get("name") or "").strip()[:255]
                if not name or name.lower() in have:
                    skipped += 1
                    continue
                qty = max(int(pr.get("stock") or 0), 0)
                now = datetime.now(timezone.utc).isoformat()
                doc = {"id": str(uuid.uuid4()), "name": name, "sku": None, "category": (str(pr.get("cat") or "").strip() or None),
                       "serial_number": None, "cost": 0, "price": float(pr.get("price") or 0), "quantity": qty,
                       "status": _item_status(qty, False), "notes": (str(pr.get("sub") or "").strip()[:5000] or None),
                       "vendor_id": None, "created_by": cu.get("username"), "created_at": now, "updated_at": now}
                await db.items.insert_one(doc)
                have.add(name.lower())
                new_ids.append(doc["id"])
                created += 1
                paths = [pr.get("img")] + str(pr.get("images") or "").split("|")
                for path in [x.strip() for x in paths if x and x.strip()][:8]:
                    try:
                        url = path if re.match(r"https?://", path) else f"{cfg['site_url']}/{path.lstrip('/')}"
                        pic = await http.get(url)
                        ctype = pic.headers.get("content-type", "").split(";")[0].strip().lower()
                        if pic.status_code != 200 or ctype not in ALLOWED_IMAGE_TYPES or len(pic.content) > RAW_UPLOAD_MAX:
                            raise ValueError(f"{pic.status_code} {ctype}")
                        await _save_item_photo(doc, pic.content, ctype, path.rsplit("/", 1)[-1])
                    except Exception:
                        photos_failed += 1
                        logger.warning("Import: could not copy photo %s of %s", path, name, exc_info=True)
    except HTTPException:
        raise
    except Exception as ex:
        logger.warning("Import from %s failed", cfg["site_url"], exc_info=True)
        raise HTTPException(502, f"Could not read the product list from {cfg['site_url']} ({type(ex).__name__})")
    if new_ids:
        _spawn(_sync_items_in_turn(new_ids))
    return {"created": created, "skipped_existing": skipped, "photos_failed": photos_failed}

# ══════════════════════════════════════════════════════════════════════
# ── LEGAL DOCUMENT UPLOAD ─────────────────────────────────────────────
# Also stored as base64 in MongoDB (db.legal_documents) for the same reason.
# ══════════════════════════════════════════════════════════════════════
ALLOWED_DOC_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
DOC_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf"}
# ownership_termination is no longer an uploadable document — the paperwork stays with
# the government office. It survives only as a Yes/No/Pending flag (ownership_termination_status).
DOC_TYPES = ["bluebook", "insurance", "tax_clearance", "transfer", "other"]
DOC_MAX_DIMENSION = 2000  # px, longest side — higher than photos so scanned text/fine print stays legible
DOC_JPEG_QUALITY = 85
DOC_MAX_BYTES = 2 * 1024 * 1024  # hard cap — every stored document must land under this, however big the source

# Same idea as _PHOTO_BYTES_CACHE / _get_photo_bytes above, for legal_documents.
_DOC_BYTES_CACHE: dict = {}
_DOC_BYTES_CACHE_SIZE = 0
DOC_CACHE_MAX_BYTES = 300 * 1024 * 1024

async def _get_doc_bytes(filt: dict) -> tuple[bytes, str]:
    global _DOC_BYTES_CACHE_SIZE
    doc_id = filt["id"]
    cached = _DOC_BYTES_CACHE.get(doc_id)
    if cached is not None:
        return cached
    d = await db.legal_documents.find_one(filt, {"_id": 0})
    if not d:
        raise HTTPException(404, "Document not found")
    if d.get("storage_path") and media_storage.enabled():
        raw = await media_storage.download(media_storage.DOC_BUCKET, d["storage_path"])
    else:
        raw = base64.b64decode(d["data"])
    cached = (raw, d["content_type"])
    if _DOC_BYTES_CACHE_SIZE + len(raw) <= DOC_CACHE_MAX_BYTES:
        _DOC_BYTES_CACHE[doc_id] = cached
        _DOC_BYTES_CACHE_SIZE += len(raw)
    return cached

def _evict_doc_cache(doc_id: str):
    global _DOC_BYTES_CACHE_SIZE
    cached = _DOC_BYTES_CACHE.pop(doc_id, None)
    if cached is not None:
        _DOC_BYTES_CACHE_SIZE -= len(cached[0])

def _compress_document_image(content: bytes) -> tuple[bytes, str]:
    """Same starting point as _compress_photo but tuned for document scans
    (bluebook, insurance card, etc.) — a higher resolution/quality ceiling since
    these get zoomed in on to read fine print. On top of that, quality is
    stepped down and, if that alone isn't enough, the image is shrunk further
    in a loop until the encoded size is under DOC_MAX_BYTES — no document
    leaves this function larger than the 2MB cap, regardless of the source."""
    img = Image.open(io.BytesIO(content))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((DOC_MAX_DIMENSION, DOC_MAX_DIMENSION), Image.LANCZOS)

    def encode(quality):
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()

    quality = DOC_JPEG_QUALITY
    data = encode(quality)
    while len(data) > DOC_MAX_BYTES and quality > 30:
        quality -= 15
        data = encode(quality)
    while len(data) > DOC_MAX_BYTES and max(img.size) > 600:
        img.thumbnail((int(img.width * 0.8), int(img.height * 0.8)), Image.LANCZOS)
        data = encode(max(quality, 50))
    return data, "image/jpeg"

def _compress_pdf(content: bytes) -> bytes:
    """Recompresses every embedded raster image inside a PDF in place (JPEG
    re-encode via pypdf's ImageFile.replace) instead of rasterizing whole
    pages, so any vector text/annotations survive untouched. Runs a second,
    more aggressive pass if the first doesn't get under DOC_MAX_BYTES. Falls
    back to the original bytes if pypdf can't parse the file, there are no
    images to shrink (born-digital PDF), or compressing didn't actually help —
    a document is never made worse by running it through this."""
    def recompress(source: bytes, dimension: int, quality: int) -> bytes:
        writer = PdfWriter()
        writer.append(PdfReader(io.BytesIO(source)))
        for page in writer.pages:
            for pimg in page.images:
                try:
                    pil_img = pimg.image
                    if pil_img.mode not in ("RGB", "L"):
                        pil_img = pil_img.convert("RGB")
                    pil_img.thumbnail((dimension, dimension), Image.LANCZOS)
                    pimg.replace(pil_img, quality=quality)
                except Exception:
                    continue  # leave this one image as-is rather than risk corrupting the PDF
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    try:
        data = recompress(content, DOC_MAX_DIMENSION, DOC_JPEG_QUALITY)
        if len(data) > DOC_MAX_BYTES:
            harder = recompress(content, 1200, 50)
            if len(harder) < len(data):
                data = harder
        return data if len(data) < len(content) else content
    except Exception:
        logger.warning("PDF compression failed, storing original", exc_info=True)
        return content

def _doc_out(d: dict) -> dict:
    # Real, cacheable URL (see get_legal_document_file) instead of inline base64 — same
    # reasoning as _photo_out: a vehicle with several scanned documents was re-sending every
    # one's full bytes, inflated ~33% by base64, on every single page open, with no caching.
    return {"id": d["id"], "filename": d["filename"], "doc_type": d["doc_type"],
            "original_name": d["original_name"], "uploaded_at": d["uploaded_at"], "size": d["size"],
            "content_type": d["content_type"], "url": f"/api/legal-documents/{d['id']}/file"}

@api_router.get("/vehicles/{vid}/legal-documents")
async def get_legal_documents(vid: str, cu: dict = Depends(require("vehicle_media", "view"))):
    v = await db.vehicles.find_one({"id": vid}, {"_id": 0, "id": 1})
    if not v: raise HTTPException(404, "Vehicle not found")
    docs = await db.legal_documents.find({"vehicle_id": vid}, {"_id": 0, "data": 0}).sort("uploaded_at", 1).to_list(200)
    return [_doc_out(d) for d in docs]

@api_router.get("/legal-documents/{doc_id}/file")
async def get_legal_document_file(doc_id: str, request: Request):
    """Same fix as get_vehicle_photo_file, for legal documents (bluebook/insurance/tax/transfer
    scans and PDFs). Deliberately unauthenticated with no company scoping: doc_id is an
    unguessable UUID (122 bits of randomness), the same trust model this app already uses for
    password-reset tokens -- knowing the exact id is what grants access, same as a Google Docs
    share link. Not indexed or listed anywhere a stranger could find it.

    A document kept in Supabase Storage sits in a private bucket: the answer is a redirect to a signed link
    that stops working after an hour, never cached."""
    d = await db.legal_documents.find_one({"id": doc_id}, {"_id": 0, "id": 1, "storage_path": 1, "company_id": 1})
    if not d:
        raise HTTPException(404, "Document not found")
    await portal_bridge.enforce_feature(request.url.path, d.get("company_id"))
    if d.get("storage_path") and media_storage.enabled():
        url = await media_storage.signed_url(media_storage.DOC_BUCKET, d["storage_path"])
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
    content, content_type = await _get_doc_bytes({"id": doc_id})
    return Response(content=content, media_type=content_type,
                     headers={"Cache-Control": "public, max-age=31536000, immutable"})

async def _compress_oversized_documents():
    """Background sweep, kicked off once from the startup event (see below) —
    no button, no admin endpoint. Recompresses every legal_document currently
    over DOC_MAX_BYTES (images via _compress_document_image, PDFs via
    _compress_pdf) so old uploads and anything from before this cap existed
    get shrunk down too, not just new ones (which are already capped at
    upload time). Awaits between documents so this never blocks the event
    loop for other requests (the actual compression work runs via asyncio.to_thread,
    not just an inter-item sleep(0)), and is safe to run every startup — anything
    already under the cap, or where compressing wouldn't actually shrink it,
    is skipped, so a repeat run does almost nothing."""
    docs = await db.legal_documents.find({}, {"_id": 0, "id": 1, "size": 1, "storage_path": 1}).to_list(100000)
    oversized_ids = [d["id"] for d in docs if (d.get("size") or 0) > DOC_MAX_BYTES and not d.get("storage_path")]
    if not oversized_ids:
        return
    logger.info(f"Compressing {len(oversized_ids)} oversized legal document(s)...")
    succeeded = 0
    for doc_id in oversized_ids:
        d = await db.legal_documents.find_one({"id": doc_id})
        if not d or not d.get("data"):
            continue
        raw = base64.b64decode(d["data"])
        content_type = d.get("content_type", "")
        try:
            if content_type.startswith("image/"):
                compressed, new_content_type = await _run_isolated(_compress_document_image, raw)
            elif content_type == "application/pdf":
                compressed, new_content_type = await _run_isolated(_compress_pdf, raw), content_type
            else:
                continue
        except Exception:
            logger.warning(f"Failed to compress legal document {doc_id}", exc_info=True)
            continue
        if len(compressed) >= len(raw):
            continue  # didn't actually help — leave the original in place
        await db.legal_documents.update_one(
            {"id": doc_id},
            {"$set": {"data": base64.b64encode(compressed).decode("ascii"),
                      "content_type": new_content_type, "size": len(compressed)}},
        )
        succeeded += 1
        await asyncio.sleep(0)  # yield to the event loop between documents
    logger.info(f"Document compression sweep done: {succeeded}/{len(oversized_ids)} shrunk.")

@api_router.post("/vehicles/{vid}/legal-documents")
async def upload_legal_document(vid: str, file: UploadFile = File(...), doc_type: str = Form("other"), cu: dict = Depends(require("vehicle_media", "create"))):
    v = await db.vehicles.find_one({"id": vid})
    if not v: raise HTTPException(404, "Vehicle not found")
    if doc_type not in DOC_TYPES: doc_type = "other"
    if not _upload_type_ok(file, ALLOWED_DOC_TYPES, DOC_EXTENSIONS):
        raise HTTPException(400, "Only PDF/JPEG/PNG/HEIC allowed for documents.")
    content = await file.read()
    if len(content) > RAW_UPLOAD_MAX:
        raise HTTPException(400, "File too large. Max 25MB.")
    content_type = _resolved_content_type(file)
    if content_type.startswith("image/"):
        try:
            content, content_type = await _run_isolated(_compress_document_image, content)
        except Exception:
            logger.warning(f"Document image compression failed for upload to vehicle {vid}, storing original", exc_info=True)
    elif content_type == "application/pdf":
        try:
            content = await _run_isolated(_compress_pdf, content)
        except Exception:
            logger.warning(f"PDF compression failed for upload to vehicle {vid}, storing original", exc_info=True)
    doc_id = str(uuid.uuid4())
    doc = {
        "id": doc_id, "vehicle_id": vid, "filename": file.filename or f"{doc_id}.pdf",
        "content_type": content_type, "data": base64.b64encode(content).decode("ascii"),
        "doc_type": doc_type, "original_name": file.filename,
        "uploaded_at": datetime.now(timezone.utc).isoformat(), "size": len(content),
        "sort_order": await db.vehicle_photos.count_documents({"vehicle_id": vid}),
    }
    if media_storage.enabled():
        path = media_storage.object_path(v.get("company_id"), vid, doc_id, content_type)
        try:
            await media_storage.upload(media_storage.DOC_BUCKET, path, content, content_type)
            doc.update(storage_path=path, data=None)
        except Exception:
            logger.warning(f"Supabase upload failed for a document of vehicle {vid}, keeping it in the database", exc_info=True)
    await db.legal_documents.insert_one(doc)
    # Update status field
    status_field = f"{doc_type}_status" if doc_type != "other" else None
    if status_field: await db.vehicles.update_one({"id": vid}, {"$set": {status_field: "ok"}})
    return _doc_out(doc)

@api_router.delete("/vehicles/{vid}/legal-documents/{doc_id}")
async def delete_legal_document(vid: str, doc_id: str, cu: dict = Depends(require("vehicle_media", "delete"))):
    d = await db.legal_documents.find_one({"id": doc_id, "vehicle_id": vid}, {"_id": 0, "storage_path": 1})
    r = await db.legal_documents.delete_one({"id": doc_id, "vehicle_id": vid})
    if r.deleted_count == 0: raise HTTPException(404, "Document not found")
    if d and d.get("storage_path") and media_storage.enabled():
        await media_storage.remove(media_storage.DOC_BUCKET, d["storage_path"])
    _evict_doc_cache(doc_id)
    return {"message": "Document deleted"}

@api_router.get("/admin/storage-usage")
async def storage_usage(cu: dict = Depends(admin_only)):
    """Aggregates storage used by uploaded vehicle photos and legal documents —
    the only two collections holding binary file data (base64 in Mongo, not disk).
    `bytes` here is the decoded file size recorded at upload time; the base64 text
    actually stored is ~33% larger than that on top."""
    photos, docs = await asyncio.gather(  # independent reads, asked at the same time
        db.vehicle_photos.find({}, {"_id": 0, "vehicle_id": 1, "size": 1}).to_list(100000),
        db.legal_documents.find({}, {"_id": 0, "vehicle_id": 1, "size": 1}).to_list(100000),
    )
    photos_bytes = sum(p.get("size", 0) or 0 for p in photos)
    docs_bytes = sum(d.get("size", 0) or 0 for d in docs)

    by_vehicle = {}
    for item in photos + docs:
        vid = item.get("vehicle_id")
        by_vehicle[vid] = by_vehicle.get(vid, 0) + (item.get("size", 0) or 0)

    top = sorted(by_vehicle.items(), key=lambda kv: kv[1], reverse=True)[:10]
    top_vehicles = []
    # the ten vehicles' names in one read (one read for each of them, one after another, before)
    named = {v["id"]: v for v in await db.vehicles.find({"id": {"$in": [vid for vid, _ in top if vid]}},
                                                         {"_id": 0, "id": 1, "brand": 1, "model": 1, "registration_number": 1}).to_list(50)}
    for vid, size in top:
        v = named.get(vid)
        label = f"{v['brand']} {v['model']}" if v else "Unknown vehicle"
        if v and v.get("registration_number"): label += f" ({v['registration_number']})"
        top_vehicles.append({"vehicle_id": vid, "label": label, "bytes": size})

    return {
        "photos": {"count": len(photos), "bytes": photos_bytes},
        "documents": {"count": len(docs), "bytes": docs_bytes},
        "total_bytes": photos_bytes + docs_bytes,
        "top_vehicles": top_vehicles,
    }

# ══════════════════════════════════════════════════════════════════════
# ── SPARE PARTS ───────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════
class SetComponentIn(BaseModel):
    name: str
    stock: int = 0  # independently tracked, decremented when this specific item (not the whole set) is used/sold
    rate: float = 0  # this item's own price; sum across all components must not exceed the set's own unit_cost

class SparePartCreate(BaseModel):
    name: str
    category: str = "General"
    brand_compatibility: Optional[str] = None
    part_number: Optional[str] = None
    quantity: int = 0
    unit_cost: float = 0  # net cost, i.e. before vat_rate is applied
    vat_rate: Optional[float] = None  # e.g. 13 for 13% — applied server-side so unit_cost is always saved VAT-inclusive
    selling_price: Optional[float] = None
    vendor_id: Optional[str] = None
    bill_no: Optional[str] = None
    entry_date: Optional[str] = None
    supplier: Optional[str] = None  # kept for backward compat
    min_stock_alert: int = 2
    location: Optional[str] = None
    notes: Optional[str] = None
    is_kit: bool = False
    stock_type: str = "singular"  # "singular" | "set" | "kit" — purely descriptive label; is_kit still drives all BOM/breakdown logic below and is only true for "kit"
    # "Set" components are a lightweight named stock count (e.g. individual stickers in a sticker
    # set) — unlike kit components they aren't links to other spare_parts rows, so they're stored
    # inline here rather than through the kit_components collection/API. This still lets a single
    # item be used/sold out of the set without touching the set's own (whole-set) `quantity`.
    set_components: List[SetComponentIn] = []

class SparePartUpdate(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    brand_compatibility: Optional[str] = None
    part_number: Optional[str] = None
    quantity: Optional[int] = None
    unit_cost: Optional[float] = None
    selling_price: Optional[float] = None
    vendor_id: Optional[str] = None
    bill_no: Optional[str] = None
    entry_date: Optional[str] = None
    supplier: Optional[str] = None
    min_stock_alert: Optional[int] = None
    location: Optional[str] = None
    notes: Optional[str] = None
    is_kit: Optional[bool] = None
    stock_type: Optional[str] = None
    set_components: Optional[List[SetComponentIn]] = None

class KitComponentIn(BaseModel):
    component_part_id: str
    qty_per_kit: int

class KitComponentsUpdate(BaseModel):
    components: List[KitComponentIn]

class BreakKitRequest(BaseModel):
    quantity: int = 1

@api_router.get("/spare-parts")
async def get_spare_parts(category: Optional[str] = None, low_stock: Optional[bool] = None, cu: dict = Depends(require("spare_parts", "view"))):
    query = {}
    if category: query["category"] = category
    parts = await db.spare_parts.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)
    if low_stock: parts = [p for p in parts if p.get("quantity", 0) <= p.get("min_stock_alert", 2)]
    # Batch-fetch vendor names
    vendor_ids = {p["vendor_id"] for p in parts if p.get("vendor_id")}
    vendor_map = {}
    if vendor_ids:
        vdocs = await db.vendors.find({"id": {"$in": list(vendor_ids)}}, {"_id": 0, "id": 1, "name": 1}).to_list(200)
        vendor_map = {v["id"]: v["name"] for v in vdocs}
    for p in parts:
        p["total_value"] = p.get("quantity", 0) * p.get("unit_cost", 0)
        p["low_stock"] = p.get("quantity", 0) <= p.get("min_stock_alert", 2)
        p["margin"] = round(((p.get("selling_price", 0) - p.get("unit_cost", 0)) / p.get("unit_cost", 1)) * 100, 1) if p.get("selling_price") and p.get("unit_cost") else None
        p["vendor_name"] = vendor_map.get(p.get("vendor_id", ""))
    return parts

def _check_set_component_rates(unit_cost: float, set_components: list):
    if not set_components: return
    total = round(sum(c.get("rate", 0) for c in set_components), 2)
    if total > unit_cost:
        raise HTTPException(400, f"Component rates add up to NPR {total}, which is more than the set's own rate (NPR {unit_cost})")

def _apply_vat(unit_cost: float, vat_rate: Optional[float]) -> float:
    if not vat_rate:
        return unit_cost
    return round(unit_cost * (1 + vat_rate / 100), 2)

@api_router.post("/spare-parts")
async def create_spare_part(part: SparePartCreate, cu: dict = Depends(require("spare_parts", "create"))):
    doc = {"id": str(uuid.uuid4()), **part.dict(), "created_at": datetime.now(timezone.utc).isoformat()}
    doc["unit_cost"] = _apply_vat(doc.get("unit_cost", 0), doc.pop("vat_rate", None))
    _check_set_component_rates(doc.get("unit_cost", 0), doc.get("set_components", []))
    if not doc.get("entry_date"): doc["entry_date"] = datetime.now(timezone.utc).date().isoformat()
    await db.spare_parts.insert_one(doc)
    doc.pop("_id", None)
    return doc

@api_router.put("/spare-parts/{pid}")
async def update_spare_part(pid: str, part: SparePartUpdate, cu: dict = Depends(require("spare_parts", "edit"))):
    upd = {k: v for k, v in part.dict().items() if v is not None}
    if not upd: raise HTTPException(400, "No fields to update")
    if "set_components" in upd or "unit_cost" in upd:
        existing = await db.spare_parts.find_one({"id": pid}, {"_id": 0, "unit_cost": 1, "set_components": 1})
        if not existing: raise HTTPException(404, "Not found")
        _check_set_component_rates(
            upd.get("unit_cost", existing.get("unit_cost", 0)),
            upd.get("set_components", existing.get("set_components", [])),
        )
    upd["updated_at"] = datetime.now(timezone.utc).isoformat()
    r = await db.spare_parts.update_one({"id": pid}, {"$set": upd})
    if r.matched_count == 0: raise HTTPException(404, "Not found")
    doc = await db.spare_parts.find_one({"id": pid}, {"_id": 0})
    return doc

@api_router.delete("/spare-parts/{pid}")
async def delete_spare_part(pid: str, cu: dict = Depends(require("spare_parts", "delete"))):
    r = await db.spare_parts.delete_one({"id": pid})
    if r.deleted_count == 0: raise HTTPException(404, "Not found")
    await db.kit_components.delete_many({"$or": [{"kit_part_id": pid}, {"component_part_id": pid}]})
    return {"message": "Deleted"}

@api_router.post("/spare-parts/{pid}/adjust-stock")
async def adjust_spare_stock(pid: str, req: dict, cu: dict = Depends(require("spare_parts", "edit"))):
    delta = req.get("delta", 0)
    p = await db.spare_parts.find_one({"id": pid}, {"_id": 0, "quantity": 1})
    if not p: raise HTTPException(404, "Not found")
    new_qty = max(0, p.get("quantity", 0) + int(delta))
    await db.spare_parts.update_one({"id": pid}, {"$set": {"quantity": new_qty}})
    return {"quantity": new_qty}

@api_router.post("/spare-parts/{pid}/stock-out")
async def stock_out_part(pid: str, req: PartStockOut, cu: dict = Depends(require("spare_parts", "edit"))):
    p = await db.spare_parts.find_one({"id": pid}, {"_id": 0})
    if not p: raise HTTPException(404, "Not found")
    if req.quantity <= 0: raise HTTPException(400, "Quantity must be positive")
    # Atomic conditional decrement (see break_kit for why) instead of the old
    # find-then-set, so two simultaneous stock-outs can't both pass the check.
    updated = await db.spare_parts.find_one_and_update(
        {"id": pid, "quantity": {"$gte": req.quantity}},
        {"$inc": {"quantity": -req.quantity}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(400, f"Insufficient stock. Available: {p.get('quantity', 0)}")
    new_qty = updated["quantity"]
    txn = {
        "id": str(uuid.uuid4()), "part_id": pid, "part_name": p.get("name"),
        "type": "out", "quantity": req.quantity, "reason": req.reason,
        "date": req.date or datetime.now(timezone.utc).isoformat()[:10],
        "job_id": req.job_id, "notes": req.notes,
        "created_by": cu.get("username"), "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.part_transactions.insert_one(txn)
    txn.pop("_id", None)
    return {"quantity": new_qty, "transaction": txn}

class SetComponentStockOut(BaseModel):
    component_name: str
    quantity: int
    reason: str
    date: Optional[str] = None
    job_id: Optional[str] = None
    notes: Optional[str] = None

@api_router.post("/spare-parts/{pid}/set-components/stock-out")
async def stock_out_set_component(pid: str, req: SetComponentStockOut, cu: dict = Depends(require("spare_parts", "edit"))):
    """Deducts from a single named item inside a Set's component checklist, independently of
    the set's own (whole-set) `quantity` — lets one sticker/item be used without touching the
    count of complete sets on hand."""
    p = await db.spare_parts.find_one({"id": pid}, {"_id": 0})
    if not p: raise HTTPException(404, "Not found")
    if req.quantity <= 0: raise HTTPException(400, "Quantity must be positive")
    comp = next((c for c in p.get("set_components", []) if c.get("name") == req.component_name), None)
    if not comp: raise HTTPException(404, f"Component '{req.component_name}' not found in this set")
    updated = await db.spare_parts.find_one_and_update(
        {"id": pid, "set_components.name": req.component_name, "set_components.stock": {"$gte": req.quantity}},
        {"$inc": {"set_components.$.stock": -req.quantity}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(400, f"Insufficient stock. Available: {comp.get('stock', 0)}")
    updated_comp = next(c for c in updated["set_components"] if c["name"] == req.component_name)
    txn = {
        "id": str(uuid.uuid4()), "part_id": pid, "part_name": f"{p.get('name')} — {req.component_name}",
        "type": "out", "quantity": req.quantity, "reason": req.reason,
        "date": req.date or datetime.now(timezone.utc).date().isoformat(),
        "job_id": req.job_id, "notes": req.notes,
        "created_by": cu.get("username"), "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.part_transactions.insert_one(txn)
    txn.pop("_id", None)
    return {"component": updated_comp, "transaction": txn}

@api_router.get("/spare-parts/summary")
async def spare_parts_summary(cu: dict = Depends(require("spare_parts", "view"))):
    parts = await db.spare_parts.find({}, {"_id": 0}).to_list(1000)
    total_value = sum(p.get("quantity", 0) * p.get("unit_cost", 0) for p in parts)
    low_stock = [p for p in parts if p.get("quantity", 0) <= p.get("min_stock_alert", 2)]
    categories = list({p.get("category", "General") for p in parts})
    return {"total_parts": len(parts), "total_value": total_value, "low_stock_count": len(low_stock), "categories": categories}

@api_router.get("/spare-parts/{pid}/transactions")
async def get_part_transactions(pid: str, cu: dict = Depends(require("spare_parts", "view"))):
    txns = await db.part_transactions.find({"part_id": pid}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return txns

# ══════════════════════════════════════════════════════════════════════
# ── KITS / BILL OF MATERIALS ──────────────────────────────────────────
# A spare_parts doc with is_kit=True keeps its own `quantity` (sealed kits on
# hand). kit_components maps that kit to the component parts it breaks down
# into, each of which also keeps its own independent `quantity` (loose stock).
# ══════════════════════════════════════════════════════════════════════

@api_router.get("/spare-parts/{pid}/kit-components")
async def get_kit_components(pid: str, cu: dict = Depends(require("spare_parts", "view"))):
    rows = await db.kit_components.find({"kit_part_id": pid}, {"_id": 0}).to_list(200)
    if not rows: return []
    comp_ids = [r["component_part_id"] for r in rows]
    comps = await db.spare_parts.find({"id": {"$in": comp_ids}}, {"_id": 0}).to_list(200)
    comp_map = {c["id"]: c for c in comps}
    out = []
    for r in rows:
        c = comp_map.get(r["component_part_id"], {})
        out.append({**r, "component_name": c.get("name"), "component_quantity": c.get("quantity", 0)})
    return out

@api_router.post("/spare-parts/{pid}/kit-components")
async def set_kit_components(pid: str, body: KitComponentsUpdate, cu: dict = Depends(require("spare_parts", "edit"))):
    kit = await db.spare_parts.find_one({"id": pid}, {"_id": 0})
    if not kit: raise HTTPException(404, "Kit part not found")
    comp_ids = [c.component_part_id for c in body.components]
    if pid in comp_ids: raise HTTPException(400, "A kit cannot contain itself")
    if len(comp_ids) != len(set(comp_ids)): raise HTTPException(400, "Duplicate component in kit")
    if comp_ids:
        comps = await db.spare_parts.find({"id": {"$in": comp_ids}}, {"_id": 0}).to_list(200)
        comp_map = {c["id"]: c for c in comps}
        for c_id in comp_ids:
            c = comp_map.get(c_id)
            if not c: raise HTTPException(400, f"Component part {c_id} not found")
            if c.get("is_kit"): raise HTTPException(400, f"{c.get('name')} is itself a kit — nested kits aren't supported")
    await db.kit_components.delete_many({"kit_part_id": pid})
    if body.components:
        now = datetime.now(timezone.utc).isoformat()
        docs = [{"id": str(uuid.uuid4()), "kit_part_id": pid, "component_part_id": c.component_part_id,
                 "qty_per_kit": c.qty_per_kit, "created_by": cu.get("username"), "created_at": now}
                for c in body.components]
        await db.kit_components.insert_many(docs)
    await db.spare_parts.update_one({"id": pid}, {"$set": {"is_kit": bool(body.components)}})
    return await get_kit_components(pid, cu)

@api_router.get("/spare-parts/{pid}/containing-kits")
async def get_containing_kits(pid: str, cu: dict = Depends(require("spare_parts", "view"))):
    """Reverse lookup: which kits (if any) this part is a component of, with each
    kit's current sealed-stock — used to offer 'break a kit' when loose stock runs out."""
    rows = await db.kit_components.find({"component_part_id": pid}, {"_id": 0}).to_list(200)
    if not rows: return []
    kit_ids = list({r["kit_part_id"] for r in rows})
    kits = await db.spare_parts.find({"id": {"$in": kit_ids}}, {"_id": 0}).to_list(200)
    kit_map = {k["id"]: k for k in kits}
    out = []
    for r in rows:
        k = kit_map.get(r["kit_part_id"])
        if not k: continue
        out.append({"kit_part_id": k["id"], "kit_name": k.get("name"), "kit_quantity": k.get("quantity", 0), "qty_per_kit": r["qty_per_kit"]})
    return out

@api_router.post("/spare-parts/{pid}/break-kit")
async def break_kit(pid: str, req: BreakKitRequest, cu: dict = Depends(require("spare_parts", "edit"))):
    if req.quantity <= 0: raise HTTPException(400, "Quantity must be positive")
    kit = await db.spare_parts.find_one({"id": pid}, {"_id": 0})
    if not kit: raise HTTPException(404, "Not found")
    components = await db.kit_components.find({"kit_part_id": pid}, {"_id": 0}).to_list(200)
    if not components: raise HTTPException(400, "This part has no kit components defined")

    # Atomic conditional decrement — the $gte guard blocks the update entirely (rather
    # than clamping to 0) if concurrent breaks/sales already dropped kit stock below
    # what this request needs, closing the race window a plain find-then-update has.
    updated_kit = await db.spare_parts.find_one_and_update(
        {"id": pid, "quantity": {"$gte": req.quantity}},
        {"$inc": {"quantity": -req.quantity}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated_kit:
        raise HTTPException(400, f"Insufficient kit stock. Available: {kit.get('quantity', 0)}")

    now_iso = datetime.now(timezone.utc).isoformat()
    txns = [{
        "id": str(uuid.uuid4()), "part_id": pid, "part_name": kit.get("name"),
        "type": "out", "quantity": req.quantity, "reason": "Kit Broken",
        "date": now_iso[:10], "job_id": None,
        "notes": f"Broken into {len(components)} component part(s)",
        "created_by": cu.get("username"), "created_at": now_iso,
    }]
    for comp in components:
        add_qty = comp["qty_per_kit"] * req.quantity
        comp_doc = await db.spare_parts.find_one_and_update(
            {"id": comp["component_part_id"]},
            {"$inc": {"quantity": add_qty}},
            return_document=ReturnDocument.AFTER,
        )
        if not comp_doc: continue
        txns.append({
            "id": str(uuid.uuid4()), "part_id": comp["component_part_id"], "part_name": comp_doc.get("name"),
            "type": "in", "quantity": add_qty, "reason": "From Broken Kit",
            "date": now_iso[:10], "job_id": None,
            "notes": f"From breaking {req.quantity}x {kit.get('name')}",
            "created_by": cu.get("username"), "created_at": now_iso,
        })
    await db.part_transactions.insert_many(txns)
    for t in txns: t.pop("_id", None)
    return {"kit_quantity": updated_kit["quantity"], "components_updated": len(components), "transactions": txns}

# ══════════════════════════════════════════════════════════════════════
# ── WEBSITE SYNC (hamroauto.com.np) ───────────────────────────────────
# ══════════════════════════════════════════════════════════════════════
@api_router.get("/sync/export")
async def export_for_website(request: Request, cu: dict = Depends(admin_only)):
    """Export available inventory in a listing format an external storefront can consume
    (originally built for hamroauto.com.np's site, but the shape/fields aren't specific to
    any one tenant -- "contact"/"source" below reflect whichever company is calling this,
    not a hardcoded business)."""
    settings = await db.settings.find_one({}, {"_id": 0}) or {}
    business_name = settings.get("business_name") or "Auto Stock Manager"
    contact_parts = [p for p in [business_name, settings.get("address"), settings.get("contact_phone")] if p]
    contact = " · ".join(contact_parts)
    source = re.sub(r"[^a-z0-9]+", "_", business_name.lower()).strip("_") or "auto_stock_manager"
    vehicles = await db.vehicles.find(STOREFRONT_LISTED, {"_id": 0}).to_list(200)
    vehicle_ids = [v["id"] for v in vehicles]
    photos_by_vehicle: dict = {}
    if vehicle_ids:
        all_photos = await db.vehicle_photos.find({"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0}).sort(PHOTO_ORDER).to_list(5000)
        for p in all_photos:
            photos_by_vehicle.setdefault(p["vehicle_id"], []).append(p)
    listings = []
    for v in vehicles:
        photos = photos_by_vehicle.get(v["id"], [])
        listings.append({
            "title": f"{v.get('brand')} {v.get('model')} {v.get('year')}",
            "brand": v.get("brand"), "model": v.get("model"), "year": v.get("year"),
            "price": v.get("selling_price"), "engine_cc": v.get("engine_cc"),
            "fuel_type": v.get("fuel_type"), "ownership": v.get("ownership_number"),
            "color": v.get("color"), "condition": v.get("condition"),
            "km_run": v.get("kilometer_run"), "registration": v.get("registration_number"),
            "notes": v.get("notes"),
            "docs": {
                "bluebook": v.get("bluebook_status"), "insurance": v.get("insurance_status"),
                "tax": v.get("tax_clearance_status"), "transfer": v.get("transfer_status"),
            },
            "photos": [_public_photo_url(request, v["id"], p["id"], p["storage_path"]) if p.get("storage_path") and media_storage.enabled()
                       else f"data:{p['content_type']};base64,{p['data']}" for p in photos],
            "contact": contact,
            "source": source,
            "exported_at": datetime.now(timezone.utc).isoformat(),
        })
    return {"count": len(listings), "listings": listings, "exported_at": datetime.now(timezone.utc).isoformat()}

@api_router.post("/sync/push")
async def push_to_website(cu: dict = Depends(admin_only)):
    """Simulate push to hamroauto.com.np — in production connect to their API."""
    vehicles = await db.vehicles.find({"status": "available"}, {"_id": 0}).to_list(200)
    sync_log = {"pushed_at": datetime.now(timezone.utc).isoformat(), "count": len(vehicles),
                "status": "exported", "message": f"Ready to sync {len(vehicles)} vehicles to hamroauto.com.np"}
    await db.sync_logs.insert_one({**sync_log, "id": str(uuid.uuid4())})
    sync_log.pop("_id", None)
    return sync_log

# ══════════════════════════════════════════════════════════════════════
# ── PUBLIC SHOP API (no auth — safe for an external storefront site) ──
# Available AND priced — an Available vehicle with no selling price would otherwise show
# up on the storefront as "NPR 0".
STOREFRONT_LISTED = {"status": "available", "selling_price": {"$gt": 0}}
# What the public site actually shows: available vehicles plus Reserved ones (booked by a
# customer but not yet sold), the latter flagged so the storefront can badge them instead of
# the vehicle silently vanishing and then reappearing if the booking falls through.
STOREFRONT_VISIBLE = {"status": {"$in": ["available", "reserved"]}, "selling_price": {"$gt": 0}}
# Read-only. Only ever returns the explicit allowlist below — never spread
# a raw vehicle dict here. Fields intentionally EXCLUDED as internal/
# sensitive: purchase_price, accessories_cost, minimum_selling_price,
# vendor_id, purchase_from, purchase_source, chassis_number, engine_number,
# customer_id, salesperson_id/name, discount, notes, created_by/at.
# ══════════════════════════════════════════════════════════════════════
def _public_vehicle_fields(v: dict) -> dict:
    return {
        "id": v.get("id"),
        "title": f"{v.get('brand', '')} {v.get('model', '')} {v.get('year', '')}".strip(),
        "brand": v.get("brand"),
        "model": v.get("model"),
        "variant": v.get("variant"),
        "type": v.get("vehicle_type", "bike"),
        "year": v.get("year"),
        "engine_cc": v.get("engine_cc"),
        "fuel_type": v.get("fuel_type"),
        "ownership_number": v.get("ownership_number"),
        "kilometer_run": v.get("kilometer_run"),
        "condition": v.get("condition"),
        "condition_rating": v.get("condition_rating"),
        "color": v.get("color"),
        "registration_number": v.get("registration_number"),
        "price": v.get("selling_price"),
        "status": "reserved" if v.get("status") == "reserved" else "available",
        "is_reserved": v.get("status") == "reserved",
        "created_at": v.get("created_at"),
    }

def _public_photo_url(request: Request, vid: str, photo_id: str, storage_path: Optional[str] = None) -> str:  # storage_path counts only when Storage is switched on here
    """Builds an absolute URL from the client-facing scheme/host, not request.base_url —
    that reflects whatever uvicorn itself saw, which is plain http behind an
    nginx/Caddy TLS-terminating reverse proxy (the typical VPS setup) unless
    X-Forwarded-Proto is both sent by the proxy and trusted by uvicorn's
    --forwarded-allow-ips. Get that wrong and every photo URL silently becomes
    http:// on an https:// site, which browsers and next/image's remotePatterns
    block outright. Reading the headers directly sidesteps needing that trust
    config to be right — safe here since this only affects a display URL, not a
    security decision.

    A photo kept in Supabase Storage gets its CDN address instead, so the storefront loads it without
    touching this server at all."""
    if storage_path and media_storage.enabled() and PHOTO_LINKS == "cdn":
        return media_storage.public_url(media_storage.PHOTO_BUCKET, storage_path)
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{scheme}://{host}/api/public/vehicles/{vid}/photos/{photo_id}"

_default_company_id_cache: Optional[str] = None

async def _default_company_id() -> Optional[str]:
    global _default_company_id_cache
    if _default_company_id_cache is None:
        c = await db.companies.find_one({}, {"_id": 0, "id": 1}, sort=[("created_at", 1)])
        _default_company_id_cache = c["id"] if c else None
    return _default_company_id_cache

async def _scope_to_default_company(request: Request):
    """FastAPI dependency for the /public/* routes below. They're unauthenticated (no
    get_current_user, so current_company_id never gets set by a JWT) but the storefront
    (hamroauto.com.np) is one specific business's public site -- without this, every
    company that ever signs up via /auth/signup would have its inventory mixed into that
    one public storefront. Scopes to whichever company was created first (the original,
    pre-multi-tenant business) rather than building a whole public-storefront-per-company
    routing scheme, which nothing has asked for yet."""
    current_company_id.set(await _default_company_id())
    await portal_bridge.enforce_feature(request.url.path, current_company_id.get())

@api_router.get("/public/vehicles", dependencies=[Depends(_scope_to_default_company)])
async def public_list_vehicles(request: Request):
    """Public, unauthenticated listing of available (and recently sold) vehicles for an external shop frontend.
    Returns one cover photo URL per vehicle (the first uploaded) to keep the payload light —
    use /public/vehicles/{id} for the full photo gallery of a single vehicle."""
    vehicles = await db.vehicles.find(STOREFRONT_VISIBLE, {"_id": 0}).sort("created_at", -1).to_list(200)
    sold = storefront_sold.sold_filter()          # recently sold: listed after the available ones, marked sold
    if sold:
        vehicles += await db.vehicles.find(sold, {"_id": 0}).sort("sold_date", -1).to_list(100)
    vehicle_ids = [v["id"] for v in vehicles]
    # One batched fetch (id/vehicle_id/uploaded_at only — never the base64 `data`) instead of
    # a per-vehicle find_one, then keep the earliest photo per vehicle as its cover.
    all_photos = (
        await db.vehicle_photos.find(
            {"vehicle_id": {"$in": vehicle_ids}}, {"_id": 0, "id": 1, "vehicle_id": 1, "uploaded_at": 1, "storage_path": 1}
        ).sort(PHOTO_ORDER).to_list(20000)
        if vehicle_ids else []
    )
    cover_by_vehicle = {}
    for p in all_photos:
        cover_by_vehicle.setdefault(p["vehicle_id"], p)  # sorted ascending, so first seen = earliest
    # How often each vehicle's page was opened in the last 30 days (from the storefront's visit
    # beacon, the same data as the admin Visits page). The storefront ranks its "most popular" rail
    # by this. Read-only, and a failure here must never break the public listing.
    views = {}
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        rows = await db.page_views.find(
            {"path": {"$in": [f"/inventory/{i}" for i in vehicle_ids]}, "created_at": {"$gte": since}},
            {"_id": 0, "path": 1}).to_list(200000) if vehicle_ids else []
        for r in rows:
            vid_ = r["path"].rsplit("/", 1)[-1]
            views[vid_] = views.get(vid_, 0) + 1
    except Exception:
        logger.warning("Could not count vehicle views for the public listing", exc_info=True)
    out = []
    for v in vehicles:
        item = storefront_sold.as_public(_public_vehicle_fields(v), v)
        item["view_count"] = views.get(v["id"], 0)
        cover = cover_by_vehicle.get(v["id"])
        item["cover_photo"] = _public_photo_url(request, v["id"], cover["id"], cover.get("storage_path")) if cover else None
        item["image_urls"] = [item["cover_photo"]] if cover else []
        out.append(item)
    return {"count": len(out), "vehicles": out}

@api_router.get("/public/vehicles/{vid}", dependencies=[Depends(_scope_to_default_company)])
async def public_get_vehicle(vid: str, request: Request):
    """Public, unauthenticated single-vehicle detail with the full photo gallery."""
    v = await db.vehicles.find_one({"id": vid, **STOREFRONT_VISIBLE}, {"_id": 0})
    sold = storefront_sold.sold_filter()
    if not v and sold:
        v = await db.vehicles.find_one({"id": vid, **sold}, {"_id": 0})
    if not v: raise HTTPException(404, "Vehicle not found or not available")
    item = storefront_sold.as_public(_public_vehicle_fields(v), v)
    # Never the base64 `data`: only what the links are made from.
    photos = await db.vehicle_photos.find({"vehicle_id": vid}, {"_id": 0, "id": 1, "storage_path": 1, "sort_order": 1, "uploaded_at": 1}).sort(PHOTO_ORDER).to_list(50)
    item["image_urls"] = [_public_photo_url(request, vid, p["id"], p.get("storage_path")) for p in photos]
    item["photos"] = item["image_urls"]  # kept for backwards compatibility with earlier consumers
    return item

@api_router.get("/public/vehicles/{vid}/photos/{photo_id}", dependencies=[Depends(_scope_to_default_company)])
async def public_get_photo(vid: str, photo_id: str):
    """Serves a single vehicle photo as a real image response (not JSON) — this gives
    hamroauto.com.np (or any consumer) a stable HTTPS URL per photo, so it can be added
    to an image-CDN allowlist (e.g. Next.js next/image remotePatterns) instead of having
    to handle inline base64 data URIs. Shares its cache (see _get_photo_bytes) with
    get_vehicle_photo_file above — same underlying bytes, just reached via a route that's
    additionally scoped to the storefront's one default company rather than any tenant's."""
    redirect = await _photo_redirect({"id": photo_id, "vehicle_id": vid})
    if redirect:
        return redirect
    content, content_type = await _get_photo_bytes({"id": photo_id, "vehicle_id": vid})
    return Response(
        content=content, media_type=content_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )

@api_router.get("/public/settings", dependencies=[Depends(_scope_to_default_company)])
async def public_get_settings():
    """Public, unauthenticated site branding/contact info for the storefront."""
    s = await db.settings.find_one({}, {"_id": 0, "id": 0})
    return s or {}

async def _scope_to_site(site_key: str):
    """For /public/visit/{site_key}: the company that owns this key (Settings > Website). The key only says whose visits these
    are; it is public, like the page it sits on."""
    row = await db.settings.find_one({"site_key": site_key}, {"_id": 0, "company_id": 1}) if re.fullmatch(r"[A-Za-z0-9]{16,40}", site_key) else None
    if not row:
        raise HTTPException(404, "Not found")
    current_company_id.set(row["company_id"])

@api_router.post("/public/visit", dependencies=[Depends(_scope_to_default_company)])
@limiter.limit("120/minute")
async def public_record_visit(request: Request):
    return await _record_visit(request, "hamroauto.com.np")

async def _scope_to_env_shop():
    if not shop_sync.company_id():
        raise HTTPException(404, "Not found")
    current_company_id.set(shop_sync.company_id())

@api_router.post("/public/shop/visit", dependencies=[Depends(_scope_to_env_shop)])
@limiter.limit("120/minute")
async def public_record_shop_visit(request: Request):
    """Kept for the first shop's already-installed tracker (it posts here). New sites use /public/visit/{site_key}."""
    host = urlparse((await _company_site())["site_url"]).hostname or ""
    return await _record_visit(request, host.removeprefix("www.") or "-")

@api_router.post("/public/visit/{site_key}", dependencies=[Depends(_scope_to_site)])
@limiter.limit("120/minute")
async def public_record_site_visit(request: Request, site_key: str):
    host = urlparse((await _company_site())["site_url"]).hostname or ""
    return await _record_visit(request, host.removeprefix("www.") or "-")

_TRACKER_JS = """(function () {
  if (navigator.webdriver) return;
  var id = null;
  try { id = localStorage.getItem('vid'); if (!id) { id = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : String(Date.now()) + '-' + Math.random().toString(16).slice(2); localStorage.setItem('vid', id); } }
  catch (e) { id = String(Date.now()) + '-' + Math.random().toString(16).slice(2); }
  var path = location.pathname, pid = new URLSearchParams(location.search).get('id');
  if (pid && /^[0-9]+$/.test(pid)) path += '/' + pid; // product.php?id=29 is reported as /product.php/29, so Visits can rank products
  var url = '__URL__', body = JSON.stringify({ visitor_id: id, path: path, referrer: document.referrer });
  try { if (!navigator.sendBeacon(url, body)) throw 0; } catch (e) { fetch(url, { method: 'POST', body: body, keepalive: true, headers: { 'Content-Type': 'text/plain' } }).catch(function () {}); }
})();
"""

@api_router.get("/public/tracker/{site_key_js}")
async def public_tracker_js(request: Request, site_key_js: str):
    """The visit tracker for a company's website: <script src=".../api/public/tracker/<site key>.js" defer></script> on its pages."""
    key = site_key_js.removesuffix(".js")
    if not re.fullmatch(r"[A-Za-z0-9]{16,40}", key) or not await db.settings.find_one({"site_key": key}, {"_id": 0, "id": 1}):
        raise HTTPException(404, "Not found")
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return Response(_TRACKER_JS.replace("__URL__", f"{scheme}://{host}/api/public/visit/{key}"), media_type="application/javascript",
                    headers={"Cache-Control": "public, max-age=3600"})

async def _record_visit(request: Request, own_host: str):
    try:  # navigator.sendBeacon posts text/plain, so don't insist on a JSON content type
        body = json.loads((await request.body()) or b"{}")
    except Exception:
        body = {}
    if not isinstance(body, dict): body = {}
    visitor = re.sub(r"[^A-Za-z0-9-]", "", str(body.get("visitor_id") or ""))[:64]
    path = (str(body.get("path") or "/").split("?")[0].split("#")[0] or "/")[:300]
    if not visitor: return {"ok": False}
    ref_host = (urlparse(str(body.get("referrer") or "")).hostname or "").lower().removeprefix("www.")[:100]
    if ref_host.endswith(own_host): ref_host = ""  # internal navigation isn't a source
    # A signed-in visitor's email rides along, but only one that really is a registered account is kept (the beacon is public).
    email = _lead_email(body.get("email"))
    if email and not await db.leads.find_one({"type": "signup", "email": email}, {"_id": 0, "id": 1}): email = None
    await db.page_views.insert_one({
        "id": str(uuid.uuid4()), "visitor_id": visitor, "path": path, "referrer": ref_host, "email": email,
        "device": _visit_device(request.headers.get("user-agent", "")),
        "created_at": datetime.now(timezone.utc).isoformat()})
    return {"ok": True}

@api_router.post("/public/leads", dependencies=[Depends(_scope_to_default_company)])
async def public_create_lead(lead: LeadCreate):
    """Public, unauthenticated — Sell / Exchange / Book Service form submissions
    from the storefront. Reviewed and managed from the admin Leads screen."""
    l = lead.model_dump()
    l["name"], l["phone"] = (l["name"] or "").strip()[:255], (l["phone"] or "").strip()[:50]
    l["email"] = _lead_email(l.get("email"))
    l["address"] = (l.get("address") or "").strip()[:500] or None
    if l["type"] == "signup" and l["email"]:
        # A registered account. The website sends it the moment someone signs in with Google (no phone yet), then again
        # when they add their number: both land on one entry. A number is only ever filled in, never overwritten, since
        # this endpoint is public; a changed number later becomes its own entry, as before.
        async with _signup_lead_lock:
            mine = await db.leads.find_one({"type": "signup", "email": l["email"]}, {"_id": 0})
            if mine and not l["phone"]: return mine  # signed in again
            if mine and not mine.get("phone"):
                patch = {"phone": l["phone"], "name": l["name"] or mine.get("name"), "message": l.get("message") or mine.get("message")}
                await db.leads.update_one({"id": mine["id"]}, {"$set": patch})
                return {**mine, **patch}
            return await _insert_lead(l)
    return await _insert_lead(l)

_signup_lead_lock = asyncio.Lock()

async def _insert_lead(l: dict) -> dict:
    l["id"] = str(uuid.uuid4())
    l["status"] = "new"
    l["created_at"] = datetime.now(timezone.utc).isoformat()
    await db.leads.insert_one(l)
    l.pop("_id", None)
    if media_storage.enabled() and any(isinstance(x, str) and x.startswith("data:image") for x in (l.get("images") or [])):
        _spawn(_move_lead_images_to_storage(l["id"]))   # the lead is saved first; its photos follow into Storage a moment later
    return l

# Photos a customer attaches to a Sell / Exchange form arrive as text (data:image/jpeg;base64,...) and used to stay inside the leads
# table, which made every read of the Leads list (the sidebar used to ask for it every minute) carry megabytes. They are moved to
# Storage, byte for byte, and the lead keeps the address instead. The move is checked (the copy in Storage is read back and compared
# with the original) before the text is replaced, so a photo is never lost; if anything fails the lead keeps the text, and the
# next start tries again.
_DATA_IMAGE = re.compile(r"^data:(image/[A-Za-z0-9.+-]+);base64,(.*)$", re.S)
_lead_images_lock = asyncio.Lock()

async def _move_lead_images_to_storage(lead_id: str) -> int:
    """Moves one lead's attached photos to Storage. Returns how many were moved."""
    if not media_storage.enabled():
        return 0
    async with _lead_images_lock:
        lead = await db.leads.find_one({"id": lead_id}, {"_id": 0, "id": 1, "company_id": 1, "images": 1})
        images = list((lead or {}).get("images") or [])
        moved = 0
        for i, img in enumerate(images):
            m = _DATA_IMAGE.match(img) if isinstance(img, str) else None
            if not m:
                continue   # already an address, or something else: left exactly as it is
            try:
                encoded = m.group(2).strip()
                raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4))
                if not raw:
                    continue
                ctype = m.group(1).lower()
                path = media_storage.object_path(lead.get("company_id"), f"leads-{lead_id}", str(uuid.uuid4()), ctype)
                await media_storage.upload(media_storage.PHOTO_BUCKET, path, raw, ctype)
                if hashlib.sha256(await media_storage.download(media_storage.PHOTO_BUCKET, path)).digest() != hashlib.sha256(raw).digest():
                    raise RuntimeError("the copy in Storage does not match the original")
                images[i] = media_storage.public_url(media_storage.PHOTO_BUCKET, path)
                moved += 1
            except Exception:  # noqa: BLE001 - the text stays in the lead; tried again at the next start
                logger.warning("Could not move photo %d of lead %s to Storage; it stays in the database", i + 1, lead_id, exc_info=True)
        if moved:
            await db.leads.update_one({"id": lead_id}, {"$set": {"images": images}})
            logger.info("Moved %d photo(s) of lead %s to Storage", moved, lead_id)
        return moved

_lead_sweep_started = False

async def _move_all_lead_images():
    """Start-up sweep for the leads that still hold photos as text. LEAD_IMAGES_SWEEP=off turns it off; it stays off for a test schema."""
    global _lead_sweep_started
    mode = os.environ.get("LEAD_IMAGES_SWEEP", "auto").lower()
    if _lead_sweep_started or mode == "off" or (mode == "auto" and os.environ.get("PG_SCHEMA")) or not media_storage.enabled():
        return
    _lead_sweep_started = True
    await asyncio.sleep(float(os.environ.get("LEAD_IMAGES_SWEEP_DELAY", "120")))   # let the app settle after a start
    try:
        leads = await db.leads.find({"images": {"$exists": True}}, {"_id": 0, "id": 1, "images": 1}).to_list(100000)
        todo = [l["id"] for l in leads if any(isinstance(x, str) and x.startswith("data:image") for x in (l.get("images") or []))]
        if not todo:
            return
        logger.info("Moving the photos of %d website lead(s) to Storage...", len(todo))
        moved = 0
        for lead_id in todo:
            moved += await _move_lead_images_to_storage(lead_id)
            await asyncio.sleep(0.2)
        logger.info("Lead photos moved to Storage: %d.", moved)
    except Exception:  # noqa: BLE001
        logger.warning("Moving lead photos to Storage stopped early", exc_info=True)

@api_router.post("/public/leads/click", dependencies=[Depends(_scope_to_default_company)])
@limiter.limit("30/minute")
async def public_lead_click(request: Request):
    """Public -- a storefront visitor tapped a WhatsApp or Call button. The website first asks who they are (name and a
    phone number are required there, address and e-mail are optional) and sends those with the tap, so the lead can be
    answered; it is stored as a lead in the admin Leads screen. Taps from an older website, with no details, are still
    stored (as 'Website visitor', no phone). Posted as text/plain via sendBeacon."""
    try:
        body = json.loads((await request.body()) or b"{}")
    except Exception:
        body = {}
    if not isinstance(body, dict): body = {}
    kind = body.get("type")
    if kind not in ("whatsapp", "call"): return {"ok": False}
    text = lambda k, n: str(body.get(k) or "").strip()[:n]
    name, phone, address, message = text("name", 255), text("phone", 50), text("address", 500), text("message", 500)
    if phone and not crm.valid_phone(phone): return {"ok": False, "error": "phone"}
    # The vehicle whose WhatsApp / Call button it was (the website sends its id); an id that isn't one of ours is dropped.
    vehicle_id = text("vehicle_id", 36)
    if vehicle_id and not await db.vehicles.find_one({"id": vehicle_id}, {"_id": 0, "id": 1}): vehicle_id = ""
    if phone:
        # the same person tapping the same button again within the hour is one lead, not several
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        if await db.leads.find_one({"phone": phone, "type": kind, "message": message, "created_at": {"$gte": cutoff}}, {"_id": 0, "id": 1}):
            return {"ok": True, "duplicate": True}
    await db.leads.insert_one({
        "id": str(uuid.uuid4()), "type": kind, "name": name or "Website visitor", "phone": phone, "email": _lead_email(body.get("email")),
        "address": address or None, "message": message, "vehicle_id": vehicle_id or None, "status": "new",
        "created_at": datetime.now(timezone.utc).isoformat()})
    return {"ok": True}

@api_router.get("/public/offers/dashain", dependencies=[Depends(_scope_to_default_company)])
async def public_dashain_offer():
    """Public, unauthenticated -- what the storefront's Offers tab needs to draw the wheel."""
    return {"review_url": OFFER_REVIEW_URL, "prizes": [p["name"] for p in await _offer_prizes()]}

@api_router.post("/public/offers/dashain/check", dependencies=[Depends(_scope_to_default_company)])
@limiter.limit("20/minute")
async def public_dashain_check(request: Request, req: OfferCodeCheck):
    bike_no = _offer_bike_no(req.code)
    if not bike_no:
        return {"ok": False, "msg": "Please enter the number plate of your bike, e.g. Ba 70 Pa 1234."}
    c = await db.offer_codes.find_one({"code": bike_no}, {"_id": 0})
    return {"ok": True, "used": bool(c and c.get("status") == "USED"), "prize": (c or {}).get("prize") or ""}

@api_router.post("/public/offers/dashain/spin", dependencies=[Depends(_scope_to_default_company)])
@limiter.limit("10/minute")
async def public_dashain_spin(request: Request, req: OfferSpin):
    bike_no = _offer_bike_no(req.code)
    name = req.name.strip()[:100]
    phone = re.sub(r"\s+", "", req.phone)
    if not bike_no:
        return {"ok": False, "msg": "Please enter the number plate of your bike, e.g. Ba 70 Pa 1234."}
    if len(name) < 2:
        return {"ok": False, "msg": "Please enter your name."}
    if not re.fullmatch(r"9\d{9}", phone):
        return {"ok": False, "msg": "Please enter a valid 10-digit mobile number."}
    prizes = await _offer_prizes()

    async def already_won():
        won = (await db.offer_codes.find_one({"code": bike_no}, {"_id": 0}) or {}).get("prize") or ""
        names = [p["name"] for p in prizes]
        return {"ok": True, "already": True, "prize": won, "prize_index": names.index(won) if won in names else 0}

    if await db.offer_codes.find_one({"code": bike_no}, {"_id": 0}):
        return await already_won()

    # Each step is one guarded write (same pattern as the spare-parts stock guard, see
    # sqldb.py), so two phones spinning at once can never share the last gift or one bike. The
    # lock also keeps the spin count steady, so only the 20th (40th, ...) spin gets a big gift.
    async with _offer_spin_lock:
        spins_so_far = await db.offer_codes.count_documents({"status": "USED"})
        pool = _offer_spin_pool(prizes, spins_so_far)
        won = None
        while pool and won is None:
            pick = secrets.SystemRandom().choices(pool, weights=[p["weight"] for p in pool])[0]
            r = await db.offer_prizes.update_one({"id": pick["id"], "stock": {"$gt": 0}}, {"$inc": {"stock": -1}})
            if r.matched_count: won = pick
            else: pool.remove(pick)
        if won is None:
            return {"ok": False, "msg": "Gifts are being restocked. Please ask our staff."}

        now = datetime.now(timezone.utc).isoformat()
        try:
            # The UNIQUE (company_id, code) key makes this the claim: only one spin per bike gets in.
            await db.offer_codes.insert_one({
                "id": str(uuid.uuid4()), "code": bike_no, "status": "USED", "customer_name": name, "phone": phone[:20],
                "prize": won["name"], "created_by": "storefront", "created_at": now, "used_at": now})
        except Exception:
            # Lost a race against another spin of the same bike (or the write failed) -- put the gift back.
            await db.offer_prizes.update_one({"id": won["id"]}, {"$inc": {"stock": 1}})
            if await db.offer_codes.find_one({"code": bike_no}, {"_id": 0}):
                return await already_won()
            logger.error("Could not record Dashain spin for %s", bike_no, exc_info=True)
            return {"ok": False, "msg": "Something went wrong. Please ask our staff."}
    return {"ok": True, "prize": won["name"], "prize_index": prizes.index(won)}

@app.on_event("shutdown")
async def shutdown():
    closing = client.close()  # the Postgres pool closes asynchronously
    if asyncio.iscoroutine(closing):
        await closing
    _compress_pool.shutdown(wait=False, cancel_futures=True)

import finance_books
finance_books.register(api_router, db, require("finance", "manage"))  # Finance page: admin + roles granted "finance"
staff_access.register(api_router, db, admin_only, company_scope, hash_pw_async, {"admin", *ROLE_PERMISSIONS})  # Settings > Staff & Access
portal_sso.register(api_router, db, limiter, _default_company_id, create_token, current_company_id,
                    hash_pw_async)  # POST /auth/sso, off until SSO_* is set
crm.register(api_router, db, require("marketing", "manage"), _sale_revenue)  # CRM tab: admin + roles granted "marketing"

# TEMPORARY - the owner-only tool that moves the data to Supabase without a login on the server. To remove it once the
# move is finished: delete backend/migration_tool.py and tools/run_migration.py, and delete this comment and the two lines below.
import migration_tool
migration_tool.register(api_router, db, get_current_user, logger, lambda: DB_BACKEND)

# Hanuman in the AI Biz Tech Nepal portal: answers each person from only the data their access level allows (hanuman_levels.py)
async def _hanuman_reply(system: str, messages: list) -> str:
    contents = [genai_types.Content(role="model" if m["role"] == "assistant" else "user", parts=[genai_types.Part.from_text(text=m["text"])])
                for m in messages]
    return await _ai_text(system, contents, max_tokens=2048)

hanuman_levels.register(api_router, db, limiter, _default_company_id, current_company_id, finance_summary, _hanuman_reply,
                        MARKDOWN_NOTE, portal_bridge.enforce_feature)

app.include_router(api_router)