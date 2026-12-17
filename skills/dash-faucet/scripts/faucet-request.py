#!/usr/bin/env python3
"""Request testnet DASH from the Pasta faucet: API key if configured, else soft CAP.js proof of work; ONE payout POST.

usage: python3 -I faucet-request.py ADDRESS [--amount DASH] [--dry-run]
       python3 -I faucet-request.py --selftest

Exit codes: 0 sent, replay, faucet dry run or local --dry-run preflight (see outcome); 2 local or preflight problem (nothing sent);
3 faucet refused with a clear answer (nothing sent); 4 payout outcome unknown, possibly sent:
NEVER retry, check the address on an explorer. One JSON summary goes to stdout.
The payout POST is made once: no retries, no redirects. A configured API key (DASH_FAUCET_KEY, else
~/.config/dash-faucet/api-key, mode 0600) replaces the CAP steps; a bad key is exit 2, never a CAP fallback.
The key is sent only to the primary payout endpoint and never printed.
Threat model: accidents. A hostile server or hostile local process is out of scope.
"""

import argparse
import contextlib
import hashlib
import http.client
import io
import json
import math
import os
import re
import socket
import stat
import sys
import tempfile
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
KEYFILE = os.path.expanduser("~/.config/dash-faucet/api-key")
KEY = re.compile(r"dfk_[A-Za-z0-9_-]{43}")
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


def fetch(method, url, body=None, timeout=STEP_SECONDS, key=None):
    """key: API key for the Authorization header (a keyed answer is never printed as free text, see classify)."""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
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


def load_key(env=None, path=None):
    """Configured API key (env beats file; empty env = unset) or None. A bad key is Fail(2) with a fixed message."""
    key = (os.environ if env is None else env).get("DASH_FAUCET_KEY") or None
    if key is None and os.name == "posix":  # the key file is POSIX-only (O_NOFOLLOW, geteuid)
        try:  # O_NOFOLLOW rejects a symlink, O_NONBLOCK keeps a FIFO from hanging; checks run on the opened fd
            try:
                fd = os.open(path or KEYFILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                return None  # only a missing file means "no key"
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.geteuid():
                    raise Fail(2, "API key file must be a regular file owned by you with mode 0600; nothing sent")
                key = os.read(fd, 256).decode("utf-8", "replace").removesuffix("\n")
            finally:
                os.close(fd)
        except OSError:
            raise Fail(2, "API key file is unreadable or a symlink; fix it; nothing sent") from None
    if key is None:
        return None
    if not KEY.fullmatch(key):
        raise Fail(2, "configured API key is empty, multi-line or not dfk_ + 43 chars; fix it, no CAP fallback; nothing sent")
    return key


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


def retries(r, keyed=False):
    """Retry-After header and JSON retryAfter values, escaped (never auto-retried); keyed: integer seconds only."""
    b = r.body or {}
    detail = b.get("detail") if isinstance(b.get("detail"), dict) else {}
    vals = [v for v in (r.retry, b.get("retryAfter"), detail.get("retryAfter")) if v not in (None, "")]
    if keyed:
        secs = [int(v) for v in vals if re.fullmatch(r"[0-9]{1,9}", str(v))]
        return {"retryAfter": secs} if secs else {}
    return {"retryAfter": [clean(v, 40) for v in vals]} if vals else {}


def classify(r, keyed=False):
    """Payout answer -> (exit code, outcome, info). Only a complete 200 with a txid counts as sent.

    keyed: the API key; answers use fixed messages and validated fields only, never server-provided text."""
    b, info = r.body, {"http": r.status, **retries(r, keyed)}
    if keyed and r.status == 401:
        return 3, "faucet rejected the API key (HTTP 401): replace it via the key portal, never fall back to CAPTCHA; nothing sent", info
    if keyed and b is None and 400 <= r.status < 500:
        b = {}  # a keyed 4xx is a refusal even without JSON
    if (b is None or "broadcast could not be confirmed" in r.text.lower() or "txid" in b and r.status != 200
            or r.status != 200 and not 400 <= r.status < 500):
        return 4, UNKNOWN, info
    if r.status != 200:
        detail = b.get("detail") if isinstance(b.get("detail"), dict) else {}
        flags = [k for k in ("requiresHardCaptcha", "requiresTurnstile", "requiresSignIn") if b.get(k) or detail.get(k)]
        why = b.get("error") or detail.get("error") or "no error text"
        info["flags"] = flags
        if keyed:
            return 3, f"faucet refused the keyed request (HTTP {r.status}); nothing sent", info
        return 3, f"faucet refused (HTTP {r.status}): {clean(why)}; nothing sent", info
    paid = num(b.get("amount"))
    if paid is not None:
        info["amount"] = b["amount"]  # what the faucet reports, which can differ from the requested amount
    if b.get("dryRun") is True:  # a dry run can carry a txid but broadcasts nothing
        return 0, "dry-run (nothing sent)", info
    txid = b.get("txid")
    if isinstance(txid, str) and HEX64.fullmatch(txid):
        kid = b.get("keyId")  # public key id: a strict pattern, and never a piece of the key itself
        if keyed and isinstance(kid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", kid) \
                and not any(keyed[i:i + 8] in kid for i in range(len(keyed) - 7)):
            info["keyId"] = kid
        replay = b.get("replay") is True and not keyed  # keyed payouts always pay again
        return 0, "replay: earlier payout returned" if replay else "sent", {**info, "txid": txid}
    return 4, UNKNOWN, info


def run(address, amount_text, dry_run, call=fetch, key=None):
    """key: configured API key (no CAP steps, no soft amount limit). Returns (exit code, outcome, info); raises Fail for every end before the payout request."""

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
    if key and b.get("apiKeysEnabled") is not True:
        raise Fail(2, "faucet status does not report apiKeysEnabled; nothing sent")
    if amount is not None and not key:
        limits = b.get("amountLimits")
        top = num(limits.get("turnstileAbove")) if isinstance(limits, dict) else None
        if top is None or amount > top:
            raise Fail(2, "amount above the soft PoW limit (amountLimits.turnstileAbove) or limits unknown; omit --amount")
    base = None if key else cap_base(b.get("capEndpoint"))
    body = {"address": address}
    if amount is not None:
        body["amount"] = int(amount) if amount == amount.to_integral() else float(amount)
    out = {**body, "auth": "api-key" if key else "cap"}
    if dry_run:
        return 0, "dry run: status and address checked, nothing requested", out

    if not key:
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
        body["capToken"] = cap

    # From here on the POST may have been processed: never retry, whatever happens.
    sent = {"address": address, "auth": out["auth"], **({"requested_amount": body["amount"]} if "amount" in body else {})}
    try:
        code, outcome, info = classify(call("POST", FAUCET + "/api/core-faucet", body, PAYOUT_SECONDS, key=key), key)
    except Net as e:
        return 4, UNKNOWN, {**sent, **({} if key else {"error": clean(e)})}
    except Exception:  # keyed: never print an exception (it could carry the request)
        if not key:
            raise
        return 4, UNKNOWN, sent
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
    key = auth = None
    try:
        key = load_key()
        auth = "api-key" if key else "cap"
        code, outcome, info = run(a.address, a.amount, a.dry_run, call, key)
    except Fail as f:
        code, outcome, info = f.code, f.msg, f.info
    except Exception:  # keyed: the payout stage is handled in run(); anything here happened before the POST
        if not key:
            raise
        code, outcome, info = 2, "unexpected local error before the payout; nothing sent", {}
    line = json.dumps({"exit": code, "outcome": outcome, "address": a.address, **({"auth": auth} if auth else {}), **info})
    if key:  # last line of defence, applied to exactly what is printed
        line, outcome = line.replace(key, "[redacted]"), outcome.replace(key, "[redacted]")
    print(line)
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

    def call(method, url, body=None, timeout=0, key=None):
        path = url.replace(FAUCET, "")
        log.append((method, path, body))
        call.keys.append(key)
        if isinstance(routes[path], Exception):
            raise routes[path]
        return routes[path]

    call.keys = []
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
    _selftest_keyed()


class _Reply(io.BytesIO):
    def __init__(self, status, body, retry=None):
        super().__init__(body)
        self.status, self.headers = status, {"Retry-After": retry}

    def getcode(self):
        return self.status


def _selftest_keyed():
    key, key2 = "dfk_" + "Ab1_-" * 8 + "xyz", "dfk_" + "Zy9-_" * 8 + "abc"
    addr, txid, st = _address(), "ab" * 32, {"status": "ok", "network": "testnet", "apiKeysEnabled": True, "capEndpoint": FAUCET + "/cap/v1/"}
    assert re.fullmatch(r"dfk_[A-Za-z0-9_-]{43}", key + "") and len(key2) == 47

    def keyed(resp, key=key, amount=None, dry_run=False, status=st):
        log = []
        call = _canned(resp, log, status)
        return run(addr, amount, dry_run, call, key), log, call.keys

    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "api-key")

        def write(text, mode=0o600):
            if os.path.lexists(f):
                os.remove(f)
            with open(f, "w") as fh:
                fh.write(text)
            os.chmod(f, mode)

        assert load_key({}, f) is None and load_key({"DASH_FAUCET_KEY": ""}, f) is None
        write(key + "\n")
        assert load_key({}, f) == key and load_key({"DASH_FAUCET_KEY": ""}, f) == key
        assert load_key({"DASH_FAUCET_KEY": key2}, f) == key2
        bad = [(key[:-1], 0o600), ("", 0o600), (key + "\n" + key + "\n", 0o600), (key, 0o644), (key, 0o640),
               ("dfk_" + "!" * 43, 0o600), ("\xff", 0o600), (key + "A", 0o600), (key + "\r\n", 0o600),
               (key + " \n", 0o600), (key, 0o400), (key, 0o700), (key, 0o4600)]
        for text, mode in bad:
            write(text, mode)
            try:
                load_key({}, f)
                raise SystemExit(f"bad key file accepted: {mode:o}")
            except Fail as e:
                assert e.code == 2 and key not in e.msg, e.msg
        write(key)
        os.symlink(f, f + ".lnk")
        assert fails(2, load_key, {}, f + ".lnk") and fails(2, load_key, {"DASH_FAUCET_KEY": key[:-1]}, f)
        assert fails(2, load_key, {}, d)
        write(key)
        with mock.patch.object(os, "fstat", side_effect=FileNotFoundError):  # only a missing file means "no key"
            assert fails(2, load_key, {}, f)
        with mock.patch.object(os, "name", "nt"):  # the key file is POSIX-only
            assert load_key({}, f) is None and load_key({"DASH_FAUCET_KEY": key}, f) == key
        os.remove(f)
        os.mkfifo(f, 0o600)  # must be rejected without blocking
        assert fails(2, load_key, {}, f)
        write(key)

        ok = Resp(200, {"txid": txid, "keyId": "k1", "replay": True}, "", None)
        (code, outcome, info), log, keys = keyed(ok, amount="250")
        assert (code, outcome, info["auth"], info["keyId"]) == (0, "sent", "api-key", "k1") and key not in json.dumps(info)
        assert log == [("GET", "/api/status", None), ("POST", "/api/core-faucet", {"address": addr, "amount": 250})]
        assert keys == [None, key] and keyed(ok)[1][-1][2] == {"address": addr}
        assert keyed(ok, amount="5")[0][0] == 0 and keyed(ok, dry_run=True)[1] == log[:1]
        for resp in (Resp(500, {"error": "x"}, "", None), Resp(503, None, "<html>", "30"), Net("timeout"), Resp(400, {"txid": txid}, "", None)):
            (code, *_), log, _ = keyed(resp)
            assert code == 4 and [m for m, *_ in log].count("POST") == 1, resp
        for kid in ({}, {"keyId": 42}, {"keyId": True}, {"keyId": "a b"}, {"keyId": "k" * 65}, {"keyId": key[3:15]}):
            assert "keyId" not in keyed(Resp(200, {"txid": txid, **kid}, "", None))[0][2], kid
        assert "retryAfter" not in keyed(Resp(429, {"retryAfter": "1234567890"}, "", None))[0][2]
        assert any(isinstance(h, _NoRedirect) for h in OPENER.handlers) and _NoRedirect().redirect_request(urllib.request.Request(FAUCET), None, 302, "", {}, FAUCET) is None
        for resp in (Resp(401, {"error": "unknown key"}, "", None), Resp(401, None, "denied", None), Resp(400, {"error": "x"}, "", None),
                     Resp(403, None, "denied", None)):
            (code, outcome, info), log, _ = keyed(resp)
            assert code == 3 and not any("/cap/" in p for _, p, _ in log), resp
        assert "replace it via the key portal" in keyed(Resp(401, {}, "", None))[0][1]
        assert keyed(Resp(401, {"txid": None}, "", None))[0][0] == 3
        assert keyed(Resp(429, {"retryAfter": "60 <x>", "detail": {"retryAfter": 7}}, "", "1e9"))[0][2]["retryAfter"] == [7]
        for apikeys in ("true", 1, None):
            assert fails(2, keyed, ok, status={**st, "apiKeysEnabled": apikeys}), apikeys
        assert keyed(Resp(429, {"error": "x"}, "", "30"))[0][0] == 3
        assert fails(2, keyed, ok, status={"status": "ok", "network": "testnet"})
        info = run(addr, None, False, _canned(Resp(200, {"txid": txid}, "", None), []))[2]
        assert info["auth"] == "cap" and "capToken" not in info

        seen = []
        echo = lambda req, timeout=None: seen.append(req) or _Reply(400, json.dumps({"error": "bad " + key}).encode(), key)
        with mock.patch.object(OPENER, "open", echo):
            r = fetch("POST", FAUCET + "/api/core-faucet", {"address": addr}, key=key)
            fetch("GET", FAUCET + "/api/status")
        assert (seen[0].get_method(), seen[0].full_url) == ("POST", FAUCET + "/api/core-faucet")
        assert seen[0].get_header("Authorization") == "Bearer " + key and json.loads(seen[0].data) == {"address": addr}
        assert not seen[1].has_header("Authorization") and key not in repr(classify(r, key))

        def cli(argv, env, resp=None, path=f):  # resp None: the real fetch (opener mocked by the caller)
            out, err, log = io.StringIO(), io.StringIO(), []
            with mock.patch.dict(os.environ, env), mock.patch.dict(globals(), KEYFILE=path), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(argv, fetch if resp is None else _canned(resp, log, st))
            return code, out.getvalue() + err.getvalue(), log

        env = {"DASH_FAUCET_KEY": key}
        code, text, log = cli([addr], env, ok)
        assert code == 0 and key not in text and '"auth": "api-key"' in text and log[-1][1] == "/api/core-faucet"
        code, text, log = cli([addr], env, Resp(400, {"error": "bad"}, "", None))
        assert code == 3 and key not in text and "bad" not in text
        for exc in (RuntimeError("boom " + key), RuntimeError):  # payout stage: exit 4, fixed text
            code, text, log = cli([addr], env, exc if exc is not RuntimeError else RuntimeError("x"))
            assert code == 4 and key not in text and "boom" not in text and '"auth": "api-key"' in text, text
        with mock.patch.dict(globals(), valid_address=lambda a: 1 / 0):  # before the payout: exit 2
            code, text, log = cli([addr], env, ok)
        assert code == 2 and "division" not in text and '"auth": "api-key"' in text and not log, text
        with mock.patch.dict(globals(), run=lambda *a, **k: (3, "bad " + key, {"keyId": key})):  # output boundary
            code, text, log = cli([addr], env, ok)
        assert key not in text and text.count("[redacted]") == 3, text

        # Echoes of the key (whole, JSON-escaped, partial) in every server-controlled field never reach the output.
        esc = lambda t: "".join("\\u%04x" % ord(c) for c in t)
        err_t = '{"error":"x %s","detail":{"error":"x %s","message":"%s"},"keyId":"%s","retryAfter":"%s"}'
        ok_t = '{"txid":"' + txid + '","keyId":"%s","error":"%s","amount":1}'
        cur = []

        def opener(req, timeout=None):
            if req.full_url.endswith("/api/status"):
                return _Reply(200, json.dumps(st).encode())
            if isinstance(cur[0], Exception):
                raise cur[0]
            return _Reply(cur[0][0], cur[0][1].encode(), cur[0][2])

        for form in (key, esc(key), key[-20:], key[:20]):
            for want, payout in ((3, (400, err_t % ((form,) * 5), form)), (3, (401, err_t % ((form,) * 5), form)),
                                 (3, (429, err_t % ((form,) * 5), form)), (4, (500, err_t % ((form,) * 5), form)),
                                 (0, (200, ok_t % (form, form), form)), (4, urllib.error.URLError("x " + form))):
                cur[:] = [payout]
                with mock.patch.object(OPENER, "open", opener):
                    code, text, log = cli([addr], env)
                assert code == want and f'"exit": {want}' in text and '"auth": "api-key"' in text, (want, text)
                assert not any(key[i:i + 12] in text for i in range(len(key) - 11)), (payout, text)
        code, text, log = cli([addr], {"DASH_FAUCET_KEY": "dfk_bad"}, ok)
        assert code == 2 and not log and "dfk_bad" not in text and f'"address": "{addr}"' in text
        code, text, log = cli([addr], {"DASH_FAUCET_KEY": ""}, ok, os.path.join(d, "none"))
        assert code == 0 and '"auth": "cap"' in text and [p for _, p, _ in log][1:3] == ["/cap/v1/challenge", "/cap/v1/redeem"]


if __name__ == "__main__":
    sys.exit(main())
