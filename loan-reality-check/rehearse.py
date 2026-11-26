"""Simulated visitors for the Development rehearsal. Stdlib only. Local app only, never Production.

    python rehearse.py BASE_URL N P_BLANK [P_PREFILLED]

N visitors, each with its own cookie jar, GET /, then press Calculate with probability P_BLANK
(blank page) or P_PREFILLED (prefilled page; defaults to P_BLANK, which makes it an A/A run).
Prints: visits=<N> conversions_sent=<K> prefilled_seen=<M>.
"""
import http.cookiejar
import random
import sys
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0.0.0 Mobile Safari/537.36")
EXAMPLE = {"amount": "15,00,000", "rate": "9.5", "course_years": "2",
           "moratorium_months": "6", "repay_years": "7"}


def run(base: str, n: int, p_blank: float, p_prefilled: float) -> tuple[int, int]:
    rng = random.Random(7)
    sent = prefilled_seen = 0
    for _ in range(n):
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.addheaders = [("User-Agent", UA)]
        page = opener.open(base + "/", timeout=20).read().decode()
        prefilled = "Example, edit any number" in page  # the arm, read from what the visitor saw
        prefilled_seen += prefilled
        if rng.random() < (p_prefilled if prefilled else p_blank):
            opener.open(base + "/", data=urllib.parse.urlencode(EXAMPLE).encode(), timeout=20).read()
            sent += 1
        time.sleep(0.2)
    return sent, prefilled_seen


if __name__ == "__main__":
    if not 4 <= len(sys.argv) <= 5:
        sys.exit(__doc__)
    base = sys.argv[1].rstrip("/")
    if urllib.parse.urlparse(base).hostname not in ("127.0.0.1", "localhost"):
        sys.exit("refusing: simulated traffic runs against the local app only, never a deployed one")
    n, p_blank = int(sys.argv[2]), float(sys.argv[3])
    p_prefilled = float(sys.argv[4]) if len(sys.argv) == 5 else p_blank
    sent, seen = run(base, n, p_blank, p_prefilled)
    print(f"visits={n} conversions_sent={sent} prefilled_seen={seen}")
