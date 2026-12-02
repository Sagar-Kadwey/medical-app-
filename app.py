"""MedicalApp - refill reminders, orders and expiry tracking for small pharmacies.

Single-file Flask app. Every query is parameterised and scoped by store_id.
Run:  python app.py      (or)   gunicorn app:app
"""
import os
import re
import csv
import io
import json
import uuid
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from urllib.parse import quote

from flask import (Flask, g, request, session, redirect, url_for, render_template,
                   render_template_string, flash, abort, send_file, jsonify, make_response)
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_COUNTRY = "91"
MAX_UPLOAD = 5 * 1024 * 1024  # 5 MB per prescription file

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
    MAX_CONTENT_LENGTH=6 * 1024 * 1024,
    DATABASE=os.environ.get("DATABASE_PATH", os.path.join(BASE_DIR, "medicalapp.db")),
    UPLOAD_DIR=os.environ.get("UPLOAD_DIR", os.path.join(BASE_DIR, "uploads")),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
)

DEFAULT_TPL_REMINDER = "Hi {name}, your refill may be due. Visit {store} or reply to order."
DEFAULT_TPL_READY = "Hi {name}, your order is ready at {store}. Please visit to collect it."

SCHEMA = """
CREATE TABLE IF NOT EXISTS stores(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, phone TEXT NOT NULL DEFAULT '',
  address TEXT NOT NULL DEFAULT '', lead_days INTEGER NOT NULL DEFAULT 5,
  warn1_days INTEGER NOT NULL DEFAULT 30, warn2_days INTEGER NOT NULL DEFAULT 60,
  tpl_reminder TEXT NOT NULL, tpl_ready TEXT NOT NULL, lang TEXT NOT NULL DEFAULT 'en',
  created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL REFERENCES stores(id),
  login TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS customers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL REFERENCES stores(id),
  name TEXT NOT NULL, whatsapp TEXT NOT NULL DEFAULT '', consent INTEGER NOT NULL DEFAULT 0,
  notes TEXT NOT NULL DEFAULT '', created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS purchases(
  id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL REFERENCES stores(id),
  customer_id INTEGER NOT NULL REFERENCES customers(id), medicine TEXT NOT NULL,
  quantity INTEGER NOT NULL, days_supply INTEGER NOT NULL, purchase_date TEXT NOT NULL,
  refill_date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Due', reminded_at TEXT);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL REFERENCES stores(id),
  customer_id INTEGER NOT NULL REFERENCES customers(id), items TEXT NOT NULL, image TEXT,
  status TEXT NOT NULL DEFAULT 'New', created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS medicines(
  id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL REFERENCES stores(id),
  name TEXT NOT NULL COLLATE NOCASE, barcode TEXT NOT NULL DEFAULT '', min_qty INTEGER NOT NULL DEFAULT 0,
  UNIQUE(store_id, name));
CREATE TABLE IF NOT EXISTS batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT, store_id INTEGER NOT NULL REFERENCES stores(id),
  medicine_id INTEGER NOT NULL REFERENCES medicines(id), batch_no TEXT NOT NULL COLLATE NOCASE,
  quantity INTEGER NOT NULL, expiry TEXT NOT NULL, unit_price REAL, status TEXT NOT NULL DEFAULT 'Active',
  UNIQUE(store_id, medicine_id, batch_no));
CREATE INDEX IF NOT EXISTS ix_cust ON customers(store_id);
CREATE INDEX IF NOT EXISTS ix_pur ON purchases(store_id, status, refill_date);
CREATE INDEX IF NOT EXISTS ix_ord ON orders(store_id, status);
CREATE INDEX IF NOT EXISTS ix_bat ON batches(store_id, status, expiry);
"""

# ----------------------------------------------------------------- database
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def q(sql, args=(), one=False):
    rows = get_db().execute(sql, args).fetchall()
    if one:
        return rows[0] if rows else None
    return rows


def run(sql, args=()):
    db = get_db()
    cur = db.execute(sql, args)
    db.commit()
    return cur.lastrowid


def init_db():
    db = get_db()
    db.executescript(SCHEMA)
    db.commit()


def sid():
    return g.store["id"]


# ----------------------------------------------------------------- helpers
def today():
    return datetime.now(IST).date()


def parse_date(s):
    try:
        return date.fromisoformat((s or "").strip())
    except ValueError:
        return None


def parse_int(s, lo, hi):
    try:
        v = int(str(s).strip())
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi else None


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def norm_phone(raw):
    """Digits with country code, e.g. '98765 43210' -> '919876543210'. None if invalid."""
    raw = (raw or "").strip()
    plus = raw.startswith("+") or raw.startswith("00")
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("00"):
        digits = digits[2:]
    if plus:
        if not 11 <= len(digits) <= 15:
            return None
        if digits.startswith(DEFAULT_COUNTRY) and len(digits) != 12:
            return None
        return digits
    digits = digits.lstrip("0")
    if len(digits) == 10 and digits[0] in "6789":
        return DEFAULT_COUNTRY + digits
    if len(digits) == 12 and digits.startswith(DEFAULT_COUNTRY) and digits[2] in "6789":
        return digits
    return None


def norm_login(s):
    s = (s or "").strip()
    if EMAIL_RE.match(s):
        return s.lower()
    return norm_phone(s)


def wa_link(number, text):
    return "https://wa.me/%s?text=%s" % (number, quote(text, safe=""))


def fill(tpl, name, medicine, store):
    return tpl.replace("{name}", name).replace("{medicine}", medicine).replace("{store}", store)


def expiry_tag(expiry_iso):
    """Returns (label_key, colour, days_left, n). Computed at query time from store thresholds."""
    d = parse_date(expiry_iso)
    days = (d - today()).days
    w1, w2 = g.store["warn1_days"], g.store["warn2_days"]
    if days < 0:
        return ("Expired", "red", days, 0)
    if days <= w1:
        return ("Expiring in {n} days", "orange", days, w1)
    if days <= w2:
        return ("Expiring in {n} days", "yellow", days, w2)
    return ("OK", "green", days, 0)


def refill_state(p):
    """Display state for a purchase row."""
    if p["status"] == "Purchased":
        return "Purchased"
    cutoff = (today() + timedelta(days=g.store["lead_days"])).isoformat()
    if p["refill_date"] > cutoff:
        return "Not due yet"
    return p["status"]  # Due / Reminded


def refill_label(refill_iso):
    days = (parse_date(refill_iso) - today()).days
    if days < 0:
        return t("Overdue by {n} days", n=-days)
    if days == 0:
        return t("Due today")
    return t("Due in {n} days", n=days)


def fmt_date(iso):
    d = parse_date(iso) if isinstance(iso, str) else iso
    return d.strftime("%d %b %Y").lstrip("0") if d else ""


def pretty_phone(n):
    n = n or ""
    if len(n) == 12 and n.startswith(DEFAULT_COUNTRY):
        return "+91 %s %s" % (n[2:7], n[7:])
    return "+" + n if n else ""


app.jinja_env.filters["pretty_phone"] = pretty_phone

from i18n import HI  # noqa: E402  (translation dictionary)


def t(s, **kw):
    lang = g.store["lang"] if g.get("store") else "en"
    out = HI.get(s, s) if lang == "hi" else s
    return out.format(**kw) if kw else out


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


@app.context_processor
def inject():
    return dict(t=t, csrf_token=csrf_token, expiry_tag=expiry_tag, refill_state=refill_state,
                refill_label=refill_label, fmt_date=fmt_date, today=today(), store=g.get("store"),
                ep=request.endpoint or "")


# ----------------------------------------------------------------- request hooks
@app.before_request
def load_user():
    g.user = g.store = None
    uid = session.get("uid")
    if uid:
        g.user = q("SELECT * FROM users WHERE id=?", (uid,), one=True)
        if g.user:
            g.store = q("SELECT * FROM stores WHERE id=?", (g.user["store_id"],), one=True)
        if not g.store:
            session.clear()


@app.before_request
def csrf_protect():
    if request.method == "POST":
        tok = request.form.get("_csrf") or request.headers.get("X-CSRF-Token") or ""
        if not tok or not secrets.compare_digest(tok, session.get("_csrf", "")):
            abort(400, "Your session expired. Please go back, refresh the page and try again.")


@app.after_request
def secure_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; frame-ancestors 'none'; form-action 'self' https://wa.me")
    return resp


def login_required(f):
    @wraps(f)
    def wrapper(*a, **k):
        if not g.store:
            return redirect(url_for("login"))
        return f(*a, **k)
    return wrapper


ERR_PAGE = """{% extends "base.html" %}{% block content %}
<div class="empty"><svg class="illus"><use href="#i-empty"/></svg>
<h2>{{ title }}</h2><p>{{ msg }}</p>
<a class="btn" href="{{ url_for('index') }}">{{ t('Go to Home') }}</a></div>{% endblock %}"""


@app.errorhandler(400)
def e400(e):
    return render_template_string(ERR_PAGE, title="Something went wrong", msg=getattr(e, "description", "")), 400


@app.errorhandler(404)
def e404(e):
    return render_template_string(ERR_PAGE, title="Page not found", msg="We couldn't find that page."), 404


@app.errorhandler(413)
def e413(e):
    flash("That file is too large. Please use a file under 5 MB.", "error")
    return redirect(request.referrer or url_for("index"))


def errors_out(errs, template, status=400, **ctx):
    for e in errs:
        flash(e, "error")
    return render_template(template, **ctx), status


# ----------------------------------------------------------------- auth
@app.route("/")
def index():
    return redirect(url_for("dashboard") if g.store else url_for("login"))


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if g.store:
        return redirect(url_for("dashboard"))
    f = request.form
    if request.method == "POST":
        name, pw = f.get("store_name", "").strip(), f.get("password", "")
        login = norm_login(f.get("login", ""))
        errs = []
        if not name:
            errs.append("Please enter your store name.")
        elif len(name) > 80:
            errs.append("Store name is too long (max 80 characters).")
        if not login:
            errs.append("Enter a valid email address or 10-digit mobile number.")
        elif q("SELECT 1 FROM users WHERE login=?", (login,), one=True):
            errs.append("An account with this email or phone already exists. Try logging in.")
        if len(pw) < 8:
            errs.append("Password must be at least 8 characters.")
        if errs:
            return errors_out(errs, "signup.html", form=f)
        now = datetime.now(IST).isoformat(timespec="seconds")
        store_id = run("INSERT INTO stores(name,tpl_reminder,tpl_ready,created) VALUES(?,?,?,?)",
                       (name, DEFAULT_TPL_REMINDER, DEFAULT_TPL_READY, now))
        uid = run("INSERT INTO users(store_id,login,password_hash) VALUES(?,?,?)",
                  (store_id, login, generate_password_hash(pw)))
        session.clear()
        session["uid"] = uid
        flash("Welcome! Your store is ready. Add your first customer.", "success")
        return redirect(url_for("dashboard"))
    return render_template("signup.html", form=f)


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.store:
        return redirect(url_for("dashboard"))
    f = request.form
    if request.method == "POST":
        login_id = norm_login(f.get("login", ""))
        user = q("SELECT * FROM users WHERE login=?", (login_id,), one=True) if login_id else None
        if user and check_password_hash(user["password_hash"], f.get("password", "")):
            session.clear()
            session["uid"] = user["id"]
            return redirect(url_for("dashboard"))
        return errors_out(["Email/phone or password is incorrect."], "login.html", form=f, status=401)
    return render_template("login.html", form=f)


@app.post("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


# ----------------------------------------------------------------- queries shared by pages
def refill_rows():
    cutoff = (today() + timedelta(days=g.store["lead_days"])).isoformat()
    return q("""SELECT p.*, c.name, c.whatsapp, c.consent FROM purchases p
                JOIN customers c ON c.id=p.customer_id AND c.store_id=p.store_id
                WHERE p.store_id=? AND p.status IN ('Due','Reminded') AND p.refill_date<=?
                ORDER BY p.refill_date, p.id""", (sid(), cutoff))


def pending_orders():
    return q("""SELECT o.*, c.name FROM orders o JOIN customers c ON c.id=o.customer_id
                WHERE o.store_id=? AND o.status IN ('New','Confirmed','Ready')
                ORDER BY CASE o.status WHEN 'New' THEN 0 WHEN 'Confirmed' THEN 1 ELSE 2 END, o.id DESC""", (sid(),))


def expiring_batches():
    cutoff = (today() + timedelta(days=g.store["warn2_days"])).isoformat()
    return q("""SELECT b.*, m.name AS medicine FROM batches b JOIN medicines m ON m.id=b.medicine_id
                WHERE b.store_id=? AND b.status='Active' AND b.expiry<=? ORDER BY b.expiry""", (sid(), cutoff))


def low_stock_rows():
    return q("""SELECT m.id, m.name, m.min_qty, m.barcode,
                  COALESCE(SUM(CASE WHEN b.status='Active' AND b.expiry>=? THEN b.quantity END),0) AS total
                FROM medicines m LEFT JOIN batches b ON b.medicine_id=m.id AND b.store_id=m.store_id
                WHERE m.store_id=? AND m.min_qty>0 GROUP BY m.id
                HAVING total < m.min_qty ORDER BY m.name""", (today().isoformat(), sid()))


# ----------------------------------------------------------------- dashboard
@app.route("/dashboard")
@login_required
def dashboard():
    refills, orders = refill_rows(), pending_orders()
    expiring, low = expiring_batches(), low_stock_rows()
    hour = datetime.now(IST).hour
    greet = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"
    return render_template("dashboard.html", greet=greet, refills=refills, orders=orders,
                           expiring=expiring, low=low)


# ----------------------------------------------------------------- customers
def customer_from_form(f, cid=None):
    name, raw = f.get("name", "").strip(), f.get("whatsapp", "").strip()
    consent = 1 if f.get("consent") else 0
    notes = f.get("notes", "").strip()
    errs, num = [], ""
    if not name:
        errs.append("Please enter the customer's name.")
    elif len(name) > 80:
        errs.append("Name is too long (max 80 characters).")
    if len(notes) > 500:
        errs.append("Notes are too long (max 500 characters).")
    if raw:
        num = norm_phone(raw)
        if not num:
            errs.append("That WhatsApp number doesn't look right. Enter a 10-digit mobile number (e.g. 98765 43210).")
    elif consent:
        errs.append("Add a WhatsApp number to allow reminders.")
    if num:
        dup = q("SELECT name FROM customers WHERE store_id=? AND whatsapp=? AND id!=?", (sid(), num, cid or 0), one=True)
        if dup:
            errs.append("%s already uses this number." % dup["name"])
    return dict(name=name, whatsapp=num, consent=consent, notes=notes[:500]), errs


@app.route("/customers")
@login_required
def customers():
    term = request.args.get("q", "").strip()[:60]
    like = "%" + term.replace("%", "").replace("_", "") + "%"
    rows = q("""SELECT c.*, (SELECT COUNT(*) FROM purchases p WHERE p.customer_id=c.id AND p.store_id=c.store_id
                   AND p.status IN ('Due','Reminded') AND p.refill_date<=?) AS due_count
                FROM customers c WHERE c.store_id=? AND (c.name LIKE ? OR c.whatsapp LIKE ?)
                ORDER BY c.name COLLATE NOCASE""",
             ((today() + timedelta(days=g.store["lead_days"])).isoformat(), sid(), like, like))
    return render_template("customers.html", mode="list", rows=rows, term=term)


@app.route("/customers/new", methods=["GET", "POST"])
@login_required
def customer_new():
    if request.method == "POST":
        data, errs = customer_from_form(request.form)
        if errs:
            return errors_out(errs, "customers.html", mode="form", c=request.form, editing=False)
        cid = run("INSERT INTO customers(store_id,name,whatsapp,consent,notes,created) VALUES(?,?,?,?,?,?)",
                  (sid(), data["name"], data["whatsapp"], data["consent"], data["notes"],
                   datetime.now(IST).isoformat(timespec="seconds")))
        flash("Customer added. Now record their purchase.", "success")
        return redirect(url_for("customer_detail", cid=cid, first=1))
    return render_template("customers.html", mode="form", c={}, editing=False)


def own_customer(cid):
    c = q("SELECT * FROM customers WHERE id=? AND store_id=?", (cid, sid()), one=True)
    if not c:
        abort(404)
    return c


@app.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
@login_required
def customer_edit(cid):
    c = own_customer(cid)
    if request.method == "POST":
        data, errs = customer_from_form(request.form, cid)
        if errs:
            return errors_out(errs, "customers.html", mode="form", c=request.form, editing=True, cust=c)
        run("UPDATE customers SET name=?,whatsapp=?,consent=?,notes=? WHERE id=? AND store_id=?",
            (data["name"], data["whatsapp"], data["consent"], data["notes"], cid, sid()))
        flash("Customer updated.", "success")
        return redirect(url_for("customer_detail", cid=cid))
    shown = dict(c)
    shown["whatsapp"] = pretty_phone(c["whatsapp"])
    return render_template("customers.html", mode="form", c=shown, editing=True, cust=c)


def medicine_names():
    names = [r[0] for r in q("SELECT DISTINCT medicine FROM purchases WHERE store_id=? ORDER BY medicine COLLATE NOCASE", (sid(),))]
    for r in q("SELECT name FROM medicines WHERE store_id=? ORDER BY name", (sid(),)):
        if r[0] not in names:
            names.append(r[0])
    return names


def render_customer(cid, status=200, form=None, **kw):
    c = own_customer(cid)
    purchases = q("SELECT * FROM purchases WHERE customer_id=? AND store_id=? ORDER BY purchase_date DESC, id DESC", (cid, sid()))
    orders = q("SELECT * FROM orders WHERE customer_id=? AND store_id=? ORDER BY id DESC", (cid, sid()))
    return render_template("customer_detail.html", c=c, purchases=purchases, orders=orders,
                           names=medicine_names(), form=form or {}, first=request.args.get("first"), **kw), status


@app.route("/customers/<int:cid>")
@login_required
def customer_detail(cid):
    return render_customer(cid)


@app.post("/customers/<int:cid>/purchase")
@login_required
def purchase_add(cid):
    own_customer(cid)
    f = request.form
    med = f.get("medicine", "").strip()
    qty = parse_int(f.get("quantity", "1"), 1, 10000)
    days = parse_int(f.get("days_supply", "30"), 1, 365)
    pdate = parse_date(f.get("purchase_date") or today().isoformat())
    errs = []
    if not med:
        errs.append("Please enter the medicine name.")
    elif len(med) > 80:
        errs.append("Medicine name is too long (max 80 characters).")
    if qty is None:
        errs.append("Quantity must be a whole number between 1 and 10000.")
    if days is None:
        errs.append("Days of supply must be a whole number between 1 and 365.")
    if pdate is None:
        errs.append("Please pick a valid purchase date.")
    elif pdate > today():
        errs.append("Purchase date can't be in the future.")
    if errs:
        for e in errs:
            flash(e, "error")
        return render_customer(cid, 400, form=f)
    refill = pdate + timedelta(days=days)
    # a new purchase of the same medicine closes the earlier open refill
    run("UPDATE purchases SET status='Purchased' WHERE store_id=? AND customer_id=? AND lower(medicine)=lower(?) AND status IN ('Due','Reminded')",
        (sid(), cid, med))
    run("INSERT INTO purchases(store_id,customer_id,medicine,quantity,days_supply,purchase_date,refill_date,status) VALUES(?,?,?,?,?,?,?,'Due')",
        (sid(), cid, med, qty, days, pdate.isoformat(), refill.isoformat()))
    flash("Purchase saved. Refill date: %s." % fmt_date(refill), "success")
    return redirect(url_for("customer_detail", cid=cid))


# ----------------------------------------------------------------- refills
@app.route("/refills")
@login_required
def refills():
    return render_template("refills.html", rows=refill_rows())


def own_purchase(pid):
    p = q("""SELECT p.*, c.name, c.whatsapp, c.consent FROM purchases p JOIN customers c ON c.id=p.customer_id
             WHERE p.id=? AND p.store_id=? AND c.store_id=?""", (pid, sid(), sid()), one=True)
    if not p:
        abort(404)
    return p


def reminder_link(p):
    text = fill(g.store["tpl_reminder"], p["name"], p["medicine"], g.store["name"])
    return wa_link(p["whatsapp"], text)


app.jinja_env.globals["reminder_link"] = lambda p: reminder_link(p)


@app.post("/refills/<int:pid>/remind")
@login_required
def refill_remind(pid):
    p = own_purchase(pid)
    ajax = request.headers.get("X-Requested-With") == "fetch"
    if not p["consent"] or not p["whatsapp"]:
        flash("%s hasn't agreed to reminders, so no message was prepared." % p["name"], "error")
        return (jsonify(ok=False), 403) if ajax else redirect(url_for("refills"))
    if p["status"] == "Due":
        run("UPDATE purchases SET status='Reminded', reminded_at=? WHERE id=? AND store_id=?",
            (today().isoformat(), pid, sid()))
    return jsonify(ok=True) if ajax else redirect(reminder_link(p))


@app.post("/refills/<int:pid>/purchased")
@login_required
def refill_purchased(pid):
    own_purchase(pid)
    run("UPDATE purchases SET status='Purchased' WHERE id=? AND store_id=?", (pid, sid()))
    flash("Marked as purchased.", "success")
    return redirect(request.referrer or url_for("refills"))


# ----------------------------------------------------------------- orders
NEXT_STATUS = {"New": ["Confirmed", "Cancelled"], "Confirmed": ["Ready", "Cancelled"],
               "Ready": ["Delivered", "Cancelled"], "Delivered": [], "Cancelled": []}
ORDER_STATUSES = ["New", "Confirmed", "Ready", "Delivered", "Cancelled"]
EXT_OK = {"jpg": b"\xff\xd8\xff", "jpeg": b"\xff\xd8\xff", "png": b"\x89PNG\r\n\x1a\n", "webp": b"RIFF", "pdf": b"%PDF-"}
MIME = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "pdf": "application/pdf"}


def save_upload(file):
    """Validate (extension + magic bytes + size) and store under a random name."""
    name = file.filename or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in EXT_OK:
        return None, "Prescription must be a JPG, PNG, WebP or PDF file."
    head = file.stream.read(16)
    file.stream.seek(0, os.SEEK_END)
    size = file.stream.tell()
    file.stream.seek(0)
    if not head.startswith(EXT_OK[ext]) or (ext == "webp" and head[8:12] != b"WEBP"):
        return None, "That file doesn't look like a real %s. Please choose another." % ext.upper()
    if size > MAX_UPLOAD:
        return None, "That file is too large. Please use a file under 5 MB."
    ext = "jpg" if ext == "jpeg" else ext
    fn = uuid.uuid4().hex + "." + ext
    os.makedirs(app.config["UPLOAD_DIR"], exist_ok=True)
    file.save(os.path.join(app.config["UPLOAD_DIR"], fn))
    return fn, None


@app.route("/orders")
@login_required
def orders():
    flt = request.args.get("s", "pending")
    if flt == "pending":
        rows = pending_orders()
    elif flt in ORDER_STATUSES:
        rows = q("SELECT o.*, c.name FROM orders o JOIN customers c ON c.id=o.customer_id WHERE o.store_id=? AND o.status=? ORDER BY o.id DESC", (sid(), flt))
    else:
        flt = "all"
        rows = q("SELECT o.*, c.name FROM orders o JOIN customers c ON c.id=o.customer_id WHERE o.store_id=? ORDER BY o.id DESC", (sid(),))
    return render_template("orders.html", mode="list", rows=rows, flt=flt, statuses=ORDER_STATUSES)


@app.route("/orders/new", methods=["GET", "POST"])
@login_required
def order_new():
    custs = q("SELECT id,name,whatsapp FROM customers WHERE store_id=? ORDER BY name COLLATE NOCASE", (sid(),))
    if request.method == "POST":
        f = request.form
        cid = parse_int(f.get("customer_id"), 1, 10**9)
        items = f.get("items", "").strip()
        errs, fn = [], None
        if not cid or not q("SELECT 1 FROM customers WHERE id=? AND store_id=?", (cid, sid()), one=True):
            errs.append("Please choose a customer. New customer? Add them first.")
        if not items:
            errs.append("Please type what the customer ordered.")
        elif len(items) > 1000:
            errs.append("Order text is too long (max 1000 characters).")
        file = request.files.get("prescription")
        if file and file.filename and not errs:
            fn, err = save_upload(file)
            if err:
                errs.append(err)
        if errs:
            return errors_out(errs, "orders.html", mode="form", custs=custs, f=f)
        oid = run("INSERT INTO orders(store_id,customer_id,items,image,status,created) VALUES(?,?,?,?, 'New', ?)",
                  (sid(), cid, items, fn, datetime.now(IST).isoformat(timespec="seconds")))
        flash("Order logged.", "success")
        return redirect(url_for("order_detail", oid=oid))
    return render_template("orders.html", mode="form", custs=custs, f={"customer_id": request.args.get("customer_id", "")})


def own_order(oid):
    o = q("""SELECT o.*, c.name, c.whatsapp, c.consent FROM orders o JOIN customers c ON c.id=o.customer_id
             WHERE o.id=? AND o.store_id=? AND c.store_id=?""", (oid, sid(), sid()), one=True)
    if not o:
        abort(404)
    return o


def ready_link(o):
    return wa_link(o["whatsapp"], fill(g.store["tpl_ready"], o["name"], "", g.store["name"]))


app.jinja_env.globals["ready_link"] = lambda o: ready_link(o)


@app.route("/orders/<int:oid>")
@login_required
def order_detail(oid):
    o = own_order(oid)
    return render_template("order_detail.html", o=o, nexts=NEXT_STATUS[o["status"]],
                           is_pdf=bool(o["image"] and o["image"].endswith(".pdf")))


@app.post("/orders/<int:oid>/status")
@login_required
def order_status(oid):
    o = own_order(oid)
    new = request.form.get("status", "")
    if new not in NEXT_STATUS[o["status"]]:
        flash("That status change isn't allowed from %s." % o["status"], "error")
    else:
        run("UPDATE orders SET status=? WHERE id=? AND store_id=?", (new, oid, sid()))
        flash("Order marked %s." % new, "success")
    return redirect(url_for("order_detail", oid=oid))


@app.post("/orders/<int:oid>/notify")
@login_required
def order_notify(oid):
    o = own_order(oid)
    if not o["whatsapp"]:
        flash("This customer has no WhatsApp number saved.", "error")
        return redirect(url_for("order_detail", oid=oid))
    return redirect(ready_link(o))


@app.route("/orders/<int:oid>/prescription")
@login_required
def order_prescription(oid):
    o = own_order(oid)  # 404 unless it belongs to this store
    if not o["image"]:
        abort(404)
    fn = os.path.basename(o["image"])
    path = os.path.join(app.config["UPLOAD_DIR"], fn)
    if not os.path.isfile(path):
        abort(404)
    resp = send_file(path, mimetype=MIME[fn.rsplit(".", 1)[-1]], conditional=False)
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["Content-Disposition"] = "inline"
    return resp


# ----------------------------------------------------------------- stock
def stock_rows(flt):
    cutoff = (today() + timedelta(days=g.store["warn2_days"])).isoformat()
    sql = """SELECT b.*, m.name AS medicine, m.barcode FROM batches b JOIN medicines m ON m.id=b.medicine_id
             WHERE b.store_id=? AND b.status='Active'"""
    args = [sid()]
    if flt == "expiring":
        sql += " AND b.expiry<=?"
        args.append(cutoff)
    return q(sql + " ORDER BY b.expiry, m.name", args)


@app.route("/stock")
@login_required
def stock():
    flt = request.args.get("f", "all")
    if flt not in ("all", "expiring", "low"):
        flt = "all"
    rows = [] if flt == "low" else stock_rows(flt)
    low = low_stock_rows()
    mins = q("""SELECT m.id, m.name, m.min_qty,
                  COALESCE(SUM(CASE WHEN b.status='Active' AND b.expiry>=? THEN b.quantity END),0) AS total
                FROM medicines m LEFT JOIN batches b ON b.medicine_id=m.id AND b.store_id=m.store_id
                WHERE m.store_id=? GROUP BY m.id ORDER BY m.name""", (today().isoformat(), sid())) if flt == "low" else []
    return render_template("stock.html", mode="list", rows=rows, flt=flt, low=low, mins=mins)


def batch_from_form(f):
    """Validate one batch (from a form or a CSV row). Returns (data, errors)."""
    med = str(f.get("medicine", "") or "").strip()
    batch_no = str(f.get("batch_no", "") or "").strip()
    qty = parse_int(f.get("quantity"), 1, 1000000)
    exp = parse_date(f.get("expiry"))
    barcode = re.sub(r"[^0-9A-Za-z\-]", "", str(f.get("barcode", "") or ""))[:32]
    price_raw = str(f.get("unit_price", "") or "").strip()
    price, errs = None, []
    if not med:
        errs.append("Please enter the medicine name.")
    elif len(med) > 80:
        errs.append("Medicine name is too long (max 80 characters).")
    if not batch_no:
        errs.append("Please enter the batch number printed on the strip/box.")
    elif len(batch_no) > 40:
        errs.append("Batch number is too long (max 40 characters).")
    if qty is None:
        errs.append("Quantity must be a whole number of at least 1.")
    if exp is None:
        errs.append("Please pick a valid expiry date.")
    if price_raw:
        try:
            price = float(price_raw)
            if not 0 <= price <= 1000000:
                raise ValueError
        except ValueError:
            errs.append("Price per unit must be a number like 12.50.")
    m = q("SELECT * FROM medicines WHERE store_id=? AND name=? COLLATE NOCASE", (sid(), med), one=True) if med else None
    if m and batch_no and q("SELECT 1 FROM batches WHERE store_id=? AND medicine_id=? AND batch_no=? COLLATE NOCASE",
                            (sid(), m["id"], batch_no), one=True):
        errs.append("Batch %s of %s is already in your stock." % (batch_no, m["name"]))
    return dict(med=med, batch_no=batch_no, qty=qty, exp=exp, price=price, barcode=barcode), errs


def insert_batch(d):
    m = q("SELECT * FROM medicines WHERE store_id=? AND name=? COLLATE NOCASE", (sid(), d["med"]), one=True)
    if not m:
        mid = run("INSERT INTO medicines(store_id,name,barcode) VALUES(?,?,?)", (sid(), d["med"], d["barcode"]))
    else:
        mid = m["id"]
        if d["barcode"] and not m["barcode"]:
            run("UPDATE medicines SET barcode=? WHERE id=? AND store_id=?", (d["barcode"], mid, sid()))
    run("INSERT INTO batches(store_id,medicine_id,batch_no,quantity,expiry,unit_price,status) VALUES(?,?,?,?,?,?, 'Active')",
        (sid(), mid, d["batch_no"], d["qty"], d["exp"].isoformat(), d["price"]))


@app.route("/stock/add", methods=["GET", "POST"])
@login_required
def batch_add():
    names = [r[0] for r in q("SELECT name FROM medicines WHERE store_id=? ORDER BY name", (sid(),))]
    if request.method == "POST":
        d, errs = batch_from_form(request.form)
        if errs:
            return errors_out(errs, "stock.html", mode="form", f=request.form, names=names)
        insert_batch(d)
        if d["exp"] < today():
            flash("Batch saved, but it is already expired. Check the date if that's a mistake.", "warning")
        else:
            flash("Batch added.", "success")
        return redirect(url_for("stock"))
    return render_template("stock.html", mode="form", f={}, names=names)


@app.get("/stock/lookup")
@login_required
def stock_lookup():
    bc = re.sub(r"[^0-9A-Za-z\-]", "", request.args.get("barcode", ""))[:32]
    m = q("SELECT name FROM medicines WHERE store_id=? AND barcode=? AND barcode!=''", (sid(), bc), one=True) if bc else None
    return jsonify(name=m["name"] if m else None)


@app.post("/stock/min")
@login_required
def stock_min():
    mid = parse_int(request.form.get("medicine_id"), 1, 10**9)
    qty = parse_int(request.form.get("min_qty"), 0, 1000000)
    m = q("SELECT name FROM medicines WHERE id=? AND store_id=?", (mid, sid()), one=True) if mid else None
    if not m:
        abort(404)
    if qty is None:
        flash("Minimum quantity must be a whole number (0 or more).", "error")
    else:
        run("UPDATE medicines SET min_qty=? WHERE id=? AND store_id=?", (qty, mid, sid()))
        flash("Minimum for %s saved." % m["name"] if qty else "Low-stock alert turned off for %s." % m["name"], "success")
    return redirect(url_for("stock", f="low"))


# ---- distributor returns ----
BATCH_NEXT = {"Active": ["Return", "Discarded"], "Return": ["Returned", "Discarded", "Active"], "Returned": [], "Discarded": []}
BATCH_MSG = {"Return": "Marked to return to the distributor.", "Returned": "Marked as returned.",
             "Discarded": "Marked as discarded.", "Active": "Moved back to active stock."}


@app.post("/stock/<int:bid>/status")
@login_required
def batch_status(bid):
    b = q("SELECT * FROM batches WHERE id=? AND store_id=?", (bid, sid()), one=True)
    if not b:
        abort(404)
    new = request.form.get("status", "")
    if new not in BATCH_NEXT[b["status"]]:
        flash("That change isn't allowed for a batch that is %s." % b["status"], "error")
    else:
        run("UPDATE batches SET status=? WHERE id=? AND store_id=?", (new, bid, sid()))
        flash(BATCH_MSG[new], "success")
    return redirect(request.referrer or url_for("stock"))


@app.route("/returns")
@login_required
def returns():
    rows = q("""SELECT b.*, m.name AS medicine FROM batches b JOIN medicines m ON m.id=b.medicine_id
                WHERE b.store_id=? AND b.status IN ('Return','Returned','Discarded') ORDER BY b.expiry""", (sid(),))
    groups = {s: [r for r in rows if r["status"] == s] for s in ("Return", "Returned", "Discarded")}
    return render_template("returns.html", groups=groups)


# ----------------------------------------------------------------- more / settings
@app.route("/more")
@login_required
def more():
    return render_template("settings.html", section="more")


ADVICE_WORDS = ["stop taking", "start taking", "skip your", "skip the", "increase the dose", "reduce the dose", "decrease the dose",
                "double the dose", "change your dose", "change the dose", "change your medicine", "dosage"]
ALLOWED_PLACEHOLDERS = {"{name}", "{medicine}", "{store}"}


def check_template(txt, label):
    errs = []
    if not txt.strip():
        errs.append("%s can't be empty." % label)
    elif len(txt) > 300:
        errs.append("%s is too long (max 300 characters)." % label)
    else:
        if any(p not in ALLOWED_PLACEHOLDERS for p in re.findall(r"\{[^{}]*\}", txt)):
            errs.append("%s can only use {name}, {medicine} and {store}." % label)
        if any(w in txt.lower() for w in ADVICE_WORDS):
            errs.append("%s must not advise starting, stopping or changing medicine. Keep it neutral." % label)
    return errs


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    cur = g.store
    if request.method == "POST":
        f = request.form
        gv = lambda k: f.get(k, cur[k] if k in cur.keys() else "")
        name, phone, addr = str(gv("name")).strip(), str(gv("phone")).strip(), str(gv("address")).strip()
        lead, w1, w2 = parse_int(gv("lead_days"), 1, 30), parse_int(gv("warn1_days"), 1, 365), parse_int(gv("warn2_days"), 1, 365)
        lang = gv("lang")
        tr, tready = str(gv("tpl_reminder")), str(gv("tpl_ready"))
        errs = []
        if not name:
            errs.append("Store name can't be empty.")
        elif len(name) > 80:
            errs.append("Store name is too long (max 80 characters).")
        if phone and not norm_phone(phone):
            errs.append("That store phone number doesn't look right.")
        if len(addr) > 200:
            errs.append("Address is too long (max 200 characters).")
        if lead is None:
            errs.append("Reminder lead time must be between 1 and 30 days.")
        if w1 is None or w2 is None:
            errs.append("Expiry warning days must be between 1 and 365.")
        elif w1 >= w2:
            errs.append("The first expiry warning (e.g. 30 days) must be shorter than the second (e.g. 60 days).")
        if lang not in ("en", "hi"):
            errs.append("Please choose English or Hindi.")
        errs += check_template(tr, "The reminder message") + check_template(tready, "The order-ready message")
        if errs:
            return errors_out(errs, "settings.html", section="settings", s=dict(f.items()))
        run("""UPDATE stores SET name=?, phone=?, address=?, lead_days=?, warn1_days=?, warn2_days=?, lang=?,
               tpl_reminder=?, tpl_ready=? WHERE id=?""", (name, phone, addr, lead, w1, w2, lang, tr.strip(), tready.strip(), sid()))
        flash("Settings saved.", "success")
        return redirect(url_for("settings"))
    return render_template("settings.html", section="settings", s=dict(cur))


# ----------------------------------------------------------------- analytics (pure SVG)
def inr(x):
    n = int(round(x or 0))
    s_ = str(abs(n))
    if len(s_) > 3:
        head, tail = s_[:-3], s_[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s_ = ",".join(parts + [tail])
    return "\u20b9" + ("-" if n < 0 else "") + s_


app.jinja_env.filters["inr"] = inr


@app.route("/analytics")
@login_required
def analytics():
    t0 = today()
    monday = t0 - timedelta(days=t0.weekday())
    weeks = [monday - timedelta(weeks=i) for i in range(7, -1, -1)]
    counts = {w: 0 for w in weeks}
    for r in q("SELECT substr(created,1,10) AS d FROM orders WHERE store_id=? AND substr(created,1,10)>=?", (sid(), weeks[0].isoformat())):
        d = parse_date(r["d"])
        if d:
            counts[d - timedelta(days=d.weekday())] = counts.get(d - timedelta(days=d.weekday()), 0) + 1
    top = max(list(counts.values()) + [1])
    bars = []
    for i, w in enumerate(weeks):
        h = round(counts[w] / top * 100)
        bars.append(dict(x=14 + i * 38, y=120 - h, h=h, n=counts[w], label=w.strftime("%d %b").lstrip("0")))
    since = (t0 - timedelta(days=90)).isoformat()
    row = q("""SELECT COUNT(*) AS sent, COALESCE(SUM(status='Purchased'),0) AS bought FROM purchases
               WHERE store_id=? AND reminded_at IS NOT NULL AND reminded_at>=?""", (sid(), since), one=True)
    pct = round(100 * row["bought"] / row["sent"]) if row["sent"] else 0
    w1 = (t0 + timedelta(days=g.store["warn1_days"])).isoformat()
    w2 = (t0 + timedelta(days=g.store["warn2_days"])).isoformat()
    val = q("""SELECT COALESCE(SUM(CASE WHEN expiry<? THEN quantity*unit_price END),0) AS expired,
                      COALESCE(SUM(CASE WHEN expiry>=? AND expiry<=? THEN quantity*unit_price END),0) AS soon,
                      COALESCE(SUM(CASE WHEN expiry>? AND expiry<=? THEN quantity*unit_price END),0) AS later,
                      COUNT(CASE WHEN unit_price IS NULL AND expiry<=? THEN 1 END) AS unpriced
               FROM batches WHERE store_id=? AND status='Active'""",
            (t0.isoformat(), t0.isoformat(), w1, w1, w2, w2, sid()), one=True)
    total = (val["expired"] + val["soon"] + val["later"]) or 1
    seg = [("red", val["expired"]), ("orange", val["soon"]), ("yellow", val["later"])]
    x, segs = 0, []
    for colour, v in seg:
        w = round(v / total * 300)
        segs.append((colour, x, w))
        x += w
    return render_template("settings.html", section="analytics", bars=bars, sent=row["sent"], bought=row["bought"], pct=pct,
                           val=val, segs=segs, total_orders=sum(counts.values()))


# ----------------------------------------------------------------- CSV import
CSV_SPECS = {
    "customers": dict(required=["name"], optional=["whatsapp", "consent", "notes"],
                      sample="name,whatsapp,consent,notes\nAsha Verma,98765 43210,yes,Prefers evening\nRakesh Gupta,98765 43211,no,\n"),
    "stock": dict(required=["medicine", "batch_no", "quantity", "expiry"], optional=["unit_price", "barcode"],
                  sample="medicine,batch_no,quantity,expiry,unit_price,barcode\nParacetamol 500mg,PC2501,120,2027-08-31,18.50,8900000000011\nCetirizine 10mg,CT2502,60,2027-03-31,22,\n"),
}
CSV_MAX_BYTES, CSV_MAX_ROWS = 1024 * 1024, 2000


def import_dir():
    p = os.path.join(app.config["UPLOAD_DIR"], "_imports")
    os.makedirs(p, exist_ok=True)
    return p


@app.route("/import")
@login_required
def import_csv():
    return render_template("settings.html", section="import")


@app.get("/import/sample/<kind>.csv")
@login_required
def import_sample(kind):
    if kind not in CSV_SPECS:
        abort(404)
    resp = make_response(CSV_SPECS[kind]["sample"])
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=sample_%s.csv" % kind
    return resp


def read_csv(file, spec):
    """Returns (rows[list of (line_no, dict)], error_message)."""
    raw = file.read(CSV_MAX_BYTES + 1)
    if len(raw) > CSV_MAX_BYTES:
        return None, "That file is too large (max 1 MB)."
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "Could not read the file. Save it as CSV (UTF-8) and try again."
    lines = list(csv.reader(io.StringIO(text)))
    if not lines or not any(c.strip() for c in lines[0]):
        return None, "The file is empty."
    header = [h.strip().lower() for h in lines[0]]
    missing = [h for h in spec["required"] if h not in header]
    if missing:
        return None, "Missing column(s): %s. Download the sample file to see the format." % ", ".join(missing)
    rows = []
    for i, cells in enumerate(lines[1:], start=2):
        if not any(c.strip() for c in cells):
            continue
        rows.append((i, {h: (cells[j].strip() if j < len(cells) else "") for j, h in enumerate(header)}))
    if not rows:
        return None, "The file has a header but no data rows."
    if len(rows) > CSV_MAX_ROWS:
        return None, "Too many rows (max %d per file)." % CSV_MAX_ROWS
    return rows, None


@app.post("/import/preview")
@login_required
def import_preview():
    kind = request.form.get("kind", "")
    file = request.files.get("file")
    if kind not in CSV_SPECS:
        flash("Choose what you are importing.", "error")
        return render_template("settings.html", section="import"), 400
    if not file or not file.filename:
        flash("Please choose a CSV file.", "error")
        return render_template("settings.html", section="import"), 400
    if not file.filename.lower().endswith(".csv"):
        flash("Only .csv files are supported.", "error")
        return render_template("settings.html", section="import"), 400
    rows, err = read_csv(file, CSV_SPECS[kind])
    if err:
        flash(err, "error")
        return render_template("settings.html", section="import"), 400
    results, good, seen = [], [], set()
    for line, r in rows:
        if kind == "customers":
            f = {"name": r.get("name", ""), "whatsapp": r.get("whatsapp", ""), "notes": r.get("notes", ""),
                 "consent": "1" if r.get("consent", "").lower() in ("1", "yes", "y", "true", "x") else ""}
            data, errs = customer_from_form(f)
            key = data["whatsapp"] or None
            if key and key in seen:
                errs.append("This number appears twice in the file.")
            if key:
                seen.add(key)
            show = [data["name"], pretty_phone(data["whatsapp"]), "Yes" if data["consent"] else "No"]
            payload = data
        else:
            d, errs = batch_from_form(r)
            key = (d["med"].lower(), d["batch_no"].lower())
            if key in seen:
                errs.append("This medicine + batch appears twice in the file.")
            seen.add(key)
            show = [d["med"], d["batch_no"], d["qty"] if d["qty"] is not None else "", d["exp"].isoformat() if d["exp"] else ""]
            payload = dict(med=d["med"], batch_no=d["batch_no"], qty=d["qty"], exp=d["exp"].isoformat() if d["exp"] else None,
                           price=d["price"], barcode=d["barcode"])
        results.append(dict(line=line, show=show, errors=errs))
        if not errs:
            good.append(payload)
    token = None
    if good:
        token = uuid.uuid4().hex
        with open(os.path.join(import_dir(), token + ".json"), "w") as fh:
            json.dump(dict(store_id=sid(), kind=kind, rows=good), fh)
    heads = ["Name", "WhatsApp", "Consent"] if kind == "customers" else ["Medicine", "Batch", "Qty", "Expiry"]
    return render_template("settings.html", section="preview", kind=kind, results=results[:200], total=len(results),
                           n_good=len(good), n_bad=len(results) - len(good), heads=heads, token=token)


@app.post("/import/confirm")
@login_required
def import_confirm():
    token = request.form.get("token", "")
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        abort(400, "That import has expired. Please upload the file again.")
    path = os.path.join(import_dir(), token + ".json")
    if not os.path.isfile(path):
        abort(400, "That import has expired or was already done. Please upload the file again.")
    with open(path) as fh:
        job = json.load(fh)
    if job.get("store_id") != sid():
        abort(404)
    os.remove(path)
    done = skipped = 0
    for r in job["rows"]:
        if job["kind"] == "customers":
            if r["whatsapp"] and q("SELECT 1 FROM customers WHERE store_id=? AND whatsapp=?", (sid(), r["whatsapp"]), one=True):
                skipped += 1
                continue
            run("INSERT INTO customers(store_id,name,whatsapp,consent,notes,created) VALUES(?,?,?,?,?,?)",
                (sid(), r["name"], r["whatsapp"], r["consent"], r["notes"], datetime.now(IST).isoformat(timespec="seconds")))
        else:
            d = dict(r, exp=parse_date(r["exp"]))
            m = q("SELECT id FROM medicines WHERE store_id=? AND name=? COLLATE NOCASE", (sid(), d["med"]), one=True)
            if m and q("SELECT 1 FROM batches WHERE store_id=? AND medicine_id=? AND batch_no=? COLLATE NOCASE", (sid(), m["id"], d["batch_no"]), one=True):
                skipped += 1
                continue
            insert_batch(d)
        done += 1
    flash("Imported %d row(s)%s." % (done, (", skipped %d duplicate(s)" % skipped) if skipped else ""), "success")
    return redirect(url_for("customers" if job["kind"] == "customers" else "stock"))




def bootstrap():
    with app.app_context():
        init_db()
        if os.environ.get("AUTO_SEED", "0") == "1":
            if get_db().execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 0:
                import seed
                seed.seed_demo(get_db())


bootstrap()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=os.environ.get("FLASK_DEBUG") == "1")
