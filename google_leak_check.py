#!/usr/bin/env python3
"""Check if Google (or Claude) can see your real country while on Mullvad.

Checks (each prints OK / LEAK / WARN):
  1. Exit IP      : am.i.mullvad.net says the IPv4 exit is a Mullvad relay
  2. IPv6         : an IPv6 request does not leave outside the tunnel
  3. DNS          : the resolver Google's DNS sees (and its ECS subnet) is not
                    in your home country
  4. Google geo   : the country YouTube / Google's geo DB assigns to you
  5. Google flag  : Google Search does not answer with a /sorry/ captcha
  6. Gemini API   : only with GEMINI_API_KEY / GOOGLE_API_KEY set
  7. Claude API   : api.anthropic.com answers 401 (reachable), not 403 (region block)
  8. Timezone     : the system timezone, which every browser exposes to sites

It cannot see browser-only leaks: WebRTC, the Google account's own country
(check https://policies.google.com/terms — it shows "Country version: ..."),
or the browser language. Check those by hand.

Usage:
  ./google_leak_check.py              # home country = ir
  ./google_leak_check.py --home tr
Exit code: 0 = no leak, 1 = at least one LEAK, 2 = inconclusive (no answer).
"""
import argparse
import json
import os
import re
import subprocess

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
UNSUPPORTED = {"cn", "hk", "mo", "ir", "ru", "by", "kp", "cu", "sy"}


def run(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except subprocess.TimeoutExpired:
        return 124, ""


def curl(url, *extra, timeout=10):
    """Return (http_code, redirect_url, body)."""
    rc, out = run(["curl", "-s", "--noproxy", "*", "-m", str(timeout), "-A", UA,
                   "-H", "Accept-Language: en-US,en;q=0.9",
                   "-w", "\n__META__%{http_code} %{redirect_url}", *extra, url],
                  timeout + 3)
    body, _, meta = out.rpartition("\n__META__")
    code, _, redirect = meta.partition(" ")
    return (int(code) if code.isdigit() else 0), redirect, body


def ip_country(ip):
    _, _, b = curl(f"https://ipinfo.io/{ip}/country")
    return b.strip().lower() or "?"


results = []


def report(name, status, detail):
    results.append(status)
    print(f"{status:<4}  {name:<12} {detail}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", default="ir", help="your real country code (default ir)")
    home = ap.parse_args().home.lower()
    bad = UNSUPPORTED | {home}

    # 1. Exit IP
    _, _, b = curl("https://am.i.mullvad.net/json")
    try:
        me = json.loads(b)
        ok = me.get("mullvad_exit_ip")
        report("Exit IP", "OK" if ok else "LEAK",
               f"{me['ip']} {me.get('country')} ({me.get('mullvad_exit_ip_hostname') or 'NOT Mullvad'})")
    except (ValueError, KeyError):
        report("Exit IP", "WARN", "am.i.mullvad.net did not answer")

    # 2. IPv6
    rc, out = run(["curl", "-6", "-s", "--noproxy", "*", "-m", "8",
                   "https://am.i.mullvad.net/json"])
    if rc != 0:
        report("IPv6", "OK", "no IPv6 route (nothing can leak)")
    else:
        try:
            v6 = json.loads(out)
            report("IPv6", "OK" if v6.get("mullvad_exit_ip") else "LEAK",
                   f"{v6['ip']} {v6.get('country')}")
        except ValueError:
            report("IPv6", "WARN", "unreadable answer")

    # 3. DNS — what Google's authoritative DNS sees as the resolver
    _, out = run(["dig", "+short", "TXT", "o-o.myaddr.l.google.com"])
    vals = re.findall(r'"([^"]+)"', out)
    resolver = next((v for v in vals if not v.startswith("edns0")), None)
    ecs = next((v.split()[-1] for v in vals if v.startswith("edns0")), None)
    if not resolver:
        report("DNS", "WARN", "no answer from o-o.myaddr.l.google.com")
    else:
        cc = ip_country(resolver)
        detail = f"resolver {resolver} ({cc})"
        status = "LEAK" if cc in bad else "OK"
        if ecs:
            ecc = ip_country(ecs.split("/")[0])
            detail += f", ECS subnet {ecs} ({ecc})"
            status = "LEAK" if ecc in bad else status
        report("DNS", status, detail)

    # 4. Google geo
    _, _, yt = curl("https://www.youtube.com/")
    m = re.search(r'"INNERTUBE_CONTEXT_GL":"([A-Z]{2})"', yt)
    geo = m.group(1).lower() if m else "?"
    report("Google geo", "LEAK" if geo in bad else ("WARN" if geo == "?" else "OK"),
           f"Google places you in: {geo}")

    # 5. Google VPN/bot flag
    code, redirect, body = curl("https://www.google.com/search?q=weather")
    flagged = code == 429 or "/sorry/" in redirect or "/sorry/" in body[:5000]
    if code == 0:
        report("Google flag", "WARN", "Google Search did not answer")
    else:
        report("Google flag", "LEAK" if flagged else "OK",
               "captcha (/sorry/) — IP flagged" if flagged else f"search answered {code}")

    # 6. Gemini API
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if key:
        _, _, b = curl("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                       "-H", f"x-goog-api-key: {key}")
        if "location is not supported" in b:
            report("Gemini API", "LEAK", "User location is not supported")
        else:
            report("Gemini API", "OK" if '"models"' in b else "WARN",
                   "available" if '"models"' in b else b[:120].replace("\n", " "))
    else:
        report("Gemini API", "SKIP", "set GEMINI_API_KEY for the exact check")

    # 7. Claude API
    code, _, _ = curl("https://api.anthropic.com/v1/models")
    report("Claude API", {401: "OK", 200: "OK", 403: "LEAK"}.get(code, "WARN"),
           {401: "reachable", 200: "reachable", 403: "403 region blocked"}.get(code, f"HTTP {code}"))

    # 8. Timezone
    tz = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
    report("Timezone", "WARN" if tz in ("Asia/Tehran",) else "OK",
           f"{tz} (browsers send this to every site)")

    leaks, warns = results.count("LEAK"), results.count("WARN")
    if leaks:
        verdict, code = f"{leaks} LEAK(S) FOUND", 1
    elif warns:
        verdict, code = f"INCONCLUSIVE: {warns} check(s) did not answer. Is the VPN connected?", 2
    else:
        verdict, code = "NO LEAK", 0
    print(f"\n{verdict}. Check by hand: WebRTC, policies.google.com/terms country version.")
    raise SystemExit(code)


if __name__ == "__main__":
    main()
