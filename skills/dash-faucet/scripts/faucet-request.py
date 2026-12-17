#!/usr/bin/env python3
"""Request testnet DASH from the Pasta faucet: soft CAP.js proof of work, ONE payout POST.

usage: python3 -I faucet-request.py ADDRESS [--amount DASH] [--dry-run]
       python3 -I faucet-request.py --selftest

Exit codes: 0 sent, replay, faucet dry run or local --dry-run preflight (see outcome); 2 local or preflight problem (nothing sent);
3 faucet refused with a clear answer (nothing sent); 4 payout outcome unknown, possibly sent:
NEVER retry, check the address on an explorer. One JSON summary goes to stdout.
The payout POST is made once: no retries, no redirects, no API keys.
Threat model: accidents. A hostile server or hostile local process is out of scope.
"""

import argparse
import hashlib
import http.client
import json
import math
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from decimal import Decimal, InvalidOperation
from unittest import mock

FAUCET = "https://faucet.thepasta.org"
CAP_DOMAINS = ("thepasta.org", "dashhq.org", "dash.org")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
TESTNET_P2PKH = 140
MIN_AMOUNT = Decimal("0.001")
MAX_HASHES = 64_000_000  # expected hashes: c * 16**d
MAX_BYTES = 1_000_000
STEP_SECONDS, PAYOUT_SECONDS = 30, 45
HEX64 = re.compile(r"[0-9a-f]{64}")
ADDR = re.compile(r"[1-9A-HJ-NP-Za-km-z]{26,35}")
UNKNOWN = "payout outcome unknown: possibly sent - do not retry, check the address on an explorer"
Resp = namedtuple("Resp", "status body text retry")


class Fail(Exception):
    """Run ends here: exit code, message, extra summary fields."""

    def __init__(self, code, msg, **info):
        super().__init__(msg)
        self.code, self.msg, self.info = code, msg, info


class Net(Exception):
    """Transport failure (connect, TLS, timeout, protocol error)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def clean(value, limit=200):
    """Untrusted server text -> bounded, escaped, quoted string."""
    return json.dumps(str(value)[:limit])


def fetch(method, url, body=None, timeout=STEP_SECONDS):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        try:
            resp = OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:  # non-2xx, redirects included
            resp = e
        with resp:
            status, retry, raw = resp.getcode(), resp.headers.get("Retry-After"), resp.read(MAX_BYTES + 1)
    except (OSError, http.client.HTTPException) as e:
        raise Net(f"{type(e).__name__}: {e}") from None
    try:
        parsed = json.loads(raw) if len(raw) <= MAX_BYTES else None
    except ValueError:
        parsed = None
    return Resp(status, parsed if isinstance(parsed, dict) else None, raw[:MAX_BYTES].decode("utf-8", "replace"), retry)


def fnv1a(text):
    h = 0x811C9DC5
    for b in text.encode():
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return h


def prng(seed, length):
    x, out = fnv1a(seed), ""
    while len(out) < length:
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        out += "%08x" % x
    return out[:length]


def solve(token, c, s, d):
    """CAP.js v4 solutions for a challenge (c, s, d); only soft bounds are accepted."""
    if not (all(type(v) is int for v in (c, s, d)) and 1 <= c <= 256 and 1 <= s <= 256 and 1 <= d <= 6
            and c * 16**d <= MAX_HASHES):
        raise Fail(3, "CAP challenge outside the soft bounds; nothing sent")
    solutions = []
    for i in range(1, c + 1):
        salt, target, n = prng(f"{token}{i}", s), prng(f"{token}{i}d", d), 0
        while not hashlib.sha256(f"{salt}{n}".encode()).hexdigest().startswith(target):
            n += 1
        solutions.append(n)
    return solutions


def valid_address(addr):
    """Testnet P2PKH base58check ('y...')."""
    if not isinstance(addr, str) or not ADDR.fullmatch(addr) or addr[0] == "1":  # "1" = a leading zero byte
        return False
    n = 0
    for ch in addr:
        n = n * 58 + B58.index(ch)
    try:
        raw = n.to_bytes(25, "big")
    except OverflowError:
        return False
    return raw[0] == TESTNET_P2PKH and raw[21:] == hashlib.sha256(hashlib.sha256(raw[:21]).digest()).digest()[:4]


def amount_ok(a):
    return a.is_finite() and a >= MIN_AMOUNT and a.as_tuple().exponent >= -8


def num(v):
    """Finite JSON number (not bool) as Decimal, else None."""
    if type(v) not in (int, float) or (type(v) is float and not math.isfinite(v)):
        return None
    return Decimal(str(v))


def cap_base(url):
    """capEndpoint must be a plain https URL on a faucet domain."""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname or ""
        ok = (p.scheme == "https" and p.netloc == host and not p.query and not p.fragment
              and any(host == dom or host.endswith("." + dom) for dom in CAP_DOMAINS))
    except (AttributeError, ValueError):
        ok = False
    if not ok:
        raise Fail(2, "capEndpoint is not a plain https URL on a faucet domain; ask the user; nothing sent")
    return url if url.endswith("/") else url + "/"


def retries(r):
    """Retry-After header and JSON retryAfter values, escaped (never auto-retried)."""
    b = r.body or {}
    detail = b.get("detail") if isinstance(b.get("detail"), dict) else {}
    vals = [v for v in (r.retry, b.get("retryAfter"), detail.get("retryAfter")) if v not in (None, "")]
    return {"retryAfter": [clean(v, 40) for v in vals]} if vals else {}


def classify(r):
    """Payout answer -> (exit code, outcome, info). Only a complete 200 with a txid counts as sent."""
    b, info = r.body, {"http": r.status, **retries(r)}
    if (b is None or "broadcast could not be confirmed" in r.text.lower() or "txid" in b and r.status != 200
            or r.status != 200 and not 400 <= r.status < 500):
        return 4, UNKNOWN, info
    if r.status != 200:
        detail = b.get("detail") if isinstance(b.get("detail"), dict) else {}
        flags = [k for k in ("requiresHardCaptcha", "requiresTurnstile", "requiresSignIn") if b.get(k) or detail.get(k)]
        why = b.get("error") or detail.get("error") or "no error text"
        info["flags"] = flags
        return 3, f"faucet refused (HTTP {r.status}): {clean(why)}; nothing sent", info
    paid = num(b.get("amount"))
    if paid is not None:
        info["amount"] = b["amount"]  # what the faucet reports, which can differ from the requested amount
    if b.get("dryRun") is True:  # a dry run can carry a txid but broadcasts nothing
        return 0, "dry-run (nothing sent)", info
    txid = b.get("txid")
    if isinstance(txid, str) and HEX64.fullmatch(txid):
        return 0, "replay: earlier payout returned" if b.get("replay") is True else "sent", {**info, "txid": txid}
    return 4, UNKNOWN, info


def run(address, amount_text, dry_run, call=fetch):
    """Returns (exit code, outcome, info); raises Fail for every end before the payout request."""

    def pre(method, url, body=None):
        try:
            return call(method, url, body, STEP_SECONDS)
        except Net as e:
            raise Fail(2, f"network error before the payout ({clean(e)}); nothing sent") from None

    if not valid_address(address):
        raise Fail(2, "ADDRESS must be a valid testnet P2PKH address (y...)")
    amount = None
    if amount_text is not None:
        try:
            amount = Decimal(amount_text)
        except InvalidOperation:
            amount = Decimal("NaN")
        if not amount_ok(amount):
            raise Fail(2, "amount must be a DASH number >= 0.001 with at most 8 decimals")
    st = pre("GET", FAUCET + "/api/status")
    b = st.body or {}
    if st.status != 200 or b.get("status") != "ok" or b.get("network") != "testnet":
        raise Fail(2, f"faucet status is not ok on testnet (HTTP {st.status}); nothing sent", **retries(st))
    if amount is not None:
        limits = b.get("amountLimits")
        top = num(limits.get("turnstileAbove")) if isinstance(limits, dict) else None
        if top is None or amount > top:
            raise Fail(2, "amount above the soft PoW limit (amountLimits.turnstileAbove) or limits unknown; omit --amount")
    base = cap_base(b.get("capEndpoint"))
    out = {"address": address}
    if amount is not None:
        out["amount"] = int(amount) if amount == amount.to_integral() else float(amount)
    if dry_run:
        return 0, "dry run: status and address checked, nothing requested", out

    ch = pre("POST", base + "challenge", {})
    cb = ch.body or {}
    p = cb.get("challenge")
    if ch.status != 200 or not (isinstance(cb.get("token"), str) and cb["token"] and isinstance(p, dict)):
        raise Fail(3, f"CAP challenge unavailable (HTTP {ch.status}); nothing sent", **retries(ch))
    sols = solve(cb["token"], p.get("c"), p.get("s"), p.get("d"))
    red = pre("POST", base + "redeem", {"token": cb["token"], "solutions": sols})
    cap = (red.body or {}).get("token")
    if red.status != 200 or not (isinstance(cap, str) and cap):
        raise Fail(3, f"CAP redemption refused (HTTP {red.status}); nothing sent", **retries(red))

    # From here on the POST may have been processed: never retry, whatever happens.
    out["capToken"] = cap
    try:
        r = call("POST", FAUCET + "/api/core-faucet", out, PAYOUT_SECONDS)
    except Net as e:
        return 4, UNKNOWN, {"error": clean(e)}
    code, outcome, info = classify(r)
    sent = {"address": address, **({"requested_amount": out["amount"]} if "amount" in out else {})}
    return code, outcome, {**sent, **info}


def main(argv=None, call=fetch):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("address", nargs="?", help="testnet P2PKH address (y...)")
    ap.add_argument("--amount", help="DASH, >= 0.001, up to 8 decimals; default: the faucet's amount")
    ap.add_argument("--dry-run", action="store_true", help="check status and address only; no CAP, no payout")
    ap.add_argument("--selftest", action="store_true", help="offline checks; no network")
    a = ap.parse_args(argv)
    if a.selftest:
        selftest()
        print("selftest ok")
        return 0
    if not a.address:
        ap.error("ADDRESS is required")
    try:
        code, outcome, info = run(a.address, a.amount, a.dry_run, call)
    except Fail as f:
        code, outcome, info = f.code, f.msg, f.info
    print(json.dumps({"exit": code, "outcome": outcome, **info}))
    if code:
        print(outcome, file=sys.stderr)
    return code


# ---- offline selftest: canned responses only; any network access fails loudly ----


def _address(version=TESTNET_P2PKH, tamper=False):
    raw = bytes([version]) + bytes(range(20))
    raw += hashlib.sha256(hashlib.sha256(raw).digest()).digest()[:4]
    n, out = int.from_bytes(raw, "big") ^ int(tamper), ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return out


def _canned(payout, log, status_body=None):
    status = {"status": "ok", "network": "testnet", "capEndpoint": FAUCET + "/cap/v1/", "amountLimits": {"turnstileAbove": 2}}
    routes = {
        "/api/status": Resp(200, status_body or status, "", None),
        "/cap/v1/challenge": Resp(200, {"token": "tok1", "challenge": {"c": 2, "s": 8, "d": 1}}, "", None),
        "/cap/v1/redeem": Resp(200, {"token": "cap1"}, "", None),
        "/api/core-faucet": payout,
    }

    def call(method, url, body=None, timeout=0):
        path = url.replace(FAUCET, "")
        log.append((method, path, body))
        if isinstance(routes[path], Exception):
            raise routes[path]
        return routes[path]

    return call


def selftest():
    def boom(*args, **kwargs):
        raise AssertionError("network access during selftest")

    with mock.patch.object(socket, "create_connection", boom), mock.patch.object(socket, "getaddrinfo", boom), \
            mock.patch.object(OPENER, "open", boom), mock.patch.object(urllib.request, "urlopen", boom):
        try:
            fetch("GET", FAUCET + "/api/status")
            raise SystemExit("selftest guard did not stop a real request")
        except AssertionError:
            pass
        _selftest_cases()


def fails(code, fn, *args, **kwargs):
    """True when fn raises Fail with this exit code."""
    try:
        fn(*args, **kwargs)
    except Fail as f:
        return f.code == code
    return False


def _selftest_cases():
    def code_of(resp, **kw):
        log = []
        return run(_address(), kw.get("amount"), kw.get("dry_run", False), _canned(resp, log))[0], log

    assert (fnv1a(""), fnv1a("a"), fnv1a("foobar")) == (0x811C9DC5, 0xE40C292C, 0xBF9CF968)
    assert (prng("seed", 16), prng("tok1", 8), prng("tok1d", 4)) == ("1dd9a7c40d0759d4", "57660d3b", "1434")
    sols = solve("tok1", 2, 8, 1)
    assert all(hashlib.sha256(f"{prng(f'tok1{i}', 8)}{n}".encode()).hexdigest().startswith(prng(f"tok1{i}d", 1))
               for i, n in enumerate(sols, 1)) and len(sols) == 2
    for bad in ((0, 8, 1), (2, 8, 7), (256, 8, 6), (True, 8, 1)):
        assert fails(3, solve, "t", *bad), bad

    assert valid_address(_address())
    assert not any(valid_address(x) for x in (_address(76), _address(tamper=True), "yabc", None, "1" + _address()))
    assert [amount_ok(Decimal(x)) for x in ("0.001", "1.5", "0.0001", "0.123456789", "NaN", "-1")] == [True, True, False, False, False, False]
    assert cap_base("https://faucet.thepasta.org/cap/v1") == "https://faucet.thepasta.org/cap/v1/"
    for url in ("http://thepasta.org/c/", "https://evil.com/c/", "https://thepasta.org.evil.com/c/",
                "https://u@thepasta.org/c/", None):
        assert fails(2, cap_base, url), url

    txid = "ab" * 32
    ok = Resp(200, {"txid": txid}, "", None)
    cases = [
        (ok, 0), (Resp(200, {"txid": txid, "replay": True}, "", None), 0),
        (Resp(200, {"dryRun": True}, "", None), 0), (Resp(200, {"txid": txid, "dryRun": True}, "", None), 0), (Resp(200, {"txid": "xyz"}, "", None), 4),
        (Resp(200, {}, "", None), 4), (Resp(200, None, "<html>", None), 4),
        (Resp(500, {"error": "x"}, "", None), 4), (Resp(503, {"error": "x"}, "", None), 4),
        (Resp(302, None, "", None), 4), (Resp(429, {"error": "slow", "retryAfter": 60}, "", "60"), 3),
        (Resp(400, {"error": "bad address"}, "", None), 3), (Resp(403, None, "denied", None), 4),
        (Resp(200, {"txid": txid, "detail": "broadcast could not be confirmed"}, "broadcast could not be confirmed", None), 4),
        (Resp(400, {"txid": txid}, "", None), 4),
    ]
    for resp, want in cases:
        assert classify(resp)[0] == want, (resp, want)
    dry = classify(Resp(200, {"txid": txid, "dryRun": True}, "", None))
    assert dry[1] == "dry-run (nothing sent)" and "txid" not in dry[2]
    assert classify(Resp(429, {"error": "x\n\x1b[31m" + "y" * 500, "requiresHardCaptcha": True, "retryAfter": 60}, "", "60"))[2].get("flags") == ["requiresHardCaptcha"]
    assert len(classify(Resp(400, {"error": "e" * 5000}, "", None))[1]) < 400

    code, log = code_of(ok, amount="1.5")
    assert code == 0 and [m for m, *_ in log] == ["GET", "POST", "POST", "POST"]
    assert log[-1] == ("POST", "/api/core-faucet", {"address": _address(), "amount": 1.5, "capToken": "cap1"})
    replay = Resp(200, {"txid": txid, "replay": True, "amount": 0.25}, "", None)
    info = run(_address(), "1.5", False, _canned(replay, []))[2]
    assert (info["requested_amount"], info["amount"]) == (1.5, 0.25) and "capToken" not in info
    code, log = code_of(ok, dry_run=True)
    assert code == 0 and [m for m, *_ in log] == ["GET"]
    assert code_of(Net("timeout"))[0] == 4 and code_of(Resp(429, {"error": "x"}, "", "30"))[0] == 3
    for amount in ("5", "0.0001", "abc"):
        assert fails(2, code_of, ok, amount=amount), amount
    assert fails(2, run, _address(), None, False, _canned(ok, [], {"status": "ok", "network": "mainnet"}))
    assert fails(2, run, "not-an-address", None, False, _canned(ok, []))


if __name__ == "__main__":
    sys.exit(main())
