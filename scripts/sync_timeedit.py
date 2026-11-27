"""Copy the TimeEdit timetables and Google Calendars into the calendar's Firestore database.

Runs daily from GitHub Actions.

The TimeEdit links are pasted in the app ("TimeEdit koppelen") and stored in
Firestore at settings/timeedit. The repository secrets TIMEEDIT_URL and
TIMEEDIT_URL_HELEN are only used as a fallback when no link is set in the app.
FIREBASE_SERVICE_ACCOUNT (the service-account key JSON) is always required.

Google Calendars are linked in the app too (settings/timeedit, fields gcal_ewoud /
gcal_helen = one or more "secret addresses in iCal format", one per line; a Todoist
calendar feed may be among them and becomes tasks). Anything already in the app for
that person is skipped, so nothing shows twice. Their events become
items/gc-<person>-<id>, read-only in the app, from 30 days ago up to a year ahead.
  FIREBASE_SERVICE_ACCOUNT   the full JSON of a Firebase service-account key

Each class becomes the document items/te-<id>, labelled for Ewoud, Helen, or both
when the same class is in both timetables. Classes that disappear from the
feed are removed (future ones only). Items people added themselves are never touched.
"""
import json
import os
import re
import sys
import urllib.request
from urllib.parse import urlparse, unquote
import base64
from datetime import date, datetime
from zoneinfo import ZoneInfo

import hashlib
import unicodedata
import subprocess
from datetime import timedelta

import firebase_admin
from firebase_admin import credentials, firestore
from icalendar import Calendar

TZ = ZoneInfo("Europe/Brussels")


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "calendar-sync"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def valid_link(url):
    """Only real TimeEdit .ics links over https are fetched."""
    try:
        u = urlparse(url.strip())
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and (host == "timeedit.net" or host.endswith(".timeedit.net")) and u.path.endswith(".ics")


def split_links(value):
    """The Google field holds one or more links, one per line (webcal:// is read as https://)."""
    out = []
    for u in re.split(r"[\s,]+", value or ""):
        u = re.sub(r"^webcal://", "https://", u.strip(), flags=re.I)
        if u and u not in out:
            out.append(u)
    return out


def is_todoist(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "todoist.com" or host.endswith(".todoist.com")


def valid_gcal(url):
    """Only Google Calendar iCal links or a Todoist calendar feed, over https, are fetched."""
    try:
        u = urlparse(url.strip())
    except ValueError:
        return False
    if u.scheme != "https":
        return False
    if is_todoist(url):
        return True
    return (u.hostname or "").lower() == "calendar.google.com" and "/calendar/ical/" in u.path and u.path.endswith(".ics")


def expander():
    """recurring-ical-events expands weekly/monthly Google events; installed on first use."""
    try:
        import recurring_ical_events
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "recurring-ical-events==2.2.3"])
        import recurring_ical_events
    return recurring_ical_events


def gcal_id(url):
    """The calendar's id (e.g. name@gmail.com) from its secret iCal link, or ''."""
    m = re.match(r"/calendar/ical/([^/]+)/", urlparse(url).path)
    return unquote(m.group(1)) if m else ""


def gcal_link(ev, uid, cal_id, repeating=False):
    """A link that opens this event in Google Calendar's edit screen, or '' if unknown."""
    if not cal_id or not uid.endswith("@google.com"):
        return ""
    eid = uid[: -len("@google.com")]
    if repeating or ev.get("RRULE") or ev.get("RECURRENCE-ID"):
        # One occurrence of a repeating event: id_YYYYMMDDTHHMMSSZ (UTC), or id_YYYYMMDD all day.
        rid = ev.decoded("RECURRENCE-ID") if ev.get("RECURRENCE-ID") else ev.decoded("DTSTART")
        if isinstance(rid, datetime):
            if rid.tzinfo is None:
                rid = rid.replace(tzinfo=TZ)
            eid += "_" + rid.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
        else:
            eid += "_" + rid.strftime("%Y%m%d")
    code = base64.urlsafe_b64encode(f"{eid} {cal_id}".encode()).decode().rstrip("=")
    return "https://calendar.google.com/calendar/r/eventedit/" + code


def parse_gcal(raw, who, today=None, kind="event", cal_id=""):
    """Expand a Google Calendar (or Todoist) feed into day items for one person."""
    rie = expander()
    cal = Calendar.from_ical(raw)
    today = today or datetime.now(TZ).date()
    start, end = today - timedelta(days=30), today + timedelta(days=366)
    out = {}
    repeating = {str(c.get("UID", "")) for c in cal.walk("VEVENT") if c.get("RRULE") or c.get("RDATE")}
    for ev in rie.of(cal).between(start, end):
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        uid = str(ev.get("UID", ""))
        dts = ev.decoded("DTSTART")
        dte = ev.decoded("DTEND") if ev.get("DTEND") else None
        title = str(ev.get("SUMMARY", "")).strip() or "(geen titel)"
        loc = re.sub(r"\s+", " ", str(ev.get("LOCATION", ""))).strip()
        desc = re.sub(r"\s+", " ", str(ev.get("DESCRIPTION", ""))).strip()[:300]
        base = {"type": kind, "who": who, "title": title, "location": loc, "notes": desc, "source": "gcal"}
        link = gcal_link(ev, uid, cal_id, uid in repeating) if kind == "event" else ""
        if link:
            base["link"] = link
        if isinstance(dts, datetime):
            d, st = to_local(dts)
            en = ""
            if isinstance(dte, datetime):
                ed, en = to_local(dte)
                if ed != d:
                    en = "23:59"   # runs past midnight: show until the end of the first day
            days = [(d, st, en)]
        else:
            last = (dte - timedelta(days=1)) if isinstance(dte, date) and not isinstance(dte, datetime) else dts
            days, cur = [], dts
            while cur <= last and len(days) < 31:
                days.append((cur.isoformat(), "", ""))
                cur += timedelta(days=1)
        for d, st, en in days:
            key = hashlib.sha1(f"{uid}|{d}|{st}".encode()).hexdigest()[:16]
            item = dict(base, date=d, start=st, end=en)
            if kind == "task":
                item["done"] = False
            out[f"gc-{who}-{key}"] = item
    return out


def norm(title):
    """Lower-case, no accents, no punctuation and no filler words, for comparing titles."""
    t = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", " ", t)
    t = re.sub(r"\b(verjaardag|jarig|examen|les|herinnering)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def same_title(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 5 and f" {short} " in f" {long_} "


def on_day(item, day):
    """Does an item from the app show on this day (one-off, weekly or yearly)?"""
    d = item.get("date") or ""
    if not d:
        return False
    if item.get("type") in ("birthday", "anniversary"):
        return d[5:] == day[5:]
    if item.get("repeat") == "weekly":
        if day < d or (item.get("until") and day > item["until"]):
            return False
        return (date.fromisoformat(day) - date.fromisoformat(d)).days % 7 == 0
    return d == day


def is_duplicate(ev, others):
    """Same title on the same day, and the same start time (or one of them has none)."""
    t = norm(ev["title"])
    for o in others:
        if not on_day(o, ev["date"]) or not same_title(t, o["_n"]):
            continue
        a, b = ev.get("start") or "", o.get("start") or ""
        if not a or not b or a == b:
            return True
    return False


def sync_gcal(db, col, in_app, today):
    """Sync each person's Google Calendars and Todoist feed. A broken feed never wipes anything.

    Nothing is shown twice: an event that is already in the app for that person (added by
    hand, via the inbox, or from TimeEdit) is skipped, and the same event in two linked
    calendars is kept once.
    """
    everything = [dict(d.to_dict(), _id=d.id) for d in col.stream()]
    for who in ("ewoud", "helen"):
        links = split_links(in_app.get("gcal_" + who))
        prefix = f"gc-{who}-"
        existing = {i["_id"]: {k: v for k, v in i.items() if k != "_id"} for i in everything if i["_id"].startswith(prefix)}
        bad = [u for u in links if not valid_gcal(u)]
        if bad:
            print(f"Google Agenda {who}: {len(bad)} link(s) are not Google Calendar/Todoist links, skipping those")
            links = [u for u in links if u not in bad]
        feed, broken = {}, False
        for n_link, url in enumerate(links, 1):
            try:
                part = parse_gcal(fetch(url), who, kind="task" if is_todoist(url) else "event", cal_id=gcal_id(url))
            except Exception as e:
                print(f"Google Agenda {who}, link {n_link}: could not read it ({e.__class__.__name__}); nothing changed")
                broken = True
                break
            print(f"Google Agenda {who}, link {n_link}: {len(part)} items")
            for k, v in part.items():
                feed.setdefault(k, v)
        if broken:
            continue

        # Drop doubles: items already in the app for this person, and repeats across calendars.
        others = [dict(i, _n=norm(i.get("title", ""))) for i in everything
                  if i.get("source") != "gcal" and i.get("who") in (who, "both")]
        kept, seen, skipped = {}, set(), 0
        for doc_id, ev in sorted(feed.items(), key=lambda kv: (kv[1]["type"] != "event", kv[0])):
            sig = (norm(ev["title"]), ev["date"], ev.get("start") or "")
            if sig in seen or is_duplicate(ev, others):
                skipped += 1
                continue
            seen.add(sig)
            kept[doc_id] = ev
        feed = kept

        batch, n, added, updated, removed = db.batch(), 0, 0, 0, 0
        for doc_id, body in feed.items():
            old = existing.get(doc_id)
            if old == body:
                continue
            batch.set(col.document(doc_id), body)
            n += 1
            if old is None:
                added += 1
            else:
                updated += 1
            if n >= 400:
                batch.commit()
                batch, n = db.batch(), 0
        for doc_id, old in existing.items():
            if doc_id not in feed and old.get("date", "") >= today:
                batch.delete(col.document(doc_id))
                n += 1
                removed += 1
                if n >= 400:
                    batch.commit()
                    batch, n = db.batch(), 0
        if n:
            batch.commit()
        if links or removed:
            print(f"Google Agenda {who}: {len(feed)} items, {skipped} doubles skipped, {added} added, {updated} updated, {removed} removed.")


def clean_title(summary):
    first = summary.split(",")[0].strip()
    first = re.sub(r"^[A-Z0-9\-]+/", "", first)  # drop course-code prefix like "PBA-BM/"
    return first or summary.strip()


def clean_location(loc):
    loc = (loc or "").strip()
    loc = re.sub(r"\.\s*Campus:\s*", ", Campus ", loc)
    loc = re.sub(r"\s+", " ", loc)
    return loc.strip(" ,.")


def to_local(v):
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=TZ)
        v = v.astimezone(TZ)
        return v.strftime("%Y-%m-%d"), v.strftime("%H:%M")
    if isinstance(v, date):
        return v.isoformat(), ""
    raise ValueError(f"unexpected date value {v!r}")


def parse(raw, who="both"):
    cal = Calendar.from_ical(raw)
    out = {}
    for ev in cal.walk("VEVENT"):
        uid = str(ev.get("UID", "")).strip()
        if not uid:
            continue
        key = re.split(r"[-@]", uid)[0] or re.sub(r"[^A-Za-z0-9]", "", uid)[:40]
        d, start = to_local(ev.decoded("DTSTART"))
        _, end = to_local(ev.decoded("DTEND")) if ev.get("DTEND") else (d, "")
        summary = str(ev.get("SUMMARY", "")).strip()
        notes = ""
        desc = str(ev.get("DESCRIPTION", ""))
        if "niet verplicht" in desc.lower() or "not required" in desc.lower():
            notes = "Optional"
        out["te-" + key] = {
            "type": "event",
            "who": who,
            "title": clean_title(summary),
            "date": d,
            "start": start,
            "end": end,
            "location": clean_location(str(ev.get("LOCATION", ""))),
            "notes": notes,
            "color": "teal",
            "source": "timeedit",
        }
    return out


def main():
    sa = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not sa:
        sys.exit("The FIREBASE_SERVICE_ACCOUNT secret is required")
    firebase_admin.initialize_app(credentials.Certificate(json.loads(sa)))
    db = firestore.client()
    col = db.collection("items")

    # Links set in the app win; the repository secrets are a fallback.
    snap = db.document("settings/timeedit").get()
    in_app = snap.to_dict() if snap.exists else {}
    feeds = []
    for who, secret in (("ewoud", "TIMEEDIT_URL"), ("helen", "TIMEEDIT_URL_HELEN")):
        url = (in_app.get(who) or "").strip() if who in in_app else os.environ.get(secret, "").strip()
        if not url:
            continue
        if not valid_link(url):
            print(f"{who}: link is not a TimeEdit .ics link, skipping it")
            continue
        feeds.append((who, url))
    if not feeds:
        print("No TimeEdit link is set; only Google Calendars are synced.")
        sync_gcal(db, col, in_app, datetime.now(TZ).date().isoformat())
        return

    # Fetch every feed first; if any fails, the script stops before changing anything.
    feed = {}
    for who, url in feeds:
        part = parse(fetch(url), who)
        if not part:
            sys.exit(f"The TimeEdit feed for {who} had no classes; changing nothing to be safe.")
        print(f"{who}: {len(part)} classes")
        for doc_id, body in part.items():
            if doc_id in feed and feed[doc_id]["who"] != who:
                feed[doc_id]["who"] = "both"   # same class in both timetables
            else:
                feed[doc_id] = body

    existing = {
        doc.id: doc.to_dict()
        for doc in col.where("source", "==", "timeedit").stream()
    }
    today = datetime.now(TZ).date().isoformat()

    added = updated = removed = 0
    batch, n = db.batch(), 0

    def commit_if_full():
        nonlocal batch, n
        if n >= 400:
            batch.commit()
            batch, n = db.batch(), 0

    for doc_id, body in feed.items():
        old = existing.get(doc_id)
        if old == body:
            continue
        batch.set(col.document(doc_id), body)
        n += 1
        if old is None:
            added += 1
        else:
            updated += 1
        commit_if_full()

    for doc_id, old in existing.items():
        if doc_id not in feed and old.get("date", "") >= today:
            batch.delete(col.document(doc_id))
            n += 1
            removed += 1
            commit_if_full()

    if n:
        batch.commit()
    print(f"TimeEdit sync: {len(feed)} classes in feed, {added} added, {updated} updated, {removed} removed.")
    sync_gcal(db, col, in_app, today)


if __name__ == "__main__":
    main()
