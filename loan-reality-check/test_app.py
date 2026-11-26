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
