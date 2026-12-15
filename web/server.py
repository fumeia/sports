#!/usr/bin/env python3
# coding: utf-8
"""
server.py — "vb", the phone remote for the ASVZ bot.

A small HTTP service (standard library only) that runs next to the
existing bot on the server and offers what the desktop app (app.py) does:

  Discover   ASVZ's public lesson search, weekly offers, "Sign me up"
  My plan    plan entries, queued sign-ups, free-spot watchers
  Activity   the bot's existing timer on/off, run now, log

It never enrolls by itself and can't see the university login: it runs
as its own user ("vb"), which has no access to the bot folder. Everything
that touches the bot goes through deploy/vb-bot-helper (run via sudo): read
and write the job list (checked), the bot's own "add" / "stop-watch",
start the bot's timer unit, read its log. The helper never hands out the
login file. Enrollment happens exactly as before, in "<scheduler> run",
started by the bot's existing timer.

The bot's scheduler saves the whole job list at the end of every run and
takes no lock, so a job written while a run is going could get lost.
Hence every change is applied only while no run is active (otherwise it
waits, see Pending), and for 15 minutes after a change it is checked
again and repaired if a run that started at the same moment undid it.

Weekly plans (asvz_plan.py, from the desktop app) live in the data dir,
not in the bot folder. New dates are queued by this service, only about
a week ahead (QUEUE_DAYS), so the job list stays as short as when you
added them by hand every Sunday.

Listens on 127.0.0.1 only; Caddy puts HTTPS in front. The page has its
own login (scrypt password hash in the data dir, 30-day session cookie).

    python3 server.py                 run (settings from VB_* env vars)
    python3 server.py set-password    set the page login (asks twice)
"""

import getpass
import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, "static")

BOT_DIR = os.path.abspath(os.environ.get("VB_BOT_DIR", "."))
DATA_DIR = os.path.abspath(os.environ.get("VB_DATA_DIR", "/var/lib/vb"))
HOST = os.environ.get("VB_HOST", "127.0.0.1")
PORT = int(os.environ.get("VB_PORT", "8710"))
SCHEDULER_NAME = os.environ.get("VB_SCHEDULER_SCRIPT", "asvz_scheduler.py")
TIMER_UNIT = os.environ.get("VB_TIMER_UNIT", "asvz-scheduler")   # for display only
HELPER = os.environ.get("VB_HELPER_CMD", "sudo -n /usr/local/sbin/vb-bot-helper").split()
QUEUE_DAYS = int(os.environ.get("VB_QUEUE_DAYS", "8"))
PUBLIC_URL = os.environ.get("VB_PUBLIC_URL") or None   # tap target of notifications
MONITOR_SECONDS = int(os.environ.get("VB_MONITOR_SECONDS", "30"))
# Dev/test only: allow the session cookie over plain http://localhost.
INSECURE_COOKIE = os.environ.get("VB_INSECURE_COOKIE") == "1"

AUTH_FILE = os.path.join(DATA_DIR, "auth.json")
SESSIONS_FILE = os.path.join(DATA_DIR, "sessions.json")
SESSION_DAYS = 30
COOKIE = "vb_session"

SPORTS_TTL = 3600
OFFERS_TTL = 600
LOOP_SECONDS = 15
REPAIR_WINDOW = int(os.environ.get("VB_TEST_REPAIR_WINDOW", 15 * 60))

sys.path.insert(0, HERE)
import asvz_plan as plan  # noqa: E402  (copy of the desktop app's module)
import week  # noqa: E402  (favourites, results, week view, notifications)

# Plan + lock in our data dir; the job list is the bot's own file, read
# and written through the helper (load_schedule/save_schedule below).
plan.PLAN_FILENAME = os.path.join(DATA_DIR, "asvz_plan.json")
plan.SCHEDULE_LOCK = os.path.join(DATA_DIR, ".schedule.lock")
week.setup(DATA_DIR)

_bookable = plan.bookable


def _bookable_soon(lessons, now=None):
    """Like asvz_plan.bookable, but only dates whose enrollment opens
    within QUEUE_DAYS (later dates get queued by a later sync), and none
    in a paused week."""
    horizon = (now or datetime.now().astimezone()) + timedelta(days=QUEUE_DAYS)
    paused = week.PAUSES.load()["weeks"]
    return [l for l in _bookable(lessons, now)
            if (l["oe_from"] or l["start"] - timedelta(days=1)) <= horizon
            and week.week_key(l["start"]) not in paused]


plan.bookable = _bookable_soon

log = logging.getLogger("vb")


# ----------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def write_private(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError):
        return False


def local_iso(naive_iso):
    """Scheduler times are naive local time of this machine (that's what
    enroll() compares against). Send them with an offset, so the page can
    show them in Zurich time whatever the server's time zone is."""
    if not naive_iso:
        return None
    try:
        return datetime.fromisoformat(naive_iso).astimezone().isoformat(timespec="minutes")
    except ValueError:
        return None


class HelperError(Exception):
    pass


def helper(*args, stdin=None, timeout=60):
    """Runs deploy/vb-bot-helper (as root through sudo) and returns its JSON."""
    try:
        r = subprocess.run(HELPER + [str(a) for a in args], capture_output=True, text=True,
                           timeout=timeout, input=stdin,
                           stdin=None if stdin is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise HelperError(f"helper timed out ({args[0]})")
    except OSError as e:
        raise HelperError(f"helper not runnable: {e}")
    try:
        data = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise HelperError(f"helper failed: {(r.stderr or r.stdout).strip()[-500:]}")
    if isinstance(data, dict) and data.get("error"):
        raise HelperError(data["error"])
    return data


def _load_schedule():
    return helper("read")["jobs"]


def _save_schedule(jobs):
    helper("write", stdin=json.dumps({"jobs": jobs}))


plan.load_schedule = _load_schedule
plan.save_schedule = _save_schedule


def timer_status():
    try:
        return helper("timer", "status")
    except HelperError as e:
        return {"active": False, "next": None, "running": False, "error": str(e)}


def kick_scheduler():
    """Process due jobs now (like the desktop app after "Sign me up").
    Starting the unit while it already runs does nothing, so this never
    causes two runs at once."""
    if timer_status().get("active"):
        helper("run-now")


def _boot_time():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime"):
                return int(line.split()[1])
    return 0


def scheduler_runs():
    """[(pid, start_unix_time)] of running "<scheduler> run" processes —
    started by the timer, "Run now", or by hand. (Option 4 of the text
    menu runs inside the menu process and can't be told apart; it's the
    same situation as using the menu while the timer runs.)"""
    found = []
    tick = os.sysconf("SC_CLK_TCK")
    boot = None
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        for i, a in enumerate(args):
            if os.path.basename(a) == SCHEDULER_NAME and "run" in args[i + 1:]:
                try:
                    with open(f"/proc/{pid}/stat") as f:
                        ticks = int(f.read().rsplit(")", 1)[1].split()[19])
                    boot = boot if boot is not None else _boot_time()
                    found.append((int(pid), boot + ticks / tick))
                except (OSError, ValueError, IndexError):
                    found.append((int(pid), 0))
                break
    return found


# ----------------------------------------------------------------------
# changing the job list safely (see module docstring)
# ----------------------------------------------------------------------

WRITE_LOCK = threading.RLock()
PENDING = []      # [(label, fn)] waiting for the running scheduler pass to end
EXPECT = {}       # str(lesson_id) -> {"until", "present", "job"}  (repair window)


def _ids(jobs):
    return {str(j.get("lesson_id")): j for j in jobs}


def _after_change(before, started):
    """Bookkeeping after one of our changes to the job list:
    - drop jobs we just added for a lesson that was already queued
      (e.g. added by number in the text menu — ids there are strings),
    - jobs added while enrollment is already open: set enrollment_start
      to now, because the bot drops non-watch jobs 5 minutes after it,
    - remember what we changed, to repair it if a run undid it."""
    with plan.schedule_lock():
        jobs = plan.load_schedule()
        old = {j["id"] for j in before}
        old_lessons = {str(j.get("lesson_id")) for j in before}
        now = datetime.now()
        keep, changed = [], False
        for j in jobs:
            if j["id"] not in old and str(j.get("lesson_id")) in old_lessons:
                changed = True
                continue
            if (j["id"] not in old and not j.get("watch_free_slot")
                    and datetime.fromisoformat(j["enrollment_start"]) < now):
                j["enrollment_start"] = now.isoformat(timespec="minutes")
                changed = True
            keep.append(j)
        if changed:
            plan.save_schedule(keep)
            jobs = keep
    week.remember_jobs(jobs)
    b, a = _ids(before), _ids(jobs)
    until = time.time() + REPAIR_WINDOW
    for lid in a.keys() - b.keys():
        EXPECT[lid] = {"until": until, "present": True, "job": a[lid]}
    for lid in b.keys() - a.keys():
        EXPECT[lid] = {"until": until, "present": False, "job": b[lid]}
    for lid in a.keys() & b.keys():
        w = bool(a[lid].get("watch_free_slot"))
        if w != bool(b[lid].get("watch_free_slot")):
            EXPECT[lid] = {"until": until, "present": True, "job": a[lid], "watch": w}
    if any(t < started for _, t in scheduler_runs()):
        log.warning("A scheduler run started while we changed the job list — will re-check after it.")


def change_now(fn):
    """Runs fn (which edits the job list through asvz_plan) while no
    scheduler pass is active. Returns fn's result."""
    with WRITE_LOCK:
        before = plan.load_schedule()
        started = time.time()
        result = fn()
        race_first()
        _after_change(before, started)
        return result


# "If full, wait for a spot" jobs: the bot hands them to its watcher at
# run_at (17 min before enrollment opens). The watcher only tells "Ausgebucht"
# from anything else, so before the opening it keeps trying to click (errors
# every 30 s), and once you're in, the same #btnRegister is "Einschreibung
# entfernen": a click signs you out again. So such a date first races the
# opening as a normal job (PRO-MODE); only if that clearly didn't get you a
# place (not signed up / missed) does it get a watch job, which then starts
# right away. Needs the bot's lesson-page check to accept the page before
# the opening (deploy/patch-bot-prestart.sh).
WATCH_AFTER_GIVE_UP = 2 * 3600 * 1000     # gone without a result for this long: drop


def race_first():
    """Turns watch jobs whose enrollment isn't open yet into normal jobs
    and remembers them in week.WATCH_AFTER. Caller holds WRITE_LOCK."""
    now = datetime.now()
    with plan.schedule_lock():
        jobs, moved = plan.load_schedule(), {}
        for j in jobs:
            if j.get("watch_free_slot") and datetime.fromisoformat(j["enrollment_start"]) > now:
                moved[str(j["lesson_id"])] = dict(j)
                j["watch_free_slot"] = False
        if not moved:
            return
        plan.save_schedule(jobs)

    def go(w):
        for lid, j in moved.items():
            w["lessons"][lid] = {"job": j, "seen": int(time.time() * 1000)}
    week.WATCH_AFTER.update(go)
    log.info(f"Wait-if-full dates race the opening first: {', '.join(moved)}")


def forget_watch_after(lesson_ids):
    ids = {str(i) for i in lesson_ids}

    def go(w):
        for lid in ids & w["lessons"].keys():
            del w["lessons"][lid]
    week.WATCH_AFTER.update(go)


def hand_off_watchers():
    """Started while the bot is idle. A remembered date whose race job is
    gone gets its watch job once the bot's log says that race ended without
    a place ("not signed up") or missed (a result logged after we last saw the job queued, i.e. from the
    run that removed it). Signed up, lesson started, or no result: dropped."""
    w = week.WATCH_AFTER.load()["lessons"]
    if not w:
        return 0
    jobs = plan.load_schedule()
    queued = {str(j.get("lesson_id")) for j in jobs}
    hist = week.HISTORY.load()["lessons"]
    now, now_ms = datetime.now(), int(time.time() * 1000)
    seen, drop, start = [], [], []
    for lid, e in w.items():
        h = hist.get(lid, {})
        fresh = h.get("t", 0) > e["seen"]
        if lid in queued:
            seen.append(lid)
        elif datetime.fromisoformat(e["job"]["lesson_start"]) <= now:
            drop.append(lid)
        elif fresh and h.get("status") in ("nospot", "missed"):
            start.append(lid)
        elif (fresh and h.get("status") in ("signed", "watch_ok", "watching")) \
                or now_ms - e["seen"] > WATCH_AFTER_GIVE_UP:
            drop.append(lid)
    if start:
        def add():
            with plan.schedule_lock():
                cur = plan.load_schedule()
                have = {str(j.get("lesson_id")) for j in cur}
                next_id = max((j["id"] for j in cur), default=0) + 1
                stamp = datetime.now().isoformat(timespec="minutes")
                for lid in start:
                    if lid in have:
                        continue
                    j = w[lid]["job"]   # opening time <= now, so race_first() leaves it alone
                    cur.append(dict(j, id=next_id, watch_free_slot=True, run_at=stamp, created_at=stamp,
                                    enrollment_start=min(j["enrollment_start"], stamp)))
                    next_id += 1
                plan.save_schedule(cur)
        change_now(add)
        log.info(f"No place at the opening, now waiting for a free spot: {', '.join(start)}")

    def go(data):
        for lid in seen:
            if lid in data["lessons"]:
                data["lessons"][lid]["seen"] = now_ms
        for lid in drop + start:
            data["lessons"].pop(lid, None)
    week.WATCH_AFTER.update(go)
    return len(start)


def change(label, fn):
    """Apply now if the bot is idle, else queue it. Returns
    (applied, result)."""
    with WRITE_LOCK:
        if not scheduler_runs() and not PENDING:
            return True, change_now(fn)
        PENDING.append((label, fn))
        log.info(f"Bot is busy — queued: {label}")
        return False, None


def repair():
    """Re-apply our recent changes that a scheduler run overwrote."""
    now_ts, now = time.time(), datetime.now()
    for lid in [k for k, e in EXPECT.items() if e["until"] < now_ts]:
        del EXPECT[lid]
    if not EXPECT:
        return
    with plan.schedule_lock():
        jobs = plan.load_schedule()
        have = _ids(jobs)
        changed = False
        for lid, e in EXPECT.items():
            if e["present"] and lid not in have:
                job = e["job"]
                # Gone because it ran (enrolled / handed to a watcher) is fine;
                # only put back what wasn't due yet.
                if datetime.fromisoformat(job["run_at"]) > now + timedelta(minutes=1):
                    job = dict(job, id=max((j["id"] for j in jobs), default=0) + 1)
                    jobs.append(job)
                    e["job"] = job
                    changed = True
                    log.warning(f"Re-added lesson {lid}: a scheduler run had overwritten it.")
            elif e["present"] and "watch" in e and bool(have[lid].get("watch_free_slot")) != e["watch"]:
                have[lid]["watch_free_slot"] = e["watch"]
                changed = True
                log.warning(f"Set wait-if-full for lesson {lid} again: a scheduler run had undone it.")
            elif not e["present"] and lid in have:
                jobs = [j for j in jobs if str(j.get("lesson_id")) != lid]
                changed = True
                log.warning(f"Removed lesson {lid} again: a scheduler run had put it back.")
        if changed:
            plan.save_schedule(jobs)


def sync_due():
    p = plan.load_plan()
    if not any(e.get("weekly") for e in p["entries"]):
        return False
    last = p.get("last_sync")
    return not last or datetime.now() - datetime.fromisoformat(last) >= plan.SYNC_INTERVAL


def background_loop():
    """Every LOOP_SECONDS, while the bot is idle: apply queued changes,
    repair, queue newly published weekly dates (throttled to 30 min
    inside asvz_plan.sync)."""
    while True:
        time.sleep(LOOP_SECONDS)
        try:
            with WRITE_LOCK:
                if scheduler_runs():
                    continue
                repair()
                while PENDING and not scheduler_runs():
                    label, fn = PENDING.pop(0)
                    try:
                        change_now(fn)
                        log.info(f"Applied queued change: {label}")
                    except Exception as e:
                        log.error(f"Queued change failed ({label}): {e}")
                if not scheduler_runs() and sync_due():
                    n = change_now(plan.sync)
                    if n:
                        log.info(f"Weekly plan: queued {n} new date(s).")
                        kick_scheduler()
                if not scheduler_runs():
                    if any(j.get("watch_free_slot") for j in plan.load_schedule()):
                        change_now(lambda: None)      # race_first() runs in there
                    if hand_off_watchers():
                        kick_scheduler()
        except Exception:
            log.exception("Background loop")


def week_result(starred=True):
    data = helper("read")
    entries = plan.load_plan()["entries"]
    return week.build_week(data["jobs"], data["watchers"], entries,
                           starred_lessons() if starred else [], plan.offer_key, pid_alive,
                           planned_lessons(entries))


def monitor_loop():
    """Results + notifications from the bot's log (see week.py)."""
    while True:
        try:
            week.monitor_once(lambda: helper("read"), lambda: helper("log", "400"),
                              runs_from_journal, timer_status, PUBLIC_URL,
                              week_fn=lambda: week_result(starred=False))
        except Exception:
            log.exception("Monitor")
        time.sleep(MONITOR_SECONDS)


def lessons_of(keys):
    """Published lessons of the given courses (offer keys), from the cached ASVZ data."""
    out = []
    for sport_id in {k.split("|", 1)[0] for k in keys}:
        try:
            offers = get_offers(sport_id)
        except Exception as e:
            log.warning(f"Couldn't load sport {sport_id}: {e}")
            continue
        for o in offers:
            if o["key"] in keys:
                out += o["lessons"]
    return out


def starred_lessons():
    return lessons_of(set(week.FAVS.load()["offers"]))


def planned_lessons(entries):
    """All published dates of your weekly courses — most aren't queued yet
    (that happens about a week ahead), but they belong in the week view
    and the calendar."""
    return lessons_of({e["key"] for e in entries if e.get("weekly")})


def health(t=None):
    t = t or timer_status()
    try:
        runs = runs_from_journal(helper("log", "60")["journal"])
    except HelperError:
        runs = []
    last = runs[0] if runs else None
    return {"timer": t.get("active"), "next": t.get("next"), "running": bool(scheduler_runs()),
            "last_run": last["start"] if last else None,
            "last_kind": last["kind"] if last else None,
            "last_label": last["label"] if last else None,
            "late": bool(t.get("active") and last and
                         time.time() * 1000 - last["start"] > week.HEALTH_LATE.total_seconds() * 1000)}


# ----------------------------------------------------------------------
# login
# ----------------------------------------------------------------------

def _scrypt(password, salt, n=2 ** 14, r=8, p=1):
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)


def set_password_interactive():
    os.makedirs(DATA_DIR, exist_ok=True)
    current = load_json(AUTH_FILE, {})
    default = current.get("user") or "me"
    user = input(f"Login name for the page [{default}]: ").strip() or default
    while True:
        pw = getpass.getpass("New password (at least 10 characters): ")
        if len(pw) < 10:
            print("Too short.")
            continue
        if getpass.getpass("Repeat it: ") != pw:
            print("They don't match, try again.")
            continue
        break
    salt = secrets.token_bytes(16)
    write_private(AUTH_FILE, {"user": user, "salt": salt.hex(), "hash": _scrypt(pw, salt).hex(),
                              "n": 2 ** 14, "r": 8, "p": 1})
    # A new password logs out every phone/browser that was signed in.
    write_private(SESSIONS_FILE, {})
    if os.geteuid() == 0:  # run as root: the page (user vb) must still read them
        st = os.stat(DATA_DIR)
        for f in (AUTH_FILE, SESSIONS_FILE):
            os.chown(f, st.st_uid, st.st_gid)
    print(f"Saved. Log in on the page as '{user}'.")


def check_password(user, password):
    a = load_json(AUTH_FILE, None)
    if not a or not a.get("hash"):
        return False
    try:
        got = _scrypt(password, bytes.fromhex(a["salt"]), a.get("n", 2 ** 14),
                      a.get("r", 8), a.get("p", 1))
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(got.hex(), a["hash"]) and hmac.compare_digest(
        user.encode(), a.get("user", "").encode())


class Sessions:
    """Session tokens (only their SHA-256 is stored) with expiry; kept on
    disk so a service restart doesn't log the phone out."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = load_json(SESSIONS_FILE, {})

    @staticmethod
    def _h(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def _save(self):
        try:
            write_private(SESSIONS_FILE, self.data)
        except OSError as e:
            log.warning(f"Could not save sessions: {e}")

    def create(self):
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            self.data = {k: v for k, v in self.data.items() if v > now}
            self.data[self._h(token)] = now + SESSION_DAYS * 86400
            self._save()
        return token

    def valid(self, token):
        if not token:
            return False
        with self.lock:
            exp = self.data.get(self._h(token))
            return bool(exp and exp > time.time())

    def drop(self, token):
        with self.lock:
            if self.data.pop(self._h(token or ""), None):
                self._save()


class Throttle:
    """Slows down password guessing: at most 5 failed logins per address
    and 20 overall per 15 minutes."""
    WINDOW, PER_IP, TOTAL = 900, 5, 20

    def __init__(self):
        self.lock = threading.Lock()
        self.fails = []  # (time, ip)

    def blocked(self, ip):
        with self.lock:
            cutoff = time.time() - self.WINDOW
            self.fails = [(t, i) for t, i in self.fails if t > cutoff]
            return (len(self.fails) >= self.TOTAL
                    or sum(1 for _, i in self.fails if i == ip) >= self.PER_IP)

    def failed(self, ip):
        with self.lock:
            self.fails.append((time.time(), ip))


SESSIONS = Sessions()
THROTTLE = Throttle()


# ----------------------------------------------------------------------
# ASVZ data (cached, like the desktop app's in-memory cache)
# ----------------------------------------------------------------------

_cache = {}
_cache_lock = threading.Lock()


def cached(key, ttl, fetch, force=False):
    with _cache_lock:
        hit = _cache.get(key)
    if hit and not force and time.time() - hit[0] < ttl:
        return hit[1]
    value = fetch()
    with _cache_lock:
        _cache[key] = (time.time(), value)
    return value


def get_offers(sport, force=False):
    if sport == "all":
        return cached("offers:all", OFFERS_TTL, plan.timetable_offers, force)
    return cached(f"offers:{sport}", OFFERS_TTL,
                  lambda: plan.group_offers(plan.fetch_lessons(sport)), force)


def offer_json(o):
    nxt = next(iter(_bookable(o["lessons"])), None)
    now = datetime.now().astimezone()
    upcoming = next((l for l in o["lessons"] if l["start"] > now and not l["cancelled"]), None)
    return {
        "key": o["key"], "sport_id": o["sport_id"], "sport_name": o["sport_name"],
        "title": o["title"], "weekday": o["weekday"], "start": o["start"], "end": o["end"],
        "location": o["location"], "niveau": o["niveau"], "instructor": o["instructor"],
        "partial": bool(o.get("partial")),
        "next": {"start": nxt["start"].isoformat(), "free": nxt["free"], "max": nxt["max"]}
        if nxt else None,
        # the next time it actually takes place (for sorting/grouping by date)
        "upcoming": upcoming["start"].isoformat() if upcoming else None,
    }


def offers_for_keys(sport, keys):
    by_key = {o["key"]: o for o in get_offers(sport)}
    missing = [k for k in keys if k not in by_key]
    if missing:  # cache expired meanwhile and ASVZ changed: reload once
        by_key = {o["key"]: o for o in get_offers(sport, force=True)}
    return [by_key[k] for k in keys if k in by_key]


# ----------------------------------------------------------------------
# plan / schedule / watchers
# ----------------------------------------------------------------------

def plan_state():
    p = plan.load_plan()
    data = helper("read")
    jobs, watchers = data["jobs"], data["watchers"]
    out_jobs = []
    for j in sorted(jobs, key=lambda j: j.get("lesson_start", "")):
        out_jobs.append({
            "id": j["id"], "lesson_id": j.get("lesson_id"),
            "lesson_url": j.get("lesson_url") or
            f"https://schalter.asvz.ch/tn/lessons/{j.get('lesson_id')}",
            "title": j.get("title"), "location": j.get("location"), "niveau": j.get("niveau"),
            "lesson_start": local_iso(j.get("lesson_start")),
            "enrollment_start": local_iso(j.get("enrollment_start")),
            "run_at": local_iso(j.get("run_at")),
            "watch": bool(j.get("watch_free_slot")),
            "from_plan": bool(j.get("offer_key")),
        })
    out_watchers = []
    for job_id, w in sorted(watchers.items(), key=lambda kv: int(kv[0])):
        if not pid_alive(w.get("pid")):
            continue
        out_watchers.append({"id": int(job_id), "lesson_id": w.get("lesson_id"),
                             "title": w.get("title"), "since": local_iso(w.get("spawned_at"))})
    out_entries = [{k: e.get(k) for k in ("key", "sport_name", "title", "weekday", "start",
                                          "end", "location", "niveau", "instructor",
                                          "weekly", "watch")}
                   for e in sorted(p["entries"], key=lambda e: (e["weekday"], e["start"]))]
    return {"entries": out_entries, "jobs": out_jobs, "watchers": out_watchers,
            "pending": [label for label, _ in PENDING], "queue_days": QUEUE_DAYS,
            "last_sync": local_iso(p.get("last_sync"))}


def bot_info():
    """Only whether a login is saved — the helper never says more."""
    try:
        return helper("info")
    except HelperError:
        return {"credentials": False, "scheduler": False}


def _clean(msg):
    # "2026-10-23 17:45:07 INFO     No scheduled jobs to run." -> "INFO No scheduled jobs to run."
    m = re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d+)?\s+(\w+)\s+(.*)$", msg)
    return f"{m.group(1)} {m.group(2)}" if m else msg


OUTCOMES = [  # first match wins, checked over the whole run
    ("error", re.compile(r"Traceback|ERROR|failed with error|Failed to spawn", re.I), "Error"),
    ("enrolled", re.compile(r"finished successfully", re.I), "Signed up"),
    ("watching", re.compile(r"detached watcher", re.I), "Waiting for a free spot"),
    ("missed", re.compile(r"missed the window", re.I), "Missed"),
    ("enrolling", re.compile(r"Executing job|Starting job", re.I), "Enrolling"),
    ("idle", re.compile(r"No scheduled jobs", re.I), "Nothing queued"),
]


def runs_from_journal(entries):
    """Groups the scheduler unit's journal into runs (one per timer tick),
    newest first, each with a one-word outcome."""
    runs, cur = [], None
    for e in entries:
        msg = e["msg"].strip()
        if e.get("who") == "systemd":
            if msg.startswith("Starting"):
                cur = {"start": e["t"], "end": None, "lines": []}
                runs.append(cur)
            elif msg.startswith(("Finished", "Failed", "Stopped")) and cur:
                cur["end"] = e["t"]
                cur["failed_unit"] = msg.startswith("Failed")
                cur = None
            continue
        if cur is None:
            cur = {"start": e["t"], "end": None, "lines": []}
            runs.append(cur)
        cur["lines"].append({"t": e["t"], "msg": _clean(msg), "prio": e.get("prio", 6)})
    out = []
    for r in runs:
        text = "\n".join(l["msg"] for l in r["lines"])
        kind, label = "checked", "Checked — nothing due yet"
        if r.get("failed_unit") or any(l["prio"] <= 3 for l in r["lines"]):
            kind, label = "error", "Error"
        else:
            for k, rx, lab in OUTCOMES:
                if rx.search(text):
                    kind, label = k, lab
                    break
        detail = next((l["msg"] for l in reversed(r["lines"])
                       if re.search(r"job|lesson|enroll|error|missed", l["msg"], re.I)), "")
        out.append({"start": r["start"], "end": r["end"], "kind": kind, "label": label,
                    "detail": detail, "lines": r["lines"]})
    return out[::-1]


BUSY_TEXT = ("The bot is busy with a run right now (up to ~20 minutes while it waits for an "
             "enrollment to open). Saved — it's applied as soon as the run is done.")


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
    ".png": "image/png", ".webmanifest": "application/manifest+json",
}

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                               "style-src 'self'; script-src 'self'; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "vb"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.info("%s %s", self.client_ip(), fmt % args)

    # ---- plumbing
    def client_ip(self):
        ip = self.client_address[0]
        fwd = self.headers.get("X-Forwarded-For")
        if fwd and ip in ("127.0.0.1", "::1"):
            ip = fwd.split(",")[-1].strip()  # the address Caddy saw
        return ip

    def cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def send(self, status, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, default=str)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 64 * 1024:
            raise ApiError(413, "Request too large")
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ApiError(400, "Bad JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "Bad JSON")
        return data

    def session_cookie(self, token, max_age):
        attrs = [f"{COOKIE}={token}", "Path=/", "HttpOnly", "SameSite=Strict",
                 f"Max-Age={max_age}"]
        if not INSECURE_COOKIE:
            attrs.append("Secure")
        return "; ".join(attrs)

    # ---- verbs
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        query = dict(urllib.parse.parse_qsl(url.query))
        try:
            if path.startswith("/cal/") and method == "GET":
                return self.calendar_feed(path)
            if not path.startswith("/api/"):
                if method != "GET":
                    raise ApiError(405, "Method not allowed")
                return self.static(path)
            if method == "POST" and self.headers.get("X-VB") != "1":
                # Custom header: a page on another site can't send it
                # without a CORS preflight, which we never answer.
                raise ApiError(403, "Missing X-VB header")
            name = method.lower() + "_" + path[5:].strip("/").replace("/", "_")
            handler = getattr(self, "api_" + name, None)
            if handler is None:
                raise ApiError(404, "Not found")
            if name not in ("post_login", "get_me") and not SESSIONS.valid(self.cookie(COOKIE)):
                raise ApiError(401, "Please log in")
            result = handler(self.body() if method == "POST" else query)
            if isinstance(result, tuple):  # (status, body, ctype, headers)
                self.send(*result)
            else:
                self.send(200, result if result is not None else {"ok": True})
        except ApiError as e:
            self.send(e.status, {"error": str(e)})
        except HelperError as e:
            log.error(f"Helper: {e}")
            self.send(502, {"error": f"Server helper: {e}"})
        except Exception as e:  # report, don't kill the thread silently
            log.exception("Request failed")
            self.send(500, {"error": f"{type(e).__name__}: {e}"})

    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.realpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not full.startswith(STATIC_DIR + os.sep) or not os.path.isfile(full):
            raise ApiError(404, "Not found")
        ext = os.path.splitext(full)[1]
        with open(full, "rb") as f:
            data = f.read()
        headers = {"Cache-Control": "no-cache"}
        if path == "/sw.js":
            headers["Service-Worker-Allowed"] = "/"
        self.send(200, data, STATIC_TYPES.get(ext, "application/octet-stream"), headers)

    # ---- login
    def api_get_me(self, q):
        a = load_json(AUTH_FILE, {})
        return {"logged_in": SESSIONS.valid(self.cookie(COOKIE)),
                "password_set": bool(a.get("hash"))}

    def api_post_login(self, b):
        ip = self.client_ip()
        if THROTTLE.blocked(ip):
            raise ApiError(429, "Too many failed attempts. Wait 15 minutes.")
        if not check_password(str(b.get("user", "")), str(b.get("password", ""))):
            THROTTLE.failed(ip)
            log.warning(f"Failed login from {ip}")
            time.sleep(1)
            raise ApiError(401, "Wrong login name or password")
        token = SESSIONS.create()
        return (200, {"ok": True}, "application/json",
                {"Set-Cookie": self.session_cookie(token, SESSION_DAYS * 86400)})

    def api_post_logout(self, b):
        SESSIONS.drop(self.cookie(COOKIE))
        return (200, {"ok": True}, "application/json", {"Set-Cookie": self.session_cookie("", 0)})

    # ---- status / activity
    def api_get_status(self, q):
        t, info = timer_status(), bot_info()
        return {
            "server_time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "timer": t.get("active"), "timer_next": t.get("next"), "helper_error": t.get("error"),
            "timer_unit": f"{TIMER_UNIT}.timer",
            "running": bool(scheduler_runs()) or bool(t.get("running")),
            "pending": len(PENDING), "credentials": {"set": info.get("credentials")},
            "bot_dir": BOT_DIR, "scheduler_ok": info.get("scheduler"),
        }

    def api_get_log(self, q):
        try:
            data = helper("log", "600")
        except HelperError as e:
            raise ApiError(502, str(e))
        return {"runs": runs_from_journal(data["journal"])[:80], "watchers": data["watchers"],
                "running": bool(scheduler_runs())}

    def api_post_timer(self, b):
        on = bool(b.get("on"))
        try:
            t = helper("timer", "on" if on else "off")
        except HelperError as e:
            raise ApiError(500, str(e))
        return {"timer": t.get("active"),
                "message": "Background checks on: due sign-ups are processed automatically again."
                if on else "Background checks off: the bot signs up for nothing until you turn them on."}

    def api_post_run(self, b):
        r = helper("run-now")
        if r.get("code"):
            raise ApiError(500, r.get("output") or "systemctl failed")
        return {"message": "Check started", "started": int(time.time() * 1000)}

    # ---- discover
    def api_get_sports(self, q):
        try:
            sports = cached("sports", SPORTS_TTL, plan.fetch_sports, q.get("force") == "1")
        except Exception as e:
            raise ApiError(502, f"Can't reach ASVZ: {e}")
        return {"sports": sports, "timetable_days": plan.TIMETABLE_DAYS}

    def api_get_offers(self, q):
        sport = q.get("sport") or "all"
        if sport == "starred":
            favs = week.FAVS.load()["offers"]
            out = []
            for sid in {m.get("sport_id") for m in favs.values() if m.get("sport_id")}:
                try:
                    out += [o for o in get_offers(sid, q.get("force") == "1") if o["key"] in favs]
                except Exception as e:
                    raise ApiError(502, f"Couldn't load offers: {e}")
            return {"offers": [offer_json(o) for o in out]}
        try:
            offers = get_offers(sport, q.get("force") == "1")
        except Exception as e:
            raise ApiError(502, f"Couldn't load offers: {e}")
        return {"offers": [offer_json(o) for o in offers]}

    def _chosen(self, b):
        keys = b.get("keys")
        if not isinstance(keys, list) or not keys or len(keys) > 200:
            raise ApiError(400, "Choose at least one offer")
        sport = str(b.get("sport") or "all")
        if sport == "starred":
            offers = []
            for sid in {str(k).split("|", 1)[0] for k in keys}:
                offers += offers_for_keys(sid, [str(k) for k in keys if str(k).startswith(sid + "|")])
        else:
            offers = offers_for_keys(sport, [str(k) for k in keys])
        if not offers:
            raise ApiError(409, "These offers are gone from ASVZ — reload the list")
        return offers

    def api_post_signup(self, b):
        if not bot_info().get("credentials"):
            raise ApiError(409, "The bot has no ASVZ login on the server yet. "
                                "Set it there first (see README).")
        offers = plan.complete_offers(self._chosen(b))  # network: before taking any lock
        weekly, watch = bool(b.get("weekly")), bool(b.get("watch"))
        applied, result = change(f"Sign up: {', '.join(o['title'] for o in offers)}",
                                 lambda: plan.add_offers(offers, weekly, watch))
        if not applied:
            return {"offers": len(offers), "queued": 0, "messages": [], "pending": True,
                    "message": BUSY_TEXT}
        count, messages = result
        kick_scheduler()
        return {"offers": len(offers), "queued": count, "messages": messages,
                "overlaps": self._overlaps(offer_keys={o["key"] for o in offers})}

    def _overlaps(self, offer_keys=(), lesson_ids=()):
        try:
            return week.overlap_messages(week_result(starred=False)["items"], offer_keys, lesson_ids)
        except Exception as e:  # a warning must never break the sign-up itself
            log.warning(f"Overlap check failed: {e}")
            return []

    def api_post_ics(self, b):
        if b.get("plan"):
            entries, name = plan.load_plan()["entries"], "asvz-plan.ics"
        else:
            entries = plan.preview_entries(self._chosen(b), bool(b.get("weekly")))
            name = "asvz-selection.ics"
        return (200, plan.build_ics(entries), "text/calendar; charset=utf-8",
                {"Content-Disposition": f'attachment; filename="{name}"'})

    # ---- my plan
    def api_get_plan(self, q):
        return plan_state()

    def _changed(self, applied, done_text):
        return {"pending": not applied, "message": done_text if applied else BUSY_TEXT}

    def api_post_plan_weekly(self, b):
        key, weekly = str(b.get("key", "")), bool(b.get("weekly"))

        def go():
            plan.set_weekly(key, weekly)
            return plan.sync(force=True) if weekly else 0
        try:
            applied, n = change("Every week " + ("on" if weekly else "off"), go)
        except Exception as e:
            return {"message": f"Saved, but couldn't reach ASVZ: {e}"}
        if applied and n:
            kick_scheduler()
        return self._changed(applied, f"{n} new date(s) queued" if n else "")

    def api_post_plan_watch(self, b):
        """"If full, wait for a spot" for a whole course: its queued dates
        now, and the dates queued later (asvz_plan copies entry["watch"])."""
        key, watch = str(b.get("key", "")), bool(b.get("watch"))

        def go():
            with plan.schedule_lock():
                p = plan.load_plan()
                e = next((e for e in p["entries"] if e["key"] == key), None)
                if not e:
                    raise ApiError(404, "Course not in your plan")
                e["watch"] = watch
                plan.save_plan(p)
                jobs, n = plan.load_schedule(), 0
                later = week.WATCH_AFTER.load()["lessons"]
                mine = [j for j in jobs if j.get("offer_key") == key]
                for j in mine:
                    if (bool(j.get("watch_free_slot")) or str(j["lesson_id"]) in later) != watch:
                        n += 1
                    j["watch_free_slot"] = watch
                if mine:
                    plan.save_schedule(jobs)
            if not watch:
                forget_watch_after(j["lesson_id"] for j in mine)
            return n
        applied, n = change("Wait if full " + ("on" if watch else "off"), go)
        return self._changed(applied, ("Waits for a spot if full" if watch else "Won't wait if full")
                             + (f" · {n} queued date{'s' if n != 1 else ''} updated" if n else ""))

    def api_post_jobs_watch(self, b):
        """The same for one queued date (also lessons added in the text menu)."""
        try:
            job_id = int(b.get("id"))
        except (TypeError, ValueError):
            raise ApiError(400, "Bad job id")
        watch = bool(b.get("watch"))

        def go():
            with plan.schedule_lock():
                jobs = plan.load_schedule()
                job = next((j for j in jobs if j["id"] == job_id), None)
                if not job:
                    raise ApiError(404, "That date isn't queued anymore")
                job["watch_free_slot"] = watch
                plan.save_schedule(jobs)
            if not watch:
                forget_watch_after([job["lesson_id"]])
        applied, _ = change("Wait if full " + ("on" if watch else "off") + " (one date)", go)
        return self._changed(applied, "Waits for a spot if full" if watch else "Won't wait if full")

    def api_post_plan_skip(self, b):
        """Skip one future date of a weekly course before it's queued."""
        key, lid = str(b.get("key", "")), str(b.get("lesson_id", ""))

        def go():
            with plan.schedule_lock():
                p = plan.load_plan()
                e = next((e for e in p["entries"] if e["key"] == key), None)
                if not e:
                    raise ApiError(404, "Course not in your plan")
                if lid.isdigit() and int(lid) not in e.setdefault("queued_ids", []):
                    e["queued_ids"].append(int(lid))  # sync never queues it now
                plan.save_plan(p)
        applied, _ = change("Skip a date", go)
        return self._changed(applied, "Date skipped")

    def api_post_plan_remove(self, b):
        key = str(b.get("key", ""))
        applied, n = change("Remove offer", lambda: plan.remove_entry(key))
        return self._changed(applied, f"Removed" + (f" with {n} queued date(s)" if n else ""))

    def api_post_plan_sync(self, b):
        if scheduler_runs():
            return {"queued": 0, "message": "The bot is busy with a run; new dates are looked "
                                            "for automatically right after it."}
        try:
            n = change_now(lambda: plan.sync(force=True))
        except Exception as e:
            raise ApiError(502, f"Couldn't reach ASVZ: {e}")
        if n:
            kick_scheduler()
        return {"queued": n, "message": f"{n} new date(s) queued" if n else
                f"Up to date — dates are queued about {QUEUE_DAYS} days ahead"}

    def api_post_history_hide(self, b):
        """Remove a sign-up result (signed up, missed, failed) from the
        calendar. Only vb's record; nothing changes on ASVZ."""
        lid = str(b.get("lesson_id", ""))
        if not lid.isdigit() or not week.hide_result(lid):
            raise ApiError(404, "That entry isn't in the calendar anymore")
        return {"message": "Removed from the calendar"}

    def api_post_jobs_remove(self, b):
        try:
            job_id = int(b.get("id"))
        except (TypeError, ValueError):
            raise ApiError(400, "Bad job id")
        applied, _ = change("Skip a date", lambda: plan.remove_job(job_id))
        return self._changed(applied, "Date skipped")

    def api_post_jobs_add(self, b):
        """The text menu's "1) Add a lesson": by lesson number, through the
        bot's own scheduler (reads the lesson page with Chrome, ~10–30 s)."""
        lesson_id = str(b.get("lesson_id", "")).strip()
        if "/lessons/" in lesson_id:
            lesson_id = lesson_id.rstrip("/").rsplit("/", 1)[-1]
        if not lesson_id.isdigit() or len(lesson_id) > 10:
            raise ApiError(400, "Lesson number: digits only, e.g. 757666")
        if not bot_info().get("credentials"):
            raise ApiError(409, "The bot has no ASVZ login on the server yet.")
        if lesson_id in _ids(plan.load_schedule()):
            raise ApiError(409, f"Lesson {lesson_id} is already queued.")
        args = ["add", lesson_id] + (["watch"] if b.get("watch") else [])
        with WRITE_LOCK:
            if scheduler_runs():
                raise ApiError(409, "The bot is busy with a run right now. Try again in a few "
                                    "minutes (nothing was added).")
            out = change_now(lambda: helper(*args, timeout=260))
        code, text = out.get("code"), out.get("output", "")
        if code:
            raise ApiError(502, "Couldn't add the lesson:\n" + text[-1500:])
        kick_scheduler()
        return {"message": text.strip().splitlines()[-1] if text.strip() else "Added"}

    def api_post_watchers_stop(self, b):
        try:
            job_id = int(b.get("id"))
        except (TypeError, ValueError):
            raise ApiError(400, "Bad job id")
        out = helper("stop-watch", job_id, timeout=70).get("output", "")
        return {"message": out.strip().splitlines()[-1] if out.strip() else "Watcher stopped"}


    # ---- week, favourites, notifications (week.py)
    def api_get_week(self, q):
        result = week_result()
        result.update(health=health(), pending=[label for label, _ in PENDING],
                      server_time=datetime.now().astimezone().isoformat(timespec="seconds"))
        return result

    def api_get_favs(self, q):
        return week.FAVS.load()

    def api_post_favs(self, b):
        kind, ident, on = b.get("kind"), str(b.get("id", ""))[:300], bool(b.get("on"))
        if kind not in ("sport", "offer") or not ident:
            raise ApiError(400, "Bad favourite")
        meta = {}
        if kind == "sport":
            meta = {"name": str(b.get("name", ""))[:100]}
        elif on:
            sport = str(b.get("sport") or ident.split("|", 1)[0])
            try:
                o = next((o for o in get_offers(sport) if o["key"] == ident), None)
            except Exception as e:
                raise ApiError(502, f"Can't reach ASVZ: {e}")
            if not o:
                raise ApiError(404, "Course not found at ASVZ")
            meta = {k: o[k] for k in week.OFFER_FIELDS}
        return week.set_fav(kind, ident, on, meta)

    def api_post_signup_lesson(self, b):
        """Sign up for one specific date (e.g. a starred course in the week view)."""
        if not bot_info().get("credentials"):
            raise ApiError(409, "The bot has no ASVZ login on the server yet.")
        key, lid, watch = str(b.get("key", "")), str(b.get("lesson_id", "")), bool(b.get("watch"))
        offer = next((o for o in get_offers(str(b.get("sport") or key.split("|", 1)[0]))
                      if o["key"] == key), None)
        lesson = next((l for l in (offer or {}).get("lessons", []) if str(l["id"]) == lid), None)
        if not lesson:
            raise ApiError(404, "That date isn't at ASVZ anymore — reload")

        def go():
            with plan.schedule_lock():
                p = plan.load_plan()
                entry = next((e for e in p["entries"] if e["key"] == key), None)
                if entry is None:
                    entry = plan._entry_from_offer(offer, False, watch)
                    p["entries"].append(entry)
                n = len(plan._queue_lessons(entry, [lesson]))
                plan.save_plan(p)
                return n
        applied, n = change(f"Sign up: {offer['title']} {week.short(lesson['start'])}", go)
        if applied:
            kick_scheduler()
        r = self._changed(applied, "Queued" if n else "Already queued")
        r["overlaps"] = self._overlaps(lesson_ids={lid}) if applied else []
        return r

    def api_post_pause(self, b):
        """Pause / resume one week (its Monday as YYYY-MM-DD)."""
        key = str(b.get("week", ""))
        try:
            mon = datetime.fromisoformat(key).replace(tzinfo=week.ZURICH)
        except ValueError:
            raise ApiError(400, "Bad week")
        if mon.weekday() != 0:
            raise ApiError(400, "Bad week")
        end, on = mon + timedelta(weeks=1), bool(b.get("on"))

        def in_week(j):
            s = week.aware(j.get("lesson_start"))
            return s is not None and mon <= s < end

        def pause():
            with plan.schedule_lock():
                jobs = plan.load_schedule()
                now = datetime.now()
                out = [j for j in jobs if in_week(j) and datetime.fromisoformat(j["run_at"]) > now]
                plan.save_schedule([j for j in jobs if j not in out])
                p = plan.load_plan()
                gone = {str(j["lesson_id"]) for j in out}
                for e in p["entries"]:
                    e["dates"] = [d for d in e.get("dates", []) if str(d["lesson_id"]) not in gone]
                plan.save_plan(p)
            week.PAUSES.update(lambda d: d["weeks"].__setitem__(key, {"removed": out}))
            return len(out)

        def resume():
            rec = week.PAUSES.update(lambda d: d["weeks"].pop(key, None)) or {}
            removed = rec.get("removed", [])
            with plan.schedule_lock():
                # weekly courses: let the next sync queue these dates again
                p = plan.load_plan()
                lids = {str(j["lesson_id"]) for j in removed}
                for e in p["entries"]:
                    e["queued_ids"] = [x for x in e.get("queued_ids", []) if str(x) not in lids]
                p.pop("last_sync", None)
                plan.save_plan(p)
                # jobs from the text menu: put them back if they're still ahead
                jobs = plan.load_schedule()
                have = _ids(jobs)
                now = datetime.now()
                for j in removed:
                    if (not j.get("offer_key") and str(j["lesson_id"]) not in have
                            and datetime.fromisoformat(j["run_at"]) > now):
                        jobs.append(dict(j, id=max((x["id"] for x in jobs), default=0) + 1))
                plan.save_schedule(jobs)
            try:
                return plan.sync(force=True)
            except Exception as e:
                log.warning(f"Resume: sync failed ({e}); the background loop retries")
                return 0

        label = ("Pause" if on else "Resume") + f" week of {mon:%d.%m.}"
        applied, n = change(label, pause if on else resume)
        if not applied:
            return {"pending": True, "message": BUSY_TEXT}
        return {"message": (f"Week paused — {n} sign-up{'s' if n != 1 else ''} taken off" if on
                            else "Week resumed — its dates are queued again")}

    def api_get_calendar(self, q):
        c = week.calendar_settings()
        path = f"/cal/{c['token']}.ics"
        return {"enabled": bool(c.get("enabled")), "path": path,
                "url": (PUBLIC_URL + path) if PUBLIC_URL else None}

    def api_post_calendar(self, b):
        def go(c):
            if "enabled" in b:
                c["enabled"] = bool(b["enabled"])
            if b.get("new_link"):
                c["token"] = secrets.token_urlsafe(24)
            return c
        week.calendar_settings()
        week.CALENDAR.update(go)
        return self.api_get_calendar({})

    def calendar_feed(self, path):
        """GET /cal/<token>.ics — no login (calendar apps can't log in); the
        long random token is the key, and it can be switched off or renewed."""
        c = week.calendar_settings()
        token = path[len("/cal/"):-len(".ics")] if path.endswith(".ics") else ""
        if not c.get("enabled") or not hmac.compare_digest(token.encode(), c["token"].encode()):
            raise ApiError(404, "Not found")
        base = PUBLIC_URL or f"http://{self.headers.get('Host', f'127.0.0.1:{PORT}')}"
        body = week.calendar_ics(week_result(starred=False), plan, base)
        log.info(f"Calendar feed fetched by {self.headers.get('User-Agent', '?')[:80]!r}: "
                 f"{body.count('BEGIN:VEVENT')} events")
        self.send(200, body, "text/calendar; charset=utf-8",
                  {"Cache-Control": "no-store", "Content-Disposition": 'inline; filename="asvz.ics"'})

    def api_get_notify(self, q):
        n = week.notify_settings()
        return {"enabled": n["enabled"], "server": n["server"], "topic": n["topic"],
                "events": n["events"],
                "labels": {**{k: v[0] for k, v in week.EVENT_TEXT.items()},
                           "summary": f"Sunday summary at {week.SUMMARY_HOUR}:00: your sign-ups for the week ahead",
                           "remind_day": "Reminder one day before each training",
                           "remind_hour": "Reminder one hour before each training"}}

    def api_post_notify(self, b):
        def go(n):
            if "enabled" in b:
                n["enabled"] = bool(b["enabled"])
            if isinstance(b.get("events"), dict):
                n.setdefault("events", {}).update(
                    {k: bool(v) for k, v in b["events"].items() if k in week.EVENT_TEXT})
            if b.get("server"):
                srv = str(b["server"]).strip().rstrip("/")
                if not srv.startswith("https://") or len(srv) > 200:
                    raise ApiError(400, "The ntfy server must be an https:// address")
                n["server"] = srv
            if b.get("new_topic"):
                n["topic"] = ""
            return n
        week.notify_settings()
        week.NOTIFY.update(go)
        return self.api_get_notify({})

    def api_post_notify_test(self, b):
        ok = week.send("Test from ASVZ Bot", "Notifications work. You'll get a message like this "
                       "when you're signed up, a course is full, or something goes wrong.",
                       "tada", 3, click=PUBLIC_URL, force=True)
        if not ok:
            raise ApiError(502, "Couldn't reach the ntfy server — see the page log on the server.")
        return {"message": "Test sent — it should pop up on your phone in a few seconds."}


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if sys.argv[1:] == ["set-password"]:
        set_password_interactive()
        return
    if sys.argv[1:]:
        sys.exit(__doc__)
    os.makedirs(DATA_DIR, exist_ok=True)
    if not load_json(AUTH_FILE, {}).get("hash"):
        log.warning("No page password yet: run 'server.py set-password'. Nobody can log in.")
    try:
        if not helper("info").get("scheduler"):
            log.error("The helper can't find the bot's scheduler script.")
    except HelperError as e:
        log.error(f"Helper not working: {e}")
    threading.Thread(target=background_loop, daemon=True).start()
    threading.Thread(target=monitor_loop, daemon=True).start()
    log.info(f"vb listening on http://{HOST}:{PORT} (bot folder {BOT_DIR}, "
             f"timer {TIMER_UNIT}.timer)")
    Server((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
