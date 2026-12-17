import os, re, sqlite3, hashlib, secrets, json, csv, io, shutil, unicodedata, hmac, time, threading, base64
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path
from functools import wraps
from functools import lru_cache

from flask import Flask, render_template, request, redirect, url_for, session, flash, send_from_directory, jsonify, Response
from markupsafe import Markup, escape
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import smtplib
import urllib.request, urllib.error
from urllib.parse import urlencode, urlsplit
from email.message import EmailMessage
from sgre import evaluate as evaluate_sgre
from career_mlp import predict_profile as predict_mlp_profile

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass


try:
    from pypdf import PdfReader
except Exception:
    PdfReader = None

try:
    from PIL import Image
    import pytesseract
except Exception:
    Image = None
    pytesseract = None

try:
    import pymupdf as fitz  # Current import name; keeps the scanned-PDF renderer on PyMuPDF.
except Exception:
    try: import fitz
    except Exception: fitz = None

try:
    import spacy
    try: NLP = spacy.load(os.environ.get("SPACY_MODEL", "en_core_web_sm"))
    except (OSError, IOError): NLP = None
except Exception:
    spacy = None
    NLP = None

BASE = Path(__file__).resolve().parent
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DB_MODE = os.environ.get("SKILLGRAPH_DB_MODE", "postgres").strip().lower()
if DB_MODE not in {"postgres", "sqlite"}:
    raise RuntimeError("SKILLGRAPH_DB_MODE must be 'postgres' or the explicit local/test option 'sqlite'.")
DB = Path(os.environ.get("SKILLGRAPH_SQLITE_PATH", str(BASE / "skillgraph.db"))).resolve()
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", str(BASE / "uploads"))).expanduser().resolve()
UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
APP_ENV=os.environ.get("APP_ENV","development").lower()
configured_secret=os.environ.get("SKILLGRAPH_SECRET","").strip()
if APP_ENV=="production" and len(configured_secret)<32:
    raise RuntimeError("Set SKILLGRAPH_SECRET to a private random value of at least 32 characters in production.")
app.secret_key = configured_secret or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=APP_ENV=="production",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=12))

# Lightweight per-process throttling for public account endpoints. For multiple
# Render instances, use a shared proxy or Redis-backed rate limiter.
_auth_rate_buckets = defaultdict(deque)
_auth_rate_lock = threading.Lock()
_auth_rate_rules = {"login": (10, 60), "register": (8, 3600), "forgot_password": (5, 3600)}

@app.before_request
def throttle_account_routes():
    rule = _auth_rate_rules.get(request.endpoint or "")
    if app.testing or request.method != "POST" or not rule:
        return None
    limit, window = rule
    key = (request.endpoint, request.remote_addr or "unknown")
    now = time.monotonic()
    with _auth_rate_lock:
        events = _auth_rate_buckets[key]
        while events and now - events[0] >= window:
            events.popleft()
        if len(events) >= limit:
            app.logger.warning("Account endpoint rate limit reached: endpoint=%s", request.endpoint)
            return "Too many attempts. Please wait and try again.", 429, {"Retry-After": str(window)}
        events.append(now)
    return None

def csrf_field():
    token=session.get("_csrf_token")
    if not token:
        token=secrets.token_urlsafe(32); session["_csrf_token"]=token
    return Markup('<input type="hidden" name="csrf_token" value="{}">'.format(escape(token)))

app.jinja_env.globals["csrf_field"]=csrf_field

@app.before_request
def validate_csrf():
    if request.method in {"POST","PUT","PATCH","DELETE"}:
        supplied=request.form.get("csrf_token") or request.headers.get("X-CSRF-Token","")
        expected=session.get("_csrf_token","")
        if not supplied or not expected or not hmac.compare_digest(supplied,expected):
            return jsonify({"error":"Invalid or missing CSRF token."}),400


ALLOWED = {"pdf","png","jpg","jpeg"}
MAX_OCR_PIXELS = 60_000_000

# Production email configuration is read from environment variables.
# Gmail: use an App Password, not your normal account password.
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER)
EMAIL_PROVIDER = os.environ.get("EMAIL_PROVIDER", "smtp").strip().lower()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
RESEND_FROM = os.environ.get("RESEND_FROM", SMTP_FROM).strip()
APP_BASE_URL = os.environ.get("APP_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
DEMO_EMAIL_MODE = os.environ.get("DEMO_EMAIL_MODE", "false").lower() in {"1","true","yes","on"}
TOKEN_HOURS = 24
SKILL_ALIASES = {
    "python":"Python","java":"Java","javascript":"JavaScript","js":"JavaScript",
    "html":"HTML","css":"CSS","react":"React","node":"Node.js","nodejs":"Node.js",
    "sql":"SQL","mysql":"SQL","sqlite":"SQL","git":"Git","github":"Git",
    "flask":"Flask","spring boot":"Spring Boot","spring":"Spring Boot",
    "rest api":"REST APIs","rest":"REST APIs","api":"REST APIs",
    "oop":"OOP","object oriented":"OOP","data structures":"Data Structures","dsa":"Data Structures",
    "excel":"Excel","pandas":"Pandas","numpy":"NumPy","statistics":"Statistics",
    "power bi":"Power BI","powerbi":"Power BI","machine learning":"Machine Learning",
    "data analytics":"Data Analytics","artificial intelligence":"Artificial Intelligence","ai":"Artificial Intelligence",
    "scikit-learn":"Scikit-learn","sklearn":"Scikit-learn","data visualization":"Data Visualization",
    "tensorflow":"TensorFlow","keras":"Keras","docker":"Docker","linux":"Linux",
    "mongodb":"MongoDB","c":"C","c++":"C++","communication":"Communication","leadership":"Leadership",
    "networking":"Networking","cybersecurity":"Security fundamentals","security fundamentals":"Security fundamentals",
    "ci/cd":"CI/CD","accessibility":"Accessibility","testing":"Testing","test automation":"Testing",
    "ui design":"UI design","user research":"User research","prototyping":"Prototyping",
    "documentation":"Documentation","troubleshooting":"Troubleshooting","postgresql":"PostgreSQL",
    "cloud platforms":"Cloud platforms","aws":"Cloud platforms","azure":"Cloud platforms"
}
ROLES = json.loads((BASE / 'career_roles.json').read_text(encoding='utf-8'))
ADZUNA_APP_ID=os.environ.get("ADZUNA_APP_ID","").strip()
ADZUNA_APP_KEY=os.environ.get("ADZUNA_APP_KEY","").strip()

@lru_cache(maxsize=96)
def _fetch_adzuna_jobs(query, location, cache_bucket):
    """Fetch a short-lived cached India job-search result; credentials stay server-side."""
    if not ADZUNA_APP_ID or not ADZUNA_APP_KEY:
        return [], "Live listings are not configured yet. Add ADZUNA_APP_ID and ADZUNA_APP_KEY to the server environment."
    params=urlencode({"app_id":ADZUNA_APP_ID,"app_key":ADZUNA_APP_KEY,"results_per_page":10,
                      "what":query,"where":location,"sort_by":"date","content-type":"application/json"})
    req=urllib.request.Request(f"https://api.adzuna.com/v1/api/jobs/in/search/1?{params}",headers={"Accept":"application/json","User-Agent":"SkillGraphAI/1.0"})
    try:
        with urllib.request.urlopen(req,timeout=8) as response:
            payload=json.loads(response.read().decode("utf-8"))
        jobs=[]
        for item in payload.get("results",[])[:10]:
            target=str(item.get("redirect_url", ""))
            parsed=urlsplit(target)
            host=(parsed.hostname or "").lower()
            valid_host=host in {"adzuna.in","adzuna.co.in"} or host.endswith((".adzuna.in",".adzuna.co.in"))
            if parsed.scheme not in {"http","https"} or not valid_host:
                continue
            company=item.get("company") or {}; area=item.get("location") or {}
            if not isinstance(company,dict): company={}
            if not isinstance(area,dict): area={}
            def salary_value(key):
                try:return max(0.0,float(item.get(key))) if item.get(key) is not None else None
                except (TypeError,ValueError):return None
            jobs.append({"title":str(item.get("title") or "Job listing")[:180],
                         "company":str(company.get("display_name") or "Company not listed")[:120],
                         "location":str(area.get("display_name") or location)[:160],
                         "description":re.sub(r"<[^>]*>"," ",str(item.get("description") or ""))[:600],
                         "url":target,"created":str(item.get("created") or ""),
                         "salary_min":salary_value("salary_min"),"salary_max":salary_value("salary_max"),
                         "salary_predicted":bool(item.get("salary_is_predicted"))})
        return jobs, ""
    except (urllib.error.URLError,TimeoutError,ValueError,KeyError,TypeError,AttributeError,UnicodeError) as exc:
        app.logger.warning("Adzuna job search failed: %s",type(exc).__name__)
        return [], "Live job listings could not be loaded right now. Try again shortly."

class PostgresCursor:
    """Small compatibility layer so the existing parameterized SQLite queries can use PostgreSQL."""
    def __init__(self, cursor, lastrowid=None): self._cursor=cursor; self.lastrowid=lastrowid; self._pending=None
    def fetchone(self):
        if self._pending is not None:
            row=self._pending; self._pending=None; return row
        return self._cursor.fetchone()
    @property
    def rowcount(self): return self._cursor.rowcount
    def fetchall(self):
        rows=self._cursor.fetchall()
        if self._pending is not None: rows=[self._pending]+rows; self._pending=None
        return rows
    def __iter__(self): return iter(self.fetchall())

class PostgresConnection:
    def __init__(self, connection): self._connection=connection
    def execute(self, sql, params=()):
        import re
        statement=sql.strip()
        # Keep the current schema definition source and adapt SQLite's identity syntax.
        statement=re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "BIGSERIAL PRIMARY KEY", statement, flags=re.I)
        statement=re.sub(r"INTEGER\s+PRIMARY\s+KEY", "BIGINT PRIMARY KEY", statement, flags=re.I)
        statement=re.sub(r"ADD\s+COLUMN\s+(?!IF\s+NOT\s+EXISTS)(\w+)", r"ADD COLUMN IF NOT EXISTS \1", statement, flags=re.I)
        statement=statement.replace("?", "%s")
        returns_id=bool(re.match(r"INSERT\s+INTO\s+(users|education|skills|projects|internships|documents|progress|goals|feedback|notifications|activity|email_tokens)\b",statement,re.I)) and "RETURNING" not in statement.upper()
        if returns_id: statement += " RETURNING id"
        cursor=self._connection.cursor()
        cursor.execute(statement, params or ())
        lastrowid=None; pending=None
        if returns_id:
            pending=cursor.fetchone()
            if pending: lastrowid=pending["id"]
        result=PostgresCursor(cursor,lastrowid); result._pending=pending
        return result
    def executescript(self, sql):
        for statement in sql.split(";"):
            if statement.strip(): self.execute(statement)
    def commit(self): self._connection.commit()
    def close(self): self._connection.close()

def db():
    if DB_MODE == "postgres":
        if not DATABASE_URL:
            raise RuntimeError("PostgreSQL is required. Set DATABASE_URL in the project .env file; SQLite fallback is disabled.")
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("PostgreSQL is configured but psycopg is missing. Install requirements.txt.") from exc
        url=DATABASE_URL
        if url.startswith("postgres://"): url="postgresql://"+url[len("postgres://"):]
        try:
            return PostgresConnection(psycopg.connect(url, row_factory=dict_row, connect_timeout=5))
        except Exception as exc:
            # Keep useful driver diagnostics while ensuring credentials are never echoed.
            detail = str(exc).replace(DATABASE_URL, "<DATABASE_URL>")
            if "password=" in detail.lower():
                detail = re.sub(r"(?i)(password\s*=\s*)[^\s]+", r"\1<redacted>", detail)
            raise RuntimeError(f"PostgreSQL connection failed: {detail or type(exc).__name__}. Check DATABASE_URL, database/role access, and SSL settings.") from None
    c=sqlite3.connect(DB); c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON"); return c

def init_db():
    c=db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,email TEXT UNIQUE NOT NULL,password TEXT NOT NULL,role TEXT DEFAULT 'student',created_at TEXT NOT NULL,last_login TEXT,email_verified INTEGER DEFAULT 0,verified_at TEXT);
    CREATE TABLE IF NOT EXISTS profiles(user_id INTEGER PRIMARY KEY,phone TEXT,location TEXT,college TEXT,branch TEXT,year TEXT,cgpa REAL DEFAULT 0,bio TEXT,target_role TEXT,career_interest TEXT,linkedin TEXT,github TEXT,portfolio TEXT,avatar_data TEXT,updated_at TEXT NOT NULL,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS education(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,degree TEXT,institution TEXT,year TEXT,score TEXT,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS skills(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,name TEXT,level INTEGER DEFAULT 50,source TEXT DEFAULT 'manual',FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,title TEXT,description TEXT,tech_stack TEXT,status TEXT DEFAULT 'Completed',link TEXT,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS internships(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,company TEXT,role TEXT,duration TEXT,description TEXT,source_document_id INTEGER,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,original_name TEXT,stored_name TEXT,doc_type TEXT,extracted_text TEXT,extracted_skills TEXT,uploaded_at TEXT,size INTEGER,checksum TEXT,extracted_data TEXT DEFAULT '{}',confirmed_at TEXT,extraction_method TEXT DEFAULT 'none',FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS progress(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,item TEXT,category TEXT,status TEXT DEFAULT 'Not Started',percent INTEGER DEFAULT 0,due_date TEXT,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS goals(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,title TEXT,description TEXT,target_date TEXT,status TEXT DEFAULT 'Active',FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,skill TEXT,rating INTEGER,comment TEXT,created_at TEXT,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,message TEXT,is_read INTEGER DEFAULT 0,created_at TEXT,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,action TEXT,created_at TEXT,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS email_tokens(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,token TEXT UNIQUE NOT NULL,token_type TEXT NOT NULL,expires_at TEXT NOT NULL,used INTEGER DEFAULT 0,created_at TEXT NOT NULL,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS analysis_history(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,target_role TEXT NOT NULL,match_score INTEGER NOT NULL,readiness_score INTEGER NOT NULL,details TEXT NOT NULL,created_at TEXT NOT NULL,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
    """)
    # Migration-safe additions
    for table,col,definition in [
        ("profiles","avatar_data","TEXT"),("skills","source","TEXT DEFAULT 'manual'"),("documents","size","INTEGER DEFAULT 0"),("documents","checksum","TEXT"),
        ("documents","extracted_data","TEXT DEFAULT '{}'"),("documents","confirmed_at","TEXT"),("documents","extraction_method","TEXT DEFAULT 'none'"),
        ("progress","due_date","TEXT"),("users","last_login","TEXT"),("users","email_verified","INTEGER DEFAULT 0"),("users","verified_at","TEXT"),
        ("internships","source_document_id","INTEGER")
    ]:
        if DB_MODE == "postgres":
            c.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {definition}")
        else:
            try: c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
            except sqlite3.OperationalError: pass
    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_documents_user_uploaded ON documents(user_id, uploaded_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_user_checksum ON documents(user_id, checksum) WHERE checksum IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_progress_user ON progress(user_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_activity_user ON activity(user_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_analysis_user ON analysis_history(user_id, id)",
    ):
        c.execute(statement)
    c.commit()
    # Optional admin bootstrap; never create an account with a public hard-coded password.
    admin_email=os.environ.get("SKILLGRAPH_ADMIN_EMAIL", "").strip().lower()
    admin_password=os.environ.get("SKILLGRAPH_ADMIN_PASSWORD", "")
    if admin_email and admin_password and not c.execute("SELECT id FROM users WHERE email=?",(admin_email,)).fetchone():
        cur=c.execute("INSERT INTO users(name,email,password,role,created_at,email_verified,verified_at) VALUES(?,?,?,?,?,?,?)",
                  ("SkillGraph Admin",admin_email,hash_password(admin_password),"admin",datetime.now().isoformat(),1,datetime.now().isoformat()))
        c.execute("INSERT INTO profiles(user_id,updated_at) VALUES(?,?)",(cur.lastrowid,datetime.now().isoformat()))
        c.commit()
    c.close()

def hash_password(p): return generate_password_hash(p, method="scrypt")
def verify_password(stored, supplied):
    try:
        return check_password_hash(stored, supplied)
    except Exception:
        # Backward compatibility with old local demo databases that used SHA-256.
        return stored == hashlib.sha256(supplied.encode()).hexdigest()


@app.template_filter("fromjson")
def fromjson_filter(s):
    try:return json.loads(s or "[]")
    except:return []

@app.context_processor
def globals():
    u=current_user()
    unread=0
    if u:
        c=db(); unread=c.execute("SELECT COUNT(*) n FROM notifications WHERE user_id=? AND is_read=0",(u["id"],)).fetchone()["n"]
        avatar=c.execute("SELECT avatar_data FROM profiles WHERE user_id=?",(u["id"],)).fetchone()
        c.close()
    else:
        avatar=None
    return {"logged_user":u,"unread":unread,"avatar_data":avatar["avatar_data"] if avatar else None}


def make_token():
    return secrets.token_urlsafe(48)

def create_email_token(uid, token_type):
    token = make_token()
    now = datetime.now()
    expires = now + timedelta(hours=TOKEN_HOURS)
    c = db()
    c.execute("UPDATE email_tokens SET used=1 WHERE user_id=? AND token_type=? AND used=0", (uid, token_type))
    c.execute(
        "INSERT INTO email_tokens(user_id,token,token_type,expires_at,used,created_at) VALUES(?,?,?,?,0,?)",
        (uid, token, token_type, expires.isoformat(), now.isoformat())
    )
    c.commit()
    c.close()
    return token


def send_email(to_email, subject, body, html=None):
    """Send through configured SMTP locally or an HTTPS email API on free Render."""
    if DEMO_EMAIL_MODE:
        app.logger.warning("DEMO_EMAIL_MODE is enabled; outbound email is suppressed. Configure an email provider to deliver account links.")
        return False, "Email delivery is disabled in demo mode."

    if EMAIL_PROVIDER == "resend":
        if not RESEND_API_KEY or not RESEND_FROM:
            app.logger.warning("Email delivery is not configured (Resend API settings are missing).")
            return False, "Resend API settings are missing."
        payload={"from":RESEND_FROM,"to":[to_email],"subject":subject,"text":body}
        if html:
            payload["html"]=html
        request_data=json.dumps(payload).encode("utf-8")
        api_request=urllib.request.Request(
            "https://api.resend.com/emails", data=request_data,
            headers={"Authorization":f"Bearer {RESEND_API_KEY}","Content-Type":"application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(api_request, timeout=20) as response:
                if 200 <= response.status < 300:
                    return True, "Email sent."
                app.logger.warning("Email API rejected delivery (Resend HTTP %s).",response.status)
                return False, "Email API rejected the message."
        except urllib.error.HTTPError as exc:
            # Do not log the response body: keep recipient data and provider details private.
            app.logger.warning("Email API rejected delivery (Resend HTTP %s).",exc.code)
            return False, "Email API rejected the message."
        except Exception as exc:
            app.logger.warning("Email API delivery failed (%s).",type(exc).__name__)
            return False, "Email API request failed."

    if EMAIL_PROVIDER != "smtp":
        app.logger.error("Unsupported EMAIL_PROVIDER configuration.")
        return False, "Unsupported email provider configuration."
    if not SMTP_USER or not SMTP_PASSWORD:
        app.logger.warning("Email delivery is not configured (SMTP credentials are missing).")
        return False, "SMTP is not configured."

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM or SMTP_USER
    msg["To"] = to_email
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
        return True, "Email sent."
    except Exception as exc:
        app.logger.warning("SMTP delivery failed (%s).",type(exc).__name__)
        return False, "SMTP delivery failed."

def send_reset_email(user_id, name, email):
    token = create_email_token(user_id, "reset")
    link = f"{APP_BASE_URL}/reset-password/{token}"
    body = f"""Hi {name},

Use this link to reset your SkillGraph AI password:
{link}

This link expires in {TOKEN_HOURS} hours.
"""
    return send_email(email, "Reset your SkillGraph AI password", body)

def current_user():
    uid=session.get("user_id")
    if not uid:return None
    c=db(); r=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone(); c.close(); return r

def log(uid,action):
    c=db(); c.execute("INSERT INTO activity(user_id,action,created_at) VALUES(?,?,?)",(uid,action,datetime.now().isoformat())); c.commit(); c.close()

def notify(uid,message):
    c=db(); c.execute("INSERT INTO notifications(user_id,message,created_at) VALUES(?,?,?)",(uid,message,datetime.now().isoformat())); c.commit(); c.close()

def login_required(f):
    @wraps(f)
    def w(*a,**k):
        if not current_user(): flash("Please sign in to continue.","warning"); return redirect(url_for("login"))
        return f(*a,**k)
    return w

def admin_required(f):
    @wraps(f)
    def w(*a,**k):
        u=current_user()
        if not u or u["role"]!="admin": return "Forbidden",403
        return f(*a,**k)
    return w

def ocr_image(image):
    """OCR a scan using Tesseract with several layouts to handle varied certificates."""
    if not Image or not pytesseract: return ""
    try:
        from PIL import ImageOps, ImageEnhance, ImageFilter
        if image.width * image.height > MAX_OCR_PIXELS:
            return ""
        image=ImageOps.exif_transpose(image).convert("L")
        image=ImageOps.autocontrast(image)
        if image.width < 2400:
            scale=min(3,2400/max(image.width,1)); image=image.resize((int(image.width*scale),int(image.height*scale)))
        image=ImageEnhance.Contrast(image).enhance(1.35).filter(ImageFilter.SHARPEN)
        # Certificates often use centered text and generous whitespace; a single
        # block-layout pass can miss it. Compare common layouts and keep the best.
        candidates=[pytesseract.image_to_string(image, lang=os.environ.get("TESSERACT_LANG","eng"), config=f"--oem 3 --psm {mode}") for mode in (6,11,3)]
        return max(candidates,key=lambda value:(sum(ch.isalnum() for ch in value),len(value)),default="")
    except Exception: return ""

@lru_cache(maxsize=1)
def tesseract_status():
    """Configure and verify the native OCR executable once per app process."""
    if not pytesseract or not Image:
        return False, "Python OCR packages are missing. Reinstall requirements.txt."
    configured=os.environ.get("TESSERACT_CMD","").strip()
    candidates=[configured,shutil.which("tesseract"),
        str(Path(os.environ.get("ProgramFiles","C:/Program Files"))/"Tesseract-OCR"/"tesseract.exe"),
        str(Path(os.environ.get("ProgramFiles(x86)","C:/Program Files (x86)"))/"Tesseract-OCR"/"tesseract.exe")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            pytesseract.pytesseract.tesseract_cmd=candidate
            try:
                pytesseract.get_tesseract_version()
                return True, ""
            except Exception:
                continue
    return False, "Tesseract OCR is not installed or was not found. Install it, then restart SkillGraph AI."

def extract_document_text(path):
    """Return (text, method); text PDFs use embedded text with per-page OCR fallback."""
    ext=path.suffix.lower()
    if ext in {".png",".jpg",".jpeg"}:
        ready,reason=tesseract_status()
        if not ready: return "",reason
        try:
            with Image.open(path) as im:
                if im.width * im.height > MAX_OCR_PIXELS:
                    return "", "Image dimensions exceed the safe OCR limit. Resize the image and retry."
                text=ocr_image(im)
            return text[:500000], "Tesseract OCR (layout comparison)" if text else "Tesseract ran but found no readable text. Check image quality and OCR language data."
        except Exception as exc: return "", f"OCR failed: {exc.__class__.__name__}"
    if ext==".pdf":
        pages=[]; did_ocr=False; ocr_text_found=False; ocr_unavailable=False; ocr_limited=False
        if PdfReader:
            try: pages=[p.extract_text() or "" for p in PdfReader(str(path)).pages]
            except Exception: pages=[]
        embedded_text_found=any(x.strip() for x in pages)
        needs_ocr=not pages or any(len(x.strip())<25 for x in pages)
        # OCR only pages that lack usable embedded text; one bad page does not discard the others.
        ready,ocr_reason=tesseract_status()
        if needs_ocr and ready and fitz and pytesseract and Image:
            try:
                doc=fitz.open(str(path)); rendered=[]
                for i,page in enumerate(doc):
                    embedded=pages[i] if i<len(pages) else ""
                    if len(embedded.strip())>=25: rendered.append(embedded); continue
                    if page.rect.width * page.rect.height * 4 > MAX_OCR_PIXELS:
                        rendered.append(embedded); ocr_limited=True; continue
                    pix=page.get_pixmap(matrix=fitz.Matrix(2,2),alpha=False)
                    im=Image.open(io.BytesIO(pix.tobytes("png")))
                    did_ocr=True; ocr_text=ocr_image(im); ocr_text_found=ocr_text_found or bool(ocr_text.strip()); rendered.append(ocr_text)
                pages=rendered
            except Exception: pass
        elif needs_ocr: ocr_unavailable=True
        if ocr_text_found:
            method="embedded text + Tesseract OCR" if embedded_text_found else "Tesseract OCR (layout comparison)"
        elif did_ocr:
            method="Tesseract ran but found no readable text. Check scan quality and OCR language data."
            if embedded_text_found: method="embedded text; scanned pages returned no OCR text"
        elif embedded_text_found:
            method="embedded text"
            if ocr_unavailable: method += "; scanned pages were not OCRed: " + ocr_reason
        else:
            method=ocr_reason if ocr_unavailable else "PDF text extraction failed"
        if ocr_limited: method += "; one or more oversized pages were skipped by the OCR safety limit"
        combined="\n".join(pages)
        if len(combined)>2_000_000: method += "; extracted text display capped at 2,000,000 characters"
        return combined[:2_000_000],method
    return "", "unsupported"

def extract_text(path):
    # Kept as a compatibility wrapper for any existing callers.
    return extract_document_text(path)[0]

def detect_skills(text):
    low=unicodedata.normalize("NFKC",text or "").lower(); found=set()
    for a,c in SKILL_ALIASES.items():
        if re.search(r"(?<!\w)"+re.escape(a)+r"(?!\w)",low):found.add(c)
    return sorted(found)

DOC_TYPES={"Resume":"Resume / CV","Certificate":"Certificate","Internship":"Internship / Experience Letter","Course":"Course Completion","Academic":"Academic Document","Other":"Supporting Document"}
def classify_document(text, selected="Other"):
    t=unicodedata.normalize("NFKC",text or "").lower()
    compact=re.sub(r"\s+"," ",t)
    # A certificate about an internship is still a certificate. Classify true
    # experience letters first, then use explicit certificate/academic headings.
    if any(x in compact for x in ("experience letter","employment letter","internship letter","internship experience letter","worked as an intern")):
        return "Internship"
    if "resume" in compact or "curriculum vitae" in compact:
        return "Resume"
    if any(x in compact for x in ("transcript","statement of marks","academic record","marksheet")):
        return "Academic"
    if "certificate" in compact and any(x in compact for x in ("presented to","unique id","certificate of","certificate\n","this certificate")):
        return "Certificate"
    if any(x in compact for x in ("course completion certificate","course certificate","certificate of completion")):
        return "Course"
    signals=[
        ("Certificate",["certificate of", "this is to certify", "credential id", "certificate number"]),
        ("Course",["course completion", "successfully completed", "course certificate", "course completion certificate"]),
        ("Internship",["experience letter", "employment letter", "worked as an intern", "interned at", "employment verification"]),
        ("Academic",["transcript", "statement of marks", "semester", "cgpa", "grade point", "university", "academic record"]),
        ("Resume",["curriculum vitae", "professional experience", "work experience", "resume", "career objective"]),
    ]
    ranked=sorted(((sum(term in t for term in terms),kind) for kind,terms in signals),reverse=True)
    if ranked and ranked[0][0]>0: return ranked[0][1]
    return selected if selected in DOC_TYPES else "Other"

FIELD_PATTERNS={
 "recipient_name":[r"(?:awarded|presented|granted|given|conferred|issued)\s+(?:to|upon)\s*[:\-]?\s*([^\n,;]{3,70})",r"\b(?:certifies that|this is to certify that|student name|recipient name|name)\b\s*[:\-]?\s*([^\n,;]{3,70})"],
 "issuer":[r"(?:issued|offered|provided|organized|conducted|awarded)\s+by\s*[:\-]?\s*([^\n,;]{3,80})",r"(?:in association with|in collaboration with|affiliated with|in partnership with)\s+([^.;]{3,100})",r"(?:organization|company|institution|university|school|academy|issuer)\s*[:\-]\s*([^\n,;]{3,80})"],
 "credential_id":[r"(?:credential|certificate|registration|enrollment|roll|unique)\s*(?:id|no\.?|number|#)\s*[:#\-]?\s*([A-Z0-9\-/]{4,30})",r"[?&]id=([A-Z0-9_-]{4,30})"],
 "date":[r"(?:issue date|issued on|date of issue|date|completed on|completion date|awarded on)\s*[:\-]?\s*((?:\d{1,2}[./-]){1,2}\d{2,4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4})",r"((?:\d{1,2}[./-]){1,2}\d{2,4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4})"],
 "duration":[r"(?:duration|期間)\s*[:\-]?\s*([^\n]{2,50})",r"(\d+\s*-?\s*(?:weeks?|months?|years?))"],
 "score":[r"(?:cgpa|gpa|percentage|score|marks)\s*[:\-]?\s*(\d{1,3}(?:\.\d+)?\s*%?)"],
 "role":[r"(?:role|position|designation|worked as|intern as)\s*[:\-]?\s*([^\n,;]{2,60})"],
 "email":[r"\b([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})\b"],
 "phone":[r"(?:\+?\d[\d ()-]{7,}\d)"],
}
FIELD_LABELS={"recipient_name":"Recipient name","issuer":"Issuer / organization","credential_id":"Credential ID","date":"Issue / completion date","date_range":"Program date range","duration":"Duration","score":"Score / CGPA","role":"Role / position","email":"Email address","phone":"Phone number","title":"Document title","credential_title":"Course / credential","skills":"Skills and topics"}
def extract_structured(text, kind):
    raw=unicodedata.normalize("NFKC",text or "")[:50000]; fields=[]
    # Titles are selected from plausible, non-empty early lines; this is a heuristic, not semantic AI.
    lines=[re.sub(r"\s+"," ",x).strip(" .|\t") for x in raw.splitlines() if len(x.strip())>=4]
    title=next((x for x in lines[:12] if not re.search(r"^(phone|email|address|www\.|http)",x.lower())),"")
    if title: fields.append({"key":"title","label":FIELD_LABELS["title"],"value":title[:120],"confidence":0.62,"source":"Document text · heading heuristic"})
    allowed={"Resume":{"recipient_name","role","issuer","duration","score","email","phone"},"Certificate":{"recipient_name","issuer","credential_id","date","duration"},"Course":{"recipient_name","issuer","date","credential_id","duration"},"Internship":{"recipient_name","issuer","role","duration","date"},"Academic":{"recipient_name","issuer","score","date"},"Other":{"recipient_name","issuer","date","score","role","duration","credential_id","email","phone"}}[kind]
    for key,patterns in FIELD_PATTERNS.items():
        if key not in allowed: continue
        for pat in patterns:
            m=re.search(pat,raw,re.I)
            if m:
                value=re.sub(r"\s+"," ",m.group(1) if m.lastindex else m.group(0)).strip(" .,:;-|")
                value=re.sub(r"^(?:to|upon|that)\s+", "", value, flags=re.I)
                if key=="recipient_name" and (re.search(r"\b(?:for|successfully|complet\w*|course|program|internship|during|conducted|from|with)\b",value,re.I) or re.search(r"\d",value)):
                    continue
                if value and not any(x["key"]==key for x in fields): fields.append({"key":key,"label":FIELD_LABELS[key],"value":value[:100],"confidence":0.78 if ":" in m.group(0) else 0.58,"source":"Document text · labeled pattern"})
                break
    if kind in {"Certificate","Course"}:
        if not any(x["key"]=="recipient_name" for x in fields):
            m=re.search(r"congratulations\s*[,!:]?\s*\n\s*([^\n]{3,70})\s*\n\s*on\b",raw,re.I)
            if m:
                fields.append({"key":"recipient_name","label":FIELD_LABELS["recipient_name"],"value":re.sub(r"\s+"," ",m.group(1)).strip(" .,:;-|"),"confidence":0.68,"source":"Document text · certificate greeting pattern"})
        if not any(x["key"]=="recipient_name" for x in fields):
            stop={"certificate","training","achievement","completion","program","internship","course","date","unique","training"}
            candidate=next((line for line in lines if 2<=len(line.split())<=7 and line.upper()==line and re.search(r"[A-Z]",line) and not re.search(r"\d",line) and not any(word.lower() in stop for word in line.split())),"")
            if candidate: fields.append({"key":"recipient_name","label":FIELD_LABELS["recipient_name"],"value":candidate,"confidence":0.50,"source":"Document text · uppercase name candidate; review carefully"})
        if not any(x["key"]=="credential_title" for x in fields):
            m=re.search(r"complet\w*.{0,80}?\n\s*['\"]?([^\n'\"]{5,120})",raw,re.I|re.S)
            candidate=re.sub(r"\s+"," ",m.group(1)).strip(" .,:;-|") if m else ""
            if m:
                continuation=next((line.strip(" '\".,;:-") for line in raw[m.end(1):].splitlines() if line.strip(" '\".,;:-")),"")
                next_word=continuation.split(" ")[0].strip("'\".,;:-") if continuation else ""
                if re.match(r"^(program|course)\b",next_word,re.I) and next_word.lower() not in candidate.lower():
                    candidate=(candidate+" "+next_word).strip()
            course_lines=[line for line in lines[:60] if re.search(r"programming|course|certification|foundations|achievement|skillsbuild|data analytics",line,re.I) and not re.fullmatch(r"certificate(?: of)?(?: achievement| completion)?",line,re.I) and not re.search(r"successfully complet(?:ing|ed)|completing the",line,re.I)]
            if not candidate:
                candidate=next(iter(sorted(course_lines,key=lambda line:(0 if re.search(r"programming|course|foundations|skillsbuild|data analytics",line,re.I) else 1,lines.index(line)))),"")
            if candidate:
                fields.append({"key":"credential_title","label":FIELD_LABELS["credential_title"],"value":candidate[:120],"confidence":0.60,"source":"Document text · course title candidate"})
        range_match=re.search(r"(?:conducted|held|program)\s+from\s+((?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4})\s+to\s+((?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4})",raw,re.I)
        if range_match:
            fields.append({"key":"date_range","label":FIELD_LABELS["date_range"],"value":range_match.group(1)+" – "+range_match.group(2),"confidence":0.72,"source":"Document text · date range pattern"})
    if kind=="Resume" and not any(x["key"]=="recipient_name" for x in fields):
        candidate=next((line for line in lines[:5] if 2<=len(line.split())<=6 and not re.search(r"resume|curriculum|profile|objective|email|phone|linkedin|github|https?://",line,re.I) and not re.search(r"\d",line)),"")
        if candidate: fields.append({"key":"recipient_name","label":FIELD_LABELS["recipient_name"],"value":candidate[:100],"confidence":0.46,"source":"Document text · first-lines name candidate; review carefully"})
    skills=detect_skills(raw)
    if skills: fields.append({"key":"skills","label":FIELD_LABELS["skills"],"value":", ".join(skills),"skills":skills,"confidence":0.86,"source":"Document text · skill dictionary match"})
    # Optional spaCy NLP enrichment: named entities can recover people, issuers,
    # and dates when labels/layout differ. Heuristics remain as a dependency-free fallback.
    if NLP:
        try:
            entities=NLP(raw[:50000]).ents
            candidates={"recipient_name":next((e.text.strip() for e in entities if e.label_=="PERSON" and 2<=len(e.text.split())<=6),""),
                        "issuer":next((e.text.strip() for e in entities if e.label_=="ORG" and len(e.text.strip())>=3),""),
                        "date":next((e.text.strip() for e in entities if e.label_=="DATE" and re.search(r"\d|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)",e.text,re.I)),"")}
            for key,value in candidates.items():
                if value and key in allowed and not any(f["key"]==key for f in fields):
                    fields.append({"key":key,"label":FIELD_LABELS[key],"value":value[:100],"confidence":0.58,"source":"Document text · spaCy named entity"})
        except Exception:
            pass
    return fields

def skills_for(uid):
    c=db(); rows=c.execute("SELECT id,name,level,source FROM skills WHERE user_id=? ORDER BY level DESC",(uid,)).fetchall(); c.close()
    return rows

def profile_complete(uid):
    c=db(); p=c.execute("SELECT * FROM profiles WHERE user_id=?",(uid,)).fetchone()
    s=c.execute("SELECT COUNT(*) n FROM skills WHERE user_id=?",(uid,)).fetchone()["n"]
    pr=c.execute("SELECT COUNT(*) n FROM projects WHERE user_id=?",(uid,)).fetchone()["n"]
    d=c.execute("SELECT COUNT(*) n FROM documents WHERE user_id=?",(uid,)).fetchone()["n"]
    c.close()
    checks=[bool(p and p["college"]),bool(p and p["branch"]),bool(p and p["target_role"]),bool(p and p["cgpa"]),s>0,pr>0,d>0]
    return round(sum(checks)/len(checks)*100)

def internship_prefill(uid, document_id=None):
    """Build an editable internship-form draft from a certificate not yet linked to experience."""
    c=db()
    if document_id:
        docs=c.execute("SELECT d.* FROM documents d LEFT JOIN internships i ON i.source_document_id=d.id WHERE d.user_id=? AND d.id=? AND i.id IS NULL",(uid,document_id)).fetchall()
    else:
        docs=c.execute("SELECT d.* FROM documents d LEFT JOIN internships i ON i.source_document_id=d.id WHERE d.user_id=? AND i.id IS NULL ORDER BY d.uploaded_at DESC,d.id DESC",(uid,)).fetchall()
    existing=c.execute("SELECT company,role,duration FROM internships WHERE user_id=?",(uid,)).fetchall(); c.close()
    for doc in docs:
        raw=unicodedata.normalize("NFKC",doc["extracted_text"] or "")
        low=raw.lower()
        if "internship" not in low: continue
        resume_sections=sum(term in low for term in ("education","work experience","technical skills","projects","career objective","professional summary","linkedin","github"))
        if doc["doc_type"]=="Resume" or resume_sections>=2: continue
        certificate_like=doc["doc_type"] in {"Certificate","Course"} or any(term in low for term in ("certificate of training","presented to","awarded to","unique id:"))
        if not certificate_like: continue
        try: fields=json.loads(doc["extracted_data"] or "[]")
        except (TypeError,ValueError): fields=[]
        values={field.get("key"):field.get("value","").strip() for field in fields if isinstance(field,dict)}
        credential=values.get("credential_title") or values.get("title","")
        company=values.get("issuer","")
        # For this branded programme, the sponsoring programme name is a better company
        # suggestion than its partner institutions; keep it editable for student review.
        if re.search(r"\bIBM\s+SkillsBuild\b",raw,re.I): company="IBM SkillsBuild"
        role=values.get("role","")
        if not role and credential:
            role=re.sub(r"^IBM\s+SkillsBuild\s*", "", credential, flags=re.I)
            role=re.sub(r"\bInternship\s+Program\b", "Intern", role, flags=re.I)
            role=re.sub(r"\bProgram\b", "", role, flags=re.I).strip(" -,:;")
            if role and not re.search(r"\bintern\b",role,re.I): role += " Intern"
        duration=values.get("duration","")
        summary=[]
        if credential: summary.append("Programme: "+credential)
        period=values.get("date_range") or values.get("date","")
        if period: summary.append("Period: "+period)
        topics=values.get("skills","")
        if topics: summary.append("Topics listed on certificate: "+topics)
        if summary: summary.append("Add your own tasks and responsibilities; the certificate does not describe them.")
        if company or role or duration:
            if any((old["company"] or "").strip().casefold()==company.strip().casefold() and (old["role"] or "").strip().casefold()==role.strip().casefold() and (old["duration"] or "").strip().casefold()==duration.strip().casefold() for old in existing):
                continue
            return {"document_id":doc["id"],"company":company,"role":role,"duration":duration,"description":"\n".join(summary)}
    return None

def analyze(uid, role_override=None, skill_overrides=None, evidence_overrides=None):
    c=db()
    p=c.execute("SELECT * FROM profiles WHERE user_id=?",(uid,)).fetchone()
    skills={r["name"]:r["level"] for r in c.execute("SELECT name,level FROM skills WHERE user_id=?",(uid,))}
    projects=c.execute("SELECT * FROM projects WHERE user_id=?",(uid,)).fetchall()
    internships=c.execute("SELECT * FROM internships WHERE user_id=?",(uid,)).fetchall()
    certs=c.execute("SELECT COUNT(*) n FROM documents WHERE user_id=? AND doc_type='Certificate'",(uid,)).fetchone()["n"]
    progress_rows=[dict(row) for row in c.execute("SELECT item,status,percent FROM progress WHERE user_id=? AND category='Skill' ORDER BY id DESC",(uid,)).fetchall()]
    c.close()
    if skill_overrides:
        known={name.casefold():name for config in ROLES.values() for name in config.get("skills",{})}
        for name,value in skill_overrides.items():
            canonical=known.get(str(name).casefold())
            if canonical:
                try:skills[canonical]=max(0,min(int(value),100))
                except (TypeError,ValueError):pass
    project_count=len(projects); internship_count=len(internships); certificate_count=certs
    if evidence_overrides:
        def bounded_count(key,current):
            try:return max(0,min(int(evidence_overrides.get(key,current)),100))
            except (TypeError,ValueError):return current
        project_count=bounded_count("projects",project_count)
        internship_count=bounded_count("internships",internship_count)
        certificate_count=bounded_count("certificates",certificate_count)
    role=role_override if role_override in ROLES else (p["target_role"] if p and p["target_role"] in ROLES else "Python Developer")
    result=evaluate_sgre(role,ROLES,skills,p["cgpa"] if p else 0,project_count,internship_count,certificate_count,progress_items=progress_rows)
    result["mlp"]=predict_mlp_profile(ROLES,skills,p["cgpa"] if p else 0,project_count,internship_count,certificate_count)
    result.update({"certs":certificate_count,"internships":internship_count,"projects":project_count})
    return result

def save_profile(form,uid):
    fields=["phone","location","college","branch","year","cgpa","bio","target_role","career_interest","linkedin","github","portfolio"]
    vals=[form.get(x,"").strip() for x in fields]
    try:vals[5]=max(0,min(float(vals[5] or 0),10))
    except:vals[5]=0
    if vals[7] not in ROLES: vals[7]="Python Developer"
    c=db(); c.execute("""UPDATE profiles SET phone=?,location=?,college=?,branch=?,year=?,cgpa=?,bio=?,target_role=?,career_interest=?,linkedin=?,github=?,portfolio=?,updated_at=? WHERE user_id=?""",
        (*vals,datetime.now().isoformat(),uid)); c.commit(); c.close(); log(uid,"Updated career profile")

@app.route("/")
def index():
    role_count=len(ROLES)
    skill_count=len({skill for role in ROLES.values() for skill in role.get("skills",{})})
    return render_template("index.html",role_count=role_count,skill_count=skill_count)

@app.get("/healthz")
def healthz():
    """Readiness check that reveals neither connection strings nor schema details."""
    try:
        c=db(); c.execute("SELECT 1").fetchone(); c.close()
        return jsonify({"status":"ok","database":DB_MODE}),200
    except Exception:
        app.logger.warning("Database health check failed")
        return jsonify({"status":"unavailable","database":DB_MODE}),503

@app.errorhandler(413)
def request_too_large(_error):
    flash("The request is too large. Documents must be 20 MB or smaller.","danger")
    return redirect(url_for("documents"))

@app.route("/register",methods=["GET","POST"])
def register():
    if request.method=="POST":
        name=request.form.get("name","").strip(); email=request.form.get("email","").strip().lower(); pw=request.form.get("password","")
        if not name or len(name)>100 or not re.fullmatch(r"[^@\s]{1,64}@[^@\s.]+(?:\.[^@\s.]+)+",email) or len(email)>254 or not 8<=len(pw)<=128:
            flash("Enter a valid name and email, and use a password between 8 and 128 characters.","danger")
            return redirect(url_for("register"))
        c=db()
        try:
            cur=c.execute("INSERT INTO users(name,email,password,created_at,email_verified,verified_at) VALUES(?,?,?,?,0,NULL)",
                      (name,email,hash_password(pw),datetime.now().isoformat()))
            uid=cur.lastrowid; c.execute("INSERT INTO profiles(user_id,updated_at) VALUES(?,?)",(uid,datetime.now().isoformat())); c.commit()
        except Exception as exc:
            if not isinstance(exc, sqlite3.IntegrityError) and exc.__class__.__name__ != "UniqueViolation": raise
            c.close(); flash("Email already registered. Try signing in or use password recovery.","danger"); return redirect(url_for("register"))
        c.close()
        session.clear(); session["user_id"]=uid
        notify(uid,"Welcome to SkillGraph AI. Complete your profile to personalize career recommendations.")
        return redirect(url_for("onboarding"))
    return render_template("auth.html",mode="register")

@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        email=request.form.get("email","").strip().lower(); pw=request.form.get("password","")
        c=db(); u=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
        if u and verify_password(u["password"],pw):
            c.execute("UPDATE users SET last_login=? WHERE id=?",(datetime.now().isoformat(),u["id"])); c.commit(); c.close()
            session.clear();session["user_id"]=u["id"]; log(u["id"],"Signed in")
            return redirect(url_for("admin" if u["role"]=="admin" else "dashboard"))
        c.close(); flash("Invalid email or password.","danger")
    return render_template("auth.html",mode="login")

@app.route("/forgot-password",methods=["GET","POST"])
def forgot_password():
    if request.method=="POST":
        email=request.form.get("email","").strip().lower()
        c=db(); u=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone(); c.close()
        if u:
            ok,_msg=send_reset_email(u["id"],u["name"],u["email"])
            if not ok: app.logger.warning("Password reset email could not be sent; check SMTP configuration.")
        flash("If the account exists, a password reset email has been sent.", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")

@app.route("/reset-password/<token>",methods=["GET","POST"])
def reset_password(token):
    c=db(); row=c.execute("SELECT * FROM email_tokens WHERE token=? AND token_type='reset' AND used=0",(token,)).fetchone(); c.close()
    if not row or datetime.fromisoformat(row["expires_at"]) < datetime.now():
        flash("This password reset link is invalid or expired.","danger"); return redirect(url_for("forgot_password"))
    if request.method=="POST":
        pw=request.form.get("password","")
        if len(pw)<8: flash("Use a password of at least 8 characters.","danger"); return render_template("reset_password.html")
        c=db(); c.execute("UPDATE users SET password=? WHERE id=?",(hash_password(pw),row["user_id"])); c.execute("UPDATE email_tokens SET used=1 WHERE id=?",(row["id"],)); c.commit(); c.close()
        flash("Password reset successfully. Please sign in.","success"); return redirect(url_for("login"))
    return render_template("reset_password.html")

@app.post("/logout")
def logout():session.clear();return redirect(url_for("index"))

@app.route("/onboarding",methods=["GET","POST"])
@login_required
def onboarding():
    if request.method=="POST":save_profile(request.form,session["user_id"]); flash("Profile created. Career intelligence is now active.","success"); return redirect(url_for("dashboard"))
    return render_template("onboarding.html",roles=list(ROLES),profile=None)

@app.route("/dashboard")
@login_required
def dashboard():
    uid=session["user_id"]; c=db()
    p=c.execute("SELECT * FROM profiles WHERE user_id=?",(uid,)).fetchone()
    projects=c.execute("SELECT * FROM projects WHERE user_id=?",(uid,)).fetchall()
    docs=c.execute("SELECT * FROM documents WHERE user_id=? ORDER BY uploaded_at DESC",(uid,)).fetchall()
    progress=c.execute("SELECT * FROM progress WHERE user_id=? ORDER BY id DESC LIMIT 8",(uid,)).fetchall()
    history=c.execute("SELECT target_role,match_score,readiness_score,created_at FROM analysis_history WHERE user_id=? ORDER BY id DESC LIMIT 5",(uid,)).fetchall()
    c.close()
    return render_template("dashboard.html",profile=p,projects=projects,docs=docs,skills=skills_for(uid),a=analyze(uid),completion=profile_complete(uid),progress=progress,history=history)

@app.route("/profile",methods=["GET","POST"])
@login_required
def profile():
    uid=session["user_id"]
    if request.method=="POST":save_profile(request.form,uid); flash("Profile updated and recommendations recalculated.","success"); return redirect(url_for("profile"))
    c=db()
    p=c.execute("SELECT * FROM profiles WHERE user_id=?",(uid,)).fetchone()
    edu=c.execute("SELECT * FROM education WHERE user_id=?",(uid,)).fetchall(); projects=c.execute("SELECT * FROM projects WHERE user_id=?",(uid,)).fetchall(); ints=c.execute("SELECT * FROM internships WHERE user_id=?",(uid,)).fetchall()
    c.close(); return render_template("profile.html",profile=p,education=edu,skills=skills_for(uid),projects=projects,internships=ints,roles=list(ROLES),completion=profile_complete(uid),internship_prefill=internship_prefill(uid,request.args.get("internship_document_id",type=int)),editing=request.args.get("edit") == "1")

@app.post("/profile/avatar")
@login_required
def profile_avatar():
    upload=request.files.get("avatar")
    if not upload or not upload.filename:
        flash("Choose a profile image first.","warning"); return redirect(url_for("profile"))
    raw=upload.read(2*1024*1024+1)
    if len(raw)>2*1024*1024:
        flash("Profile images must be 2 MB or smaller.","danger"); return redirect(url_for("profile"))
    if Image is None:
        flash("Image support is unavailable. Install Pillow and try again.","danger"); return redirect(url_for("profile"))
    try:
        image=Image.open(io.BytesIO(raw))
        if image.format not in {"JPEG","PNG","WEBP"} or image.width*image.height>20_000_000:
            raise ValueError("unsupported image")
        image=image.convert("RGB"); image.thumbnail((512,512))
        output=io.BytesIO(); image.save(output,format="JPEG",quality=86,optimize=True)
    except Exception:
        flash("Use a valid JPG, PNG, or WebP image.","danger"); return redirect(url_for("profile"))
    data="data:image/jpeg;base64,"+base64.b64encode(output.getvalue()).decode("ascii")
    c=db(); c.execute("UPDATE profiles SET avatar_data=?,updated_at=? WHERE user_id=?",(data,datetime.now().isoformat(),session["user_id"])); c.commit(); c.close()
    log(session["user_id"],"Updated profile photo"); flash("Profile photo updated.","success"); return redirect(url_for("profile"))

@app.post("/profile/avatar/remove")
@login_required
def remove_profile_avatar():
    c=db(); c.execute("UPDATE profiles SET avatar_data=NULL,updated_at=? WHERE user_id=?",(datetime.now().isoformat(),session["user_id"])); c.commit(); c.close()
    flash("Profile photo removed.","success"); return redirect(url_for("profile"))

@app.post("/profile/education")
@login_required
def add_education():
    uid=session["user_id"];degree=request.form.get("degree","").strip()[:160];institution=request.form.get("institution","").strip()[:200]
    if not degree or not institution:flash("Degree and institution are required.","danger");return redirect(url_for("profile"))
    c=db(); c.execute("INSERT INTO education(user_id,degree,institution,year,score) VALUES(?,?,?,?,?)",(uid,degree,institution,request.form.get("year","")[:40],request.form.get("score","")[:40])); c.commit(); c.close(); log(uid,"Added education"); return redirect(url_for("profile"))

@app.post("/profile/skill")
@login_required
def add_skill():
    uid=session["user_id"]; name=request.form.get("name","").strip()[:80]
    try:level=max(0,min(int(request.form.get("level",50)),100))
    except (TypeError,ValueError):level=50
    if not name:flash("Enter a skill name.","danger");return redirect(url_for("profile"))
    c=db(); old=c.execute("SELECT id FROM skills WHERE user_id=? AND lower(name)=lower(?)",(uid,name)).fetchone()
    if old:c.execute("UPDATE skills SET level=?,source='manual' WHERE id=?",(level,old["id"]))
    else:c.execute("INSERT INTO skills(user_id,name,level,source) VALUES(?,?,?,'manual')",(uid,name,level))
    c.commit(); c.close(); log(uid,f"Updated skill: {name}"); notify(uid,f"SkillGraph recalculated recommendations after updating {name}."); return redirect(url_for("profile"))

@app.post("/profile/project")
@login_required
def add_project():
    uid=session["user_id"];title=request.form.get("title","").strip()[:160];status=request.form.get("status","Completed")
    if not title or status not in {"Completed","In Progress","Planned"}:flash("Enter a project title and valid status.","danger");return redirect(url_for("profile"))
    c=db(); c.execute("INSERT INTO projects(user_id,title,description,tech_stack,status,link) VALUES(?,?,?,?,?,?)",(uid,title,request.form.get("description","")[:4000],request.form.get("tech_stack","")[:500],status,request.form.get("link","")[:500])); c.commit(); c.close(); log(uid,"Added project"); return redirect(url_for("profile"))

@app.post("/profile/internship")
@login_required
def add_internship():
    uid=session["user_id"];company=request.form.get("company","").strip()[:200];role=request.form.get("role","").strip()[:160]
    if not company or not role:flash("Company and role are required.","danger");return redirect(url_for("profile"))
    c=db(); source_id=request.form.get("source_document_id",type=int)
    source=c.execute("SELECT id FROM documents WHERE id=? AND user_id=?",(source_id,uid)).fetchone() if source_id else None
    linked_id=source["id"] if source else None
    c.execute("INSERT INTO internships(user_id,company,role,duration,description,source_document_id) VALUES(?,?,?,?,?,?)",(uid,company,role,request.form.get("duration","")[:120],request.form.get("description","")[:4000],linked_id))
    if linked_id:
        c.execute("UPDATE documents SET confirmed_at=COALESCE(confirmed_at,?) WHERE id=? AND user_id=?",(datetime.now().isoformat(),linked_id,uid))
    c.commit(); c.close(); log(uid,"Added internship experience"); flash("Internship saved to your profile. Review or edit the imported details before adding future certificates.","success"); return redirect(url_for("profile"))

@app.post("/delete/<table>/<int:item_id>")
@login_required
def delete_item(table,item_id):
    if table not in {"education","skills","projects","internships","documents","progress","goals"}:return "Forbidden",403
    c=db(); c.execute(f"DELETE FROM {table} WHERE id=? AND user_id=?",(item_id,session["user_id"])); c.commit(); c.close(); return redirect(request.referrer or url_for("profile"))

@app.route("/documents",methods=["GET","POST"])
@login_required
def documents():
    uid=session["user_id"]
    if request.method=="POST":
        f=request.files.get("file"); typ=request.form.get("doc_type","Other")
        if not f or not f.filename:flash("Choose a document.","danger");return redirect(url_for("documents"))
        ext=Path(f.filename).suffix.lower().lstrip(".")
        if ext not in ALLOWED:flash("Only PDF, PNG, JPG and JPEG are supported.","danger");return redirect(url_for("documents"))
        data=f.stream.read(app.config["MAX_CONTENT_LENGTH"]+1)
        if len(data)>app.config["MAX_CONTENT_LENGTH"]:flash("The document exceeds the 20 MB limit.","danger");return redirect(url_for("documents"))
        signatures={"pdf":data[:1024].find(b"%PDF-")>=0,"png":data.startswith(b"\x89PNG\r\n\x1a\n"),
                    "jpg":data.startswith(b"\xff\xd8\xff"),"jpeg":data.startswith(b"\xff\xd8\xff")}
        if not signatures.get(ext,False):flash("The file contents do not match the selected document type.","danger");return redirect(url_for("documents"))
        checksum=hashlib.sha256(data).hexdigest()
        c=db()
        if c.execute("SELECT id FROM documents WHERE user_id=? AND checksum=?",(uid,checksum)).fetchone():
            c.close();flash("You have already uploaded this file.","warning");return redirect(url_for("documents"))
        safe=secrets.token_hex(16)+"_"+secure_filename(f.filename)
        if safe.endswith("_"): safe+=ext
        path=UPLOAD_DIR/safe
        try:
            path.write_bytes(data)
            txt,method=extract_document_text(path); kind=classify_document(txt,typ); found=detect_skills(txt); fields=extract_structured(txt,kind)
            c.execute("""INSERT INTO documents(user_id,original_name,stored_name,doc_type,extracted_text,extracted_skills,uploaded_at,size,checksum,extracted_data,extraction_method) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(uid,f.filename,safe,kind,txt,json.dumps(found),datetime.now().isoformat(),len(data),checksum,json.dumps(fields),method))
            c.commit()
        except Exception:
            c.close()
            try: path.unlink()
            except OSError: pass
            app.logger.warning("Document upload could not be saved")
            flash("The upload could not be saved. Please retry.","danger");return redirect(url_for("documents"))
        c.close();log(uid,f"Uploaded and analyzed {kind}: {f.filename}")
        flash(f"Document analyzed as {DOC_TYPES.get(kind,kind)}. Review the extracted fields and confirm any that are correct.","success");return redirect(url_for("documents"))
    c=db(); docs=c.execute("SELECT * FROM documents WHERE user_id=? ORDER BY uploaded_at DESC",(uid,)).fetchall();c.close();return render_template("documents.html",docs=docs)

@app.post("/documents/<int:document_id>/reanalyze")
@login_required
def reanalyze_document(document_id):
    uid=session["user_id"]; c=db()
    doc=c.execute("SELECT * FROM documents WHERE id=? AND user_id=?",(document_id,uid)).fetchone()
    if not doc:
        c.close(); return "Not found",404
    if doc["confirmed_at"]:
        c.close(); flash("This document was already reviewed. Upload it again to create a fresh analysis.","warning"); return redirect(url_for("documents"))
    path=UPLOAD_DIR/doc["stored_name"]
    if not path.is_file():
        c.close(); flash("The saved upload is missing. Upload the document again.","danger"); return redirect(url_for("documents"))
    text,method=extract_document_text(path)
    kind=classify_document(text,doc["doc_type"])
    fields=extract_structured(text,kind)
    c.execute("UPDATE documents SET extracted_text=?,extracted_skills=?,extracted_data=?,extraction_method=?,doc_type=? WHERE id=? AND user_id=?",
              (text,json.dumps(detect_skills(text)),json.dumps(fields),method,kind,document_id,uid))
    c.commit(); c.close(); log(uid,f"Re-analyzed {doc['original_name']}")
    if text:
        flash(f"Re-extracted {len(text)} characters using {method}. Review the suggested fields.","success")
    else:
        flash(f"Extraction still returned no text: {method}","warning")
    return redirect(url_for("documents"))

@app.post("/documents/<int:document_id>/confirm")
@login_required
def confirm_document(document_id):
    uid=session["user_id"]; c=db(); doc=c.execute("SELECT * FROM documents WHERE id=? AND user_id=?",(document_id,uid)).fetchone()
    if not doc: c.close(); return "Not found",404
    fields=json.loads(doc["extracted_data"] or "[]"); selected=set(request.form.getlist("field")); approved=[]
    for i,field in enumerate(fields):
        if str(i) not in selected: continue
        value=request.form.get(f"value_{i}",field.get("value","")).strip()
        if value:
            if field.get("key")=="skills":
                field["skills"]=detect_skills(value); field["value"] = ", ".join(field["skills"])
            else: field["value"]=value
            approved.append(field)
    now=datetime.now().isoformat()
    for field in approved:
        if field["key"]=="skills":
            for name in field.get("skills",[]):
                if not c.execute("SELECT id FROM skills WHERE user_id=? AND lower(name)=lower(?)",(uid,name)).fetchone(): c.execute("INSERT INTO skills(user_id,name,level,source) VALUES(?,?,60,?)",(uid,name,f"document:{doc['original_name']}"))
        elif field["key"] in {"issuer","title","role","duration","score","date"}:
            pass
    values={x["key"]:x["value"] for x in approved}
    # Confirmed internship evidence is integrated into the existing profile table.
    if doc["doc_type"]=="Internship" and any(k in values for k in ("issuer","role","duration")):
        c.execute("INSERT INTO internships(user_id,company,role,duration,description) VALUES(?,?,?,?,?)",(uid,values.get("issuer",""),values.get("role",values.get("title","Internship")),values.get("duration",values.get("date","")),f"Confirmed from {doc['original_name']}"))
    # Academic institution / qualification is captured only when both are identifiable.
    if doc["doc_type"]=="Academic" and values.get("issuer") and values.get("title"):
        c.execute("INSERT INTO education(user_id,degree,institution,year,score) VALUES(?,?,?,?,?)",(uid,values["title"],values["issuer"],values.get("date",""),values.get("score","")))
    c.execute("UPDATE documents SET extracted_data=?,confirmed_at=? WHERE id=? AND user_id=?",(json.dumps(fields),now,document_id,uid)); c.commit(); c.close()
    log(uid,f"Confirmed extracted fields for {doc['original_name']}"); flash(f"Confirmed {len(approved)} extracted field(s). Approved skills and supported profile details were added.","success"); return redirect(url_for("documents"))

@app.route("/analysis")
@login_required
def analysis_page():
    uid=session["user_id"]; result=analyze(uid)
    c=db(); c.execute("INSERT INTO analysis_history(user_id,target_role,match_score,readiness_score,details,created_at) VALUES(?,?,?,?,?,?)",
                      (uid,result["role"],result["match"],result["readiness"],json.dumps(result),datetime.now().isoformat())); c.commit(); c.close()
    return render_template("analysis.html",a=result)

@app.route("/roadmap")
@login_required
def roadmap():
    uid=session["user_id"]; result=analyze(uid); c=db()
    rows=c.execute("SELECT item,status,percent FROM progress WHERE user_id=? AND category='Skill' ORDER BY id DESC",(uid,)).fetchall(); c.close()
    saved={}
    for row in rows: saved.setdefault((row["item"] or "").casefold(),row)
    for item in result["roadmap"]:
        previous=saved.get(item["skill"].casefold())
        item["status"]=previous["status"] if previous else "Not Started"
        item["percent"]=previous["percent"] if previous else 0
    return render_template("roadmap.html",a=result)

@app.route("/progress",methods=["GET","POST"])
@login_required
def progress():
    uid=session["user_id"];c=db()
    if request.method=="POST":
        item=request.form.get("item","").strip()[:160]; category=request.form.get("category","Other"); status=request.form.get("status","Not Started")
        if not item or category not in {"Skill","Course","Project","Certification","Other"} or status not in {"Not Started","In Progress","Completed"}:
            c.close();flash("Enter a valid progress item, category, and status.","danger");return redirect(url_for("progress"))
        try:pct=max(0,min(int(request.form.get("percent",0)),100))
        except (TypeError,ValueError):pct=0
        if status=="Completed":pct=100
        old=c.execute("SELECT id FROM progress WHERE user_id=? AND lower(item)=lower(?) AND category=? ORDER BY id DESC LIMIT 1",(uid,item,category)).fetchone()
        if old:c.execute("UPDATE progress SET status=?,percent=?,due_date=? WHERE id=? AND user_id=?",(status,pct,request.form.get("due_date","") or None,old["id"],uid))
        else:c.execute("INSERT INTO progress(user_id,item,category,status,percent,due_date) VALUES(?,?,?,?,?,?)",(uid,item,category,status,pct,request.form.get("due_date","") or None))
        c.commit();notify(uid,"Progress tracker updated.")
    rows=c.execute("SELECT * FROM progress WHERE user_id=? ORDER BY id DESC",(uid,)).fetchall();c.close();return render_template("progress.html",rows=rows,a=analyze(uid))

@app.post("/progress/<int:item_id>")
@login_required
def update_progress(item_id):
    uid=session["user_id"]; status=request.form.get("status","Not Started")
    if status not in {"Not Started","In Progress","Completed"}:return "Invalid status",400
    try:percent=max(0,min(int(request.form.get("percent",0)),100))
    except (TypeError,ValueError):return "Invalid progress value",400
    if status=="Completed":percent=100
    c=db(); owned=c.execute("SELECT id FROM progress WHERE id=? AND user_id=?",(item_id,uid)).fetchone()
    if not owned:c.close();return "Not found",404
    c.execute("UPDATE progress SET status=?,percent=? WHERE id=? AND user_id=?",(status,percent,item_id,uid));c.commit();c.close()
    notify(uid,"Progress tracker updated.");return redirect(url_for("progress"))

@app.route("/resources")
@login_required
def resources():
    uid=session["user_id"]
    a=analyze(uid)
    c=db()
    saved_skill_count=c.execute("SELECT COUNT(*) AS n FROM skills WHERE user_id=?",(uid,)).fetchone()["n"]
    c.close()
    # Skill recommendations are already represented by the ranked learning cards.
    # Keep only the distinct project/certification actions here to avoid duplicates.
    actions=[item for item in a["recommendations"] if item.get("type") in {"Project","Certification"}]
    return render_template("resources.html",a=a,actions=actions,has_skill_data=saved_skill_count>0,roles=ROLES)

@app.route("/simulation",methods=["GET","POST"])
@login_required
def simulation():
    uid=session["user_id"]
    c=db()
    profile=c.execute("SELECT target_role FROM profiles WHERE user_id=?",(uid,)).fetchone()
    saved_skills={row["name"].casefold():row["level"] for row in c.execute("SELECT name,level FROM skills WHERE user_id=?",(uid,)).fetchall()}
    c.close()
    default_role=profile["target_role"] if profile and profile["target_role"] in ROLES else "Python Developer"
    role=request.values.get("role",default_role)
    if role not in ROLES:role=default_role
    baseline=analyze(uid,role_override=role)
    role_skills=list(ROLES[role].get("skills",{}))
    values={name:max(0,min(int(saved_skills.get(name.casefold(),0)),100)) for name in role_skills}
    counts={"projects":baseline["projects"],"internships":baseline["internships"],"certificates":baseline["certs"]}
    scenario=None
    if request.method=="POST":
        for index,name in enumerate(role_skills):
            try:values[name]=max(0,min(int(request.form.get(f"skill_{index}",values[name])),100))
            except (TypeError,ValueError):pass
        for key in counts:
            try:counts[key]=max(0,min(int(request.form.get(key,counts[key])),100))
            except (TypeError,ValueError):pass
        scenario=analyze(uid,role_override=role,skill_overrides=values,evidence_overrides=counts)
    controls=[{"name":name,"current":max(0,min(int(saved_skills.get(name.casefold(),0)),100)),"value":values[name]} for name in role_skills]
    return render_template("simulation.html",roles=ROLES,role=role,controls=controls,counts=counts,baseline=baseline,scenario=scenario)

@app.route("/goals",methods=["GET","POST"])
@login_required
def goals():
    uid=session["user_id"];c=db()
    if request.method=="POST":
        title=request.form.get("title","").strip()[:160];description=request.form.get("description","").strip()[:2000]
        if not title:c.close();flash("Enter a goal title.","danger");return redirect(url_for("goals"))
        c.execute("INSERT INTO goals(user_id,title,description,target_date,status) VALUES(?,?,?,?,?)",(uid,title,description,request.form.get("target_date","")[:10],"Active"));c.commit();notify(uid,"New career goal created.")
    rows=c.execute("SELECT * FROM goals WHERE user_id=? ORDER BY id DESC",(uid,)).fetchall();c.close();return render_template("goals.html",rows=rows)

@app.post("/goals/<int:goal_id>")
@login_required
def update_goal(goal_id):
    uid=session["user_id"]; title=request.form.get("title","").strip()[:160]; description=request.form.get("description","").strip()[:2000]
    status=request.form.get("status","Active")
    if not title or status not in {"Active","In Progress","Completed","Paused"}:
        flash("Enter a valid goal title and status.","danger");return redirect(url_for("goals"))
    c=db(); owned=c.execute("SELECT id FROM goals WHERE id=? AND user_id=?",(goal_id,uid)).fetchone()
    if not owned:c.close();return "Not found",404
    c.execute("UPDATE goals SET title=?,description=?,target_date=?,status=? WHERE id=? AND user_id=?",
              (title,description,request.form.get("target_date","") or "",status,goal_id,uid));c.commit();c.close()
    log(uid,"Updated a career goal");flash("Goal updated.","success");return redirect(url_for("goals"))

@app.route("/notifications")
@login_required
def notifications():
    uid=session["user_id"];c=db();rows=c.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 50",(uid,)).fetchall();c.execute("UPDATE notifications SET is_read=1 WHERE user_id=?",(uid,));c.commit();c.close();return render_template("notifications.html",rows=rows)

@app.route("/activity")
@login_required
def activity():
    c=db();rows=c.execute("SELECT * FROM activity WHERE user_id=? ORDER BY id DESC LIMIT 50",(session["user_id"],)).fetchall();c.close();return render_template("activity.html",rows=rows)

@app.route("/career-explorer")
@login_required
def career_explorer():
    query=request.args.get("jobs_q","").strip()[:100]
    location=request.args.get("jobs_location","India").strip()[:100] or "India"
    jobs=[]; jobs_error=""
    if query:
        if not ADZUNA_APP_ID or not ADZUNA_APP_KEY:
            jobs_error="Live listings are not configured yet. Add ADZUNA_APP_ID and ADZUNA_APP_KEY to the server environment."
        else:
            jobs,jobs_error=_fetch_adzuna_jobs(query,location,int(time.time()//600))
    return render_template("career_explorer.html",roles=ROLES,jobs=jobs,jobs_error=jobs_error,
                           jobs_query=query,jobs_location=location,jobs_enabled=bool(ADZUNA_APP_ID and ADZUNA_APP_KEY))

@app.route("/career/<path:role>")
@login_required
def career(role):
    if role not in ROLES:return "Not found",404
    r=ROLES[role]
    prerequisites=r.get("prerequisites",{})
    graph=[{"skill":skill,"requires":prerequisites.get(skill,[]),
            "unlocks":[target for target,items in prerequisites.items() if skill in items]}
           for skill in r.get("skills",{})]
    return render_template("career.html",role=role,data=r,graph=graph,a=analyze(session["user_id"],role_override=role))

@app.post("/career/<path:role>/select")
@login_required
def select_career_role(role):
    if role not in ROLES:return "Not found",404
    uid=session["user_id"]; c=db()
    c.execute("UPDATE profiles SET target_role=?,updated_at=? WHERE user_id=?",(role,datetime.now().isoformat(),uid)); c.commit(); c.close()
    log(uid,"Selected target role: "+role); flash("Target role updated. Your analysis and roadmap now use "+role+".","success")
    return redirect(url_for("career",role=role))

@app.route("/report.csv")
@login_required
def report_csv():
    uid=session["user_id"];a=analyze(uid);u=current_user()
    rows=[["SkillGraph AI Career Report"],["Student",u["name"]],["Email",u["email"]],["Target Role",a["role"]],["Skill Match",f"{a['match']}%"],["Placement Readiness",f"{a['readiness']}%"],[],["Skill Gap","Current Level","Priority"]]
    rows += [[g["skill"],g["level"],g["priority"]] for g in a["gaps"]]
    def safe_cell(value):
        text=str(value or "")
        return "'"+text if text.startswith(("=","+","-","@","\t","\r")) else text
    out=io.StringIO();csv.writer(out).writerows([[safe_cell(value) for value in row] for row in rows])
    return Response(out.getvalue(),mimetype="text/csv",headers={"Content-Disposition":"attachment; filename=skillgraph-career-report.csv"})

@app.route("/api/analysis")
@login_required
def api_analysis():return jsonify(analyze(session["user_id"]))

@app.route("/api/profile")
@login_required
def api_profile():
    uid=session["user_id"];c=db();p=c.execute("SELECT * FROM profiles WHERE user_id=?",(uid,)).fetchone();c.close()
    return jsonify(dict(p) if p else {})

@app.route("/uploads/<path:name>")
@login_required
def uploaded(name):
    c=db(); owned=c.execute("SELECT 1 FROM documents WHERE user_id=? AND stored_name=?",(session["user_id"],name)).fetchone(); c.close()
    if not owned:return "Not found",404
    return send_from_directory(UPLOAD_DIR,name,as_attachment=False)

@app.route("/admin")
@login_required
@admin_required
def admin():
    c=db(); users=c.execute("SELECT id,name,email,role,created_at,last_login FROM users ORDER BY id DESC").fetchall()
    stats={"users":c.execute("SELECT COUNT(*) n FROM users WHERE role='student'").fetchone()["n"],
           "documents":c.execute("SELECT COUNT(*) n FROM documents").fetchone()["n"],
           "projects":c.execute("SELECT COUNT(*) n FROM projects").fetchone()["n"],
           "skills":c.execute("SELECT COUNT(*) n FROM skills").fetchone()["n"]}
    c.close();return render_template("admin.html",users=users,stats=stats)

init_db()

if __name__=="__main__":
    app.run(debug=False, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")))
