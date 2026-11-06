#!/usr/bin/env python3
"""Find the best Mullvad WireGuard relays for Google + Claude, by country.

Phase 1: ping every active relay with fping (through the current tunnel, so
         numbers are relative) and keep the best K relays per country,
         then the best N candidates overall.
Phase 2: connect to each candidate and measure:
         - claude  : median time of api.anthropic.com/v1/models (401 = reachable,
                     403 = region blocked). This is the path Claude Code uses.
         - download: Mbps from a 10 MB Cloudflare download
         - google  : median HTTPS time to www.google.com/generate_204
         - captcha : Google Search redirects to /sorry/ or returns 429
                     (= Google flags the IP as a VPN/bot)
         - geo     : the country YouTube (Google's geo DB) thinks you are in
         - gemini  : only if GEMINI_API_KEY or GOOGLE_API_KEY is set — a real
                     call that returns "User location is not supported"
Phase 3: rank passing relays by rank-sum of (claude ms, download Mbps,
         google ms), print the top 3 countries, connect to the best relay.
         If none pass, or you press Ctrl-C, it restores the original relay.

Ceiling: without an API key, the "not supported in your country" check is
indirect (geo + captcha). Set GEMINI_API_KEY for the exact check.

Usage:
  ./mullvad_google_best.py                  # 15 candidates, all countries
  ./mullvad_google_best.py -n 20 -c de nl se ch us
  ./mullvad_google_best.py --no-switch      # test only, keep current relay
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time

RELAYS_URL = "https://api.mullvad.net/www/relays/wireguard/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
# Countries where Gemini / Claude are not offered. Relays here are skipped,
# and a Google geo result in this set fails the relay.
UNSUPPORTED = {"cn", "hk", "mo", "ir", "ru", "by", "kp", "cu", "sy"}
DOWNLOAD_URL = "https://speed.cloudflare.com/__down?bytes=10000000"


def sh(cmd, timeout=30):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def curl(url, extra=(), timeout=12):
    """Return (http_code, redirect_url, time_total, speed_bytes_per_s, body)."""
    cmd = ["curl", "-s", "--noproxy", "*", "-m", str(timeout), "-A", UA,
           "-H", "Accept-Language: en-US,en;q=0.9",
           "-w", "\n__META__%{http_code} %{time_total} %{speed_download} %{redirect_url}",
           *extra, url]
    try:
        _, out = sh(cmd, timeout=timeout + 3)
    except subprocess.TimeoutExpired:
        return 0, "", 99.0, 0.0, ""
    body, _, meta = out.rpartition("\n__META__")
    p = meta.split(" ", 3) + ["", "", "", ""]
    code = int(p[0]) if p[0].isdigit() else 0
    t = float(p[1]) if p[1] else 99.0
    speed = float(p[2]) if p[2] else 0.0
    return code, p[3], t, speed, body


def current_relay():
    _, out = sh(["mullvad", "status"])
    m = re.search(r"Relay:\s+(\S+)", out)
    return m.group(1) if m else None


def switch_to(host, timeout=25):
    sh(["mullvad", "relay", "set", "location", host])
    sh(["mullvad", "connect"])
    end = time.time() + timeout
    while time.time() < end:
        _, out = sh(["mullvad", "status"])
        if out.startswith("Connected") and host in out:
            time.sleep(1.5)  # let routes settle
            return True
        time.sleep(0.5)
    return False


def load_relays(countries):
    cache = os.path.expanduser("~/.cache/mullvad_relays.json")
    _, out = sh(["curl", "-s", "--noproxy", "*", "--retry", "3", "-m", "20",
                 RELAYS_URL], timeout=90)
    try:
        relays = json.loads(out)
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        with open(cache, "w") as f:
            f.write(out)
    except ValueError:
        if not os.path.exists(cache):
            sys.exit("Cannot download the Mullvad relay list. Try again.")
        print("Relay list download failed; using the cached copy.")
        with open(cache) as f:
            relays = json.load(f)
    return [x for x in relays
            if x.get("active") and x["country_code"] not in UNSUPPORTED
            and (not countries or x["country_code"] in countries)]


def ping_all(relays):
    ips = {r["ipv4_addr_in"]: r for r in relays}
    _, out = sh(["fping", "-C", "3", "-q", "-t", "800", "-p", "50", *ips],
                timeout=300)
    results = []
    for line in out.splitlines():
        ip, _, rest = line.partition(" : ")
        vals = [float(v) for v in rest.split() if v != "-"]
        if ip.strip() in ips and vals:
            results.append((statistics.median(vals), ips[ip.strip()]))
    return sorted(results, key=lambda p: p[0])


def pick_candidates(ranked, n, per_country):
    """Best `per_country` relays of each country, then the best n overall."""
    seen, picked = {}, []
    for ping, r in ranked:
        cc = r["country_code"]
        if seen.get(cc, 0) < per_country:
            seen[cc] = seen.get(cc, 0) + 1
            picked.append((ping, r))
    return picked[:n]


def measure(api_key):
    claude = [curl("https://api.anthropic.com/v1/models", timeout=8) for _ in range(3)]
    claude_ms = statistics.median(c[2] for c in claude) * 1000
    codes = [c[0] for c in claude]
    # 2 of 3 must answer; 403 = Anthropic region block, 0 = timeout.
    claude_ok = sum(c in (200, 401) for c in codes) >= 2
    claude_state = "ok" if claude_ok else ("BLOCKED" if 403 in codes else "TIMEOUT")

    _, _, _, speed, _ = curl(DOWNLOAD_URL, timeout=25)
    mbps = speed * 8 / 1e6

    google_ms = statistics.median(
        curl("https://www.google.com/generate_204", timeout=8)[2] for _ in range(3)) * 1000

    code, redirect, _, _, body = curl("https://www.google.com/search?q=weather")
    captcha = code == 429 or "/sorry/" in redirect or "/sorry/" in body[:5000]

    yt = curl("https://www.youtube.com/")[4]
    m = re.search(r'"INNERTUBE_CONTEXT_GL":"([A-Z]{2})"', yt)
    geo = m.group(1).lower() if m else "?"

    gemini = "skip"
    if api_key:
        b = curl("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                 ["-H", f"x-goog-api-key: {api_key}"])[4]
        gemini = ("BLOCKED" if "location is not supported" in b
                  else "ok" if '"models"' in b else "error")

    ok = (claude_ok and mbps >= 1 and google_ms < 5000 and not captcha
          and geo != "?" and geo not in UNSUPPORTED and gemini in ("ok", "skip"))
    return dict(claude_ms=claude_ms, claude_state=claude_state, mbps=mbps,
                google_ms=google_ms, captcha=captcha, geo=geo,
                gemini=gemini, ok=ok)


def rank_sum(rows):
    """Lower is better. Equal weight: Claude latency, download, Google latency."""
    def ranks(key, reverse=False):
        order = sorted(rows, key=lambda x: x["m"][key], reverse=reverse)
        return {id(x): i for i, x in enumerate(order)}
    rc, rd, rg = ranks("claude_ms"), ranks("mbps", reverse=True), ranks("google_ms")
    for x in rows:
        x["score"] = rc[id(x)] + rd[id(x)] + rg[id(x)]
    return sorted(rows, key=lambda x: (x["score"], x["m"]["claude_ms"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-n", type=int, default=15, help="candidates to test (default 15)")
    ap.add_argument("-k", type=int, default=2, help="max candidates per country (default 2)")
    ap.add_argument("-c", nargs="*", default=[], help="limit to country codes, e.g. de nl")
    ap.add_argument("--no-switch", action="store_true",
                    help="test only; restore the original relay at the end")
    a = ap.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    original = current_relay()
    print(f"Current relay: {original}")
    if not api_key:
        print("No GEMINI_API_KEY set: Gemini check skipped (geo + captcha only).")

    relays = load_relays({c.lower() for c in a.c})
    print(f"Pinging {len(relays)} relays ...")
    cands = pick_candidates(ping_all(relays), a.n, a.k)
    if not cands:
        sys.exit("No relay answered ping.")
    print(f"Testing {len(cands)} candidates (~20 s each)\n")

    rows = []
    try:
        for i, (ping, r) in enumerate(cands, 1):
            host = r["hostname"]
            print(f"[{i:>2}/{len(cands)}] {host:<16} ", end="", flush=True)
            if not switch_to(host):
                print("connect FAILED")
                continue
            m = measure(api_key)
            rows.append(dict(host=host, cc=r["country_code"],
                             country=r["country_name"], ping=ping, m=m))
            print(f"claude {m['claude_ms']:5.0f} ms{'' if m['claude_state'] == 'ok' else ' ' + m['claude_state']}"
                  f" | dl {m['mbps']:6.1f} Mbps | google {m['google_ms']:5.0f} ms"
                  f" | captcha={'YES' if m['captcha'] else 'no'} geo={m['geo']}"
                  f"{'' if m['geo'] in (r['country_code'], '?') else '(!=' + r['country_code'] + ')'}"
                  f" gemini={m['gemini']} | {'PASS' if m['ok'] else 'FAIL'}")
    except KeyboardInterrupt:
        print("\nInterrupted. Restoring the original relay.")
        if original:
            switch_to(original)
        sys.exit(1)

    passing = rank_sum([x for x in rows if x["m"]["ok"]])
    print()
    if not passing:
        print("No relay passed. Restoring the original relay.")
        if original:
            switch_to(original)
        sys.exit(2)

    best_per_country = {}
    for x in passing:  # already sorted best first
        best_per_country.setdefault(x["cc"], x)
    print("Top 3 countries (best relay each):")
    print(f"  {'#':<2} {'country':<16} {'relay':<16} {'claude':>8} {'download':>11} {'google':>8}")
    for i, x in enumerate(list(best_per_country.values())[:3], 1):
        m = x["m"]
        print(f"  {i:<2} {x['country']:<16} {x['host']:<16} {m['claude_ms']:6.0f}ms"
              f" {m['mbps']:6.1f} Mbps {m['google_ms']:6.0f}ms")

    best = passing[0]["host"]
    target = original if a.no_switch and original else best
    switch_to(target)
    print(f"\nNow connected to: {target}" + ("" if target == best else f"  (best: {best})"))
    print(f"Switch manually: mullvad relay set location <relay>")


if __name__ == "__main__":
    main()
