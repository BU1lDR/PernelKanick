"""Plain-assert checks. Run: python test_app.py (one `ok` line per check, exit code 0 = pass)."""
import sys
import traceback

import app as m

# ---- Task 1: loan model and input parsing ----

GOOD = {"amount": "15,00,000", "rate": "9.5", "course_years": "2",
        "moratorium_months": "6", "repay_years": "7"}
GOOD_PARSED = {"amount": 1500000.0, "rate": 9.5, "course_years": 2,
               "moratorium_months": 6, "repay_years": 7}


def test_emi_known_value():
    assert round(m.emi(100000, 12, 12), 2) == 8884.88


def test_example_loan():
    s = m.loan_summary(1500000, 9.5, 2, 6, 7)
    assert s["accrued_interest"] == 356250.0
    assert s["principal_at_repayment"] == 1856250.0
    assert round(s["emi"]) == 30339
    assert round(s["total_repaid"]) == 2548435
    assert round(s["total_interest"]) == 1048435
    assert round(s["multiple"], 1) == 1.7


def test_inr():
    cases = {999: "₹999", 1000: "₹1,000", 100000: "₹1,00,000", 1234567: "₹12,34,567",
             1500000: "₹15,00,000", 10000000: "₹1,00,00,000", 30338.516: "₹30,339"}
    for amount, text in cases.items():
        assert m.inr(amount) == text, (amount, m.inr(amount))


def test_parse_inputs_accepts():
    assert m.parse_inputs(GOOD) == (GOOD_PARSED, None)
    assert m.parse_inputs({**GOOD, "amount": "₹ 15,00,000"}) == (GOOD_PARSED, None)
    assert m.parse_inputs({**GOOD, "amount": " 1500000 "}) == (GOOD_PARSED, None)
    assert m.parse_inputs({**GOOD, "rate": "9.5%"}) == (GOOD_PARSED, None)


def test_parse_inputs_rejects():
    bad = {"amount": ["", "abc", "nan", "inf", "-inf", "1e999", "-5", "0", "15 lakh", "9999", "500000001"],
           "rate": ["0.5", "31"],
           "course_years": ["0", "9", "2.5"],
           "moratorium_months": ["-1", "37"],
           "repay_years": ["0", "26"]}
    for field, values in bad.items():
        for v in values:
            out, err = m.parse_inputs({**GOOD, field: v})
            assert out is None and err, (field, v, out, err)
    missing = {k: v for k, v in GOOD.items() if k != "rate"}
    out, err = m.parse_inputs(missing)
    assert out is None and err


# ---- Task 2: bot filter and visitor id ----

CHROME = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/120.0.0.0 Mobile Safari/537.36")
BROWSERS = [
    CHROME,
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.1 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 13; SM-S918B Build/TP1A.220624.014; wv) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/120.0.6099.144 Mobile Safari/537.36 Instagram 310.0.0.37.109 "
    "Android (33/13; 480dpi; 1080x2340; samsung; SM-S918B; dm3q; qcom; en_US; 543851903)",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Mobile/21B74 [FBAN/FBIOS;FBAV/440.0.0.31.108;FBBV/553120000;FBDV/iPhone14,5;FBMD/iPhone;"
    "FBSN/iOS;FBSV/17.1;FBSS/3;FBID/phone;FBLC/en_US;FBOP/5]",
    "Mozilla/5.0 (Linux; Android 12; CUBOT_X50) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/119.0.0.0 Mobile Safari/537.36",
]
BOTS = [
    "WhatsApp/2.23.20.0 A",
    "TelegramBot (like TwitterBot)",
    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
    "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
    "Twitterbot/1.0",
    "LinkedInBot/1.0 (compatible; Mozilla/5.0; Apache-HttpClient +http://www.linkedin.com)",
    "Mozilla/5.0+(compatible; UptimeRobot/2.0; http://www.uptimerobot.com/)",
    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
    "curl/8.4.0",
    "python-requests/2.31.0",
]


def test_is_bot_browsers_pass():
    for ua in BROWSERS:
        assert m.is_bot(ua, "GET") is False, ua


def test_is_bot_filtered():
    for ua in BOTS:
        assert m.is_bot(ua, "GET") is True, ua


def test_is_bot_empty_and_head():
    assert m.is_bot(None, "GET") is True
    assert m.is_bot("", "GET") is True
    assert m.is_bot(CHROME, "HEAD") is True


def test_get_vid():
    import uuid
    good = str(uuid.uuid4())
    assert m.get_vid(good) == (good, False)
    for bad in (None, "", "../../x", "a" * 5000, str(uuid.uuid1())):
        vid, is_new = m.get_vid(bad)
        assert is_new is True and uuid.UUID(vid).version == 4 and vid != bad, bad


# ---- Task 3: page, flag wiring and fail-safe ----

import re
import uuid

from flagsmith.models import DefaultFlag, Flag

UA = {"User-Agent": CHROME}
WHATSAPP = {"User-Agent": "WhatsApp/2.23.20.0 A"}
PREFILLED = Flag(enabled=True, value="prefilled", feature_id=1, feature_name="loan_prefill", variant="prefilled")
BLANK = Flag(enabled=True, value="blank", feature_id=1, feature_name="loan_prefill", variant="control")
EXAMPLE = {"amount": "15,00,000", "rate": "9.5", "course_years": "2", "moratorium_months": "6", "repay_years": "7"}


class FakeFlagsmith:
    def __init__(self, flag=None, raises=()):
        self.flag = flag if flag is not None else DefaultFlag(enabled=False, value="blank")
        self.raises = set(raises)
        self.calls = []

    def _call(self, kind, *args):
        self.calls.append((kind, *args))
        if kind in self.raises:
            raise RuntimeError("boom")

    def get_experiment_flag(self, feature_name, identifier):
        self._call("get", feature_name, identifier)
        return self.flag

    def track_event(self, event, identifier=None, **kwargs):
        self._call("track", event, identifier)

    def flush_events(self):
        self._call("flush")

    def of(self, kind):
        return [c for c in self.calls if c[0] == kind]


def setup(flag=None, raises=()):
    fake = FakeFlagsmith(flag, raises)
    m.fm = fake
    return fake, m.app.test_client()


def set_cookies(resp):
    return resp.headers.getlist("Set-Cookie")


def vid_of(resp):
    return re.search(r"vid=([^;]+)", set_cookies(resp)[0]).group(1)


def test_get_prefilled_arm():
    fake, c = setup(PREFILLED)
    r = c.get("/", headers=UA)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "15,00,000" in body and "Example, edit any number" in body and "₹30,339" not in body
    cookie = set_cookies(r)[0]
    assert cookie.startswith("vid=") and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert "Secure" not in cookie
    assert fake.of("get") == [("get", "loan_prefill", vid_of(r))]
    assert len(fake.of("flush")) == 1 and not fake.of("track")


def test_get_blank_arm():
    fake, c = setup(BLANK)
    body = c.get("/", headers=UA).get_data(as_text=True)
    assert "Example, edit any number" not in body and "15,00,000" not in body
    assert 'placeholder="%"' in body and 'placeholder="years"' in body and 'placeholder="months"' in body


def test_returning_visitor():
    fake, c = setup(BLANK)
    first = c.get("/", headers=UA)
    second = c.get("/", headers=UA)
    assert set_cookies(first) and not set_cookies(second)
    ids = {call[2] for call in fake.of("get")}
    assert ids == {vid_of(first)}


def test_secure_cookie_over_https():
    fake, c = setup(BLANK)
    r = c.get("/", headers={**UA, "X-Forwarded-Proto": "https"})
    assert "Secure" in set_cookies(r)[0]


def test_post_valid():
    fake, c = setup(BLANK)
    vid = str(uuid.uuid4())
    c.set_cookie("vid", vid)
    r = c.post("/", data=EXAMPLE, headers=UA)
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "₹30,339" in body and "₹25,48,435" in body
    assert fake.of("track") == [("track", "first_calculation", vid)]
    assert not fake.of("get") and fake.of("flush") and not set_cookies(r)


def test_post_invalid():
    fake, c = setup(BLANK)
    c.set_cookie("vid", str(uuid.uuid4()))
    r = c.post("/", data={**EXAMPLE, "amount": "abc"}, headers=UA)
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "Loan amount" in body and "abc" in body
    assert not fake.of("track")


def test_post_without_cookie():
    fake, c = setup(BLANK)
    r = c.post("/", data=EXAMPLE, headers=UA)
    assert r.status_code == 200 and "₹30,339" in r.get_data(as_text=True)
    assert not fake.of("get") and not fake.of("track") and not set_cookies(r)


def test_bot_get_head_post():
    fake, c = setup(BLANK)
    r = c.get("/", headers=WHATSAPP)
    assert r.status_code == 200 and "What will your education loan really cost?" in r.get_data(as_text=True)
    assert not fake.of("get") and not set_cookies(r) and not fake.of("flush")
    c.head("/", headers=UA)
    assert not fake.of("get")
    c.set_cookie("vid", str(uuid.uuid4()))
    c.post("/", data=EXAMPLE, headers=WHATSAPP)
    assert not fake.of("track")


def test_default_flag_failsafe():
    fake, c = setup(DefaultFlag(enabled=False, value="blank"))
    r = c.get("/", headers=UA)
    assert r.status_code == 200 and "Example, edit any number" not in r.get_data(as_text=True)
    assert set_cookies(r)


def test_sdk_exceptions_never_500():
    fake, c = setup(PREFILLED, raises={"get"})
    r = c.get("/", headers=UA)
    assert r.status_code == 200 and "Example, edit any number" not in r.get_data(as_text=True)
    fake, c = setup(BLANK, raises={"track", "flush"})
    c.set_cookie("vid", str(uuid.uuid4()))
    r = c.post("/", data=EXAMPLE, headers=UA)
    assert r.status_code == 200 and "₹30,339" in r.get_data(as_text=True)
    assert c.get("/", headers=UA).status_code == 200


def test_fm_none():
    m.fm = None
    c = m.app.test_client()
    assert c.get("/", headers=UA).status_code == 200
    c.set_cookie("vid", str(uuid.uuid4()))
    r = c.post("/", data=EXAMPLE, headers=UA)
    assert r.status_code == 200 and "₹30,339" in r.get_data(as_text=True)


def test_forged_cookie_replaced():
    fake, c = setup(BLANK)
    c.set_cookie("vid", "../../x")
    r = c.get("/", headers=UA)
    new = vid_of(r)
    assert uuid.UUID(new).version == 4 and fake.of("get")[0][2] == new


def test_healthz():
    fake, c = setup(BLANK)
    for r in (c.get("/healthz"), c.head("/healthz")):
        assert r.status_code == 200 and not set_cookies(r)
    assert c.get("/healthz").get_data(as_text=True) == "ok" and not fake.calls


def test_oversize_body():
    fake, c = setup(BLANK)
    c.set_cookie("vid", str(uuid.uuid4()))
    assert c.post("/", data={**EXAMPLE, "amount": "1" * 10000}, headers=UA).status_code == 413


def test_input_echo_escaped():
    fake, c = setup(BLANK)
    hostile = '"><script>alert(1)</script>'
    body = c.post("/", data={**EXAMPLE, "amount": hostile}, headers=UA).get_data(as_text=True)
    assert hostile not in body and "&lt;script&gt;" in body


def test_footer_and_meta():
    fake, c = setup(BLANK)
    body = c.get("/", headers=UA).get_data(as_text=True)
    assert "A/B test" in body and "never stored or sent" in body
    assert 'og:title" content="What will your education loan really cost?"' in body
    assert 'og:description" content="Type your numbers. See the total you repay."' in body
    assert "og:image" not in body


if __name__ == "__main__":
    failed = 0
    for name, fn in [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]:
        try:
            fn()
            print("ok", name)
        except Exception:
            failed += 1
            print("FAIL", name)
            traceback.print_exc()
    sys.exit(1 if failed else 0)
