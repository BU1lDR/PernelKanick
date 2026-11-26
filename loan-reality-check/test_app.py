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
