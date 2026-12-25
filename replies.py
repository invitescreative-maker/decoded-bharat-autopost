"""
Comment keyword -> one private DM with the link, then a short public reply. Runs inside the cloud runner.
Settings: campaigns.json (nothing is sent unless "enabled": true). Meta allows ONE private reply per comment,
within 7 days of the comment. This repo is public: never log or store usernames or comment text.
  python replies.py --dry-run     # count what would be sent
"""
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import poster

ROOT = Path(__file__).resolve().parent
CAMPAIGNS, DONE = ROOT / "campaigns.json", ROOT / "replies_state.json"
MAX_PER_RUN = 25


def load(p, default):
    return json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else default


def person(user_id):
    """Keyed one-way code, so 'one DM per person per post' works without storing who they are."""
    return hmac.new(os.environ["TELEGRAM_BOT_TOKEN"].encode(), str(user_id).encode(), hashlib.sha256).hexdigest()[:16]


def wants(text, keyword):
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text or "", re.I) is not None


def active(c, now):
    start = datetime.fromisoformat(c["since"])
    return c.get("enabled") and c.get("media_id") and start <= now <= start + timedelta(days=c.get("days", 30))


def comments(media_id):
    out, after = [], None
    for _ in range(10):
        r = poster.api("GET", f"{media_id}/comments", params={"fields": "id,text,timestamp,from", "limit": 50, **({"after": after} if after else {})})
        out += r.get("data", [])
        after = r.get("paging", {}).get("cursors", {}).get("after") if r.get("paging", {}).get("next") else None
        if not after:
            break
    return out


def run(dry=False, now=None):
    now = now or datetime.now(timezone.utc)
    st = load(DONE, {"comments": [], "people": {}, "alerted": []})
    save = lambda: DONE.write_text(json.dumps(st, indent=1), encoding="utf-8")
    sent = 0
    for c in load(CAMPAIGNS, []):
        if not active(c, now):
            continue
        if not dry and now.timestamp() - st.get("paused", {}).get(c["media_id"], 0) < 3 * 3600:
            continue                                                       # a DM failed recently: wait before retrying
        for cm in comments(c["media_id"]):
            uid = (cm.get("from") or {}).get("id")
            age = now - datetime.fromisoformat(cm["timestamp"].replace("+0000", "+00:00"))
            if cm["id"] in st["comments"] or not uid or uid == poster.IG_USER or age > timedelta(days=6, hours=20) or not wants(cm.get("text"), c["keyword"]):
                continue
            who = f"{c['media_id']}:{person(uid)}"
            if dry:
                sent += 1
                continue
            if sent >= MAX_PER_RUN:
                break
            st["comments"].append(cm["id"]); save()                      # claim first: never message twice
            if who in st["people"]:
                continue
            try:
                poster.api("POST", f"{poster.IG_USER}/messages", json={"recipient": {"comment_id": cm["id"]}, "message": {"text": c["dm"]}})
            except Exception as e:                                         # tell the owner once per post; send no public "sent" reply
                if c["media_id"] not in st["alerted"]:
                    st["alerted"].append(c["media_id"])
                    poster.say(f"⚠️ Auto-DM failed on {c['name']}. Reply by hand for now.\n{e}")
                st["comments"].remove(cm["id"])                            # Meta allows one per comment, so a retry cannot double-send
                st.setdefault("paused", {})[c["media_id"]] = now.timestamp()
                save()
                poster.log("dm failed")
                break
            st["people"][who] = now.strftime("%Y-%m-%d"); save()
            sent += 1
            try:
                texts = c["public_replies"]
                poster.api("POST", f"{cm['id']}/replies", data={"message": texts[sent % len(texts)]})
            except Exception as e:
                poster.log(f"public reply failed: {e}")
    poster.log(f"auto-reply: {sent} {'would be sent' if dry else 'sent'}")
    return sent


if __name__ == "__main__":
    run("--dry-run" in sys.argv)
