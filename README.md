# MedicalApp

**Never lose a regular customer, never let a medicine expire unnoticed.**

A phone-first web app for small medical stores. It replaces the register, memory and WhatsApp scrolling with a refill-due list, an order log, batch-level expiry tracking and a dashboard that shows what needs attention today.

Stack: Python, Flask, SQLite, Jinja2, plain HTML/CSS/JS. No CDN, no paid APIs, no external services. Icons and charts are inline SVG.

## Features

**Core**
- Signup, login, logout, store profile. Passwords hashed (werkzeug), CSRF token on every POST, every query scoped by `store_id`.
- Customers: add, edit, search, purchase history, WhatsApp number (normalised to `91XXXXXXXXXX`), reminder-consent checkbox.
- Refill due list: record a purchase (medicine, quantity, days of supply, date). "Send Reminder" opens a `wa.me` click-to-chat link with the message pre-filled and marks the refill *Reminded*. Disabled when the customer has not given consent.
- Orders: log a WhatsApp order with an optional prescription photo/PDF. Status buttons: New, Confirmed, Ready, Delivered, Cancelled. "Notify" opens a `wa.me` link with a ready-message.
- Stock: batches with colour-coded expiry tags (red, orange, yellow, green).
- Dashboard: four cards (refills due, pending orders, expiring batches, low stock), quick actions, today's tasks.

**Extras**
- Low-stock alerts (minimum quantity per medicine), distributor returns (Return, Returned, Discarded), CSV import with preview and row-level errors plus sample files, simple analytics (pure SVG), settings (lead time, expiry thresholds, editable messages, English/Hindi labels), barcode scanning with manual fallback.

## Setup

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
python seed.py                    # optional: demo data
python app.py                     # http://localhost:5000
```

Demo login (after `python seed.py`): `demo@medicalapp.test` / `demo1234`.
`python seed.py --reset` wipes the local database and re-creates the demo.

Run the tests: `python -m unittest -v test_app`

## How the rules work

**Refills.** `refill date = purchase date + days of supply`. A purchase appears in *Refill Due* when its status is Due or Reminded and `refill date <= today + lead time` (default 5 days). Overdue ones stay in the list. Recording a new purchase of the same medicine for the same customer closes the earlier open refill (status Purchased). Statuses: Due, Reminded, Purchased. A customer's history also shows "Not due yet" for refills outside the lead window.

**Expiry.** Computed at query time from today's date, for Active batches only. `days = expiry date - today`:

| days left | tag |
|---|---|
| below 0 (expired yesterday or earlier) | Expired, red |
| 0 to 30 | Expiring in 30 days, orange |
| 31 to 60 | Expiring in 60 days, yellow |
| above 60 | OK, green |

Both thresholds (30 and 60) can be changed in Settings. A batch expiring *today* is not yet expired (orange).

**Low stock.** A medicine is low when the quantity in Active, non-expired batches is below its minimum (0 turns alerts off).

**Messages.** Templates use `{name}`, `{medicine}`, `{store}`. Defaults are neutral, e.g. "Hi {name}, your refill may be due. Visit {store} or reply to order." Settings rejects templates containing obvious advice about starting, stopping or changing medicine. This is a simple word check, not a guarantee, so review your own wording.

## Prescription images
Allowed: JPG, PNG, WebP, PDF, up to 5 MB. Checked by extension and file signature, saved under a random name, and served only through `/orders/<id>/prescription`, which requires login and checks that the order belongs to your store. The upload folder is not a public static path.

## Barcode scanning: honest status
The Add Batch form uses the browser `BarcodeDetector` API with the phone camera. It needs a supported browser (mainly Chrome/Edge on Android; many others lack it), camera permission, and HTTPS or localhost. If any of that is missing, the Scan button stays hidden or shows a message, and you type the barcode and medicine name instead. **The camera scanning code has not been tested with a real camera.** Only the server side (saving and looking up barcodes) is covered by automated tests.

## Limitations
- WhatsApp is a click-to-chat link: the owner taps Send inside WhatsApp. Nothing is sent automatically, and the app cannot know whether the message was actually sent. "Reminded" means the link was opened.
- "Notify" on an order does not require reminder consent (the customer started the conversation by ordering). Reminders do.
- Tested with Flask's test client and a local dev server only. Not tested in real phone browsers, with real WhatsApp, or under load.
- No login rate limiting, password reset or email verification. One user per store.
- English/Hindi labels cover screens and common messages; some messages containing names or numbers stay in English. The Hindi text should be reviewed by a native speaker.
- Batch price per unit is an optional field added so "stock value near expiry" can be calculated.
- SQLite suits one small store. Dates use India time (IST).

## Project structure
```
app.py            routes, validation, SQLite access, business rules
i18n.py           English -> Hindi label dictionary (small helper module)
seed.py           demo data (also used for optional auto-seed)
test_app.py       automated tests
templates/        base, login, signup, dashboard, customers, customer_detail, refills,
                  orders, order_detail, stock, returns, settings (also More, analytics, CSV import),
                  _macros.html (shared card components)
static/           style.css, script.js
requirements.txt  .gitignore  README.md
```

## Deploy on Render
1. Push to GitHub (commands below). In Render: New, Web Service, choose the repo.
2. Build command: `pip install -r requirements.txt`. Start command: `gunicorn app:app`
3. Environment variables:

| name | value |
|---|---|
| `SECRET_KEY` | a long random string (required in production) |
| `COOKIE_SECURE` | `1` (cookies only over HTTPS) |
| `AUTO_SEED` | `1` to create the demo store on first start when the database is empty |
| `DATABASE_PATH` | optional, e.g. `/var/data/medicalapp.db` if you attach a disk |
| `UPLOAD_DIR` | optional, e.g. `/var/data/uploads` if you attach a disk |

**Important:** Render's free tier has an ephemeral filesystem. The SQLite database and uploaded prescription images are **erased on every redeploy or restart/spin-down** unless you attach a persistent disk and point `DATABASE_PATH` and `UPLOAD_DIR` at it. With `AUTO_SEED=1` the demo store is re-created each time, so a demo is never empty, but real data will not survive on the free tier. Tables are created automatically on start.

## Git
```bash
git init
git add .
git commit -m "MedicalApp MVP"
git branch -M main
git remote add origin https://github.com/<you>/medicalapp.git
git push -u origin main
```
