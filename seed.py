"""Demo data. Run `python seed.py` (add --reset to wipe the local DB first).
All phone numbers are obviously fake (99999 000xx)."""
import os
import sys
from datetime import datetime, timedelta, timezone

from werkzeug.security import generate_password_hash

IST = timezone(timedelta(hours=5, minutes=30))
DEMO_LOGIN = "demo@medicalapp.test"
DEMO_PASSWORD = "demo1234"


def seed_demo(db):
    """Fill an empty database with a demo store. `db` is a sqlite3 connection."""
    today = datetime.now(IST).date()
    d = lambda n: (today + timedelta(days=n)).isoformat()
    now = datetime.now(IST).isoformat(timespec="seconds")
    cur = db.execute(
        "INSERT INTO stores(name,phone,address,tpl_reminder,tpl_ready,created) VALUES(?,?,?,?,?,?)",
        ("Shree Ganesh Medical Store", "9999900000", "Shop 4, Anand Nagar Market, Bhopal",
         "Hi {name}, your refill may be due. Visit {store} or reply to order.",
         "Hi {name}, your order is ready at {store}. Please visit to collect it.", now))
    sid = cur.lastrowid
    db.execute("INSERT INTO users(store_id,login,password_hash) VALUES(?,?,?)",
               (sid, DEMO_LOGIN, generate_password_hash(DEMO_PASSWORD)))

    people = [  # name, number, consent, notes
        ("Ramesh Sharma", "919999900001", 1, "Prefers morning pickup"),
        ("Sunita Verma", "919999900002", 1, ""),
        ("Abdul Rahman", "919999900003", 1, "Home delivery for his mother"),
        ("Kavita Patel", "919999900004", 0, "Asked not to be messaged"),
        ("Mohan Lal Yadav", "919999900005", 1, ""),
        ("Priya Nair", "919999900006", 1, ""),
        ("Gurpreet Singh", "919999900007", 1, "Pays monthly"),
        ("Lakshmi Iyer", "919999900008", 1, ""),
        ("Deepak Joshi", "919999900009", 0, ""),
        ("Fatima Khan", "919999900010", 1, "Regular, comes on weekends"),
    ]
    cid = {}
    for name, num, consent, notes in people:
        cid[name] = db.execute(
            "INSERT INTO customers(store_id,name,whatsapp,consent,notes,created) VALUES(?,?,?,?,?,?)",
            (sid, name, num, consent, notes, now)).lastrowid

    # (customer, medicine, qty, days_supply, bought N days ago, status)
    purchases = [
        ("Ramesh Sharma", "Metformin 500mg", 60, 30, 33, "Due"),        # overdue by 3
        ("Sunita Verma", "Amlodipine 5mg", 30, 30, 30, "Due"),          # due today
        ("Abdul Rahman", "Telmisartan 40mg", 30, 30, 27, "Due"),        # due in 3 (lead window)
        ("Kavita Patel", "Thyroxine 50mcg", 30, 30, 28, "Due"),         # due, no consent
        ("Mohan Lal Yadav", "Atorvastatin 10mg", 30, 30, 31, "Reminded"),
        ("Priya Nair", "Pantoprazole 40mg", 15, 15, 14, "Due"),         # due in 1
        ("Gurpreet Singh", "Metformin 500mg", 60, 30, 10, "Due"),       # not yet due
        ("Lakshmi Iyer", "Cetirizine 10mg", 10, 10, 45, "Purchased"),
        ("Deepak Joshi", "Vitamin D3 60K", 4, 28, 5, "Due"),            # not yet due
        ("Fatima Khan", "Amlodipine 5mg", 30, 30, 36, "Purchased"),
    ]
    for name, med, qty, days, ago, status in purchases:
        pd = today - timedelta(days=ago)
        db.execute("INSERT INTO purchases(store_id,customer_id,medicine,quantity,days_supply,purchase_date,refill_date,status,reminded_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (sid, cid[name], med, qty, days, pd.isoformat(), (pd + timedelta(days=days)).isoformat(), status,
                    d(-1) if status in ("Reminded", "Purchased") else None))

    orders = [
        ("Priya Nair", "Cough syrup 100ml x1, ORS sachets x5", "New"),
        ("Abdul Rahman", "Telmisartan 40mg x 30 tabs (home delivery please)", "Confirmed"),
        ("Fatima Khan", "Paracetamol 500mg x 2 strips, Vitamin C x1 strip", "Ready"),
        ("Ramesh Sharma", "Glucose test strips x 1 box", "Delivered"),
        ("Gurpreet Singh", "Azithromycin 500mg x 1 strip", "Cancelled"),
    ]
    for name, items, status in orders:
        db.execute("INSERT INTO orders(store_id,customer_id,items,image,status,created) VALUES(?,?,?,?,?,?)",
                   (sid, cid[name], items, None, status, now))

    meds = {  # name: (barcode, min_qty)
        "Paracetamol 500mg": ("8900000000011", 100), "Metformin 500mg": ("8900000000028", 200),
        "Amlodipine 5mg": ("8900000000035", 100), "Azithromycin 500mg": ("8900000000042", 20),
        "Cetirizine 10mg": ("8900000000059", 50), "ORS sachets": ("8900000000066", 30),
        "Pantoprazole 40mg": ("", 0), "Vitamin D3 60K": ("", 0),
    }
    mid = {n: db.execute("INSERT INTO medicines(store_id,name,barcode,min_qty) VALUES(?,?,?,?)", (sid, n, b, m)).lastrowid
           for n, (b, m) in meds.items()}
    batches = [  # medicine, batch, qty, days to expiry, price
        ("Paracetamol 500mg", "PC2301", 40, -12, 18.0),    # expired
        ("Paracetamol 500mg", "PC2405", 150, 200, 18.0),
        ("Azithromycin 500mg", "AZ2402", 8, 12, 95.0),     # expiring in 30, and low stock
        ("Cetirizine 10mg", "CT2311", 60, 25, 22.0),       # expiring in 30
        ("Pantoprazole 40mg", "PP2312", 45, 45, 64.0),     # expiring in 60
        ("Vitamin D3 60K", "VD2403", 20, 58, 38.0),        # expiring in 60
        ("Metformin 500mg", "MF2410", 120, 300, 30.0),     # OK but below minimum 200
        ("Amlodipine 5mg", "AM2408", 260, 240, 24.0),      # OK
        ("ORS sachets", "OR2409", 90, 365, 12.0),          # OK
    ]
    for med, batch, qty, days, price in batches:
        db.execute("INSERT INTO batches(store_id,medicine_id,batch_no,quantity,expiry,unit_price,status) VALUES(?,?,?,?,?,?, 'Active')",
                   (sid, mid[med], batch, qty, d(days), price))
    db.commit()
    return sid


if __name__ == "__main__":
    import app as appmod
    if "--reset" in sys.argv and os.path.exists(appmod.app.config["DATABASE"]):
        os.remove(appmod.app.config["DATABASE"])
    with appmod.app.app_context():
        appmod.init_db()
        db = appmod.get_db()
        if db.execute("SELECT COUNT(*) FROM stores").fetchone()[0]:
            print("Database already has data. Use `python seed.py --reset` to start fresh.")
        else:
            seed_demo(db)
            print("Demo store created. Login: %s / %s" % (DEMO_LOGIN, DEMO_PASSWORD))
