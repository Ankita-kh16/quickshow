# QuickShow – Movie Ticket Booking (Full Stack Mini Project)

**Frontend:** HTML + CSS + JavaScript (single page app, `static/index.html`)
**Backend:** Python Flask REST API (`app.py`)
**Database:** SQLite (`quickshow.db`, auto-created on first run)

## Run (2 steps)
```
pip install -r requirements.txt     (Flask + reportlab for PDF receipts)
python app.py
```
Open http://127.0.0.1:5000

| Role  | Email               | Password  |
|-------|---------------------|-----------|
| Admin | admin@quickshow.in  | admin123  |
| User  | user@quickshow.in   | user123   |

New users can also **Sign up** from the Login popup.
First run creates ~230 sample bookings + 15 sample customers so the admin dashboard has data.
`python app.py --reset` = rebuild DB with demo data, `python app.py --no-demo` = clean DB.

## Features
**User:** sign up / login (hashed passwords, session cookie) · browse 190 movies, 50 cities, 4 theaters/city · seat map · favorites · checkout with **UPI / Card / Net Banking** · 10-minute seat hold · e-ticket with booking ID (printable) · **payment receipt** (on screen + PDF download, shows REFUNDED after cancel) · My Bookings · cancel with refund (up to 2 hrs before show)

**Admin Dashboard:** total revenue, total bookings, tickets sold, total users, today's revenue, avg ticket price, refunds, failed payments · 14-day revenue chart · revenue by payment method · top movies / cities / languages · recent bookings · **Add / List / Delete shows** · all bookings with search + status filter + **Cancel & refund** + **CSV export** · users list with total spent

## Payment (simulated gateway – no real money)
- UPI: any valid id, e.g. `test@okaxis` (ids starting with `fail` are declined)
- Card: `4111 1111 1111 1111`, any future expiry, any CVV (Luhn checked) · `4000 0000 0000 0002` = declined
- Net Banking: pick any bank
Only the last 4 card digits are stored; CVV/full number are never saved.

## Database tables
`users` · `movies` · `shows` · `bookings` · `booking_seats` · `payments` · `favorites`
Double booking is blocked by a unique index on (show, seat) for active seats – even with simultaneous requests.

## Main API
```
POST /api/register  /api/login  /api/logout      GET /api/me
GET  /api/movies    /api/movies/<id>/shows?city=&date=&th=    GET /api/shows/<id>
POST /api/bookings                 (hold seats)   POST /api/bookings/<id>/pay   /cancel
GET  /api/bookings                 (my bookings)  GET /api/bookings/<id>/receipt.pdf  POST /api/favorites/<movie_id>
GET  /api/admin/stats  /bookings  /bookings.csv  /users  /shows      (admin only)
POST /api/admin/shows   DELETE /api/admin/shows/<id>   POST /api/admin/bookings/<id>/cancel
```

## Folder
```
app.py            backend + DB schema + demo data
data/movies.json  movie catalogue (seeded into DB)
static/           index.html (frontend) + posters/
quickshow.db      created automatically
```
