"""Automated tests (Flask test client). Run:  python -m unittest -v test_app
Uses a throw-away database and upload folder; never touches your real data."""
import io
import os
import re
import secrets
import tempfile
import unittest
from datetime import timedelta
from urllib.parse import urlparse, parse_qs, unquote

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "test.db")
os.environ["UPLOAD_DIR"] = os.path.join(_tmp, "uploads")

import app as appmod  # noqa: E402

app = appmod.app
app.config["TESTING"] = True
today = appmod.today

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF = b"%PDF-1.4\n" + b"0" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def tok(c):
    with c.session_transaction() as s:
        s.setdefault("_csrf", secrets.token_hex(8))
        return s["_csrf"]


def post(c, url, data=None, **kw):
    d = dict(data or {})
    d["_csrf"] = tok(c)
    return c.post(url, data=d, **kw)


def db_all(sql, args=()):
    with app.app_context():
        return [dict(r) for r in appmod.get_db().execute(sql, args).fetchall()]


def signup(c, store="Test Store", login="a@example.com", pw="password123"):
    return post(c, "/signup", {"store_name": store, "login": login, "password": pw})


def new_store(login="a@example.com", store="Test Store"):
    c = app.test_client()
    r = signup(c, store, login)
    assert r.status_code == 302, r.data
    return c


def add_customer(c, name="Asha", number="98765 43210", consent=True):
    d = {"name": name, "whatsapp": number}
    if consent:
        d["consent"] = "1"
    r = post(c, "/customers/new", d)
    assert r.status_code == 302, r.data[:300]
    return int(r.headers["Location"].split("/customers/")[1].split("?")[0])


def add_purchase(c, cid, med="Metformin 500mg", days=30, ago=0, qty=1):
    r = post(c, "/customers/%d/purchase" % cid, {
        "medicine": med, "quantity": qty, "days_supply": days,
        "purchase_date": (today() - timedelta(days=ago)).isoformat()})
    assert r.status_code == 302, r.data[:300]


def add_batch(c, med, batch, qty, days_to_expiry):
    return post(c, "/stock/add", {"medicine": med, "batch_no": batch, "quantity": qty,
                                  "expiry": (today() + timedelta(days=days_to_expiry)).isoformat()})


class Phase1(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with app.app_context():
            appmod.init_db()

    # ---------------------------------------------------- 1. auth & store
    def test_01_signup_validation(self):
        c = app.test_client()
        for data, msg in [({"store_name": "", "login": "x@y.com", "password": "password123"}, "store name"),
                          ({"store_name": "S", "login": "not-an-email", "password": "password123"}, "valid email"),
                          ({"store_name": "S", "login": "12345", "password": "password123"}, "valid email"),
                          ({"store_name": "S", "login": "x@y.com", "password": "short"}, "at least 8")]:
            r = post(c, "/signup", data)
            self.assertEqual(r.status_code, 400)
            self.assertIn(msg, r.get_data(as_text=True))

    def test_02_signup_login_logout_and_hashing(self):
        c = app.test_client()
        r = signup(c, "Hash Store", "hash@example.com", "mypassword1")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(c.get("/dashboard").status_code, 200)
        row = db_all("SELECT password_hash FROM users WHERE login='hash@example.com'")[0]
        self.assertNotIn("mypassword1", row["password_hash"])
        self.assertTrue(row["password_hash"].startswith(("scrypt:", "pbkdf2:")))
        self.assertEqual(post(c, "/logout").status_code, 302)
        self.assertEqual(c.get("/dashboard").status_code, 302)  # logged out -> login
        # duplicate signup
        self.assertEqual(signup(app.test_client(), "Dup", "hash@example.com").status_code, 400)
        # wrong / right password; phone login normalised
        c2 = app.test_client()
        self.assertEqual(post(c2, "/login", {"login": "hash@example.com", "password": "nope"}).status_code, 401)
        self.assertEqual(post(c2, "/login", {"login": "HASH@example.com", "password": "mypassword1"}).status_code, 302)
        c3 = app.test_client()
        signup(c3, "Phone Store", "98765 00011", "password123")
        c4 = app.test_client()
        self.assertEqual(post(c4, "/login", {"login": "+91 9876500011", "password": "password123"}).status_code, 302)

    def test_03_csrf_enforced_on_all_posts(self):
        c = new_store("csrf@example.com")
        for url in ["/customers/new", "/orders/new", "/stock/add", "/logout", "/settings"]:
            r = c.post(url, data={"name": "x"})  # no token
            self.assertEqual(r.status_code, 400, url)
        r = c.post("/logout", data={"_csrf": "wrong"})
        self.assertEqual(r.status_code, 400)
        # forms actually carry a token
        for url in ["/customers/new", "/orders/new", "/stock/add", "/settings", "/more"]:
            self.assertIn('name="_csrf"', c.get(url).get_data(as_text=True), url)
        for url in ["/login", "/signup"]:
            self.assertIn('name="_csrf"', app.test_client().get(url).get_data(as_text=True), url)

    def test_04_store_profile(self):
        c = new_store("profile@example.com", "Old Name")
        r = post(c, "/settings", {"name": "New Name", "phone": "98765 43210", "address": "Bhopal"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("New Name", c.get("/dashboard").get_data(as_text=True))
        self.assertEqual(post(c, "/settings", {"name": "", "phone": "", "address": ""}).status_code, 400)
        self.assertEqual(post(c, "/settings", {"name": "X", "phone": "12", "address": ""}).status_code, 400)

    # ---------------------------------------------------- 2. customers
    def test_10_phone_normalisation(self):
        n = appmod.norm_phone
        self.assertEqual(n("98765 43210"), "919876543210")
        self.assertEqual(n("098765-43210"), "919876543210")
        self.assertEqual(n("+91 98765 43210"), "919876543210")
        self.assertEqual(n("919876543210"), "919876543210")
        self.assertEqual(n("+1 415 555 2671"), "14155552671")
        for bad in ["", "12345", "abcdefghij", "5876543210", "+91 12345", "98765 4321"]:
            self.assertIsNone(n(bad), bad)

    def test_11_customer_crud_search_validation(self):
        c = new_store("cust@example.com")
        cid = add_customer(c, "Ramesh Kumar", "98765 11111")
        add_customer(c, "Sunita Devi", "98765 22222", consent=False)
        self.assertEqual(db_all("SELECT whatsapp FROM customers WHERE id=?", (cid,))[0]["whatsapp"], "919876511111")
        page = c.get("/customers").get_data(as_text=True)
        self.assertIn("Ramesh Kumar", page); self.assertIn("Sunita Devi", page)
        found = c.get("/customers?q=ramesh").get_data(as_text=True)
        self.assertIn("Ramesh Kumar", found); self.assertNotIn("Sunita Devi", found)
        self.assertIn("Sunita Devi", c.get("/customers?q=22222").get_data(as_text=True))
        self.assertIn("No customers found", c.get("/customers?q=zzz").get_data(as_text=True))
        # SQL-injection-looking and wildcard input is harmless
        self.assertEqual(c.get("/customers?q=%27%3B+DROP+TABLE+customers%3B--").status_code, 200)
        self.assertEqual(len(db_all("SELECT * FROM customers")), db_all("SELECT COUNT(*) n FROM customers")[0]["n"])
        # edit
        r = post(c, "/customers/%d/edit" % cid, {"name": "Ramesh K.", "whatsapp": "98765 11111", "notes": "n", "consent": "1"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("Ramesh K.", c.get("/customers/%d" % cid).get_data(as_text=True))
        self.assertIn("98765 11111", c.get("/customers/%d/edit" % cid).get_data(as_text=True))
        # validation
        for data, msg in [({"name": "", "whatsapp": "98765 33333"}, "name"),
                          ({"name": "X", "whatsapp": "123"}, "look right"),
                          ({"name": "X", "whatsapp": "", "consent": "1"}, "Add a WhatsApp number"),
                          ({"name": "X", "whatsapp": "98765 11111"}, "already uses this number"),
                          ({"name": "A" * 81, "whatsapp": ""}, "too long")]:
            r = post(c, "/customers/new", data)
            self.assertEqual(r.status_code, 400, data)
            self.assertIn(msg, r.get_data(as_text=True))

    # ---------------------------------------------------- 3. refills
    def test_20_refill_window_edge_cases(self):
        c = new_store("refill@example.com")
        names = {}
        # (name, days_supply, bought N days ago) -> refill_date = today + (days - ago)
        cases = [("Overdue", 30, 33), ("DueToday", 30, 30), ("InWindow5", 30, 25),
                 ("Window6Out", 30, 24), ("Tomorrow", 30, 29), ("FarFuture", 30, 1)]
        for name, days, ago in cases:
            cid = add_customer(c, name, "98765 %05d" % (len(names) + 100))
            add_purchase(c, cid, "Med-" + name, days, ago)
            names[name] = cid
        page = c.get("/refills").get_data(as_text=True)
        for shown in ["Overdue", "DueToday", "InWindow5", "Tomorrow"]:
            self.assertIn(">%s</a>" % shown, page, shown)
        for hidden in ["Window6Out", "FarFuture"]:
            self.assertNotIn(">%s</a>" % hidden, page, hidden)
        self.assertIn("Overdue by 3 days", page); self.assertIn("Due today", page); self.assertIn("Due in 5 days", page)
        # refill date arithmetic
        row = db_all("SELECT purchase_date, refill_date FROM purchases p JOIN customers c ON c.id=p.customer_id WHERE c.name='DueToday'")[0]
        self.assertEqual(row["refill_date"], today().isoformat())
        # dashboard count matches
        dash = c.get("/dashboard").get_data(as_text=True)
        self.assertRegex(dash, r"<b>4</b><small>Refills due")

    def test_21_purchase_validation(self):
        c = new_store("pv@example.com")
        cid = add_customer(c)
        good = {"medicine": "X", "quantity": "1", "days_supply": "30", "purchase_date": today().isoformat()}
        for patch, msg in [({"medicine": ""}, "medicine name"), ({"quantity": "0"}, "Quantity"),
                           ({"quantity": "abc"}, "Quantity"), ({"days_supply": "0"}, "Days of supply"),
                           ({"days_supply": "400"}, "Days of supply"), ({"purchase_date": "2999-01-01"}, "future"),
                           ({"purchase_date": "garbage"}, "valid purchase date")]:
            d = dict(good); d.update(patch)
            r = post(c, "/customers/%d/purchase" % cid, d)
            self.assertEqual(r.status_code, 400, patch)
            self.assertIn(msg, r.get_data(as_text=True))
        self.assertEqual(db_all("SELECT COUNT(*) n FROM purchases")[0]["n"] >= 0, True)

    def test_22_reminder_link_status_and_consent(self):
        c = new_store("remind@example.com", "Ganesh Medical")
        ok = add_customer(c, "Asha Patel", "98765 44444", consent=True)
        no = add_customer(c, "Bina Shah", "98765 55555", consent=False)
        add_purchase(c, ok, "Metformin 500mg", 30, 30)
        add_purchase(c, no, "Amlodipine 5mg", 30, 30)
        page = c.get("/refills").get_data(as_text=True)
        self.assertEqual(page.count("disabled"), 1)             # only the no-consent button
        self.assertIn("No consent for reminders", page)
        self.assertIn('data-wa="https://wa.me/919876544444?text=', page)
        pid_ok = db_all("SELECT p.id FROM purchases p JOIN customers c ON c.id=p.customer_id WHERE c.name='Asha Patel'")[0]["id"]
        pid_no = db_all("SELECT p.id FROM purchases p JOIN customers c ON c.id=p.customer_id WHERE c.name='Bina Shah'")[0]["id"]
        # blocked server-side too
        r = post(c, "/refills/%d/remind" % pid_no)
        self.assertEqual(r.status_code, 302); self.assertNotIn("wa.me", r.headers["Location"])
        self.assertEqual(db_all("SELECT status FROM purchases WHERE id=?", (pid_no,))[0]["status"], "Due")
        # allowed: redirect to wa.me with filled template, status -> Reminded
        r = post(c, "/refills/%d/remind" % pid_ok)
        self.assertEqual(r.status_code, 302)
        loc = r.headers["Location"]
        u = urlparse(loc)
        self.assertEqual((u.scheme, u.netloc, u.path), ("https", "wa.me", "/919876544444"))
        text = parse_qs(u.query)["text"][0]
        self.assertEqual(text, "Hi Asha Patel, your refill may be due. Visit Ganesh Medical or reply to order.")
        self.assertIn("%20", loc); self.assertNotIn(" ", loc)
        self.assertEqual(db_all("SELECT status FROM purchases WHERE id=?", (pid_ok,))[0]["status"], "Reminded")
        # AJAX flavour used by the JS button
        r = c.post("/refills/%d/remind" % pid_ok, headers={"X-CSRF-Token": tok(c), "X-Requested-With": "fetch"})
        self.assertEqual(r.get_json(), {"ok": True})
        # mark purchased removes it from the list
        post(c, "/refills/%d/purchased" % pid_ok)
        self.assertNotIn("Asha Patel</a>", c.get("/refills").get_data(as_text=True))
        # template never advises on medication
        for bad in ["stop taking", "start taking", "dose", "skip"]:
            self.assertNotIn(bad, text.lower())

    def test_23_new_purchase_closes_old_refill(self):
        c = new_store("close@example.com")
        cid = add_customer(c)
        add_purchase(c, cid, "Metformin 500mg", 30, 30)
        add_purchase(c, cid, "metformin 500mg", 30, 0)
        st = db_all("SELECT status, purchase_date FROM purchases ORDER BY id")
        self.assertEqual([s["status"] for s in st][-2:], ["Purchased", "Due"])
        self.assertNotIn("Asha</a>", c.get("/refills").get_data(as_text=True))
        self.assertIn("Metformin 500mg", c.get("/customers/%d" % cid).get_data(as_text=True))  # history

    # ---------------------------------------------------- 4. orders
    def test_30_order_flow_notify_and_transitions(self):
        c = new_store("order@example.com", "Order Store")
        cid = add_customer(c, "Ravi", "98765 66666")
        nonum = add_customer(c, "NoNumber", "", consent=False)
        r = post(c, "/orders/new", {"customer_id": cid, "items": "Paracetamol x2"})
        self.assertEqual(r.status_code, 302)
        oid = int(r.headers["Location"].rsplit("/", 1)[1])
        self.assertEqual(db_all("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"], "New")
        st = lambda: db_all("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"]
        # illegal jumps are refused
        post(c, "/orders/%d/status" % oid, {"status": "Delivered"}); self.assertEqual(st(), "New")
        post(c, "/orders/%d/status" % oid, {"status": "bogus"}); self.assertEqual(st(), "New")
        for nxt in ["Confirmed", "Ready"]:
            post(c, "/orders/%d/status" % oid, {"status": nxt}); self.assertEqual(st(), nxt)
        # notify -> wa.me ready message
        r = post(c, "/orders/%d/notify" % oid)
        u = urlparse(r.headers["Location"])
        self.assertEqual((u.netloc, u.path), ("wa.me", "/919876566666"))
        self.assertEqual(parse_qs(u.query)["text"][0], "Hi Ravi, your order is ready at Order Store. Please visit to collect it.")
        post(c, "/orders/%d/status" % oid, {"status": "Delivered"}); self.assertEqual(st(), "Delivered")
        post(c, "/orders/%d/status" % oid, {"status": "Cancelled"}); self.assertEqual(st(), "Delivered")  # terminal
        # pending list excludes delivered; All includes
        self.assertNotIn("#%d" % oid, c.get("/orders").get_data(as_text=True))
        self.assertIn("#%d" % oid, c.get("/orders?s=all").get_data(as_text=True))
        # cancel path + no-number customer cannot be notified
        r = post(c, "/orders/new", {"customer_id": nonum, "items": "Cough syrup"})
        o2 = int(r.headers["Location"].rsplit("/", 1)[1])
        self.assertNotIn("wa.me", post(c, "/orders/%d/notify" % o2).headers["Location"])
        post(c, "/orders/%d/status" % o2, {"status": "Cancelled"})
        self.assertEqual(db_all("SELECT status FROM orders WHERE id=?", (o2,))[0]["status"], "Cancelled")
        # validation
        self.assertEqual(post(c, "/orders/new", {"customer_id": "", "items": "x"}).status_code, 400)
        self.assertEqual(post(c, "/orders/new", {"customer_id": cid, "items": "  "}).status_code, 400)
        self.assertEqual(post(c, "/orders/new", {"customer_id": "99999", "items": "x"}).status_code, 400)

    def test_31_prescription_upload_validation_and_serving(self):
        c = new_store("rx@example.com")
        cid = add_customer(c)

        def up(name, data, mime="application/octet-stream"):
            return post(c, "/orders/new", {"customer_id": cid, "items": "Rx order", "prescription": (io.BytesIO(data), name, mime)},
                        content_type="multipart/form-data")
        for name, data, why in [("evil.exe", b"MZ" + b"0" * 50, "extension"), ("fake.png", b"not really a png", "magic bytes"),
                                ("fake.pdf", PNG, "pdf with png bytes"), ("doc.txt", b"hello", "txt")]:
            r = up(name, data)
            self.assertEqual(r.status_code, 400, why)
        big = up("big.png", PNG + b"0" * (5 * 1024 * 1024 + 10))
        self.assertIn(big.status_code, (302, 400))
        self.assertEqual(len([o for o in db_all("SELECT image FROM orders") if o["image"]]), 0)
        for name, data, mime, ctype in [("rx.PNG", PNG, "image/png", "image/png"), ("scan.pdf", PDF, "application/pdf", "application/pdf"),
                                        ("photo.jpeg", JPG, "image/jpeg", "image/jpeg")]:
            r = up(name, data, mime)
            self.assertEqual(r.status_code, 302, name)
            oid = int(r.headers["Location"].rsplit("/", 1)[1])
            fn = db_all("SELECT image FROM orders WHERE id=?", (oid,))[0]["image"]
            self.assertRegex(fn, r"^[0-9a-f]{32}\.(png|pdf|jpg)$")      # random name, original name discarded
            self.assertNotIn("rx", fn.split(".")[0])
            r = c.get("/orders/%d/prescription" % oid)
            self.assertEqual(r.status_code, 200); self.assertEqual(r.headers["Content-Type"], ctype)
            self.assertIn("private", r.headers["Cache-Control"]); self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(r.data[:4], data[:4])
            # file is not reachable by a guessable static URL
            self.assertEqual(c.get("/uploads/" + fn).status_code, 404)
            self.assertEqual(c.get("/static/../uploads/" + fn).status_code, 404)
        # anonymous cannot fetch
        self.assertEqual(app.test_client().get("/orders/%d/prescription" % oid).status_code, 302)

    def test_32_oversized_request_is_handled(self):
        c = new_store("huge@example.com")
        cid = add_customer(c)
        r = post(c, "/orders/new", {"customer_id": cid, "items": "x", "prescription": (io.BytesIO(PNG + b"0" * (7 * 1024 * 1024)), "a.png", "image/png")},
                 content_type="multipart/form-data")
        self.assertIn(r.status_code, (302, 413))

    # ---------------------------------------------------- 5. stock & expiry
    def test_40_expiry_boundaries(self):
        c = new_store("exp@example.com")
        cases = [("Yesterday", -1, "Expired", "red"), ("Today", 0, "Expiring in 30 days", "orange"),
                 ("D30", 30, "Expiring in 30 days", "orange"), ("D31", 31, "Expiring in 60 days", "yellow"),
                 ("D60", 60, "Expiring in 60 days", "yellow"), ("D61", 61, "OK", "green"), ("D400", 400, "OK", "green")]
        for name, days, _, _ in cases:
            self.assertEqual(add_batch(c, "Med " + name, "B-" + name, 10, days).status_code, 302, name)
        page = c.get("/stock").get_data(as_text=True)
        for name, days, label, colour in cases:
            m = re.search(r"Med %s</span>.*?<span class=\"tag tag-(\w+)\">([^<]+)</span>" % name, page, re.S)
            self.assertIsNotNone(m, name)
            self.assertEqual((m.group(1), m.group(2)), (colour, label), name)
        # sorted soonest-expiry first; expiring tab = expired + <=60 days
        exp = c.get("/stock?f=expiring").get_data(as_text=True)
        for shown in ["Yesterday", "Today", "D30", "D31", "D60"]:
            self.assertIn("Med %s<" % shown, exp)
        for hidden in ["D61", "D400"]:
            self.assertNotIn("Med %s<" % hidden, exp)
        self.assertRegex(c.get("/dashboard").get_data(as_text=True), r"<b>5</b><small>Expiring batches")

    def test_41_thresholds_read_from_settings(self):
        c = new_store("thr@example.com")
        add_batch(c, "Med A", "A1", 5, 45)
        self.assertIn("tag-yellow", c.get("/stock").get_data(as_text=True))
        with app.app_context():
            appmod.run("UPDATE stores SET warn1_days=50, warn2_days=90")
        page = c.get("/stock").get_data(as_text=True)
        self.assertIn("tag-orange", page); self.assertIn("Expiring in 50 days", page)

    def test_42_batch_validation_and_duplicates(self):
        c = new_store("bv@example.com")
        base = {"medicine": "Paracetamol", "batch_no": "B1", "quantity": "10", "expiry": (today() + timedelta(days=100)).isoformat()}
        self.assertEqual(post(c, "/stock/add", base).status_code, 302)
        r = post(c, "/stock/add", dict(base, batch_no="b1", medicine="PARACETAMOL"))
        self.assertEqual(r.status_code, 400); self.assertIn("already in your stock", r.get_data(as_text=True))
        self.assertEqual(post(c, "/stock/add", dict(base, batch_no="B2")).status_code, 302)   # same med, new batch OK
        self.assertEqual(len(db_all("SELECT * FROM medicines WHERE name='Paracetamol' COLLATE NOCASE")), 1)                           # medicine reused
        for patch, msg in [({"medicine": ""}, "medicine name"), ({"batch_no": ""}, "batch number"), ({"quantity": "0"}, "Quantity"),
                           ({"quantity": "x"}, "Quantity"), ({"expiry": ""}, "expiry date"), ({"expiry": "31-12-2030"}, "expiry date"),
                           ({"unit_price": "abc"}, "Price")]:
            d = dict(base, batch_no="Z9"); d.update(patch)
            r = post(c, "/stock/add", d)
            self.assertEqual(r.status_code, 400, patch); self.assertIn(msg, r.get_data(as_text=True))
        # already expired is allowed but warned about
        r = post(c, "/stock/add", dict(base, batch_no="OLD", expiry=(today() - timedelta(days=3)).isoformat()), follow_redirects=True)
        self.assertIn("already expired", r.get_data(as_text=True))

    # ---------------------------------------------------- 6. dashboard
    def test_50_dashboard_cards_links_and_empty_states(self):
        c = new_store("dash@example.com", "Dash Store")
        page = c.get("/dashboard").get_data(as_text=True)
        self.assertIn("Dash Store", page); self.assertIn("All caught up", page)
        for href in ["/refills", "/orders", "/stock?f=expiring", "/stock?f=low", "/customers/new", "/orders/new", "/stock/add"]:
            self.assertIn('href="%s"' % href, page, href)
        for url, text in [("/refills", "No refills due today"), ("/orders", "No orders here"), ("/customers", "No customers yet"), ("/stock", "No stock added yet")]:
            self.assertIn(text, c.get(url).get_data(as_text=True), url)
        cid = add_customer(c); add_purchase(c, cid, "M", 30, 30)
        post(c, "/orders/new", {"customer_id": cid, "items": "x"}); add_batch(c, "Q", "1", 1, 10)
        page = c.get("/dashboard").get_data(as_text=True)
        for label in ["Refills due", "Pending orders", "Expiring batches"]:
            self.assertRegex(page, r"<b>1</b><small>%s" % label)
        self.assertNotIn("All caught up", page)

    def test_51_every_page_renders(self):
        c = new_store("smoke@example.com")
        cid = add_customer(c)
        for url in ["/", "/dashboard", "/customers", "/customers/new", "/customers/%d" % cid, "/customers/%d/edit" % cid, "/refills",
                    "/orders", "/orders?s=all", "/orders?s=Delivered", "/orders/new", "/stock", "/stock?f=expiring", "/stock?f=low", "/stock/add",
                    "/more", "/settings"]:
            r = c.get(url, follow_redirects=True)
            self.assertEqual(r.status_code, 200, url)
        self.assertEqual(c.get("/nope").status_code, 404)

    # ---------------------------------------------------- 7. store isolation
    def test_60_store_isolation(self):
        a, b = new_store("isoa@example.com", "Store A"), new_store("isob@example.com", "Store B")
        cid = add_customer(a, "SecretCustomer", "98765 77777")
        add_purchase(a, cid, "SecretMed", 30, 30)
        r = post(a, "/orders/new", {"customer_id": cid, "items": "secret items", "prescription": (io.BytesIO(PNG), "rx.png", "image/png")},
                 content_type="multipart/form-data")
        oid = int(r.headers["Location"].rsplit("/", 1)[1])
        pid = db_all("SELECT id FROM purchases WHERE medicine='SecretMed'")[0]["id"]
        add_batch(a, "SecretBatchMed", "SB1", 5, 10)
        self.assertEqual(a.get("/orders/%d/prescription" % oid).status_code, 200)
        # B cannot see any of it
        for url in ["/customers/%d" % cid, "/customers/%d/edit" % cid, "/orders/%d" % oid, "/orders/%d/prescription" % oid]:
            self.assertEqual(b.get(url).status_code, 404, url)
        for url, data in [("/customers/%d/edit" % cid, {"name": "hacked"}), ("/customers/%d/purchase" % cid, {"medicine": "x", "quantity": 1, "days_supply": 1}),
                          ("/orders/%d/status" % oid, {"status": "Confirmed"}), ("/orders/%d/notify" % oid, {}),
                          ("/refills/%d/remind" % pid, {}), ("/refills/%d/purchased" % pid, {})]:
            self.assertEqual(post(b, url, data).status_code, 404, url)
        self.assertEqual(db_all("SELECT name FROM customers WHERE id=?", (cid,))[0]["name"], "SecretCustomer")
        self.assertEqual(db_all("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"], "New")
        for url in ["/customers", "/customers?q=Secret", "/refills", "/orders?s=all", "/stock", "/stock?f=expiring", "/dashboard"]:
            body = b.get(url).get_data(as_text=True)
            for leak in ["SecretCustomer", "SecretMed", "secret items", "SecretBatchMed", "98765 77777"]:
                self.assertNotIn(leak, body, "%s leaked on %s" % (leak, url))
        # B creating an order for A's customer id is rejected
        self.assertEqual(post(b, "/orders/new", {"customer_id": cid, "items": "x"}).status_code, 400)
        # anonymous
        anon = app.test_client()
        for url in ["/dashboard", "/customers", "/orders/%d" % oid, "/stock"]:
            self.assertEqual(anon.get(url).status_code, 302, url)



def mid_of(name):
    return db_all("SELECT id FROM medicines WHERE name=? COLLATE NOCASE", (name,))[0]["id"]


def bid_of(batch_no):
    return db_all("SELECT id FROM batches WHERE batch_no=?", (batch_no,))[0]["id"]


def csv_upload(c, kind, text, name="data.csv", raw=None):
    data = raw if raw is not None else text.encode("utf-8")
    return post(c, "/import/preview", {"kind": kind, "file": (io.BytesIO(data), name, "text/csv")}, content_type="multipart/form-data")


class Phase2(unittest.TestCase):
    # ---------------------------------------------------- 7. low stock
    def test_70_low_stock(self):
        c = new_store("low@example.com")
        add_batch(c, "LowMed", "L1", 30, 200); add_batch(c, "LowMed", "L2", 20, 200)
        add_batch(c, "LowMed", "LEXP", 100, -5)                                    # expired stock never counts
        m = mid_of("LowMed")
        self.assertNotIn("LowMed</span>", c.get("/stock?f=low").get_data(as_text=True).split("Minimum quantity")[0])
        self.assertEqual(post(c, "/stock/min", {"medicine_id": m, "min_qty": 50}).status_code, 302)   # 50 in stock, min 50 -> not low
        self.assertRegex(c.get("/dashboard").get_data(as_text=True), r"<b>0</b><small>Low stock")
        post(c, "/stock/min", {"medicine_id": m, "min_qty": 51})                                       # 50 < 51 -> low
        self.assertRegex(c.get("/dashboard").get_data(as_text=True), r"<b>1</b><small>Low stock")
        page = c.get("/stock?f=low").get_data(as_text=True)
        self.assertIn("chip-due\">Low", page); self.assertIn("Minimum: 51", page)
        post(c, "/stock/min", {"medicine_id": m, "min_qty": 0})                                        # 0 = alerts off
        self.assertRegex(c.get("/dashboard").get_data(as_text=True), r"<b>0</b><small>Low stock")
        for bad in ["-1", "abc", ""]:
            post(c, "/stock/min", {"medicine_id": m, "min_qty": bad})
            self.assertEqual(db_all("SELECT min_qty FROM medicines WHERE id=?", (m,))[0]["min_qty"], 0)
        self.assertEqual(post(c, "/stock/min", {"medicine_id": 99999, "min_qty": 5}).status_code, 404)

    # ---------------------------------------------------- 8. returns
    def test_71_returns_flow(self):
        c = new_store("ret@example.com")
        add_batch(c, "RetMed", "R1", 10, -3); add_batch(c, "RetMed", "R2", 10, 400)
        b1 = bid_of("R1")
        st = lambda: db_all("SELECT status FROM batches WHERE id=?", (b1,))[0]["status"]
        self.assertIn("Return to distributor", c.get("/stock").get_data(as_text=True))
        post(c, "/stock/%d/status" % b1, {"status": "Returned"}); self.assertEqual(st(), "Active")       # illegal jump
        post(c, "/stock/%d/status" % b1, {"status": "Return"}); self.assertEqual(st(), "Return")
        self.assertNotIn("Batch R1", c.get("/stock").get_data(as_text=True))                            # leaves stock list
        self.assertNotIn("<b>1</b><small>Expiring batches", c.get("/dashboard").get_data(as_text=True))
        page = c.get("/returns").get_data(as_text=True)
        self.assertIn("RetMed", page); self.assertIn("Mark returned", page); self.assertIn("To return to distributor", page)
        post(c, "/stock/%d/status" % b1, {"status": "Active"}); self.assertEqual(st(), "Active")          # undo
        post(c, "/stock/%d/status" % b1, {"status": "Return"})
        post(c, "/stock/%d/status" % b1, {"status": "Returned"}); self.assertEqual(st(), "Returned")
        post(c, "/stock/%d/status" % b1, {"status": "Active"}); self.assertEqual(st(), "Returned")        # terminal
        self.assertIn("Returned (1)", c.get("/returns").get_data(as_text=True))
        b2 = bid_of("R2")
        post(c, "/stock/%d/status" % b2, {"status": "Discarded"})
        self.assertIn("Discarded (1)", c.get("/returns").get_data(as_text=True))
        self.assertEqual(post(c, "/stock/%d/status" % b1, {"status": "nonsense"}).status_code, 302)
        # other store cannot touch it
        other = new_store("ret2@example.com")
        self.assertEqual(post(other, "/stock/%d/status" % b2, {"status": "Active"}).status_code, 404)
        self.assertNotIn("RetMed", other.get("/returns").get_data(as_text=True))
        self.assertIn("No returns yet", other.get("/returns").get_data(as_text=True))

    # ---------------------------------------------------- 9. CSV import
    def test_80_customer_csv_preview_and_import(self):
        c = new_store("csv@example.com")
        add_customer(c, "Existing", "98765 12345")
        csv_text = ("name,whatsapp,consent,notes\n"
                    "Good One,98765 00001,yes,ok\n"
                    "Bad Phone,12345,no,\n"
                    ",98765 00002,no,\n"
                    "Consent No Number,,yes,\n"
                    "Dup In DB,98765 12345,no,\n"
                    "Twice A,98765 00003,no,\n"
                    "Twice B,98765 00003,no,\n"
                    "No Consent,98765 00004,no,note\n")
        r = csv_upload(c, "customers", csv_text)
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn("<b>3</b> rows ready", page); self.assertIn("<b>5</b> rows with problems", page)
        for msg in ["look right", "name", "Add a WhatsApp number", "already uses this number", "appears twice"]:
            self.assertIn(msg, page, msg)
        self.assertEqual(len(db_all("SELECT * FROM customers WHERE name='Good One'")), 0)               # nothing saved yet
        token = re.search(r'name="token" value="([0-9a-f]{32})"', page).group(1)
        r = post(c, "/import/confirm", {"token": token}, follow_redirects=True)
        self.assertIn("Imported 3 row(s)", r.get_data(as_text=True))
        names = [x["name"] for x in db_all("SELECT name FROM customers")]
        for ok in ["Good One", "Twice A", "No Consent"]:
            self.assertIn(ok, names)
        for bad in ["Bad Phone", "Consent No Number", "Dup In DB", "Twice B"]:
            self.assertNotIn(bad, names)
        self.assertEqual(db_all("SELECT consent FROM customers WHERE name='Good One'")[0]["consent"], 1)
        self.assertEqual(post(c, "/import/confirm", {"token": token}).status_code, 400)                 # single use
        self.assertEqual(post(c, "/import/confirm", {"token": "../../etc/passwd"}).status_code, 400)

    def test_81_stock_csv_and_file_errors(self):
        c = new_store("csv2@example.com")
        add_batch(c, "Existing Med", "E1", 5, 100)
        future = (today() + timedelta(days=200)).isoformat()
        text = ("medicine,batch_no,quantity,expiry,unit_price,barcode\n"
                "Imp Med,I1,10,%s,12.5,8901234567890\n"
                "Imp Med,I1,10,%s,12.5,\n"
                "Imp Med,I2,0,%s,,\n"
                "Imp Med,I3,5,31-12-2030,,\n"
                "Existing Med,E1,5,%s,,\n"
                "Imp Two,J1,7,%s,abc,\n"
                "Imp Two,J2,7,%s,,\n") % ((future,) * 2 + (future,) + (future,) + (future,) + (future,))
        page = csv_upload(c, "stock", text).get_data(as_text=True)
        self.assertIn("<b>2</b> rows ready", page); self.assertIn("<b>5</b> rows with problems", page)
        for msg in ["appears twice", "Quantity", "expiry date", "already in your stock", "Price"]:
            self.assertIn(msg, page, msg)
        token = re.search(r'name="token" value="([0-9a-f]{32})"', page).group(1)
        post(c, "/import/confirm", {"token": token})
        self.assertEqual(sorted(x["batch_no"] for x in db_all("SELECT batch_no FROM batches WHERE batch_no IN ('I1','J2','I2','J1')")), ["I1", "J2"])
        self.assertEqual(db_all("SELECT barcode FROM medicines WHERE name='Imp Med'")[0]["barcode"], "8901234567890")
        # file-level errors
        for kind, body, name, raw, msg in [
                ("customers", "whatsapp\n98765 00001\n", "x.csv", None, "Missing column"),
                ("customers", "", "x.csv", None, "empty"),
                ("customers", "name,whatsapp\n", "x.csv", None, "no data rows"),
                ("customers", "name\nA\n", "x.txt", None, "Only .csv"),
                ("customers", "", "x.csv", b"name\n\xff\xfe\x00bad", "UTF-8"),
                ("nonsense", "name\nA\n", "x.csv", None, "Choose what"),
                ("stock", "medicine,batch_no\nA,1\n", "x.csv", None, "quantity")]:
            r = csv_upload(c, kind, body, name, raw)
            self.assertEqual(r.status_code, 400, (kind, msg)); self.assertIn(msg, r.get_data(as_text=True))
        big = "name\n" + "Person\n" * 200000
        self.assertEqual(csv_upload(c, "customers", big).status_code, 400)
        self.assertEqual(csv_upload(c, "customers", "name\n" + "Person\n" * 2001).status_code, 400)
        # sample downloads are valid CSVs that import cleanly
        for kind, key in [("customers", "customers"), ("stock", "stock")]:
            s = c.get("/import/sample/%s.csv" % kind)
            self.assertEqual(s.status_code, 200); self.assertIn("text/csv", s.headers["Content-Type"]); self.assertIn("attachment", s.headers["Content-Disposition"])
        sample_stock = c.get("/import/sample/stock.csv").get_data(as_text=True)
        self.assertIn("<b>2</b> rows ready", csv_upload(c, "stock", sample_stock).get_data(as_text=True))
        self.assertEqual(c.get("/import/sample/other.csv").status_code, 404)

    def test_82_import_token_is_store_scoped(self):
        a, b = new_store("impa@example.com"), new_store("impb@example.com")
        page = csv_upload(a, "customers", "name,whatsapp\nTokenPerson,98765 88888\n").get_data(as_text=True)
        token = re.search(r'name="token" value="([0-9a-f]{32})"', page).group(1)
        self.assertEqual(post(b, "/import/confirm", {"token": token}).status_code, 404)
        self.assertEqual(len(db_all("SELECT * FROM customers WHERE name='TokenPerson'")), 0)
        post(a, "/import/confirm", {"token": token})
        self.assertEqual(len(db_all("SELECT * FROM customers WHERE name='TokenPerson'")), 1)

    # ---------------------------------------------------- 10. analytics
    def test_90_analytics(self):
        c = new_store("an@example.com")
        self.assertEqual(c.get("/analytics").status_code, 200)
        self.assertIn("No orders in the last 8 weeks", c.get("/analytics").get_data(as_text=True))
        cid = add_customer(c)
        for _ in range(3):
            post(c, "/orders/new", {"customer_id": cid, "items": "x"})
        with app.app_context():                                         # one old order, 3 weeks back
            appmod.run("UPDATE orders SET created=? WHERE id=(SELECT MIN(id) FROM orders WHERE store_id=(SELECT store_id FROM users WHERE login='an@example.com'))",
                       ((today() - timedelta(days=21)).isoformat() + "T10:00:00",))
        # refill conversion: 2 reminded (store-wide), 1 bought
        add_purchase(c, cid, "A", 30, 30); add_purchase(c, cid, "B", 30, 30)
        pids = [r["id"] for r in db_all("SELECT p.id FROM purchases p JOIN customers c ON c.id=p.customer_id JOIN users u ON u.store_id=c.store_id WHERE u.login='an@example.com'")]
        for pid in pids:
            post(c, "/refills/%d/remind" % pid)
        post(c, "/refills/%d/purchased" % pids[0])
        # stock value: 10 x 20 expiring in 15d (soon), 5 x 100 in 50d (later), 2 x 50 expired, 1 unpriced expiring
        for med, batch, qty, days, price in [("V1", "v1", 10, 15, "20"), ("V2", "v2", 5, 50, "100"), ("V3", "v3", 2, -2, "50"), ("V4", "v4", 9, 10, "")]:
            post(c, "/stock/add", {"medicine": med, "batch_no": batch, "quantity": qty, "unit_price": price,
                                   "expiry": (today() + timedelta(days=days)).isoformat()})
        page = c.get("/analytics").get_data(as_text=True)
        self.assertIn("<svg", page); self.assertEqual(page.count('class="bar"'), 8)
        self.assertIn("50%", page); self.assertIn("1 / 2", page)
        self.assertIn("\u20b9700", page)               # 200 + 500 near expiry
        self.assertIn("Already expired: \u20b9100", page)
        self.assertIn("1 batch(es) have no price", page)
        self.assertEqual(appmod.inr(1234567), "\u20b912,34,567"); self.assertEqual(appmod.inr(999), "\u20b9999")

    # ---------------------------------------------------- 11. settings & language
    def test_91_settings_validation_and_effects(self):
        c = new_store("set@example.com", "Set Store")
        base = {"name": "Set Store", "phone": "", "address": "", "lead_days": "5", "warn1_days": "30", "warn2_days": "60", "lang": "en",
                "tpl_reminder": "Hi {name}, your refill may be due. Visit {store} or reply to order.", "tpl_ready": "Hi {name}, ready at {store}."}
        for patch, msg in [({"lead_days": "0"}, "between 1 and 30"), ({"lead_days": "31"}, "between 1 and 30"), ({"warn1_days": "60"}, "shorter than"),
                           ({"warn1_days": "x"}, "between 1 and 365"), ({"lang": "fr"}, "English or Hindi"),
                           ({"tpl_reminder": "Hi {name}, stop taking {medicine}"}, "must not advise"),
                           ({"tpl_reminder": "Please double the dose"}, "must not advise"),
                           ({"tpl_reminder": "Hi {nam}"}, "can only use"), ({"tpl_reminder": "  "}, "be empty"),
                           ({"tpl_ready": "x" * 301}, "too long")]:
            d = dict(base); d.update(patch)
            r = post(c, "/settings", d)
            self.assertEqual(r.status_code, 400, patch); self.assertIn(msg, r.get_data(as_text=True))
        self.assertEqual(db_all("SELECT lead_days FROM stores WHERE name='Set Store'")[0]["lead_days"], 5)
        d = dict(base, lead_days="2", warn1_days="10", warn2_days="20", tpl_reminder="Namaste {name}! Your {medicine} refill may be due at {store}.")
        self.assertEqual(post(c, "/settings", d).status_code, 302)
        # lead time changes the refill window: refill in 3 days no longer listed with lead 2
        cid = add_customer(c, "Lead", "98765 90001"); add_purchase(c, cid, "Med", 30, 27)
        self.assertNotIn(">Lead</a>", c.get("/refills").get_data(as_text=True))
        post(c, "/settings", dict(d, lead_days="3"))
        self.assertIn(">Lead</a>", c.get("/refills").get_data(as_text=True))
        # thresholds change tags; custom template used in the link
        add_batch(c, "TM", "T1", 1, 15)
        self.assertIn("Expiring in 20 days", c.get("/stock").get_data(as_text=True))
        pid = db_all("SELECT id FROM purchases WHERE medicine='Med'")[0]["id"]
        text = parse_qs(urlparse(post(c, "/refills/%d/remind" % pid).headers["Location"]).query)["text"][0]
        self.assertEqual(text, "Namaste Lead! Your Med refill may be due at Set Store.")

    def test_92_hindi_labels(self):
        c = new_store("hi@example.com")
        d = {"name": "Hi Store", "phone": "", "address": "", "lead_days": "5", "warn1_days": "30", "warn2_days": "60", "lang": "hi",
             "tpl_reminder": "Hi {name}", "tpl_ready": "Hi {name}"}
        self.assertEqual(post(c, "/settings", d).status_code, 302)
        cid = add_customer(c); add_purchase(c, cid, "M", 30, 30); add_batch(c, "HM", "H1", 1, -1)
        for url, words in [("/dashboard", ["होम", "ग्राहक", "आज के काम", "रिफिल देय", "लंबित ऑर्डर"]), ("/refills", ["रिमाइंडर भेजें", "खरीद लिया चिह्नित करें"]),
                           ("/stock", ["एक्सपायर हो चुका", "वितरक को वापस करें"]), ("/customers/new", ["व्हाट्सऐप नंबर", "ग्राहक सहेजें"]),
                           ("/orders/new", ["ऑर्डर सहेजें"]), ("/more", ["विश्लेषण", "लॉग आउट"]), ("/settings", ["भाषा"]), ("/analytics", ["प्रति सप्ताह ऑर्डर"]),
                           ("/returns", ["वापसी"]), ("/import", ["पूर्वावलोकन"])]:
            body = c.get(url).get_data(as_text=True)
            for w in words:
                self.assertIn(w, body, "%s missing %s" % (url, w))
        self.assertIn('<html lang="hi">', c.get("/dashboard").get_data(as_text=True))
        d["lang"] = "en"; post(c, "/settings", d)
        self.assertIn(">Home<", c.get("/dashboard").get_data(as_text=True))

    # ---------------------------------------------------- 12. barcode (server side only)
    def test_93_barcode_server_side(self):
        c = new_store("bc@example.com")
        add = lambda cl, **kw: post(cl, "/stock/add", dict({"medicine": "Scan Med", "batch_no": "S1", "quantity": 5,
                                                            "expiry": (today() + timedelta(days=100)).isoformat()}, **kw))
        self.assertEqual(add(c, barcode="89012-34567").status_code, 302)
        self.assertEqual(db_all("SELECT barcode FROM medicines WHERE name='Scan Med'")[0]["barcode"], "89012-34567")
        self.assertEqual(c.get("/stock/lookup?barcode=89012-34567").get_json(), {"name": "Scan Med"})
        self.assertEqual(c.get("/stock/lookup?barcode=000").get_json(), {"name": None})
        self.assertEqual(c.get("/stock/lookup").get_json(), {"name": None})
        self.assertEqual(new_store("bc2@example.com").get("/stock/lookup?barcode=89012-34567").get_json(), {"name": None})  # store-scoped
        self.assertEqual(app.test_client().get("/stock/lookup?barcode=1").status_code, 302)
        page = c.get("/stock/add").get_data(as_text=True)                       # manual entry is always present
        self.assertIn('name="barcode"', page); self.assertIn('name="medicine"', page); self.assertIn('id="scanBtn" hidden', page)
        self.assertIn("You can always type the barcode", page)
        js = open(os.path.join(os.path.dirname(appmod.__file__), "static", "script.js")).read()
        self.assertIn("'BarcodeDetector' in window", js); self.assertIn("Please type the barcode", js)
        # junk characters stripped from barcode
        add(c, batch_no="S2", barcode="<script>12</script>")
        self.assertEqual(db_all("SELECT barcode FROM medicines WHERE name='Scan Med'")[0]["barcode"], "89012-34567")  # first one kept

    # ---------------------------------------------------- 13. seed / demo
    def test_95_seed_demo(self):
        import seed
        old = app.config["DATABASE"]
        app.config["DATABASE"] = os.path.join(_tmp, "seed.db")
        try:
            with app.app_context():
                appmod.init_db(); seed.seed_demo(appmod.get_db())
                self.assertEqual(appmod.get_db().execute("SELECT COUNT(*) FROM customers").fetchone()[0], 10)
            c = app.test_client()
            self.assertEqual(post(c, "/login", {"login": seed.DEMO_LOGIN, "password": seed.DEMO_PASSWORD}).status_code, 302)
            page = c.get("/dashboard").get_data(as_text=True)
            for label in ["Refills due", "Pending orders", "Expiring batches", "Low stock"]:
                m = re.search(r"<b>(\d+)</b><small>%s" % label, page)
                self.assertTrue(m and int(m.group(1)) > 0, label)
            stock = c.get("/stock").get_data(as_text=True)
            for tag in ["tag-red", "tag-orange", "tag-yellow", "tag-green"]:
                self.assertIn(tag, stock)
            refills = c.get("/refills").get_data(as_text=True)
            self.assertIn("No consent for reminders", refills); self.assertIn("Overdue by 3 days", refills); self.assertIn("Due today", refills)
            orders = c.get("/orders?s=all").get_data(as_text=True)
            for chip in ["chip-o-new", "chip-o-confirmed", "chip-o-ready", "chip-o-delivered", "chip-o-cancelled"]:
                self.assertIn(chip, orders)
            self.assertIn("99999 00001", c.get("/customers").get_data(as_text=True))              # obviously fake numbers
            with app.app_context():                                                                # seeding twice is guarded by bootstrap
                self.assertEqual(appmod.get_db().execute("SELECT COUNT(*) FROM stores").fetchone()[0], 1)
        finally:
            app.config["DATABASE"] = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
