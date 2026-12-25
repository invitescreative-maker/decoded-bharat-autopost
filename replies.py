"""
Comment keyword -> one private DM with the link, then a short public reply. Runs inside the cloud runner.
Settings: campaigns.json (nothing is sent unless "enabled": true). Meta allows ONE private reply per comment,
within 7 days of the comment. This repo is public: never log or store usernames or comment text.
Followers-only campaigns have "gate_dm": the first DM asks the person to follow and reply DONE. Instagram reveals
"follows us" only after the person has messaged, so the kit ("dm") goes out when that check says yes.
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


def campaigns(st):
    """Campaigns with "job_id" (made before the reel is live) get their media_id and start time once that job has posted."""
    out = []
    for c in load(CAMPAIGNS, []):
        if c.get("enabled") and not c.get("media_id") and c.get("job_id"):
            links = st.setdefault("linked", {})
            job = load(ROOT / "jobs" / f"{c['job_id']}.json", {})
            if c["job_id"] not in links and job.get("status") == "posted" and job.get("link"):
                try:
                    for m in poster.api("GET", f"{poster.IG_USER}/media", params={"fields": "id,permalink,timestamp", "limit": 25}).get("data", []):
                        if m["permalink"].rstrip("/") == job["link"].rstrip("/"):
                            links[c["job_id"]] = {"media_id": m["id"], "since": when(m["timestamp"]).isoformat()}
                            DONE.write_text(json.dumps(st, indent=1), encoding="utf-8")
                except Exception as e:
                    poster.log(f"could not link campaign yet: {why(e)}")
            if c["job_id"] not in links:
                continue
            c = {**c, **links[c["job_id"]]}
        out.append(c)
    return out


def comments(media_id):
    out, after = [], None
    for _ in range(10):
        r = poster.api("GET", f"{media_id}/comments", params={"fields": "id,text,timestamp,from", "limit": 50, **({"after": after} if after else {})})
        out += r.get("data", [])
        after = r.get("paging", {}).get("cursors", {}).get("after") if r.get("paging", {}).get("next") else None
        if not after:
            break
    return out


READY = re.compile(r"(?<!\w)(done|dne|kit|follow\w*|ho ?gaya|kar ?diya|kar ?liya|haa?n|yes|ok(ay)?)(?!\w)|डन|हो गया|कर दिया|कर लिया|हाँ|हां", re.I)
WINDOW = timedelta(hours=23)                                                # Meta: we may answer within 24 h of their message


def when(ts):
    return datetime.fromisoformat(ts.replace("+0000", "+00:00"))


def why(e):
    return str(e) if isinstance(e, RuntimeError) else type(e).__name__       # network errors can carry the token in the URL


def dm(user_id, text):
    poster.api("POST", f"{poster.IG_USER}/messages", json={"recipient": {"id": user_id}, "message": {"text": text}})


def answer_waiting(st, save, now):
    """People who got the gate DM: once they reply, check the follow and send the kit or one gentle reminder."""
    waiting = st.setdefault("waiting", {})
    for k in [k for k, w in waiting.items() if now - datetime.fromisoformat(w["at"]) > timedelta(days=7)]:
        del waiting[k]; save()
    if not waiting:
        return 0
    camps = {c["media_id"]: c for c in campaigns(st) if c.get("enabled") and c.get("gate_dm")}
    oldest = min(datetime.fromisoformat(w["at"]) for w in waiting.values())
    chats, after = [], None
    for _ in range(5):
        r = poster.api("GET", f"{poster.IG_USER}/conversations", params={"platform": "instagram", "limit": 25,
                       "fields": "updated_time,messages.limit(10){id,from,created_time,message}", **({"after": after} if after else {})})
        chats += r.get("data", [])
        page = r.get("paging", {})
        after = page.get("cursors", {}).get("after") if page.get("next") else None
        if not after or when(chats[-1]["updated_time"]) < oldest:
            break
    kits = 0
    for chat in chats:
        theirs = [m for m in chat.get("messages", {}).get("data", []) if (m.get("from") or {}).get("id") not in (None, poster.IG_USER)]
        if not theirs:
            continue
        uid = theirs[0]["from"]["id"]
        for key in [k for k in waiting if k.split(":")[1] == person(uid)]:
            w, c = waiting[key], camps.get(key.split(":")[0])
            fresh = [m for m in theirs if when(m["created_time"]) > datetime.fromisoformat(w["at"]) and now - when(m["created_time"]) < WINDOW
                     and READY.search(m.get("message") or "")]
            if not c or not fresh:
                continue
            last = person(max(fresh, key=lambda m: m["created_time"])["id"])
            if last == w.get("answered"):
                continue
            try:
                follows = poster.api("GET", uid, params={"fields": "is_user_follow_business"}).get("is_user_follow_business")
                if follows is None:
                    raise RuntimeError("Instagram did not say whether this person follows")
            except Exception as e:                                         # never guess: tell the owner once, keep trying
                if not w.get("alerted"):
                    w["alerted"] = True; save()
                    poster.say(f"⚠️ Follow check failed for someone who replied on {c['name']}. Please check your Instagram inbox and send the kit by hand if they follow.\n{why(e)}")
                poster.log("follow check failed")
                continue
            w["answered"] = last                                           # claim first: never answer one message twice
            if follows:
                del waiting[key]
            elif w.get("reminders", 0) >= 3:
                save(); continue
            else:
                w["reminders"] = w.get("reminders", 0) + 1
            save()
            try:
                dm(uid, c["dm"] if follows else c["not_following_dm"])
                kits += bool(follows)
            except Exception as e:
                poster.say(f"⚠️ {'Kit' if follows else 'Follow reminder'} DM failed on {c['name']}. Please answer in your Instagram inbox.\n{why(e)}")
                poster.log("follow-up dm failed")
    return kits


def run(dry=False, now=None):
    now = now or datetime.now(timezone.utc)
    st = load(DONE, {"comments": [], "people": {}, "alerted": []})
    save = lambda: DONE.write_text(json.dumps(st, indent=1), encoding="utf-8")
    sent = 0
    if not dry:
        try:
            poster.log(f"kits sent to followers: {answer_waiting(st, save, now)}")
        except Exception as e:
            poster.log(f"inbox check failed: {why(e)}")
    for c in campaigns(st):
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
                r = poster.api("POST", f"{poster.IG_USER}/messages", json={"recipient": {"comment_id": cm["id"]}, "message": {"text": c.get("gate_dm") or c["dm"]}})
            except Exception as e:                                         # tell the owner once per post; send no public "sent" reply
                if c["media_id"] not in st["alerted"]:
                    st["alerted"].append(c["media_id"])
                    poster.say(f"⚠️ Auto-DM failed on {c['name']}. Reply by hand for now.\n{e}")
                st["comments"].remove(cm["id"])                            # Meta allows one per comment, so a retry cannot double-send
                st.setdefault("paused", {})[c["media_id"]] = now.timestamp()
                save()
                poster.log("dm failed")
                break
            st["people"][who] = now.strftime("%Y-%m-%d")
            if c.get("gate_dm"):
                st.setdefault("waiting", {})[f"{c['media_id']}:{person(r.get('recipient_id') or uid)}"] = {"at": now.isoformat(timespec="seconds")}
            save()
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
