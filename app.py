#!/usr/bin/env python3
"""QuickShow - Movie Ticket Booking (Flask + SQLite full-stack mini project)

Run:  python app.py        ->  http://127.0.0.1:5000
      python app.py --reset      (delete DB and rebuild with demo data)
      python app.py --no-demo    (fresh DB with only movies + admin account)
"""
import argparse, csv, io, json, os, random, re, secrets, sqlite3, string
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Flask, Response, g, jsonify, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("QS_DB", os.path.join(BASE, "quickshow.db"))
HOLD_MINUTES = 10                      # seats are held this long while paying
ADMIN_EMAIL = os.environ.get("QS_ADMIN_EMAIL", "admin@quickshow.in")
ADMIN_PASSWORD = os.environ.get("QS_ADMIN_PASSWORD", "admin123")

CITIES = ("Mumbai,Delhi,Bengaluru,Hyderabad,Chennai,Kolkata,Pune,Ahmedabad,Jaipur,Lucknow,Surat,Kanpur,Nagpur,"
          "Indore,Bhopal,Patna,Vadodara,Ghaziabad,Ludhiana,Agra,Nashik,Faridabad,Meerut,Rajkot,Varanasi,Srinagar,"
          "Amritsar,Ranchi,Chandigarh,Guwahati,Coimbatore,Kochi,Thiruvananthapuram,Visakhapatnam,Mysuru,"
          "Bhubaneswar,Dehradun,Goa,Raipur,Jodhpur,Udaipur,Shimla,Madurai,Vijayawada,Jabalpur,Gwalior,Allahabad,"
          "Jamshedpur,Siliguri,Aurangabad").split(",")
SLOTS = ["10:30", "14:30", "18:30", "21:30"]
ROWS = "ABCDEFGHIJ"
BANKS = ["State Bank of India", "HDFC Bank", "ICICI Bank", "Axis Bank", "Kotak Mahindra Bank", "Punjab National Bank"]
SEAT_RE = re.compile(r"^[A-J][1-9]$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# PVR-style pricing: metro > tier-2 > smaller cities, evening/night shows cost more, PVR/INOX cost more than others.
METRO = set(CITIES[:8])                       # Mumbai ... Ahmedabad
TIER2 = set(CITIES[8:35])
CITY_MULT = {c: (1.20 if c in METRO else 1.0 if c in TIER2 else 0.85) for c in CITIES}
SLOT_ADJ = [-40, 0, 40, 60]                   # 10:30 / 14:30 / 18:30 / 21:30
THEATER_ADJ = [30, 20, 0, 0]                  # PVR / INOX / Cinepolis / Carnival


def show_price(base_price, slot_i, th, city):
    raw = (base_price + SLOT_ADJ[slot_i] + THEATER_ADJ[th]) * CITY_MULT[city]
    return int(round(raw / 5.0) * 5)


def theater_name(city, th):
    return [f"PVR {city}", f"INOX {city} Mall", f"Cinepolis {city} Central", f"Carnival {city} Square"][th]


# ----------------------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('user','admin')),
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS movies(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL, lang TEXT NOT NULL, genres TEXT NOT NULL, year TEXT NOT NULL,
  rating REAL NOT NULL DEFAULT 0, duration TEXT, base_price INTEGER NOT NULL,
  description TEXT, upcoming INTEGER NOT NULL DEFAULT 0, poster TEXT, trailer TEXT);
CREATE TABLE IF NOT EXISTS shows(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  movie_id INTEGER NOT NULL REFERENCES movies(id),
  city TEXT NOT NULL, theater INTEGER NOT NULL CHECK(theater BETWEEN 0 AND 3),
  show_date TEXT NOT NULL, show_time TEXT NOT NULL, price INTEGER NOT NULL,
  custom INTEGER NOT NULL DEFAULT 0,
  UNIQUE(movie_id, city, theater, show_date, show_time));
CREATE TABLE IF NOT EXISTS bookings(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ref TEXT NOT NULL UNIQUE,
  user_id INTEGER NOT NULL REFERENCES users(id),
  show_id INTEGER NOT NULL REFERENCES shows(id),
  tickets INTEGER NOT NULL, amount INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending','confirmed','cancelled','expired')),
  created_at TEXT NOT NULL, expires_at TEXT, paid_at TEXT, cancelled_at TEXT);
CREATE TABLE IF NOT EXISTS booking_seats(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  booking_id INTEGER NOT NULL REFERENCES bookings(id),
  show_id INTEGER NOT NULL, seat TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_seat ON booking_seats(show_id, seat) WHERE active=1;
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  booking_id INTEGER NOT NULL REFERENCES bookings(id),
  method TEXT NOT NULL, amount INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('success','failed','refunded')),
  txn_id TEXT, detail TEXT, note TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS favorites(
  user_id INTEGER NOT NULL REFERENCES users(id),
  movie_id INTEGER NOT NULL REFERENCES movies(id),
  PRIMARY KEY(user_id, movie_id));
CREATE INDEX IF NOT EXISTS ix_bookings_user ON bookings(user_id);
CREATE INDEX IF NOT EXISTS ix_bookings_status ON bookings(status, paid_at);
CREATE INDEX IF NOT EXISTS ix_shows_lookup ON shows(movie_id, city, theater, show_date);
"""


def connect():
    db = sqlite3.connect(DB_PATH, isolation_level=None, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    return db


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@contextmanager
def tx(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def now():
    return datetime.now().replace(microsecond=0)


def ts(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def show_dt(d, t):
    return datetime.strptime(f"{d} {t}", "%Y-%m-%d %H:%M")


def release_expired(db):
    n = ts(now())
    db.execute("UPDATE booking_seats SET active=0 WHERE active=1 AND booking_id IN "
               "(SELECT id FROM bookings WHERE status='pending' AND expires_at < ?)", (n,))
    db.execute("UPDATE bookings SET status='expired' WHERE status='pending' AND expires_at < ?", (n,))


def pretaken(show_id):
    """Seats already sold 'at the counter' - deterministic so the map looks lived-in."""
    r = random.Random(show_id * 7919 + 13)
    return set(r.sample([f"{ROWS[i // 9]}{i % 9 + 1}" for i in range(90)], 14))


def seat_key(s):
    return (s[0], int(s[1:]))


def new_ref(db):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        ref = "QS" + "".join(secrets.choice(alphabet) for _ in range(6))
        if not db.execute("SELECT 1 FROM bookings WHERE ref=?", (ref,)).fetchone():
            return ref


def ensure_show(db, movie_id, city, th, d, t, price, custom=0):
    db.execute("INSERT OR IGNORE INTO shows(movie_id,city,theater,show_date,show_time,price,custom) VALUES(?,?,?,?,?,?,?)",
               (movie_id, city, th, d, t, price, custom))
    return db.execute("SELECT id FROM shows WHERE movie_id=? AND city=? AND theater=? AND show_date=? AND show_time=?",
                      (movie_id, city, th, d, t)).fetchone()["id"]


def virtual_slots(movie_id, base_price, d, city, th):
    """Default timetable generator (same logic as the original front-end)."""
    ci, off = CITIES.index(city), (d - date.today()).days
    return [(t, show_price(base_price, i, th, city)) for i, t in enumerate(SLOTS) if (movie_id + off + i + th + ci) % 3]


# ----------------------------------------------------------------------------- app
app = Flask(__name__, static_folder="static", static_url_path="")
_key_file = os.path.join(BASE, ".secret_key")
if os.environ.get("QS_SECRET"):
    app.secret_key = os.environ["QS_SECRET"]
else:
    if not os.path.exists(_key_file):
        with open(_key_file, "w") as f:
            f.write(secrets.token_hex(32))
    app.secret_key = open(_key_file).read().strip()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", JSON_SORT_KEYS=False)


class ApiError(Exception):
    def __init__(self, msg, status=400, **extra):
        self.msg, self.status, self.extra = msg, status, extra


@app.errorhandler(ApiError)
def _api_error(e):
    return jsonify(error=e.msg, **e.extra), e.status


@app.errorhandler(404)
def _404(e):
    if request.path.startswith("/api/"):
        return jsonify(error="Not found"), 404
    return send_from_directory(app.static_folder, "index.html")


@app.errorhandler(Exception)
def _500(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify(error=e.description), e.code
    app.logger.exception(e)
    return jsonify(error="Server error"), 500


@app.teardown_appcontext
def _close(_):
    db = g.pop("db", None)
    if db:
        db.close()


@app.before_request
def _json_only():
    if request.path.startswith("/api/") and request.method in ("POST", "PUT", "DELETE") and not request.is_json:
        raise ApiError("Content-Type must be application/json", 415)


@app.after_request
def _headers(r):
    if request.path.startswith("/api/"):
        r.headers["Cache-Control"] = "no-store"
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


def body():
    d = request.get_json(silent=True)
    return d if isinstance(d, dict) else {}


def user_dict(u):
    return {"id": u["id"], "name": u["name"], "email": u["email"], "role": u["role"]}


def current_user():
    if "u" not in g:
        uid = session.get("uid")
        g.u = get_db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None
    return g.u


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if not current_user():
            raise ApiError("Please log in first", 401)
        return f(*a, **k)
    return w


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        u = current_user()
        if not u:
            raise ApiError("Please log in first", 401)
        if u["role"] != "admin":
            raise ApiError("Admin access only", 403)
        return f(*a, **k)
    return w


def to_int(v, name, lo=None, hi=None):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ApiError(f"Invalid {name}")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ApiError(f"Invalid {name}")
    return v


# ----------------------------------------------------------------------------- auth
_attempts = {}


def _throttle(key):
    t = now().timestamp()
    _attempts[key] = [x for x in _attempts.get(key, []) if t - x < 300]
    if len(_attempts[key]) >= 8:
        raise ApiError("Too many failed attempts. Try again in a few minutes.", 429)


@app.post("/api/register")
def register():
    d, db = body(), get_db()
    name, email, pw = (d.get("name") or "").strip(), (d.get("email") or "").strip().lower(), d.get("password") or ""
    if len(name) < 2 or len(name) > 60:
        raise ApiError("Enter your name (2-60 characters)")
    if not EMAIL_RE.match(email) or len(email) > 120:
        raise ApiError("Enter a valid email address")
    if len(pw) < 6 or len(pw) > 100:
        raise ApiError("Password must be at least 6 characters")
    try:
        cur = db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                         (name, email, generate_password_hash(pw, method="pbkdf2:sha256"), "user", ts(now())))
    except sqlite3.IntegrityError:
        raise ApiError("An account with this email already exists", 409)
    session.clear(); session["uid"] = cur.lastrowid
    return jsonify(user=user_dict(db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())), 201


@app.post("/api/login")
def login():
    d, db = body(), get_db()
    email, pw = (d.get("email") or "").strip().lower(), d.get("password") or ""
    key = f"{request.remote_addr}|{email}"
    _throttle(key)
    u = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not u or not check_password_hash(u["password_hash"], pw):
        _attempts.setdefault(key, []).append(now().timestamp())
        raise ApiError("Incorrect email or password", 401)
    _attempts.pop(key, None)
    session.clear(); session["uid"] = u["id"]
    return jsonify(user=user_dict(u))


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/me")
def me():
    u = current_user()
    if not u:
        return jsonify(user=None, favs=[])
    favs = [r["movie_id"] for r in get_db().execute("SELECT movie_id FROM favorites WHERE user_id=?", (u["id"],))]
    return jsonify(user=user_dict(u), favs=favs)


# ----------------------------------------------------------------------------- catalogue
def movie_dict(r):
    return {"id": r["id"], "title": r["title"], "lang": r["lang"], "genres": json.loads(r["genres"]),
            "year": r["year"], "rating": r["rating"], "duration": r["duration"], "price": r["base_price"],
            "desc": r["description"], "upcoming": bool(r["upcoming"]), "poster": r["poster"], "trailer": r["trailer"]}


@app.get("/api/config")
def config():
    return jsonify(cities=CITIES, slots=SLOTS, banks=BANKS, hold_minutes=HOLD_MINUTES,
                   theaters=[theater_name("{city}", i) for i in range(4)])


@app.get("/api/movies")
def movies():
    return jsonify(movies=[movie_dict(r) for r in get_db().execute("SELECT * FROM movies ORDER BY id")])


@app.get("/api/movies/<int:mid>/shows")
def movie_shows(mid):
    db = get_db()
    city = request.args.get("city", "Mumbai")
    if city not in CITIES:
        raise ApiError("Unknown city")
    th = to_int(request.args.get("th", 0), "theater", 0, 3)
    try:
        d = date.fromisoformat(request.args.get("date") or date.today().isoformat())
    except ValueError:
        raise ApiError("Invalid date")
    if not (date.today() <= d <= date.today() + timedelta(days=9)):
        raise ApiError("Bookings open for the next 10 days only")
    m = db.execute("SELECT * FROM movies WHERE id=?", (mid,)).fetchone()
    if not m:
        raise ApiError("Movie not found", 404)
    if m["upcoming"]:
        return jsonify(shows=[])
    with tx(db):
        release_expired(db)
        for t, price in virtual_slots(mid, m["base_price"], d, city, th):
            ensure_show(db, mid, city, th, d.isoformat(), t, price)
    rows = db.execute("SELECT * FROM shows WHERE movie_id=? AND city=? AND theater=? AND show_date=? ORDER BY show_time",
                      (mid, city, th, d.isoformat())).fetchall()
    out, n = [], now()
    for s in rows:
        used = len(pretaken(s["id"])) + db.execute("SELECT COUNT(*) c FROM booking_seats WHERE show_id=? AND active=1", (s["id"],)).fetchone()["c"]
        out.append({"id": s["id"], "time": s["show_time"], "price": s["price"], "left": 90 - used,
                    "past": show_dt(s["show_date"], s["show_time"]) <= n})
    return jsonify(shows=out)


@app.get("/api/shows/<int:sid>")
def show_detail(sid):
    db = get_db()
    with tx(db):
        release_expired(db)
    s = db.execute("SELECT s.*, m.title FROM shows s JOIN movies m ON m.id=s.movie_id WHERE s.id=?", (sid,)).fetchone()
    if not s:
        raise ApiError("Show not found", 404)
    booked = pretaken(sid) | {r["seat"] for r in db.execute("SELECT seat FROM booking_seats WHERE show_id=? AND active=1", (sid,))}
    sib = db.execute("SELECT id, show_time, price FROM shows WHERE movie_id=? AND city=? AND theater=? AND show_date=? ORDER BY show_time",
                     (s["movie_id"], s["city"], s["theater"], s["show_date"])).fetchall()
    n = now()
    return jsonify(show={"id": s["id"], "movie_id": s["movie_id"], "title": s["title"], "city": s["city"], "th": s["theater"],
                         "theater": theater_name(s["city"], s["theater"]), "date": s["show_date"], "time": s["show_time"],
                         "price": s["price"], "past": show_dt(s["show_date"], s["show_time"]) <= n},
                   booked=sorted(booked, key=seat_key),
                   siblings=[{"id": x["id"], "time": x["show_time"], "price": x["price"],
                              "past": show_dt(s["show_date"], x["show_time"]) <= n} for x in sib])


@app.get("/api/favorites")
@login_required
def favorites():
    return jsonify(favs=[r["movie_id"] for r in get_db().execute("SELECT movie_id FROM favorites WHERE user_id=?", (current_user()["id"],))])


@app.post("/api/favorites/<int:mid>")
@login_required
def toggle_fav(mid):
    db, uid = get_db(), current_user()["id"]
    if not db.execute("SELECT 1 FROM movies WHERE id=?", (mid,)).fetchone():
        raise ApiError("Movie not found", 404)
    if db.execute("DELETE FROM favorites WHERE user_id=? AND movie_id=?", (uid, mid)).rowcount:
        return jsonify(fav=False)
    db.execute("INSERT INTO favorites(user_id,movie_id) VALUES(?,?)", (uid, mid))
    return jsonify(fav=True)


# ----------------------------------------------------------------------------- bookings & payment
BOOKING_SQL = """
SELECT b.*, s.movie_id, s.city, s.theater, s.show_date, s.show_time, s.price AS seat_price,
       m.title, m.lang, m.poster, u.name AS user_name, u.email AS user_email,
       (SELECT group_concat(seat, ',') FROM booking_seats bs WHERE bs.booking_id=b.id) AS seats,
       (SELECT method FROM payments p WHERE p.booking_id=b.id AND p.status IN ('success','refunded') ORDER BY p.id DESC LIMIT 1) AS pay_method,
       (SELECT txn_id FROM payments p WHERE p.booking_id=b.id AND p.status IN ('success','refunded') ORDER BY p.id DESC LIMIT 1) AS txn_id,
       (SELECT detail FROM payments p WHERE p.booking_id=b.id AND p.status IN ('success','refunded') ORDER BY p.id DESC LIMIT 1) AS pay_detail,
       (SELECT status FROM payments p WHERE p.booking_id=b.id ORDER BY p.id DESC LIMIT 1) AS pay_status
FROM bookings b JOIN shows s ON s.id=b.show_id JOIN movies m ON m.id=s.movie_id JOIN users u ON u.id=b.user_id
"""


def booking_dict(r, admin=False):
    start = show_dt(r["show_date"], r["show_time"])
    refunded = r["status"] == "cancelled" and r["pay_status"] == "refunded"
    d = {"id": r["id"], "ref": r["ref"], "status": r["status"], "refunded": refunded, "movie_id": r["movie_id"],
         "title": r["title"], "lang": r["lang"], "city": r["city"], "theater": theater_name(r["city"], r["theater"]),
         "date": r["show_date"], "time": r["show_time"], "seats": sorted((r["seats"] or "").split(","), key=seat_key) if r["seats"] else [],
         "tickets": r["tickets"], "amount": r["amount"], "created_at": r["created_at"], "paid_at": r["paid_at"],
         "expires_at": r["expires_at"],
         "expires_in": max(0, int((datetime.strptime(r["expires_at"], "%Y-%m-%d %H:%M:%S") - now()).total_seconds())) if r["status"] == "pending" and r["expires_at"] else None,
         "method": r["pay_method"], "txn_id": r["txn_id"], "show_id": r["show_id"],
         "pay_detail": r["pay_detail"], "seat_price": r["seat_price"], "receipt_no": f"RCPT-{r['id']:06d}",
         "cancelled_at": r["cancelled_at"], "user": r["user_name"], "email": r["user_email"],
         "has_receipt": bool(r["paid_at"]) and (r["status"] == "confirmed" or refunded),
         "can_cancel": r["status"] == "pending" or (r["status"] == "confirmed" and start - now() > timedelta(hours=2))}
    if admin:
        d.update(user=r["user_name"], email=r["user_email"], can_cancel=r["status"] in ("pending", "confirmed"))
    return d


def get_booking(db, bid, uid=None):
    sql = BOOKING_SQL + " WHERE b.id=?" + (" AND b.user_id=?" if uid else "")
    r = db.execute(sql, (bid, uid) if uid else (bid,)).fetchone()
    if not r:
        raise ApiError("Booking not found", 404)
    return r


@app.post("/api/bookings")
@login_required
def create_booking():
    d, db, u = body(), get_db(), current_user()
    sid = to_int(d.get("show_id"), "show")
    seats = d.get("seats")
    if not isinstance(seats, list) or not (1 <= len(seats) <= 10) or len(set(seats)) != len(seats) \
            or not all(isinstance(x, str) and SEAT_RE.match(x) for x in seats):
        raise ApiError("Select 1 to 10 valid seats")
    try:
        with tx(db):
            release_expired(db)
            s = db.execute("SELECT * FROM shows WHERE id=?", (sid,)).fetchone()
            if not s:
                raise ApiError("Show not found", 404)
            if show_dt(s["show_date"], s["show_time"]) <= now():
                raise ApiError("This show has already started")
            if pretaken(sid) & set(seats):
                raise ApiError("Some selected seats are already booked", 409)
            # drop this user's older unpaid hold on the same show (they re-picked seats)
            old = [r["id"] for r in db.execute("SELECT id FROM bookings WHERE user_id=? AND show_id=? AND status='pending'", (u["id"], sid))]
            for b in old:
                db.execute("UPDATE booking_seats SET active=0 WHERE booking_id=?", (b,))
                db.execute("UPDATE bookings SET status='cancelled', cancelled_at=? WHERE id=?", (ts(now()), b))
            n = now()
            cur = db.execute("INSERT INTO bookings(ref,user_id,show_id,tickets,amount,status,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                             (new_ref(db), u["id"], sid, len(seats), len(seats) * s["price"], "pending", ts(n),
                              ts(n + timedelta(minutes=HOLD_MINUTES))))
            for seat in seats:
                db.execute("INSERT INTO booking_seats(booking_id,show_id,seat,active) VALUES(?,?,?,1)", (cur.lastrowid, sid, seat))
            bid = cur.lastrowid
    except sqlite3.IntegrityError:
        raise ApiError("Some selected seats were just taken. Please pick different seats.", 409)
    return jsonify(booking=booking_dict(get_booking(db, bid))), 201


def luhn(num):
    total = 0
    for i, ch in enumerate(reversed(num)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n * 2 > 9 else n * 2
        total += n
    return total % 10 == 0


def gateway(method, d):
    """Simulated payment gateway. Returns (ok, detail, decline_reason). Raises ApiError on bad input."""
    if method == "upi":
        vpa = (d.get("upi_id") or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9._\-]{2,}@[a-z]{2,}", vpa):
            raise ApiError("Enter a valid UPI ID, e.g. name@okaxis")
        return (False, vpa, "Payment declined by your bank") if vpa.startswith("fail") else (True, vpa, None)
    if method == "card":
        num = re.sub(r"\s|-", "", d.get("card_number") or "")
        if not (num.isdigit() and 13 <= len(num) <= 19 and luhn(num)):
            raise ApiError("Invalid card number")
        m = re.fullmatch(r"(\d{2})\s*/\s*(\d{2})", (d.get("expiry") or "").strip())
        if not m or not (1 <= int(m.group(1)) <= 12):
            raise ApiError("Enter expiry as MM/YY")
        y, mo = 2000 + int(m.group(2)), int(m.group(1))
        if (y, mo) < (date.today().year, date.today().month):
            raise ApiError("Card has expired")
        if not re.fullmatch(r"\d{3,4}", (d.get("cvv") or "").strip()):
            raise ApiError("Enter a valid CVV")
        if len((d.get("card_name") or "").strip()) < 2:
            raise ApiError("Enter the name on the card")
        return (False, "•••• " + num[-4:], "Card declined: insufficient funds") if num == "4000000000000002" \
            else (True, "•••• " + num[-4:], None)
    if method == "netbanking":
        bank = d.get("bank")
        if bank not in BANKS:
            raise ApiError("Select your bank")
        return True, bank, None
    raise ApiError("Choose a payment method")


@app.post("/api/bookings/<int:bid>/pay")
@login_required
def pay_booking(bid):
    d, db, u = body(), get_db(), current_user()
    method = d.get("method")
    with tx(db):
        release_expired(db)
        b = db.execute("SELECT * FROM bookings WHERE id=? AND user_id=?", (bid, u["id"])).fetchone()
        if not b:
            raise ApiError("Booking not found", 404)
        if b["status"] == "confirmed":
            raise ApiError("This booking is already paid", 409)
        if b["status"] != "pending":
            raise ApiError("This booking has expired. Please select your seats again.", 410)
        ok, detail, reason = gateway(method, d)
        n = ts(now())
        if not ok:
            db.execute("INSERT INTO payments(booking_id,method,amount,status,detail,note,created_at) VALUES(?,?,?,?,?,?,?)",
                       (bid, method, b["amount"], "failed", detail, reason, n))
            failed = True
        else:
            txn = "TXN" + "".join(secrets.choice(string.digits) for _ in range(10))
            db.execute("INSERT INTO payments(booking_id,method,amount,status,txn_id,detail,created_at) VALUES(?,?,?,?,?,?,?)",
                       (bid, method, b["amount"], "success", txn, detail, n))
            db.execute("UPDATE bookings SET status='confirmed', paid_at=?, expires_at=NULL WHERE id=?", (n, bid))
            failed = False
    if failed:
        raise ApiError(reason + ". Your seats are still held - try another method.", 402)
    return jsonify(booking=booking_dict(get_booking(db, bid)))


def cancel_booking(db, b):
    """Cancel pending (release) or confirmed (refund) booking. Caller holds the transaction."""
    n = ts(now())
    db.execute("UPDATE booking_seats SET active=0 WHERE booking_id=?", (b["id"],))
    db.execute("UPDATE bookings SET status='cancelled', cancelled_at=? WHERE id=?", (n, b["id"]))
    db.execute("UPDATE payments SET status='refunded' WHERE booking_id=? AND status='success'", (b["id"],))


@app.post("/api/bookings/<int:bid>/cancel")
@login_required
def cancel(bid):
    db, u = get_db(), current_user()
    with tx(db):
        r = get_booking(db, bid, u["id"])
        if r["status"] not in ("pending", "confirmed"):
            raise ApiError("This booking can't be cancelled", 409)
        if r["status"] == "confirmed" and show_dt(r["show_date"], r["show_time"]) - now() <= timedelta(hours=2):
            raise ApiError("Confirmed tickets can be cancelled up to 2 hours before the show")
        cancel_booking(db, r)
    return jsonify(booking=booking_dict(get_booking(db, bid)))


@app.get("/api/bookings")
@login_required
def my_bookings():
    db = get_db()
    with tx(db):
        release_expired(db)
    rows = db.execute(BOOKING_SQL + " WHERE b.user_id=? ORDER BY b.id DESC", (current_user()["id"],)).fetchall()
    return jsonify(bookings=[booking_dict(r) for r in rows])


def _fmt_dt(v):
    return datetime.strptime(v, "%Y-%m-%d %H:%M:%S").strftime("%d %b %Y, %I:%M %p") if v else "-"


def build_receipt_pdf(b):
    from reportlab.lib.colors import HexColor, white
    from reportlab.lib.pagesizes import A5
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    W, H = A5
    c = canvas.Canvas(buf, pagesize=A5)
    c.setTitle("QuickShow Payment Receipt " + b["receipt_no"])
    pink, grey, dark = HexColor("#f84565"), HexColor("#666666"), HexColor("#111111")
    c.setFillColor(pink); c.rect(0, H - 70, W, 70, stroke=0, fill=1)
    c.setFillColor(white); c.setFont("Helvetica-Bold", 22); c.drawString(28, H - 38, "QuickShow")
    c.setFont("Helvetica", 10); c.drawString(28, H - 54, "PAYMENT RECEIPT")
    refunded = b["status"] == "cancelled"
    stamp = "REFUNDED" if refunded else "PAID"
    c.setFont("Helvetica-Bold", 13); c.drawRightString(W - 28, H - 42, stamp)
    y = H - 100

    def row(label, value, bold=False):
        nonlocal y
        c.setFillColor(grey); c.setFont("Helvetica", 8.5); c.drawString(28, y, label.upper())
        c.setFillColor(dark); c.setFont("Helvetica-Bold" if bold else "Helvetica", 10.5)
        c.drawString(140, y, str(value)[:48]); y -= 19

    row("Receipt no", b["receipt_no"], True); row("Date", _fmt_dt(b["paid_at"]))
    row("Billed to", b["user"]); row("Email", b["email"])
    y -= 6; c.setStrokeColor(HexColor("#dddddd")); c.line(28, y + 8, W - 28, y + 8); y -= 8
    row("Booking ref", b["ref"], True); row("Transaction id", b["txn_id"] or "-")
    pay = {"upi": "UPI", "card": "Card", "netbanking": "Net Banking"}.get(b["method"], "-")
    row("Payment method", pay + (" (" + b["pay_detail"] + ")" if b["pay_detail"] else ""))
    y -= 6; c.line(28, y + 8, W - 28, y + 8); y -= 8
    row("Movie", b["title"], True); row("Theater", f'{b["theater"]}, {b["city"]}')
    row("Show", f'{datetime.strptime(b["date"], "%Y-%m-%d").strftime("%a, %d %b %Y")} at {datetime.strptime(b["time"], "%H:%M").strftime("%I:%M %p")}')
    row("Seats", ", ".join(b["seats"]))
    y -= 8
    c.setFillColor(HexColor("#f4f4f6")); c.rect(28, y - 52, W - 56, 62, stroke=0, fill=1)
    c.setFillColor(dark); c.setFont("Helvetica", 10)
    c.drawString(38, y - 8, f'Tickets: {b["tickets"]} x Rs. {b["seat_price"]}')
    c.drawRightString(W - 38, y - 8, f'Rs. {b["amount"]:,}')
    c.setFont("Helvetica-Bold", 13); c.drawString(38, y - 38, "Total paid"); c.drawRightString(W - 38, y - 38, f'Rs. {b["amount"]:,}')
    y -= 78
    if refunded:
        c.setFillColor(pink); c.setFont("Helvetica-Bold", 10)
        c.drawString(28, y, f'Refunded in full on {_fmt_dt(b["cancelled_at"])}'); y -= 18
    c.setFillColor(grey); c.setFont("Helvetica-Oblique", 8)
    c.drawString(28, 44, "This is a computer-generated receipt and does not need a signature.")
    c.drawString(28, 32, "QuickShow  |  contact@quickshow.in  |  +91-98765-43210  |  Demo project: no real payment was made")
    c.showPage(); c.save()
    return buf.getvalue()


@app.get("/api/bookings/<int:bid>/receipt.pdf")
@login_required
def receipt_pdf(bid):
    u, db = current_user(), get_db()
    b = booking_dict(get_booking(db, bid, None if u["role"] == "admin" else u["id"]))
    if not b["has_receipt"]:
        raise ApiError("No payment receipt for this booking", 404)
    try:
        pdf = build_receipt_pdf(b)
    except ImportError:
        raise ApiError("PDF support missing. Run: pip install reportlab", 501)
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="receipt_{b["ref"]}.pdf"'})


# ----------------------------------------------------------------------------- admin
def _status_filter(args):
    st, q = args.get("status", ""), (args.get("q") or "").strip().lower()
    sql, p = " WHERE 1=1", []
    if st in ("pending", "confirmed", "cancelled", "expired"):
        sql += " AND b.status=?"; p.append(st)
    if q:
        sql += " AND (lower(b.ref) LIKE ? OR lower(m.title) LIKE ? OR lower(u.name) LIKE ? OR lower(u.email) LIKE ?)"
        p += [f"%{q}%"] * 4
    return sql, p


@app.get("/api/admin/stats")
@admin_required
def admin_stats():
    db = get_db()
    with tx(db):
        release_expired(db)
    one = lambda sql, *p: db.execute(sql, p).fetchone()[0] or 0
    today = date.today()
    tot = db.execute("SELECT COUNT(*) n, COALESCE(SUM(amount),0) rev, COALESCE(SUM(tickets),0) tix FROM bookings WHERE status='confirmed'").fetchone()
    days = [today - timedelta(days=i) for i in range(13, -1, -1)]
    by_day = {r["d"]: r for r in db.execute(
        "SELECT substr(paid_at,1,10) d, COUNT(*) n, SUM(amount) rev, SUM(tickets) tix FROM bookings "
        "WHERE status='confirmed' AND substr(paid_at,1,10)>=? GROUP BY d", (days[0].isoformat(),))}
    daily = []
    for x in days:
        r = by_day.get(x.isoformat())
        daily.append({"date": x.isoformat(), "bookings": r["n"] if r else 0, "revenue": r["rev"] if r else 0, "tickets": r["tix"] if r else 0})
    grp = lambda col, join_col, lim: [dict(r) for r in db.execute(
        f"SELECT {col} AS name, COUNT(*) bookings, SUM(b.tickets) tickets, SUM(b.amount) revenue FROM bookings b "
        f"JOIN shows s ON s.id=b.show_id JOIN movies m ON m.id=s.movie_id WHERE b.status='confirmed' "
        f"GROUP BY {join_col} ORDER BY revenue DESC LIMIT {lim}")]
    methods = [dict(r) for r in db.execute(
        "SELECT p.method name, COUNT(*) bookings, SUM(b.amount) revenue FROM bookings b "
        "JOIN payments p ON p.booking_id=b.id AND p.status='success' WHERE b.status='confirmed' GROUP BY p.method ORDER BY revenue DESC")]
    langs = [dict(r) for r in db.execute(
        "SELECT m.lang name, COUNT(*) bookings, SUM(b.amount) revenue FROM bookings b JOIN shows s ON s.id=b.show_id "
        "JOIN movies m ON m.id=s.movie_id WHERE b.status='confirmed' GROUP BY m.lang ORDER BY revenue DESC")]
    status = {r["status"]: r["c"] for r in db.execute("SELECT status, COUNT(*) c FROM bookings GROUP BY status")}
    recent = db.execute(BOOKING_SQL + " WHERE b.status IN ('confirmed','cancelled') ORDER BY b.id DESC LIMIT 8").fetchall()
    return jsonify(
        totals={"bookings": tot["n"], "revenue": tot["rev"], "tickets": tot["tix"],
                "users": one("SELECT COUNT(*) FROM users WHERE role='user'"),
                "today_revenue": one("SELECT SUM(amount) FROM bookings WHERE status='confirmed' AND substr(paid_at,1,10)=?", today.isoformat()),
                "today_bookings": one("SELECT COUNT(*) FROM bookings WHERE status='confirmed' AND substr(paid_at,1,10)=?", today.isoformat()),
                "avg_ticket": round(tot["rev"] / tot["tix"]) if tot["tix"] else 0,
                "refunded": one("SELECT SUM(amount) FROM bookings b WHERE status='cancelled' AND EXISTS(SELECT 1 FROM payments p WHERE p.booking_id=b.id AND p.status='refunded')"),
                "failed_payments": one("SELECT COUNT(*) FROM payments WHERE status='failed'"),
                "active_movies": one("SELECT COUNT(*) FROM movies WHERE upcoming=0"), "cities": len(CITIES)},
        daily=daily, top_movies=grp("m.title", "m.id", 6), top_cities=grp("s.city", "s.city", 6),
        methods=methods, languages=langs, status=status, recent=[booking_dict(r, True) for r in recent])


@app.get("/api/admin/bookings")
@admin_required
def admin_bookings():
    db = get_db()
    with tx(db):
        release_expired(db)
    where, p = _status_filter(request.args)
    rows = db.execute(BOOKING_SQL + where + " ORDER BY b.id DESC LIMIT 300", p).fetchall()
    return jsonify(bookings=[booking_dict(r, True) for r in rows])


@app.get("/api/admin/bookings.csv")
@admin_required
def admin_bookings_csv():
    where, p = _status_filter(request.args)
    rows = get_db().execute(BOOKING_SQL + where + " ORDER BY b.id DESC", p).fetchall()
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["Booking Ref", "Customer", "Email", "Movie", "City", "Theater", "Show Date", "Show Time", "Seats", "Tickets",
                "Amount (INR)", "Status", "Payment Method", "Transaction ID", "Booked At"])
    for r in rows:
        b = booking_dict(r, True)
        w.writerow([b["ref"], b["user"], b["email"], b["title"], b["city"], b["theater"], b["date"], b["time"],
                    " ".join(b["seats"]), b["tickets"], b["amount"], b["status"], b["method"] or "", b["txn_id"] or "", b["created_at"]])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=quickshow_bookings.csv"})


@app.post("/api/admin/bookings/<int:bid>/cancel")
@admin_required
def admin_cancel(bid):
    db = get_db()
    with tx(db):
        r = get_booking(db, bid)
        if r["status"] not in ("pending", "confirmed"):
            raise ApiError("This booking can't be cancelled", 409)
        cancel_booking(db, r)
    return jsonify(booking=booking_dict(get_booking(db, bid), True))


@app.get("/api/admin/users")
@admin_required
def admin_users():
    rows = get_db().execute(
        "SELECT u.id,u.name,u.email,u.role,u.created_at, "
        "COALESCE(SUM(CASE WHEN b.status='confirmed' THEN 1 END),0) bookings, "
        "COALESCE(SUM(CASE WHEN b.status='confirmed' THEN b.tickets END),0) tickets, "
        "COALESCE(SUM(CASE WHEN b.status='confirmed' THEN b.amount END),0) spent "
        "FROM users u LEFT JOIN bookings b ON b.user_id=u.id GROUP BY u.id ORDER BY spent DESC, u.id").fetchall()
    return jsonify(users=[dict(r) for r in rows])


@app.get("/api/admin/shows")
@admin_required
def admin_shows():
    rows = get_db().execute(
        "SELECT s.*, m.title, "
        "(SELECT COUNT(*) FROM booking_seats bs WHERE bs.show_id=s.id AND bs.active=1) AS booked, "
        "(SELECT COALESCE(SUM(amount),0) FROM bookings b WHERE b.show_id=s.id AND b.status='confirmed') AS revenue "
        "FROM shows s JOIN movies m ON m.id=s.movie_id "
        "WHERE s.show_date>=? AND (s.custom=1 OR EXISTS(SELECT 1 FROM booking_seats bs WHERE bs.show_id=s.id AND bs.active=1)) "
        "ORDER BY s.show_date, s.show_time LIMIT 300", (date.today().isoformat(),)).fetchall()
    return jsonify(shows=[{"id": r["id"], "movie_id": r["movie_id"], "title": r["title"], "city": r["city"],
                           "theater": theater_name(r["city"], r["theater"]), "date": r["show_date"], "time": r["show_time"],
                           "price": r["price"], "booked": r["booked"], "revenue": r["revenue"], "custom": bool(r["custom"])} for r in rows])


@app.post("/api/admin/shows")
@admin_required
def admin_add_shows():
    d, db = body(), get_db()
    mid, th, price = to_int(d.get("movie_id"), "movie"), to_int(d.get("theater", 0), "theater", 0, 3), to_int(d.get("price"), "price", 50, 5000)
    city, times = d.get("city"), d.get("times")
    if city not in CITIES:
        raise ApiError("Select a city")
    if not isinstance(times, list) or not times or len(times) > 30:
        raise ApiError("Add at least one show time")
    m = db.execute("SELECT upcoming FROM movies WHERE id=?", (mid,)).fetchone()
    if not m or m["upcoming"]:
        raise ApiError("Pick a movie that is now showing")
    parsed = []
    for t in times:
        try:
            dt = datetime.strptime(str(t), "%Y-%m-%dT%H:%M")
        except ValueError:
            raise ApiError("Invalid date/time")
        if dt <= now():
            raise ApiError("Show time must be in the future")
        parsed.append(dt)
    with tx(db):
        for dt in parsed:
            db.execute("INSERT INTO shows(movie_id,city,theater,show_date,show_time,price,custom) VALUES(?,?,?,?,?,?,1) "
                       "ON CONFLICT(movie_id,city,theater,show_date,show_time) DO UPDATE SET price=excluded.price, custom=1",
                       (mid, city, th, dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"), price))
    return jsonify(added=len(parsed)), 201


@app.delete("/api/admin/shows/<int:sid>")
@admin_required
def admin_delete_show(sid):
    db = get_db()
    with tx(db):
        s = db.execute("SELECT custom FROM shows WHERE id=?", (sid,)).fetchone()
        if not s:
            raise ApiError("Show not found", 404)
        if db.execute("SELECT 1 FROM bookings WHERE show_id=? AND status IN ('pending','confirmed')", (sid,)).fetchone():
            raise ApiError("This show has bookings. Cancel/refund them first.", 409)
        db.execute("DELETE FROM payments WHERE booking_id IN (SELECT id FROM bookings WHERE show_id=?)", (sid,))
        db.execute("DELETE FROM booking_seats WHERE show_id=?", (sid,))
        db.execute("DELETE FROM bookings WHERE show_id=?", (sid,))
        db.execute("DELETE FROM shows WHERE id=?", (sid,))
    return jsonify(ok=True)


# ----------------------------------------------------------------------------- pages
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# ----------------------------------------------------------------------------- setup & demo data
def init_db(demo=True):
    db = connect()
    db.executescript(SCHEMA)
    if not db.execute("SELECT 1 FROM movies LIMIT 1").fetchone():
        data = json.load(open(os.path.join(BASE, "data", "movies.json"), encoding="utf-8"))
        db.execute("BEGIN")
        for m in data:
            db.execute("INSERT INTO movies VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (m["id"], m["title"], m["lang"], json.dumps(m["genres"]), m["year"], m["rating"], m["duration"],
                        m["price"], m["desc"], int(m["upcoming"]), m["poster"], m["trailer"]))
        db.execute("COMMIT")
    else:  # existing DB: sync posters/trailers from movies.json (no --reset needed)
        data = json.load(open(os.path.join(BASE, "data", "movies.json"), encoding="utf-8"))
        db.execute("BEGIN")
        for m in data:
            db.execute("INSERT OR IGNORE INTO movies VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (m["id"], m["title"], m["lang"], json.dumps(m["genres"]), m["year"], m["rating"], m["duration"],
                        m["price"], m["desc"], int(m["upcoming"]), m["poster"], m["trailer"]))
            db.execute("UPDATE movies SET title=?, lang=?, genres=?, year=?, rating=?, duration=?, description=?, "
                       "upcoming=?, poster=?, trailer=? WHERE id=?",
                       (m["title"], m["lang"], json.dumps(m["genres"]), m["year"], m["rating"], m["duration"], m["desc"],
                        int(m["upcoming"]), m["poster"], m["trailer"], m["id"]))
        db.execute("COMMIT")
    fresh = not db.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    if not db.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
        db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                   ("Admin", ADMIN_EMAIL, generate_password_hash(ADMIN_PASSWORD, method="pbkdf2:sha256"), "admin", ts(now() - timedelta(days=30))))
    if fresh and demo:
        seed_demo(db)
    db.close()


DEMO_NAMES = ["Aarav Sharma", "Priya Patel", "Rohan Mehta", "Sneha Iyer", "Vikram Singh", "Ananya Reddy", "Karan Malhotra",
              "Neha Gupta", "Arjun Nair", "Pooja Verma", "Rahul Joshi", "Ishita Bansal", "Siddharth Rao", "Meera Kapoor"]


def seed_demo(db):
    """Sample customers + ~230 bookings over the last 2 weeks so the admin dashboard has data to show."""
    rnd, n0 = random.Random(2026), now()
    pw = generate_password_hash("demo123", method="pbkdf2:sha256")
    uid = [db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                      ("Demo User", "user@quickshow.in", generate_password_hash("user123", method="pbkdf2:sha256"), "user",
                       ts(n0 - timedelta(days=20)))).lastrowid]
    for nm in DEMO_NAMES:
        uid.append(db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                              (nm, nm.lower().replace(" ", ".") + "@example.com", pw, "user",
                               ts(n0 - timedelta(days=rnd.randint(2, 28), hours=rnd.randint(0, 20))))).lastrowid)
    mv = [dict(r) for r in db.execute("SELECT id, base_price, year, poster FROM movies WHERE upcoming=0")]
    mw = [8 if (m["poster"] and m["year"] >= "2025") else 3 if m["poster"] else 2 if m["year"] >= "2023" else 1 for m in mv]
    cw = [6 if i < 8 else 1 for i in range(len(CITIES))]
    used = {}
    db.execute("BEGIN")
    for _ in range(230):
        m = rnd.choices(mv, mw)[0]
        city, th = rnd.choices(CITIES, cw)[0], rnd.randint(0, 3)
        created = n0 - timedelta(days=rnd.random() * 14, minutes=15)
        created = created.replace(hour=rnd.randint(8, 23), minute=rnd.randint(0, 59), second=rnd.randint(0, 59), microsecond=0)
        if created > n0 - timedelta(minutes=10):
            created -= timedelta(days=1)
        i = rnd.randrange(4)
        sd = created.date() + timedelta(days=rnd.randint(0, 2))
        if show_dt(sd.isoformat(), SLOTS[i]) <= created:
            sd += timedelta(days=1)
        sid = ensure_show(db, m["id"], city, th, sd.isoformat(), SLOTS[i], show_price(m["base_price"], i, th, city))
        price = db.execute("SELECT price FROM shows WHERE id=?", (sid,)).fetchone()["price"]
        free = [f"{r}{c}" for r in ROWS for c in range(1, 10) if f"{r}{c}" not in pretaken(sid) and f"{r}{c}" not in used.setdefault(sid, set())]
        k = min(rnd.choices([1, 2, 3, 4, 5], [3, 6, 3, 2, 1])[0], len(free))
        seats = rnd.sample(free, k)
        roll = rnd.random()
        status = "confirmed" if roll < .88 else "cancelled" if roll < .95 else "expired"
        method = rnd.choices(["upi", "card", "netbanking"], [55, 30, 15])[0]
        paid = created + timedelta(seconds=rnd.randint(40, 200))
        bid = db.execute("INSERT INTO bookings(ref,user_id,show_id,tickets,amount,status,created_at,expires_at,paid_at,cancelled_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (new_ref(db), rnd.choice(uid), sid, k, k * price, status, ts(created),
                          ts(created + timedelta(minutes=HOLD_MINUTES)) if status == "expired" else None,
                          ts(paid) if status != "expired" else None,
                          ts(paid + timedelta(hours=rnd.randint(1, 20))) if status == "cancelled" else None)).lastrowid
        active = 1 if status == "confirmed" and show_dt(sd.isoformat(), SLOTS[i]) > n0 else 0
        if status == "confirmed":
            used[sid].update(seats)
        for s in seats:
            db.execute("INSERT INTO booking_seats(booking_id,show_id,seat,active) VALUES(?,?,?,?)",
                       (bid, sid, s, 1 if status == "confirmed" else 0))
        if status != "expired":
            detail = {"upi": rnd.choice(["@okaxis", "@oksbi", "@ybl", "@paytm"]), "card": "•••• %04d" % rnd.randint(0, 9999),
                      "netbanking": rnd.choice(BANKS)}[method]
            if method == "upi":
                detail = rnd.choice(DEMO_NAMES).split()[0].lower() + detail
            db.execute("INSERT INTO payments(booking_id,method,amount,status,txn_id,detail,created_at) VALUES(?,?,?,?,?,?,?)",
                       (bid, method, k * price, "success" if status == "confirmed" else "refunded",
                        "TXN" + "".join(rnd.choice(string.digits) for _ in range(10)), detail, ts(paid)))
        if rnd.random() < .06:   # an earlier declined attempt
            db.execute("INSERT INTO payments(booking_id,method,amount,status,detail,note,created_at) VALUES(?,?,?,?,?,?,?)",
                       (bid, "card", k * price, "failed", "•••• 0002", "Card declined: insufficient funds", ts(created + timedelta(seconds=20))))
    db.execute("COMMIT")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 5000)))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--reset", action="store_true", help="delete the database and rebuild it")
    ap.add_argument("--no-demo", action="store_true", help="don't create sample customers/bookings")
    a = ap.parse_args()
    if a.reset:
        for ext in ("", "-wal", "-shm"):
            try:
                os.remove(DB_PATH + ext)
            except FileNotFoundError:
                pass
    init_db(demo=not a.no_demo)
    print(f"\n  QuickShow running ->  http://{a.host}:{a.port}\n  Admin login: {ADMIN_EMAIL} / {ADMIN_PASSWORD}\n  Demo user  : user@quickshow.in / user123\n")
    app.run(host=a.host, port=a.port, debug=False, threaded=True)
else:
    init_db()
