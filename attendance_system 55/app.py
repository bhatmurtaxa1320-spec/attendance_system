"""Employee Attendance System with GPS geofencing (Flask; Postgres online, SQLite on your own computer)."""
import calendar
import csv
import hashlib
import io
import math
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("ATTENDANCE_DB", os.path.join(BASE, "attendance.db"))
# Local time zone as minutes ahead of UTC. 330 = India Standard Time.
TZ = timezone(timedelta(minutes=int(os.environ.get("TZ_OFFSET_MINUTES", "330"))))
def find_database_url():
    """DATABASE_URL, or the same address under a prefixed name such as STORAGE_URL."""
    names = ["DATABASE_URL", "POSTGRES_URL", "STORAGE_URL"]
    names += sorted(n for n in os.environ if n.endswith(("_DATABASE_URL", "_POSTGRES_URL")))
    for name in names:
        value = os.environ.get(name, "").strip().strip("'\"")
        if value.startswith(("postgres://", "postgresql://")):
            return value
    return ""


# A Postgres address is required on Vercel; without one, SQLite is used locally.
DATABASE_URL = find_database_url()
ON_VERCEL = any(os.environ.get(n) for n in ("VERCEL", "VERCEL_ENV", "AWS_LAMBDA_FUNCTION_NAME"))
IntegrityError = sqlite3.IntegrityError
DRIVER_ERROR = ""
if DATABASE_URL:
    try:
        import psycopg
        IntegrityError = psycopg.IntegrityError
    except Exception as exc:
        DRIVER_ERROR = type(exc).__name__
STATUSES = ["Present", "Late", "Half Day", "Absent", "Leave"]


def secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    if DATABASE_URL:  # the address contains a private password, so derive a key from it
        return hashlib.sha256(("session:" + DATABASE_URL).encode()).hexdigest()
    if ON_VERCEL:
        return secrets.token_hex(32)  # only used to show the "no database" page
    path = os.path.join(BASE, ".secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


# Vercel serves everything in public/ directly; Flask serves it when run locally.
app = Flask(__name__, static_folder="public", static_url_path="")
app.config.update(SECRET_KEY=secret_key(), SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=ON_VERCEL)


# ---------- database ----------
class Row(tuple):
    """Postgres row readable by position or column name, like sqlite3.Row."""
    def __new__(cls, names, values):
        row = super().__new__(cls, values)
        row.names = names
        return row

    def __getitem__(self, key):
        if isinstance(key, str):
            if key not in self.names:
                raise KeyError(key)
            key = self.names.index(key)
        return super().__getitem__(key)


def row_factory(cursor):
    names = [c.name for c in cursor.description or []]
    return lambda values: Row(names, values)


class Database:
    """The same small interface over SQLite and Postgres."""
    def __init__(self):
        if DATABASE_URL:
            # prepare_threshold=None keeps pooled connections (e.g. Neon) happy.
            self.conn = psycopg.connect(DATABASE_URL, row_factory=row_factory,
                                        prepare_threshold=None)
        else:
            self.conn = sqlite3.connect(DB_PATH)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")

    def execute(self, sql, params=()):
        if DATABASE_URL:
            return self.conn.execute(sql.replace("?", "%s"), tuple(params) or None)
        return self.conn.execute(sql, tuple(params))

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()


def db():
    if "db" not in g:
        g.db = Database()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn:
        conn.close()


def init_db():
    conn = Database()
    auto_id = "SERIAL PRIMARY KEY" if DATABASE_URL else "INTEGER PRIMARY KEY AUTOINCREMENT"
    if DATABASE_URL:  # stop two servers creating the tables at the same moment
        conn.execute("SELECT pg_advisory_xact_lock(724001)")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS users(
        id {auto_id},
        username TEXT NOT NULL,
        password TEXT NOT NULL,
        name TEXT NOT NULL,
        department TEXT DEFAULT '',
        role TEXT NOT NULL DEFAULT 'employee',
        active INTEGER NOT NULL DEFAULT 1)""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username ON users(lower(username))")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS attendance(
        id {auto_id},
        user_id INTEGER NOT NULL REFERENCES users(id),
        day TEXT NOT NULL,
        status TEXT NOT NULL,
        check_in TEXT, in_lat DOUBLE PRECISION, in_lng DOUBLE PRECISION, in_dist DOUBLE PRECISION,
        check_out TEXT, out_lat DOUBLE PRECISION, out_lng DOUBLE PRECISION, out_dist DOUBLE PRECISION,
        note TEXT DEFAULT '',
        UNIQUE(user_id, day))""")
    conn.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    defaults = {"office_lat": "", "office_lng": "", "radius": "100",
                "late_after": "09:30", "max_accuracy": "150"}
    for item in defaults.items():
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT DO NOTHING", item)
    conn.commit()
    conn.close()


def settings():
    return {r["key"]: r["value"] for r in db().execute("SELECT * FROM settings")}


def now():
    return datetime.now(TZ)


def today():
    return now().date()


def start_date():
    """The day the company set the website up. The calendar begins here."""
    row = db().execute("SELECT value FROM settings WHERE key='start_date'").fetchone()
    if not row:
        db().execute("INSERT INTO settings VALUES('start_date',?) ON CONFLICT DO NOTHING",
                     (today().isoformat(),))
        db().commit()
        return today()
    return datetime.strptime(row["value"], "%Y-%m-%d").date()


def distance_m(lat1, lng1, lat2, lng2):
    """Haversine distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))


def valid_coords(lat, lng):
    return math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180


# ---------- startup check ----------
ready = False


def startup_problem():
    """Create the tables. Return an explanation instead of crashing if that fails."""
    global ready
    if ready:
        return None
    if ON_VERCEL and not DATABASE_URL:
        return ("No database is connected.",
                "In Vercel open this project, go to Storage, create a Neon database, "
                "connect it to this project, then Redeploy.")
    if DRIVER_ERROR:
        return (f"The database package could not load ({DRIVER_ERROR}).",
                "Check that requirements.txt is uploaded and contains psycopg[binary]>=3.2, "
                "then Redeploy.")
    try:
        init_db()
    except Exception as exc:
        app.logger.exception("Database startup failed")
        # Only the error type is shown: full messages can contain the database address.
        return (f"Could not use the database ({type(exc).__name__}).",
                "Check the database address in Vercel environment variables, "
                "that the Neon database is active, then Redeploy. Details are in Vercel Logs.")
    ready = True
    return None


# ---------- security ----------
def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.context_processor
def company():
    row = db().execute("SELECT value FROM settings WHERE key='company_name'").fetchone()
    return {"company_name": row["value"] if row else ""}


@app.before_request
def guard():
    problem = startup_problem()
    if problem:
        return (f"<!doctype html><meta name=viewport content='width=device-width'>"
                f"<title>Setup needed</title><body style='font-family:sans-serif;padding:24px'>"
                f"<h2>Setup needed</h2><p><b>{problem[0]}</b></p><p>{problem[1]}</p>"), 503
    if request.method == "POST":
        sent = request.form.get("csrf", "")
        if not secrets.compare_digest(sent.encode(), session.get("csrf", "").encode()) or not sent:
            abort(400, "Session expired. Go back, refresh the page and try again.")
    g.user = None
    if session.get("uid"):
        g.user = db().execute("SELECT * FROM users WHERE id=? AND active=1",
                              (session["uid"],)).fetchone()
    has_admin = db().execute("SELECT 1 FROM users WHERE role='admin'").fetchone()
    if not has_admin and request.endpoint not in ("setup", "static"):
        return redirect(url_for("setup"))


def login_required(role=None):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                return redirect(url_for("login"))
            if role and g.user["role"] != role:
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


# ---------- auth ----------
@app.route("/setup", methods=["GET", "POST"])
def setup():
    if db().execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
        return redirect(url_for("login"))
    if request.method == "POST":
        company_name = request.form.get("company_name", "").strip()[:60]
        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if not company_name or not name or not username or len(password) < 6:
            flash("Fill all fields. Password needs at least 6 characters.", "error")
        else:
            # Saved once at first-time setup; no page in the site can change it.
            db().execute("INSERT INTO settings VALUES('company_name',?) ON CONFLICT DO NOTHING", (company_name,))
            db().execute("INSERT INTO settings VALUES('start_date',?) ON CONFLICT DO NOTHING",
                         (today().isoformat(),))
            db().execute("INSERT INTO users(username,password,name,role) VALUES(?,?,?,'admin')",
                         (username, generate_password_hash(password), name))
            db().commit()
            flash("Admin account created. Please log in.", "ok")
            return redirect(url_for("login"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = db().execute("SELECT * FROM users WHERE lower(username)=lower(?) AND active=1",
                            (request.form.get("username", "").strip(),)).fetchone()
        if user and check_password_hash(user["password"], request.form.get("password", "")):
            session.clear()
            session["uid"] = user["id"]
            return redirect(url_for("home"))
        flash("Wrong username or password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required()
def home():
    return redirect(url_for("dashboard" if g.user["role"] == "admin" else "my_attendance"))


@app.route("/password", methods=["GET", "POST"])
@login_required()
def password():
    if request.method == "POST":
        new = request.form.get("new", "")
        if not check_password_hash(g.user["password"], request.form.get("old", "")):
            flash("Current password is wrong.", "error")
        elif len(new) < 6:
            flash("New password needs at least 6 characters.", "error")
        else:
            db().execute("UPDATE users SET password=? WHERE id=?",
                         (generate_password_hash(new), g.user["id"]))
            db().commit()
            flash("Password changed.", "ok")
            return redirect(url_for("home"))
    return render_template("password.html")


# ---------- employee ----------
@app.route("/me")
@login_required("employee")
def my_attendance():
    today = now().date().isoformat()
    rec = db().execute("SELECT * FROM attendance WHERE user_id=? AND day=?",
                       (g.user["id"], today)).fetchone()
    history = db().execute("SELECT * FROM attendance WHERE user_id=? ORDER BY day DESC LIMIT 31",
                           (g.user["id"],)).fetchall()
    return render_template("employee.html", rec=rec, history=history, today=today, s=settings())


@app.route("/punch", methods=["POST"])
@login_required("employee")
def punch():
    back = redirect(url_for("my_attendance"))
    s = settings()
    if not s["office_lat"] or not s["office_lng"]:
        flash("Office location is not set yet. Ask your admin.", "error")
        return back
    try:
        lat = float(request.form["lat"])
        lng = float(request.form["lng"])
        acc = float(request.form["accuracy"])
    except (KeyError, ValueError):
        flash("Could not read your GPS location. Allow location access and retry.", "error")
        return back
    if not valid_coords(lat, lng) or not math.isfinite(acc) or acc < 0:
        flash("Invalid GPS data.", "error")
        return back
    if acc > float(s["max_accuracy"]):
        flash(f"GPS signal too weak (±{acc:.0f} m). Move near a window or outdoors and retry.", "error")
        return back
    dist = distance_m(lat, lng, float(s["office_lat"]), float(s["office_lng"]))
    if dist > float(s["radius"]):
        flash(f"You are {dist:.0f} m from the office. You must be within {s['radius']} m.", "error")
        return back

    t = now()
    day, clock = t.date().isoformat(), t.strftime("%H:%M")
    rec = db().execute("SELECT * FROM attendance WHERE user_id=? AND day=?",
                       (g.user["id"], day)).fetchone()
    action = request.form.get("action")
    if action == "in" and not rec:
        status = "Late" if clock > s["late_after"] else "Present"
        db().execute("""INSERT INTO attendance
                        (user_id,day,status,check_in,in_lat,in_lng,in_dist) VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                     (g.user["id"], day, status, clock, lat, lng, dist))
        flash(f"Checked in at {clock} ({status}).", "ok")
    elif action == "out" and rec and rec["check_in"] and not rec["check_out"]:
        db().execute("UPDATE attendance SET check_out=?,out_lat=?,out_lng=?,out_dist=? WHERE id=?",
                     (clock, lat, lng, dist, rec["id"]))
        flash(f"Checked out at {clock}.", "ok")
    else:
        flash("That action is not available for today.", "error")
    db().commit()
    return back


# ---------- admin ----------
def parse_day(value):
    """A date between the company's start date and today."""
    try:
        day = datetime.strptime(value or "", "%Y-%m-%d").date()
    except ValueError:
        day = today()
    return min(max(day, start_date()), today()).isoformat()


@app.route("/admin")
@login_required("admin")
def dashboard():
    day = parse_day(request.args.get("day"))
    rows = db().execute("""
        SELECT u.id AS uid, u.name, u.department, a.*
        FROM users u LEFT JOIN attendance a ON a.user_id=u.id AND a.day=?
        WHERE u.role='employee' AND (u.active=1 OR a.id IS NOT NULL)
        ORDER BY u.name""", (day,)).fetchall()
    counts = {k: sum(1 for r in rows if r["status"] == k) for k in STATUSES}
    counts["Not marked"] = sum(1 for r in rows if not r["status"])
    points = [{"name": r["name"], "lat": r["in_lat"], "lng": r["in_lng"], "time": r["check_in"]}
              for r in rows if r["in_lat"] is not None]
    return render_template("dashboard.html", rows=rows, day=day, counts=counts,
                           points=points, statuses=STATUSES, s=settings(),
                           first=start_date().isoformat(), last=today().isoformat())


@app.route("/admin/mark", methods=["POST"])
@login_required("admin")
def mark():
    day = parse_day(request.form.get("day"))
    uid = request.form.get("user_id", type=int)
    status = request.form.get("status")
    note = request.form.get("note", "").strip()[:200]
    emp = db().execute("SELECT 1 FROM users WHERE id=? AND role='employee'", (uid,)).fetchone()
    if request.form.get("day") != day:
        flash("Attendance can only be set from the start date up to today.", "error")
    elif not emp or status not in STATUSES:
        flash("Choose a status before saving.", "error")
    else:
        db().execute("""INSERT INTO attendance(user_id,day,status,note) VALUES(?,?,?,?)
                        ON CONFLICT(user_id,day) DO UPDATE SET status=excluded.status,
                        note=excluded.note""", (uid, day, status, note))
        db().commit()
        flash("Attendance saved.", "ok")
    return redirect(url_for("dashboard", day=day))


@app.route("/admin/calendar")
@login_required("admin")
def calendar_view():
    people = db().execute("SELECT id,name FROM users WHERE role='employee' ORDER BY name").fetchall()
    uid = request.args.get("uid", type=int)
    emp = next((p for p in people if p["id"] == uid), people[0] if people else None)
    first, last = start_date(), today()
    low, high = first.strftime("%Y-%m"), last.strftime("%Y-%m")
    try:
        month = datetime.strptime(request.args.get("month", ""), "%Y-%m").strftime("%Y-%m")
    except ValueError:
        month = high
    month = min(max(month, low), high)
    year, mon = int(month[:4]), int(month[5:])

    records = {}
    if emp:
        found = db().execute("SELECT * FROM attendance WHERE user_id=? AND day LIKE ?",
                             (emp["id"], month + "%")).fetchall()
        records = {r["day"]: r for r in found}

    weeks, counts = [], {k: 0 for k in STATUSES + ["Not marked"]}
    for week in calendar.Calendar().monthdatescalendar(year, mon):
        cells = []
        for d in week:
            if d.month != mon:
                cells.append(None)
                continue
            active = first <= d <= last
            rec = records.get(d.isoformat()) if active else None
            if active:
                counts[rec["status"] if rec else "Not marked"] += 1
            cells.append({"num": d.day, "iso": d.isoformat(), "active": active,
                          "rec": rec, "today": d == last})
        weeks.append(cells)

    def shift(step):
        index = year * 12 + mon - 1 + step
        value = f"{index // 12:04d}-{index % 12 + 1:02d}"
        return value if low <= value <= high else None

    return render_template("calendar.html", people=people, emp=emp, weeks=weeks, counts=counts,
                           month=month, title=f"{calendar.month_name[mon]} {year}",
                           prev=shift(-1), next=shift(1), low=low, high=high,
                           first=first.isoformat())


@app.route("/admin/employees", methods=["GET", "POST"])
@login_required("admin")
def employees():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        pw = request.form.get("password", "")
        dept = request.form.get("department", "").strip()
        if not name or not username or len(pw) < 6:
            flash("Name, username and a password of 6+ characters are required.", "error")
        else:
            try:
                db().execute("INSERT INTO users(username,password,name,department) VALUES(?,?,?,?)",
                             (username, generate_password_hash(pw), name, dept))
                db().commit()
                flash(f"{name} added.", "ok")
            except IntegrityError:
                flash("That username is already taken.", "error")
        return redirect(url_for("employees"))
    rows = db().execute("SELECT * FROM users WHERE role='employee' ORDER BY name").fetchall()
    return render_template("employees.html", rows=rows)


@app.route("/admin/employees/<int:uid>", methods=["POST"])
@login_required("admin")
def update_employee(uid):
    action = request.form.get("action")
    if action == "toggle":
        db().execute("UPDATE users SET active=1-active WHERE id=? AND role='employee'", (uid,))
        flash("Employee updated.", "ok")
    elif action == "reset":
        pw = request.form.get("password", "")
        if len(pw) < 6:
            flash("Password needs at least 6 characters.", "error")
        else:
            db().execute("UPDATE users SET password=? WHERE id=? AND role='employee'",
                         (generate_password_hash(pw), uid))
            flash("Password reset.", "ok")
    db().commit()
    return redirect(url_for("employees"))


@app.route("/admin/settings", methods=["GET", "POST"])
@login_required("admin")
def office():
    if request.method == "POST":
        try:
            lat = float(request.form["office_lat"])
            lng = float(request.form["office_lng"])
            radius = int(request.form["radius"])
            acc = int(request.form["max_accuracy"])
            late = datetime.strptime(request.form["late_after"], "%H:%M").strftime("%H:%M")
            if not valid_coords(lat, lng) or radius <= 0 or acc <= 0:
                raise ValueError
        except (KeyError, ValueError):
            flash("Please enter valid values in every field.", "error")
        else:
            values = {"office_lat": lat, "office_lng": lng, "radius": radius,
                      "max_accuracy": acc, "late_after": late}
            for key, value in values.items():
                db().execute("UPDATE settings SET value=? WHERE key=?", (str(value), key))
            db().commit()
            flash("Settings saved.", "ok")
        return redirect(url_for("office"))
    return render_template("settings.html", s=settings())


def safe_cell(v):
    """Stop spreadsheet apps treating user text as a formula."""
    text = "" if v is None else str(v)
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


@app.route("/admin/export")
@login_required("admin")
def export():
    month = parse_day(request.args.get("day"))[:7]
    rows = db().execute("""SELECT a.day,u.name,u.username,u.department,a.status,a.check_in,
        a.check_out,a.in_lat,a.in_lng,a.out_lat,a.out_lng,a.note FROM attendance a
        JOIN users u ON u.id=a.user_id WHERE a.day LIKE ? ORDER BY a.day,u.name""",
                        (month + "%",)).fetchall()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Date", "Name", "Username", "Department", "Status", "Check in", "Check out",
                "In lat", "In lng", "Out lat", "Out lng", "Note"])
    for r in rows:
        values = list(r)
        w.writerow([safe_cell(v) if isinstance(v, str) else v for v in values])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=attendance_{month}.csv"})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
