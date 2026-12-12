# mullvad-google-best

Two small macOS/Linux scripts for Mullvad VPN users in regions where Google
(Gemini) or Claude say "not supported in your country".

## `mullvad_google_best.py` — find the best relay

Pings every active Mullvad WireGuard relay, then connects to the best
candidates and measures each one:

| Metric   | How |
|----------|-----|
| Claude   | median time of `api.anthropic.com/v1/models` (401 = reachable, 403 = region blocked) |
| Download | Mbps from a 10 MB Cloudflare download |
| Google   | median HTTPS time to `www.google.com/generate_204` |
| Captcha  | Google Search answers with `/sorry/` or 429 = IP flagged |
| Geo      | the country YouTube (Google's geo database) puts you in |
| Gemini   | exact "User location is not supported" check, only with `GEMINI_API_KEY` |

Passing relays are ranked by the rank-sum of Claude latency, download speed and
Google latency. It prints the top 3 countries and connects to the best relay.
On Ctrl-C or if nothing passes, it restores your original relay.

```bash
./mullvad_google_best.py                    # 15 candidates, all countries
./mullvad_google_best.py -n 20 -c de nl ch  # only these countries
./mullvad_google_best.py --no-switch        # test only
```

Note: phase 1 pings go through your current tunnel, so they are relative.

## `google_leak_check.py` — can Google see your real country?

Checks exit IP, IPv6, DNS (the resolver and ECS subnet Google's DNS sees),
Google's geo, Google's captcha flag, Gemini API (with a key), Claude API region
block and the system timezone.

```bash
./google_leak_check.py --home ir   # your real country code
```

Exit code: `0` no leak, `1` leak, `2` inconclusive.

It cannot check browser-only leaks: WebRTC, browser language, or your Google
account's country (see "Country version" at https://policies.google.com/terms).

## Requirements

- Mullvad app with the `mullvad` CLI, logged in
- `python3` (3.9+), `curl`, `fping`, `dig`
- Optional: `GEMINI_API_KEY` or `GOOGLE_API_KEY` for the exact Gemini check

## License

MIT

## Autotune (gateway box)

`mullvad_autotune.py` runs on the box that runs the Mullvad app (for example a VM with a
SOCKS5 proxy on `:1080`). It measures everything through the tunnel, ranks the obfuscation
modes (LWO, Udp2Tcp, Shadowsocks) and relays, and connects the best one.

```bash
python3 mullvad_autotune.py              # tune once, connect the winner
python3 mullvad_autotune.py --watch      # tune, then re-check every 10 min and retune when slow
sudo python3 mullvad_autotune.py --install   # install --watch as a systemd service
```
