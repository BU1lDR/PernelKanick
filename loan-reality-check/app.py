"""Loan Reality Check: one page, one A/B test (flag `loan_prefill`, event `first_calculation`)."""
import math
import re
import uuid
from collections.abc import Mapping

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
