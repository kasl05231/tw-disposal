"""Send the daily "site updated" push to every phone in the PUSH_CONFIG secret.

PUSH_CONFIG: one code per line, each copied from the site's 更新通知 card:
  {"sub": <push subscription>, "key": <phone's private key, base64url>, "pub": <public key>}
Sends once per trading day, only after the live site shows the new data.
Run with --test to send now (used to check the setup)."""
import datetime as dt
import json
import os
import sys
import time

import requests
from py_vapid import Vapid02
from pywebpush import WebPushException, webpush

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = "https://kasl05231.github.io/tw-disposal/docs/"
SENT = os.path.join(ROOT, "data", "notified.json")
WEEK = "一二三四五六日"


def configs():
    raw = os.environ.get("PUSH_CONFIG", "").strip()
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            c = json.loads(line)
            assert c["sub"]["endpoint"] and c["key"]
            out.append(c)
        except (ValueError, KeyError, TypeError, AssertionError):
            print(f"!! PUSH_CONFIG line is not a valid code (starts {line[:30]!r}); copy it again from the site")
    return out


def message(d):
    day = dt.datetime.strptime(d["twse"]["date"], "%Y%m%d")
    names = [x["name"] or x["code"] for m in ("twse", "tpex") for x in d[m]["now"] if x["n"] == 1]
    body = "差 1 次：" + ("、".join(names[:8]) + (f" 等 {len(names)} 檔" if len(names) > 8 else "") if names else "無")
    return {"title": f"處置預測已更新 {day.month}/{day.day}（{WEEK[day.weekday()]}）", "body": body, "url": SITE}


def wait_for_site(d, minutes=8):
    """GitHub Pages needs a minute or two to publish; don't notify before the phone can see it."""
    end = time.time() + minutes * 60
    while time.time() < end:
        try:
            live = requests.get(SITE + "data.json", params={"t": int(time.time())}, timeout=20).json()
            if live.get("generated") == d.get("generated"):
                return True
        except (requests.RequestException, ValueError):
            pass
        time.sleep(20)
    print(f"!! live site still shows older data after {minutes} min; sending anyway")
    return False


def send(c, msg):
    vapid = Vapid02.from_raw(c["key"].encode())  # RFC 8292 "vapid t=..., k=..." header (Apple needs it)
    try:
        webpush(c["sub"], json.dumps(msg, ensure_ascii=False), vapid_private_key=vapid,
                vapid_claims={"sub": "https://kasl05231.github.io", "exp": int(time.time()) + 3600},
                ttl=12 * 3600)  # Apple wants a short token life
        return "ok"
    except WebPushException as e:
        code = getattr(e.response, "status_code", None)
        if code in (404, 410):
            return "expired: open the site from the home screen, tap 重設, put the new code in PUSH_CONFIG"
        return f"error {code}: {e}"


def main():
    test = "--test" in sys.argv
    with open(os.path.join(ROOT, "docs", "data.json"), encoding="utf-8") as f:
        d = json.load(f)
    date = d["twse"]["date"]
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y%m%d")
    last = (json.load(open(SENT)) if os.path.exists(SENT) else {}).get("date")
    if not test and (date != today or last == date):
        print(f"notify: skip (data {date}, today {today}, last sent {last})")
        return 0
    cs = configs()
    if not cs:
        print("notify: no PUSH_CONFIG secret yet, nothing sent")
        return 0
    wait_for_site(d, 1 if test else 8)
    msg = message(d)
    if test:
        msg["title"] = "測試：" + msg["title"]
    res = [send(c, msg) for c in cs]
    for i, r in enumerate(res, 1):
        print(f"notify phone {i}: {r}")
    print(f"notify: {msg['title']} | {msg['body']}")
    if not test and "ok" in res:
        with open(SENT, "w", encoding="utf-8") as f:
            json.dump({"date": date}, f)
    return 0 if "ok" in res else 1  # every phone failed -> job fails -> email


if __name__ == "__main__":
    sys.exit(main())
