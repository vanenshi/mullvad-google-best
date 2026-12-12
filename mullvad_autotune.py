#!/usr/bin/env python3
"""mullvad_autotune.py - fully automatic Mullvad relay + obfuscation tuner for a gateway box.

Runs ON the box that runs the Mullvad app (e.g. a VM with a SOCKS5 proxy on :1080).
Everything is measured through the tunnel, the same path the proxy users take.

  python3 mullvad_autotune.py                 # tune once (~25 min), connect the winner
  python3 mullvad_autotune.py --watch         # tune, then re-check every 10 min, retune when slow
  sudo python3 mullvad_autotune.py --install  # install --watch as a systemd service

Stages (each stops when the --budget minutes are spent):
  0 mode probe : 3 known-good relays x {lwo, udp2tcp, shadowsocks}  -> ranks the modes today
  1 relay scan : ~2 random relays per country x the 2 best modes    -> quick tests
  2 final      : top 4 relays x 2 best modes, full tests            -> winner
  3 verify     : connect the winner, test through the SOCKS5 proxy; on failure try the next

A combo passes if: Claude API reachable (401) in >=75% of calls, Google reachable in >=50%,
download >= --min-mbps, Google's geo is known and not a blocked country, and no captcha.
Score = Mbps * claude_ok_ratio / (1 + claude_median_seconds).
State is kept in ~/.cache/mullvad_autotune.json. Exit code: 0 connected to a passing combo,
1 connected to the best failing combo (nothing passed), 2 could not connect at all.

Ceiling: one sample per combo in stages 0-1, so a lucky or unlucky burst can mislead the
ranking; stage 2 repeats with more samples. The watchdog is what corrects a bad pick later.
"""
import argparse, json, os, random, re, statistics, subprocess, sys, time

MODES = ["lwo", "udp2tcp", "shadowsocks"]
COUNTRIES = "nl gb ch se de fr no dk fi at be cz es it pl".split()
BAD_GEO = {"IR", "CN", "RU", "BY", "KP", "CU", "SY"}
SOCKS = "127.0.0.1:1080"
DL = ["https://fsn1-speed.hetzner.com/100MB.bin", "https://speed.cloudflare.com/__down?bytes=100000000"]
STATE = os.path.expanduser("~/.cache/mullvad_autotune.json")
SEED_RELAYS = ["ch-zrh-wg-002", "nl-ams-wg-008", "gb-lon-wg-006", "se-mma-wg-112"]


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def run(cmd, timeout=60):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired:
        return ""


def mv(*args, timeout=60):
    return run(["mullvad", *args], timeout)


def curl(url, t, fmt="%{http_code} %{time_total}", proxy=None, extra=(), body=False):
    cmd = ["curl", "-4", "-s", "-m", str(t)]
    if not body:
        cmd += ["-o", "/dev/null", "-w", fmt]
    if proxy:
        cmd += ["--socks5-hostname", proxy]
    return run([*cmd, *extra, url], t + 3).strip()


def med(xs):
    return statistics.median(xs) if xs else None


def connect(relay, mode):
    mv("relay", "set", "location", relay)
    mv("anti-censorship", "set", "mode", mode)
    mv("reconnect")
    for _ in range(40):
        time.sleep(1)
        if mv("status").startswith("Connected"):
            time.sleep(2)
            return True
    return False


def measure(n_claude=6, n_google=3, n_dl=1, min_mbps=2.0, proxy=None):
    """Test the current tunnel. Returns a dict with the numbers and a pass flag."""
    ok, times = 0, []
    for _ in range(n_claude):
        out = curl("https://api.anthropic.com/v1/models", 6, proxy=proxy).split()
        if len(out) == 2 and out[0] == "401":
            ok += 1
            times.append(float(out[1]))
    g_ok = 0
    for _ in range(n_google):
        out = curl("https://www.google.com/generate_204", 6, proxy=proxy).split()
        g_ok += len(out) == 2 and out[0] == "204"
    mbps = []
    for i in range(n_dl):
        out = curl(DL[i % len(DL)], 14, "%{speed_download}", proxy, ("-r", "0-7999999"))
        try:
            mbps.append(float(out) * 8 / 1e6)
        except ValueError:
            mbps.append(0.0)
    geo = "?"
    for _ in range(2):
        html = curl("https://www.youtube.com/", 8, proxy=proxy, extra=("-H", "Accept-Language: en"), body=True)
        m = re.search(r'"INNERTUBE_CONTEXT_GL":"([A-Z]{2})"', html)
        if m:
            geo = m.group(1)
            break
    captcha = "sorry" in curl("https://www.google.com/search?q=weather", 8, "%{redirect_url}", proxy)
    r = dict(claude_ok=ok, claude_n=n_claude, claude_med=med(times) or 9.9, google_ok=g_ok,
             google_n=n_google, mbps=med(mbps) or 0.0, geo=geo, captcha=captcha)
    r["pass"] = (ok / n_claude >= 0.75 and g_ok / n_google >= 0.5 and r["mbps"] >= min_mbps
                 and geo != "?" and geo not in BAD_GEO and not captcha)
    r["score"] = r["mbps"] * (ok / n_claude) / (1 + r["claude_med"]) if r["pass"] else 0.0
    return r


def fmt(relay, mode, r):
    return (f"{relay:<14} {mode:<11} claude={r['claude_ok']}/{r['claude_n']} {r['claude_med']:.2f}s "
            f"google={r['google_ok']}/{r['google_n']} dl={r['mbps']:5.1f}Mbps geo={r['geo']}"
            f"{' CAPTCHA' if r['captcha'] else ''} {'PASS' if r['pass'] else 'fail'} score={r['score']:.1f}")


def test(relay, mode, full, min_mbps, proxy=None):
    if not connect(relay, mode):
        log(f"{relay:<14} {mode:<11} connect FAILED")
        return None
    r = measure(*((8, 4, 2) if full else (4, 2, 1)), min_mbps=min_mbps, proxy=proxy)
    r.update(relay=relay, mode=mode)
    log(fmt(relay, mode, r))
    return r


def all_relays():
    by = {}
    for line in mv("relay", "list").splitlines():
        m = re.match(r"\s+(([a-z]{2})-[a-z]+-wg-\d+)\s", line)
        if m:
            by.setdefault(m.group(2), []).append(m.group(1))
    return by


def load():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w"), indent=1)


def tune(a):
    deadline = time.time() + a.budget * 60
    left = lambda: time.time() < deadline
    st = load()
    orig = (mv("relay", "get"), st.get("best"))
    by = all_relays()
    log(f"tune start: {sum(map(len, by.values()))} relays, budget {a.budget} min")

    # stage 0: which obfuscation mode works today?
    seeds = ([st["best"]["relay"]] if st.get("best") else []) + SEED_RELAYS
    seeds = list(dict.fromkeys(seeds))[:3]
    mode_score = {m: [] for m in MODES}
    for relay in seeds:
        for mode in MODES:
            if left() and (r := test(relay, mode, False, a.min_mbps)):
                mode_score[mode].append(r["score"])
    ranked = sorted(MODES, key=lambda m: -sum(mode_score[m]))
    modes = [m for m in ranked if sum(mode_score[m]) > 0][:2] or ranked[:2]
    log(f"mode ranking today: {ranked}; using {modes}")

    # stage 1: relay scan with the best modes
    cand = []
    for cc in COUNTRIES:
        cand += random.sample(by.get(cc, []), min(2, len(by.get(cc, []))))
    cand = [c for c in dict.fromkeys(cand) if c not in seeds]
    results = []
    for relay in cand:
        if not left():
            break
        if r := test(relay, modes[0], False, a.min_mbps):
            results.append(r)
    pool = sorted(results, key=lambda r: -r["score"])[:3]
    top = list(dict.fromkeys([r["relay"] for r in pool] + seeds))[:4]

    # stage 2: final, more samples
    finals = []
    for relay in top:
        for mode in modes:
            if left() and (r := test(relay, mode, True, a.min_mbps)):
                finals.append(r)
    finals.sort(key=lambda r: (-r["pass"], -r["score"], -r["mbps"]))

    # stage 3: connect the best and verify through the SOCKS5 proxy (what the phone uses)
    for r in finals[:3]:
        v = test(r["relay"], r["mode"], True, a.min_mbps, proxy=SOCKS)
        if v and v["pass"]:
            st.update(best=dict(relay=r["relay"], mode=r["mode"], mbps=v["mbps"], score=v["score"],
                                at=time.strftime("%F %T")), modes=ranked)
            save(st)
            log(f"RESULT: connected {r['relay']} {r['mode']} | claude {v['claude_ok']}/{v['claude_n']} "
                f"{v['claude_med']:.2f}s | {v['mbps']:.1f} Mbps | geo {v['geo']}")
            return 0
    if finals:
        b = finals[0]
        connect(b["relay"], b["mode"])
        log(f"RESULT: nothing passed. Connected the least bad: {b['relay']} {b['mode']} ({b['mbps']:.1f} Mbps)")
        return 1
    log("RESULT: no combo could connect")
    return 2


def healthy(a):
    st = load()
    r = measure(4, 2, 1, a.min_mbps, proxy=SOCKS)
    floor = max(a.min_mbps, 0.4 * (st.get("best") or {}).get("mbps", 0))
    ok = r["claude_ok"] / r["claude_n"] >= 0.75 and r["mbps"] >= floor and not r["captcha"]
    log(f"health: claude {r['claude_ok']}/{r['claude_n']} dl {r['mbps']:.1f} Mbps (floor {floor:.1f}) -> "
        f"{'ok' if ok else 'DEGRADED'}")
    return ok


def install():
    unit = f"""[Unit]
Description=Mullvad autotune watchdog
After=mullvad-daemon.service
[Service]
ExecStart=/usr/bin/python3 -u {os.path.abspath(__file__)} --watch
User={os.environ.get('SUDO_USER', 'root')}
Restart=always
RestartSec=60
[Install]
WantedBy=multi-user.target
"""
    open("/etc/systemd/system/mullvad-autotune.service", "w").write(unit)
    print(run(["systemctl", "daemon-reload"]) + run(["systemctl", "enable", "--now", "mullvad-autotune"]))
    log("installed: journalctl -u mullvad-autotune -f")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--budget", type=int, default=35, help="max minutes for one tune (default 35)")
    p.add_argument("--min-mbps", type=float, default=2.0)
    p.add_argument("--watch", action="store_true", help="after tuning, re-check every --interval min")
    p.add_argument("--interval", type=int, default=10)
    p.add_argument("--install", action="store_true", help="install --watch as a systemd service (sudo)")
    a = p.parse_args()
    if a.install:
        return install()
    if not a.watch:
        return tune(a)
    tune(a)
    last = time.time()
    while True:
        time.sleep(a.interval * 60)
        degraded = not (mv("status").startswith("Connected") and healthy(a))
        if degraded and time.time() - last > 900:  # at most one retune per 15 min
            tune(a)
            last = time.time()


if __name__ == "__main__":
    sys.exit(main())
