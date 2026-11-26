"""Loan Reality Check: one page, one A/B test (flag `loan_prefill`, event `first_calculation`)."""
import atexit
import math
import os
import re
import uuid
from collections.abc import Mapping

from flagsmith import Flagsmith
from flagsmith.models import DefaultFlag
from flask import Flask, make_response, render_template_string, request
from urllib3.util.retry import Retry

# ---------------------------------------------------------------- loan model


def emi(principal: float, annual_rate_pct: float, months: int) -> float:
    """Standard EMI formula; a zero rate degenerates to equal instalments."""
    r = annual_rate_pct / 12 / 100
    if r == 0:
        return principal / months
    growth = (1 + r) ** months
    return principal * r * growth / (growth - 1)


def loan_summary(amount: float, rate_pct: float, course_years: int,
                 moratorium_months: int, repay_years: int) -> dict[str, float]:
    """Simple interest on the full amount during course + moratorium, added to the
    principal when repayment starts; then a standard EMI over the repayment months."""
    accrued = amount * rate_pct / 100 * (course_years + moratorium_months / 12)
    principal = amount + accrued
    months = repay_years * 12
    payment = emi(principal, rate_pct, months)
    total = payment * months
    return {
        "accrued_interest": accrued,
        "principal_at_repayment": principal,
        "emi": payment,
        "total_repaid": total,
        "total_interest": total - amount,
        "multiple": total / amount,
    }


def inr(amount: float) -> str:
    """Rupee sign, Indian digit grouping, whole rupees: 1500000 -> ₹15,00,000."""
    digits = str(round(amount))
    head, tail = digits[:-3], digits[-3:]
    if head:
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head) + ","
    return "₹" + head + tail


# name: (label, low, high, whole number only)
FIELDS = {
    "amount": ("Loan amount", 10_000, 50_000_000, False),
    "rate": ("Interest rate", 1, 30, False),
    "course_years": ("Course length (years)", 1, 8, True),
    "moratorium_months": ("Moratorium (months)", 0, 36, True),
    "repay_years": ("Repayment period (years)", 1, 25, True),
}


def _clean(name: str, raw: str) -> str:
    text = raw.strip()
    if name == "amount":
        return text.lstrip("₹").replace(",", "").replace(" ", "")
    if name == "rate":
        return text.rstrip("%").strip()
    return text


def parse_inputs(form: Mapping[str, str]) -> tuple[dict | None, str | None]:
    """(values, None) or (None, error text). Never raises on user text."""
    values = {}
    for name, (label, low, high, whole) in FIELDS.items():
        text = _clean(name, form.get(name) or "")
        pattern = r"\d+" if whole else r"\d+(\.\d+)?"
        number = float(text) if re.fullmatch(pattern, text, re.ASCII) else math.nan
        if not (math.isfinite(number) and low <= number <= high):
            fmt = inr if name == "amount" else (lambda v: f"{v:g}")
            return None, f"{label}: enter a {'whole ' if whole else ''}number from {fmt(low)} to {fmt(high)}."
        values[name] = int(number) if whole else number
    return values, None

# ------------------------------------------------- bot filter, visitor id

# Lowercase substrings of crawler / link-preview / monitor user agents. A bare "bot"
# is NOT here on purpose: it would drop phones such as CUBOT.
BOT_TOKENS = ("bot/", "bot;", "bot ", "bot-", "spider", "crawler", "slurp", "whatsapp",
              "facebookexternalhit", "headless", "curl", "wget", "python", "http-client")


def is_bot(user_agent: str | None, method: str) -> bool:
    """True for link previews, crawlers, monitors, HEAD requests and empty user agents."""
    if not user_agent or method.upper() == "HEAD":
        return True
    ua = user_agent.lower()
    return any(token in ua for token in BOT_TOKENS)


def get_vid(cookie_value: str | None) -> tuple[str, bool]:
    """(vid, is_new): keeps a canonical uuid4 cookie value, anything else gets a fresh uuid4."""
    try:
        parsed = uuid.UUID(cookie_value)
        if parsed.version == 4 and str(parsed) == cookie_value:
            return cookie_value, False
    except (ValueError, AttributeError, TypeError):
        pass
    return str(uuid.uuid4()), True


# ------------------------------------------------------- flag wiring, routes

FLAG_NAME = "loan_prefill"
EVENT_NAME = "first_calculation"
EXAMPLE = {"amount": "15,00,000", "rate": "9.5", "course_years": "2",
           "moratorium_months": "6", "repay_years": "7"}
PLACEHOLDERS = {"amount": "₹", "rate": "%", "course_years": "years",
                "moratorium_months": "months", "repay_years": "years"}


def make_client():
    """Flagsmith client (remote evaluation, events on), or None when the key is unset."""
    key = os.environ.get("FLAGSMITH_ENVIRONMENT_KEY")
    if not key:
        print("flagsmith=MISSING", flush=True)
        return None
    return Flagsmith(
        environment_key=key,
        enable_events=True,
        request_timeout_seconds=3,
        retries=Retry(total=1),
        default_flag_handler=lambda _name: DefaultFlag(enabled=False, value="blank"),
    )


fm = make_client()
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4096


@atexit.register
def _close_client():
    if fm is not None:
        try:
            fm.close()
        except Exception:
            pass


def read_flag(vid: str):
    """Exposure read: the one flag object that decides what is rendered."""
    try:
        return fm.get_experiment_flag(FLAG_NAME, vid)
    except Exception as exc:  # fm None, network, SDK: the visitor still gets the blank page
        app.logger.warning("flag read failed: %s", type(exc).__name__)
        return DefaultFlag(enabled=False, value="blank")


def flush():
    if fm is None:
        return
    try:
        fm.flush_events()  # inside the request: a serverless host freezes the process after the response
    except Exception as exc:
        app.logger.warning("flush failed: %s", type(exc).__name__)


def is_https() -> bool:
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"


def page(prefilled=False, form=None, error=None, result=None):
    values = form if form is not None else (EXAMPLE if prefilled else {})
    return render_template_string(
        PAGE, fields=FIELDS, values=values, placeholders=PLACEHOLDERS, error=error, result=result,
        hint=prefilled and form is None)


@app.route("/", methods=["GET", "POST"])
def index():
    if is_bot(request.headers.get("User-Agent"), request.method):
        return page()  # link previews still get the og tags; no flag read, no cookie, no event
    vid, is_new = get_vid(request.cookies.get("vid"))
    if request.method == "POST":
        return calculate(vid, is_new)
    flag = read_flag(vid)
    prefilled = flag.enabled and flag.value == "prefilled"  # same object decides the render
    resp = make_response(page(prefilled=prefilled))
    if is_new:
        resp.set_cookie("vid", vid, max_age=31536000, httponly=True, samesite="Lax", secure=is_https())
        arm = "fallback" if flag.is_default else (getattr(flag, "variant", None) or "none")
        print(f"new_visitor arm={arm}", flush=True)
    flush()
    return resp


def calculate(vid: str, is_new: bool):
    """POST: never evaluates the flag. A conversion is sent only with a valid vid cookie."""
    values, error = parse_inputs(request.form)
    if error:
        return page(form=request.form, error=error)
    summary = loan_summary(values["amount"], values["rate"], values["course_years"],
                           values["moratorium_months"], values["repay_years"])
    if not is_new and fm is not None:
        try:
            fm.track_event(EVENT_NAME, identifier=vid)
        except Exception as exc:
            app.logger.warning("track failed: %s", type(exc).__name__)
        flush()
    result = {"emi": inr(summary["emi"]), "total": inr(summary["total_repaid"]),
              "interest": inr(summary["total_interest"]), "multiple": f"{summary['multiple']:.1f}"}
    return page(form=request.form, result=result)


@app.route("/healthz")
def healthz():
    return "ok", 200, {"Content-Type": "text/plain"}


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>What will your education loan really cost?</title>
<meta property="og:title" content="What will your education loan really cost?">
<meta property="og:description" content="Type your numbers. See the total you repay.">
<style>
body{font-family:system-ui,sans-serif;max-width:30rem;margin:0 auto;padding:1rem;line-height:1.4}
label{display:block;margin-top:.8rem;font-weight:600}
input{width:100%;box-sizing:border-box;padding:.6rem;font-size:1rem}
button{margin-top:1rem;padding:.7rem 1.2rem;font-size:1rem}
.hint,.small{color:#555;font-size:.9rem}.error{color:#b00020;font-weight:600}
.result{background:#f3f6fa;padding:.8rem;margin-top:1rem}
</style></head><body>
<h1>What will your education loan really cost?</h1>
<form method="post" action="/">
{% if hint %}<p class="hint">Example, edit any number</p>{% endif %}
{% if error %}<p class="error">{{ error }}</p>{% endif %}
{% for name, spec in fields.items() %}
<label for="{{ name }}">{{ spec[0] }}</label>
<input type="text" inputmode="decimal" id="{{ name }}" name="{{ name }}" autocomplete="off"
 placeholder="{{ placeholders[name] }}" value="{{ values.get(name, '') }}">
{% endfor %}
<button type="submit">Calculate</button>
</form>
{% if result %}
<div class="result">
<p>Monthly EMI: <strong>{{ result.emi }}</strong></p>
<p>Total you repay: <strong>{{ result.total }}</strong> ({{ result.multiple }}x what you borrow)</p>
<p>Total interest: <strong>{{ result.interest }}</strong></p>
<p class="small">Assumptions: simple interest on the full amount during the course and the moratorium,
added to the principal when repayment starts; the full amount is treated as paid out on day one, so
interest is overstated against tranche disbursal; fixed rate; no fees or tax benefit; lenders differ.</p>
<p class="small">An illustration, not financial advice.</p>
</div>
{% endif %}
<p class="small">This page is an A/B test. Only an anonymous visit id and the press of Calculate
are recorded; your numbers are never stored or sent on.</p>
</body></html>"""
