"""Billing (mocked Stripe events, no network, no real keys) and the Fly-Client-IP rate-limit fix.
Run: python3 -m unittest discover -s tests -v   (own server on 127.0.0.1:8798, own keys DB)"""
import json, os, sys, threading, time, unittest, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["QUIET"] = "1"
from fdaapi import keys, server, billing
from http.server import ThreadingHTTPServer

PORT = 8798
BASE = "http://127.0.0.1:%d" % PORT
SECRET = "whsec_test_not_a_real_secret"
PRICES = {"STRIPE_PRICE_PRO_MONTH": "price_pro_m", "STRIPE_PRICE_PRO_YEAR": "price_pro_y",
          "STRIPE_PRICE_TEAM_MONTH": "price_team_m", "STRIPE_PRICE_TEAM_YEAR": "price_team_y"}


def call(method, path, body=None, headers=None):
    req = urllib.request.Request(BASE + path, data=body, headers=headers or {}, method=method)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(req) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def webhook(ev, secret=SECRET, sig=None, t=None):
    raw = json.dumps(ev).encode()
    return call("POST", "/api/stripe/webhook", raw, {"Content-Type": "application/json", "Stripe-Signature": sig or billing.sign(raw, secret, t)})


def ev(eid, typ, obj):
    return {"id": eid, "type": typ, "data": {"object": obj}}


def sub(cid, price, status="active", sid="sub_1"):
    return {"id": sid, "customer": cid, "status": status, "items": {"data": [{"price": {"id": price}}]}}


def session(sid, cid, tier="pro", paid="paid"):
    return {"id": sid, "mode": "subscription", "payment_status": paid, "customer": cid, "subscription": "sub_1",
            "customer_details": {"email": "buyer@example.com"}, "metadata": {"tier": tier}}


class Billing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        keys.KEYS_DB = ROOT / "data" / "keys_test_billing.db"
        if keys.KEYS_DB.exists():
            keys.KEYS_DB.unlink()
        cls.env = dict(PRICES, STRIPE_WEBHOOK_SECRET=SECRET, STRIPE_SECRET_KEY="sk_test_fake", SITE_URL="https://example.test")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        keys.KEYS_DB.unlink()

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in list(self.env) + ["BILLING_ENABLED", "TRUST_FLY_CLIENT_IP", "FLY_APP_NAME"]}
        os.environ.update(self.env)
        os.environ["BILLING_ENABLED"] = "1"
        os.environ.pop("FLY_APP_NAME", None)
        self.orig_post = billing.http_post

    def tearDown(self):
        billing.http_post = self.orig_post
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # ---- flag and signature
    def test_off_by_default(self):
        os.environ.pop("BILLING_ENABLED")
        self.assertFalse(billing.enabled())
        self.assertEqual(webhook(ev("evt_off", "customer.subscription.deleted", sub("cus_x", "price_pro_m")))[0], 404)
        self.assertEqual(call("POST", "/api/billing/checkout", b"plan=pro", {"Content-Type": "application/x-www-form-urlencoded"})[0], 404)
        self.assertEqual(call("POST", "/api/billing/portal", b"api_key=x", {"Content-Type": "application/x-www-form-urlencoded"})[0], 404)
        for p in ("/billing/plans/", "/billing/manage/", "/billing/success/?session_id=cs_test_abc1234567"):   # no page exists while billing is off
            self.assertEqual(call("GET", p)[0], 404, p)
        # flag on but no webhook secret = still off (half-configured must not expose anything)
        os.environ["BILLING_ENABLED"] = "1"; os.environ.pop("STRIPE_WEBHOOK_SECRET")
        self.assertFalse(billing.enabled())
        self.assertEqual(call("GET", "/billing/plans/")[0], 404)

    def test_signature_rules(self):
        raw = b'{"a":1}'
        good = billing.sign(raw, SECRET)
        self.assertTrue(billing.verify_signature(raw, good, SECRET))
        self.assertFalse(billing.verify_signature(raw + b" ", good, SECRET))                      # body altered
        self.assertFalse(billing.verify_signature(raw, good, "whsec_other"))                      # wrong secret
        self.assertFalse(billing.verify_signature(raw, billing.sign(raw, SECRET, time.time() - 1000), SECRET))   # replay, outside 300 s
        self.assertFalse(billing.verify_signature(raw, "", SECRET))
        self.assertFalse(billing.verify_signature(raw, "t=abc,v1=00", SECRET))
        self.assertTrue(billing.verify_signature(raw, good + ",v0=junk,v1=" + "0" * 64, SECRET))  # unknown/extra parts ignored
        self.assertEqual(webhook(ev("evt_bad", "x", {}), sig="t=%d,v1=%s" % (time.time(), "0" * 64))[0], 400)

    # ---- full lifecycle
    def test_lifecycle(self):
        # 1. checkout completes: key issued, shown once
        s, _, b = webhook(ev("evt_1", "checkout.session.completed", session("cs_test_abc1234567", "cus_L")))
        self.assertEqual((s, json.loads(b)["result"]), (200, "issued_key"))
        s, h, page = call("GET", "/billing/success/?session_id=cs_test_abc1234567")
        self.assertEqual(s, 200); self.assertEqual(h["Cache-Control"], "no-store")
        key = page.decode().split("<code id=key>")[1].split("</code>")[0]
        self.assertTrue(key.startswith("fdi_"))
        self.assertNotIn(key, call("GET", "/billing/success/?session_id=cs_test_abc1234567")[2].decode())   # second view: gone
        self.assertEqual(keys.lookup(key), "pro")
        c = keys._db()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM api_keys WHERE key_hash=?", (key,)).fetchone()[0], 0)   # only the hash is stored
        c.close()
        # 2. duplicate delivery does nothing
        self.assertEqual(json.loads(webhook(ev("evt_1", "checkout.session.completed", session("cs_test_abc1234567", "cus_L")))[2])["result"], "duplicate")
        # 3. upgrade to Team in the portal
        webhook(ev("evt_2", "customer.subscription.updated", sub("cus_L", "price_team_y")))
        self.assertEqual(keys.lookup(key), "bulk")
        # 4. card fails: access stays (Stripe retries), status recorded
        self.assertEqual(json.loads(webhook(ev("evt_3", "invoice.payment_failed", {"customer": "cus_L"}))[2])["result"], "payment_failed_recorded")
        self.assertEqual(keys.lookup(key), "bulk")
        # 5. Stripe gives up: unpaid -> back to Free, key still works
        webhook(ev("evt_4", "customer.subscription.updated", sub("cus_L", "price_team_y", status="unpaid")))
        self.assertEqual(keys.lookup(key), "free")
        # 6. customer pays again: back on
        webhook(ev("evt_5", "customer.subscription.updated", sub("cus_L", "price_pro_m", status="active")))
        self.assertEqual(keys.lookup(key), "pro")
        # 7. cancellation ends: downgraded to Free, key keeps working with Free limits
        self.assertEqual(json.loads(webhook(ev("evt_6", "customer.subscription.deleted", sub("cus_L", "price_pro_m")))[2])["result"], "downgraded")
        self.assertEqual(keys.lookup(key), "free")
        s, h, b = call("GET", "/v1/datasets", headers={"Authorization": "Bearer " + key})
        self.assertEqual((s, h["X-RateLimit-Limit"]), (200, "1000"))
        # 8. resubscribing re-activates the same key at the new tier
        webhook(ev("evt_7", "checkout.session.completed", session("cs_test_def7654321", "cus_L", tier="bulk")))
        self.assertEqual(keys.lookup(key), "bulk")

    def test_downgrade_when_email_already_has_free_key(self):
        keys.create("free", "existing", "dup@example.com")
        webhook(ev("evt_d1", "checkout.session.completed", dict(session("cs_test_dxxxxxxxxx", "cus_D"), customer_details={"email": "dup@example.com"})))
        key = call("GET", "/billing/success/?session_id=cs_test_dxxxxxxxxx")[2].decode().split("<code id=key>")[1].split("</code>")[0]
        self.assertEqual(keys.lookup(key), "pro")
        res = json.loads(webhook(ev("evt_d2", "customer.subscription.deleted", sub("cus_D", "price_pro_m", sid="sub_d")))[2])["result"]
        self.assertEqual(res, "ended_key_off")                      # the email keeps its one free key; this key switches off, no 500 loop
        self.assertIsNone(keys.lookup(key))

    def test_unpaid_or_unknown_ignored(self):
        self.assertEqual(json.loads(webhook(ev("evt_u1", "checkout.session.completed", session("cs_test_u1xxxxxxxx", "cus_U", paid="unpaid")))[2])["result"], "ignored_not_paid_subscription")
        self.assertEqual(json.loads(webhook(ev("evt_u2", "checkout.session.completed", session("cs_test_u2xxxxxxxx", "cus_U", tier="gold")))[2])["result"], "ignored_unknown_tier")
        self.assertEqual(json.loads(webhook(ev("evt_u3", "customer.subscription.updated", sub("cus_U", "price_unknown")))[2])["result"], "ignored_unknown_price")
        self.assertEqual(json.loads(webhook(ev("evt_u4", "customer.subscription.deleted", sub("cus_nobody", "price_pro_m")))[2])["result"], "ignored_unknown_customer")
        self.assertEqual(json.loads(webhook(ev("evt_u5", "charge.refunded", {}))[2])["result"], "ignored")

    def test_event_order_updated_before_checkout(self):
        self.assertEqual(json.loads(webhook(ev("evt_o1", "customer.subscription.updated", sub("cus_O", "price_team_m")))[2])["result"], "recorded_before_checkout")
        webhook(ev("evt_o2", "checkout.session.completed", session("cs_test_oxxxxxxxxx", "cus_O", tier="bulk")))
        key = call("GET", "/billing/success/?session_id=cs_test_oxxxxxxxxx")[2].decode().split("<code id=key>")[1].split("</code>")[0]
        self.assertEqual(keys.lookup(key), "bulk")

    def test_success_page_rejects_junk_ids(self):
        self.assertNotIn(b"<code id=key>", call("GET", "/billing/success/?session_id=%27%20OR%201%3D1")[2])
        self.assertNotIn(b"<code id=key>", call("GET", "/billing/success/")[2])

    # ---- Checkout / portal (Stripe REST mocked)
    def test_checkout_and_portal(self):
        sent = []
        billing.http_post = lambda path, data: (sent.append((path, data)), {"url": "https://checkout.stripe.test/c/1" if "checkout" in path else "https://billing.stripe.test/p/1"})[1]
        s, h, _ = call("POST", "/api/billing/checkout", b"plan=team&interval=year&email=a%40b.co", {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((s, h["Location"]), (303, "https://checkout.stripe.test/c/1"))
        d = sent[0][1]
        self.assertEqual((d["mode"], d["line_items[0][price]"], d["metadata[tier]"], d["customer_email"]), ("subscription", "price_team_y", "bulk", "a@b.co"))
        self.assertIn("{CHECKOUT_SESSION_ID}", d["success_url"])
        self.assertEqual(call("POST", "/api/billing/checkout", b'{"plan":"gold"}', {"Content-Type": "application/json"})[0], 400)
        # portal: needs a key that has a Stripe customer
        webhook(ev("evt_p1", "checkout.session.completed", session("cs_test_pxxxxxxxxx", "cus_P")))
        key = call("GET", "/billing/success/?session_id=cs_test_pxxxxxxxxx")[2].decode().split("<code id=key>")[1].split("</code>")[0]
        s, _, b = call("POST", "/api/billing/portal", b"", {"Authorization": "Bearer " + key})
        self.assertEqual((s, json.loads(b)["url"]), (200, "https://billing.stripe.test/p/1"))
        self.assertEqual(sent[-1][1]["customer"], "cus_P")
        self.assertEqual(call("POST", "/api/billing/portal", b"")[0], 401)
        free = keys.create("free", "t")
        self.assertEqual(call("POST", "/api/billing/portal", b"", {"X-API-Key": free})[0], 404)

    def test_plain_price_env_names_and_pages(self):
        for k in PRICES: os.environ.pop(k)
        self.assertEqual(billing.monthly_plans(), [])
        s, _, b = call("GET", "/billing/plans/")
        self.assertEqual(s, 200); self.assertIn(b"No paid plan is available", b); self.assertNotIn(b"Subscribe to", b)
        os.environ.update(STRIPE_PRICE_PRO="price_p", STRIPE_PRICE_TEAM="price_t")
        try:
            self.assertEqual(billing.price_map(), {"price_p": ("pro", "month"), "price_t": ("bulk", "month")})
            self.assertEqual([p[0] for p in billing.monthly_plans()], ["pro", "team"])
            s, h, b = call("GET", "/billing/plans/")
            self.assertEqual((s, h["Cache-Control"]), (200, "no-store"))
            self.assertIn(b"$29 per month", b); self.assertIn(b"$79 per month", b); self.assertIn(b"value='pro'", b); self.assertIn(b"value='team'", b)
            sent = []
            billing.http_post = lambda path, data: (sent.append(data), {"url": "https://checkout.stripe.test/x"})[1]
            self.assertEqual(call("POST", "/api/billing/checkout", b"plan=pro&interval=month", {"Content-Type": "application/x-www-form-urlencoded"})[0], 303)
            self.assertEqual(sent[0]["line_items[0][price]"], "price_p")
            self.assertEqual(call("POST", "/api/billing/checkout", b"plan=pro&interval=year", {"Content-Type": "application/x-www-form-urlencoded"})[0], 400)   # yearly not configured
            os.environ.pop("STRIPE_SECRET_KEY")
            self.assertEqual(call("POST", "/api/billing/checkout", b"plan=pro&interval=month", {"Content-Type": "application/x-www-form-urlencoded"})[0], 400)   # no secret key: clean error, no Stripe call
            os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake"
        finally:
            os.environ.pop("STRIPE_PRICE_PRO"); os.environ.pop("STRIPE_PRICE_TEAM")

    def test_manage_page_and_portal_form(self):
        s, h, b = call("GET", "/billing/manage/")
        self.assertEqual(s, 200); self.assertIn(b"name=api_key", b); self.assertIn(b"<label for=k>", b)
        sent = []
        billing.http_post = lambda path, data: (sent.append((path, data)), {"url": "https://billing.stripe.test/p/9"})[1]
        webhook(ev("evt_m1", "checkout.session.completed", session("cs_test_mxxxxxxxxx", "cus_M")))
        key = call("GET", "/billing/success/?session_id=cs_test_mxxxxxxxxx")[2].decode().split("<code id=key>")[1].split("</code>")[0]
        s, h, _ = call("POST", "/api/billing/portal", ("api_key=" + key).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((s, h["Location"]), (303, "https://billing.stripe.test/p/9"))
        self.assertEqual(sent[-1][1]["customer"], "cus_M")
        self.assertEqual(call("POST", "/api/billing/portal", b"api_key=fdi_wrong", {"Content-Type": "application/x-www-form-urlencoded"})[0], 401)
        self.assertEqual(call("POST", "/api/billing/portal", b"", {"X-API-Key": key})[0], 200)         # header + JSON path unchanged

    # ---- Fly-Client-IP fix
    def test_anon_limit_uses_fly_client_ip_when_trusted(self):
        os.environ["TRUST_FLY_CLIENT_IP"] = "1"
        a, b = "203.0.113.%d" % (int(time.time()) % 200 + 1), "198.51.100.%d" % (int(time.time()) % 200 + 1)
        codes = [call("GET", "/v1/datasets", headers={"Fly-Client-IP": a})[0] for _ in range(12)]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10:], [429, 429])                                       # caller A hit the keyless per-minute cap (10)
        self.assertEqual(call("GET", "/v1/datasets", headers={"Fly-Client-IP": b})[0], 200)   # caller B has its own counter

    def test_fly_client_ip_ignored_when_not_on_fly(self):
        os.environ.pop("TRUST_FLY_CLIENT_IP", None); os.environ.pop("FLY_APP_NAME", None)
        spoof = "192.0.2.%d" % (int(time.time()) % 200 + 1)
        # spoofing the header must not buy a fresh counter: all calls count against the socket address 127.0.0.1
        for _ in range(40):
            call("GET", "/v1/datasets", headers={"Fly-Client-IP": spoof + "-" + str(_)})
        self.assertEqual(call("GET", "/v1/datasets", headers={"Fly-Client-IP": "192.0.2.250"})[0], 429)


if __name__ == "__main__":
    unittest.main()
