#!/usr/bin/env python3
"""Erebus mail checker - API client (Premium Unlimited). Only the standard library is needed.

Setup:   export EREBUS_API_KEY="ek_..."      (the key from the bot: /api -> Create API Key)
         export EREBUS_API_URL="https://your-bot.onrender.com"

Usage:   python api_client.py john                      one name  (a name without @ means @hi2.in)
         python api_client.py john jane@telegmail.com   many
         python api_client.py -f names.txt -o out.csv   from a file (one per line), save as CSV
         python api_client.py --me                      plan and API usage
"""
import argparse, csv, json, os, sys, time, urllib.request, urllib.error

BASE = os.getenv("EREBUS_API_URL", "https://dihhosttestbot01.onrender.com/api/v1/check").rstrip("/")
KEY = os.getenv("EREBUS_API_KEY", "ek_b67c6479b4bf1885cc161a0c50e107f53a0ea6a9")
BATCH = 50          # the server's default maximum per request


def call(path, payload=None, retries=6):
    """One API call. Waits and retries by itself when the server says 'slow down' (429) or 'busy' (503)."""
    data = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(retries + 1):
        req = urllib.request.Request(BASE + path, data=data, method="POST" if data else "GET",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json",
                                              "User-Agent": "erebus-api-client/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try: body = json.load(e)
            except Exception: body = {"ok": False, "error": "http_%d" % e.code, "message": str(e)}
            if e.code in (429, 503) and attempt < retries:
                time.sleep(float(body.get("retry_after") or e.headers.get("Retry-After") or 2)); continue
            return body
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < retries: time.sleep(2 * (attempt + 1)); continue
            return {"ok": False, "error": "network", "message": str(e)}
    return {"ok": False, "error": "failed", "message": "Too many retries."}


def check_many(emails, batch=BATCH):
    """Yield (email, status) for every address. status: available | taken | unknown | invalid."""
    seen, items = set(), []
    for e in emails:
        e = e.strip()
        if e and e.lower() not in seen: seen.add(e.lower()); items.append(e)
    for i in range(0, len(items), batch):
        chunk = items[i:i + batch]
        r = call("/api/v1/check", {"emails": chunk})
        if not r.get("ok"):
            sys.exit("API error: %s - %s" % (r.get("error"), r.get("message")))
        for x in r["results"]:
            yield x["email"], x["status"]


def check_one(email):
    return next(check_many([email]))[1]


def main():
    ap = argparse.ArgumentParser(description="Erebus mail checker API client")
    ap.add_argument("emails", nargs="*", help="usernames or full addresses")
    ap.add_argument("-f", "--file", help="text file, one name per line")
    ap.add_argument("-o", "--out", help="save results as CSV")
    ap.add_argument("--me", action="store_true", help="show plan and usage")
    a = ap.parse_args()
    if not KEY: sys.exit("Set EREBUS_API_KEY first (get it in the bot with /api).")
    if "YOUR-BOT-URL" in BASE: sys.exit("Set EREBUS_API_URL to your bot's public address.")
    if a.me:
        print(json.dumps(call("/api/v1/me"), indent=2)); return
    names = list(a.emails)
    if a.file:
        with open(a.file, encoding="utf-8") as f: names += [l.strip() for l in f if l.strip()]
    if not names: ap.error("give at least one name, or use -f / --me")
    rows, tally = [], {}
    for email, status in check_many(names):
        rows.append((email, status)); tally[status] = tally.get(status, 0) + 1
        print("%-40s %s" % (email, status))
    print("\n" + "  ".join("%s: %d" % kv for kv in sorted(tally.items())))
    if a.out:
        with open(a.out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f); w.writerow(["email", "status"]); w.writerows(rows)
        print("saved ->", a.out)


if __name__ == "__main__":
    main()