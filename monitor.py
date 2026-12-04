"""DULMS monitor: logs in, watches assignments, quizzes, meetings, files and grades, alerts you on Telegram.
Also answers Telegram commands (/grades, /assignments, ...) and reminds you before deadlines."""
import hashlib
import html
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE = "https://dulms.deltauniv.edu.eg"
LOGIN_URL = f"{BASE}/login.aspx"
STATE_FILE = Path("state.json")
PAGES_FILE = Path("pages.json")
MAX_EVENTS = 8  # events per Telegram message
TIMEOUT = (10, 25)  # (connect, read) seconds for every request, so one slow call can not hang the run
RUN_BUDGET = 170  # seconds; stop starting new checks after this (the workflow is killed at 5 min)
RUN_START = time.monotonic()
LINE = "━━━━━━━━━━━━━━"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


# ---------------------------------------------------------------- basics
def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing secret: {name}")
    return value


def telegram(text):
    """Send an HTML-formatted message. Retries transient failures; never alerts about its own failure."""

    def send():
        r = requests.post(
            f"https://api.telegram.org/bot{env('TG_TOKEN')}/sendMessage",
            data={
                "chat_id": env("TG_CHAT_ID"),
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
            timeout=TIMEOUT,
        )
        r.raise_for_status()

    with_retry(send, label="telegram send")


def telegram_file(filename, content, caption=""):
    def send():
        r = requests.post(
            f"https://api.telegram.org/bot{env('TG_TOKEN')}/sendDocument",
            data={"chat_id": env("TG_CHAT_ID"), "caption": caption[:900]},
            files={"document": (filename, content)},
            timeout=(10, 60),
        )
        r.raise_for_status()

    with_retry(send, label="telegram file")



def describe(e):
    """One clear line about what went wrong: type, HTTP status, URL."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        url = re.sub(r"/bot[^/]+/", "/bot<token>/", str(e.response.url))  # never log the bot token
        return f"HTTP {e.response.status_code} {e.response.reason} for {url}"
    text = re.sub(r"/bot[^/\s]+/", "/bot<token>/", str(e))
    return f"{type(e).__name__}: {text}"


def is_transient(e):
    if isinstance(e, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return e.response.status_code in (429, 500, 502, 503, 504)
    return False


def with_retry(func, *args, label="request", attempts=3, **kwargs):
    """Retry a network call on a timeout, connection reset or 429/5xx. Real errors fail at once."""
    for attempt in range(1, attempts + 1):
        try:
            return func(*args, **kwargs)
        except requests.RequestException as e:
            if not is_transient(e) or attempt == attempts:
                raise
            wait = 2 * attempt
            print(f"RETRY {attempt}/{attempts - 1} {label}: {describe(e)} (waiting {wait}s)")
            time.sleep(wait)


def over_budget():
    return time.monotonic() - RUN_START > RUN_BUDGET


def log_error(where, e):
    """Clear failure line + full traceback in the Actions log. Nothing is sent to Telegram."""
    msg = describe(e) if isinstance(e, requests.RequestException) else f"{type(e).__name__}: {e}"
    print(f"::error title={where} failed::{msg}")
    print(f"ERROR [{where}] {msg}")
    traceback.print_exc()


def login(session):
    def attempt():
        r = session.get(LOGIN_URL, timeout=TIMEOUT)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        # ASP.NET hidden fields (__VIEWSTATE, __EVENTVALIDATION, ...)
        data = {i["name"]: i.get("value", "") for i in soup.select("input[type=hidden][name]")}
        data.update(
            {
                "txtname": env("DULMS_USER"),
                "type": "1",  # 1 = Student
                "txtPass": env("DULMS_PASS"),
                "Button1": "Login",
            }
        )
        r = session.post(LOGIN_URL, data=data, timeout=TIMEOUT)
        r.raise_for_status()
        return r

    r = with_retry(attempt, label="DULMS login")
    if "txtPass" in r.text:
        sys.exit("Login failed: wrong ID/password, or the site blocked this server.")
    print("login ok")


def save(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=False)


def card(title, *rows, link=None):
    """One event: bold title, divider, then 'label: value' rows. All values are escaped."""
    lines = [f"<b>{esc(title)}</b>", LINE]
    for row in rows:
        if row is None:
            continue
        label, value = row
        if value in (None, ""):
            continue
        lines.append(esc(value) if label == "🕒" else f"{label} {esc(value)}")
    if link:
        lines.append(f'🔗 <a href="{html.escape(link)}">فتح الصفحة</a>')
    return "\n".join(lines)


def section(title, count=None):
    head = f"<b>{esc(title)}</b>" + (f"  ({count})" if count is not None else "")
    return f"{head}\n{LINE}"


# ------------------------------------------------ time display (Egyptian Arabic, Cairo time)
CAIRO = ZoneInfo("Africa/Cairo")
AR_WEEKDAYS = ["الاتنين", "التلات", "الأربع", "الخميس", "الجمعة", "السبت", "الحد"]  # Monday first
AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
DT_FORMATS = ("%b %d, %Y at %I:%M %p", "%d-%m-%Y %I:%M %p", "%d/%m/%Y %I:%M %p", "%Y-%m-%d %H:%M")


def parse_dt(text):
    """The site's date strings are Cairo local time. Returns a naive datetime or None."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    for f in DT_FORMATS:
        try:
            return datetime.strptime(t, f)
        except ValueError:
            pass
    return None


def fmt_dt(text):
    """'Oct 20, 2026 at 12:00 AM' -> 'الثلاثاء 20 أكتوبر 2026 - 12:00 ص'. Unknown format: shown as is."""
    dt = parse_dt(text)
    if dt is None:
        return str(text)
    hour12 = dt.hour % 12 or 12
    mark = "ص" if dt.hour < 12 else "م"
    note = " (منتصف الليل)" if dt.hour == 0 and dt.minute == 0 else ""
    return f"{AR_WEEKDAYS[dt.weekday()]} {dt.day} {AR_MONTHS[dt.month - 1]} {dt.year} - {hour12}:{dt.minute:02d} {mark}{note}"


def _unit(n, one, two, few, many):
    if n == 1:
        return one
    if n == 2:
        return two
    return f"{n} {few if 3 <= n <= 10 else many}"


def ar_duration(td):
    secs = max(int(td.total_seconds()), 0)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    mi = rem // 60
    days = _unit(d, "يوم", "يومين", "أيام", "يوم") if d else None
    hours = _unit(h, "ساعة", "ساعتين", "ساعات", "ساعة") if h else None
    mins = _unit(mi, "دقيقة", "دقيقتين", "دقايق", "دقيقة") if mi else None
    parts = [days, hours] if d else [hours, mins]
    parts = [p for p in parts if p]
    if not parts:
        return "أقل من دقيقة" if not mins else mins
    return " و".join(parts)


def remaining_ar(remaining, end=None):
    """Clear remaining time. Uses the site's own countdown; falls back to the deadline itself."""
    td = parse_remaining(remaining)
    if td is None:
        dt = parse_dt(end)
        if dt is not None:
            td = dt - datetime.now(CAIRO).replace(tzinfo=None)
    if td is None:
        return str(remaining)
    return ar_duration(td)


def closes_text(remaining, end=None):
    """'🟢 يقفل بعد يومين و3 ساعات' + the exact deadline on the next line (if we know it)."""
    out = f"🟢 يقفل بعد {remaining_ar(remaining, end)}"
    if parse_dt(end) is not None:
        out += f"\n📅 الميعاد: {fmt_dt(end)}"
    return out


def first(x):
    return x[0] if isinstance(x, list) and x else x


# ------------------------------------------------ JSON monitors (the site's own data)
def status_text(d):
    if d.get("IsStarted") == 0:
        return f"⏳ يفتح: {fmt_dt(d.get('StartDate'))}"
    if d.get("IsEnded") == 1:
        return f"🔒 اتقفل: {fmt_dt(d.get('EndDate'))}"
    return closes_text(d.get("RemainingTime"), d.get("EndDate"))


def activity_state(d):
    if d.get("IsStarted") == 0:
        return "upcoming"
    if d.get("IsEnded") == 1:
        return "closed"
    return "open"


def parse_assignments(data):
    items = {}
    for course in data:
        label = f"{first(course.get('CourseCode'))} - {course.get('CourseName')}"
        for d in course.get("Data") or []:
            if d.get("AssignmentId") is None:
                continue
            items[str(d["AssignmentId"])] = {
                "course": label,
                "name": d.get("AssignmentName"),
                "start": d.get("StartDate"),
                "end": d.get("EndDate"),
                "started": d.get("IsStarted"),
                "status": status_text(d),
                # extra fields, used only by reports/reminders (not saved in state)
                "submitted": d.get("AssignmentAnswerId") is not None,
                "late": d.get("IsLate") == 1,
                "grade": d.get("Grade"),
                "max": d.get("MaximumGrade"),
                "passed": d.get("IsPassed"),
                "remaining": d.get("RemainingTime"),
                "state": activity_state(d),
                "pending": d.get("AssignmentAnswerId") is None and activity_state(d) == "open",
            }
    return items


def parse_quizzes(data):
    items = {}
    for d in data:
        if d.get("Quiz_Id") is None:
            continue
        items[str(d["Quiz_Id"])] = {
            "course": f"{d.get('Code')} - {d.get('Name')}",
            "name": d.get("QuizName"),
            "start": d.get("StartDate"),
            "end": d.get("EndDate"),
            "started": d.get("IsStarted"),
            "status": status_text(d),
            "attempts": d.get("AttemptsNo") or 0,
            "inprogress": bool(d.get("Inprogress")),
            "grade": d.get("Grade"),
            "max": d.get("MaxGrade"),
            "passed": d.get("IsPassed"),
            "remaining": d.get("RemainingTime"),
            "state": activity_state(d),
            "pending": activity_state(d) == "open"
            and ((d.get("AttemptsNo") or 0) == 0 or bool(d.get("Inprogress"))),
        }
    return items


def parse_files(data):
    items = {}
    for d in data:
        if d.get("FileId") is None:
            continue
        who = d.get("NameEn_Employee") or ""
        if d.get("NameEn_Title"):
            who = f"{d['NameEn_Title']} / {who}"
        items[str(d["FileId"])] = {
            "course": f"{d.get('Code')} - {d.get('Name')}",
            "name": d.get("FileName"),
            "where": f"أسبوع {d.get('WeekNumber')} / {d.get('NameEn')}",
            "by": who,
        }
    return items


def parse_grades(data):
    items = {}
    for course in data:
        label = f"{course.get('Code')} - {course.get('CourseName')}"
        for d in course.get("Data") or []:
            if d.get("QuizOrAssignId") is None:
                continue
            items[f"{d.get('TypeId')}:{d['QuizOrAssignId']}"] = {
                "course": label,
                "name": f"{d.get('Type')}: {d.get('QuizOrAssignName')}",
                "grade": d.get("StudentGrade"),
                "max": d.get("MaxGrade"),
                "percent": d.get("studentPercent"),
                "status": d.get("StudentStatus"),
            }
    return items


def meeting_state(d):
    """Same rules the site's own page uses: upcoming / open / closed."""
    if d.get("IsStarted") == 0 and d.get("CloseDate") is None:
        return "upcoming"
    if d.get("CloseDate") is not None or d.get("IsEnded") == 1:
        return "closed"
    return "open"


def meeting_status(d, state):
    if state == "upcoming":
        return f"⏳ يفتح: {fmt_dt(d.get('StartDateS'))}"
    if state == "closed":
        return f"🔒 اتقفل: {fmt_dt(d.get('CloseDateS') or d.get('EndDateS'))}"
    return closes_text(d.get("RemainingTime"), d.get("EndDateS"))


def parse_meetings(data):
    items = {}
    for course in data:
        cid = first(course.get("CourseId"))
        for d in course.get("Data") or []:
            if d.get("StartDate") is None:  # a week with no meeting
                continue
            key = "|".join(
                str(d.get(k)) for k in ("WeekId", "StartDate", "MeetingName", "CreatedBy", "VLcId")
            )
            state = meeting_state(d)
            items[f"{cid}|{key}"] = {
                "course": course.get("CourseName"),
                "name": d.get("MeetingName"),
                "week": d.get("WeekNumber"),
                "start": d.get("StartDateS"),
                "state": state,
                "status": meeting_status(d, state),
                "end": d.get("EndDateS"),
            }
    return items


def meeting_on_new(it):
    if it["state"] == "closed":  # an old meeting showing up already finished: not news
        return None
    head = "🔴 ميتنج مفتوح دلوقتي" if it["state"] == "open" else "🆕 ميتنج جديد"
    return card(head, ("📚", it["course"]), ("🎥", f"{it['name']} (أسبوع {it['week']})"), ("🕒", it["status"]))


def meeting_on_change(it, old, new):
    if old.get("state") != "open" and new.get("state") == "open":
        return card("🔴 الميتنج فتح دلوقتي", ("📚", it["course"]), ("🎥", it["name"]), ("🕒", it["status"]))
    return None


def schedule_changes(old, new):
    out = []
    if not old.get("started") and new.get("started"):
        out.append(("🟢", "اتفتح دلوقتي"))
    for field, label in (("start", "ميعاد الفتح"), ("end", "ميعاد القفل")):
        if old.get(field) and new.get(field) and old[field] != new[field]:
            out.append(("📅", f"{label} اتغير:\n      قبل: {fmt_dt(old[field])}\n      بعد: {fmt_dt(new[field])}"))
    return out


def schedule_events(label):
    def on_new(it):
        return card(f"🆕 {label} جديد", ("📚", it["course"]), ("📝", it["name"]), ("🕒", it["status"]))

    def on_change(it, old, new):
        rows = schedule_changes(old, new)
        if not rows:
            return None
        return card(f"🔄 تحديث {label}", ("📚", it["course"]), ("📝", it["name"]), *rows)

    return on_new, on_change


def grade_text(it):
    g = it.get("grade")
    if g == "":
        return "اتصحح"
    mx = it.get("max")
    return f"{g} / {mx}" if mx not in (None, "") else str(g)


def grade_event(it, title):
    pct = it.get("percent")
    return card(
        title,
        ("📚", it["course"]),
        ("📝", it["name"]),
        ("🎯 الدرجة:", grade_text(it)),
        ("📈 النسبة:", pct if pct not in (None, "") else None),
        ("📌 الحالة:", it.get("status") if it.get("status") not in (None, "") else None),
    )


def grade_on_new(it):
    return grade_event(it, "🎯 درجة جديدة") if it.get("grade") is not None else None


def grade_on_change(it, old, new):
    if new.get("grade") is None or new.get("grade") == old.get("grade"):
        return None
    if old.get("grade") is None:
        return grade_event(it, "🎯 درجة جديدة")
    return grade_event(it, f"🎯 الدرجة اتغيرت (كانت {old.get('grade')})")


def file_on_new(it):
    return card(
        "📎 ملف جديد",
        ("📚", it["course"]),
        ("🗂", it["where"]),
        ("📄", it["name"]),
        ("👤 بواسطة:", it.get("by")),
    )


a_new, a_change = schedule_events("اسيمنت")
q_new, q_change = schedule_events("كويز")

# "tracked" = the only fields saved in state.json (never countdowns/download counts),
# so the file doesn't change on every run.
def grade_word(g):
    if g in ("F", "FAIL"):
        return "Failed"
    if g == "W":
        return "Withdrawed"
    if g == "I":
        return "Postponed"
    return "Passed"


def parse_final_results(data):
    items = {}
    if not data:
        return items
    head = data[0]
    if head.get("Code") == "-1":  # the site blocks the result and puts the reason in Name
        items["blocked"] = {
            "kind": "blocked",
            "course": "النتيجة",
            "name": "blocked",
            "reason": head.get("Name"),
        }
        return items
    for i, d in enumerate(data):
        items[str(d.get("Code") or i)] = {
            "kind": "course",
            "course": f"{d.get('Code')} - {d.get('Name')}",
            "name": d.get("Name"),
            "grade": d.get("Grade"),
            "status": grade_word(d.get("Grade")),
        }
    items["__totals"] = {
        "kind": "total",
        "course": "المعدل",
        "name": "totals",
        "sgpa": head.get("SGPA"),
        "cgpa": head.get("CGPA"),
    }
    return items


def fr_on_new(it):
    if it["kind"] == "total":
        return card("🎓 النتيجة النهائية نزلت", ("📊 SGPA:", f"{it['sgpa']} / 4"), ("📊 CGPA:", f"{it['cgpa']} / 4"))
    if it["kind"] == "blocked":
        return card("⛔ النتيجة متوقفة", ("📌 السبب:", it["reason"]))
    return card("🎓 نتيجة مادة جديدة", ("📚", it["course"]), ("🎯 الدرجة:", f"{it['grade']} ({it['status']})"))


def fr_on_change(it, old, new):
    if it["kind"] == "total":
        if old.get("sgpa") != new.get("sgpa") or old.get("cgpa") != new.get("cgpa"):
            return card(
                "🎓 المعدل اتغير",
                ("📊 SGPA:", f"{new['sgpa']} (كانت {old.get('sgpa')})"),
                ("📊 CGPA:", f"{new['cgpa']} (كانت {old.get('cgpa')})"),
            )
        return None
    if it["kind"] == "blocked":
        if old.get("reason") != new.get("reason"):
            return card("⛔ سبب إيقاف النتيجة اتغير", ("📌 السبب:", new["reason"]))
        return None
    if old.get("grade") != new.get("grade"):
        return card(
            "🎓 الدرجة اتغيرت",
            ("📚", it["course"]),
            ("🎯 الدرجة:", f"{old.get('grade')} ← {new.get('grade')}"),
        )
    return None


API_MONITORS = [
    {
        "key": "assignments", "plural": "الاسيمنتات",
        "url": "/Assignment/GetStudentAssignments", "page": "/Assignment/AssignmentStudentList",
        "method": "GET", "parse": parse_assignments,
        "tracked": ("name", "start", "end", "started"),
        "on_new": a_new, "on_change": a_change,
    },
    {
        "key": "quizzes", "plural": "الكويزات",
        "url": "/Quizzes/GetStudentQuizzes", "page": "/Quizzes/StudentQuizzes",
        "method": "GET", "parse": parse_quizzes,
        "tracked": ("name", "start", "end", "started"),
        "on_new": q_new, "on_change": q_change,
    },
    {
        "key": "meetings", "plural": "الميتنجات",
        "url": "/StudentMeeting/GetStudentMeeting", "page": "/StudentMeeting/MeetingList",
        "method": "GET", "parse": parse_meetings,
        "tracked": ("name", "start", "state"),
        "on_new": meeting_on_new, "on_change": meeting_on_change,
        "summary": lambda items: f" منهم {sum(1 for i in items.values() if i['state'] == 'open')} مفتوح دلوقتي",
    },
    {
        "key": "files", "plural": "الملفات والمواد",
        "url": "/ELearning/GetStudentElearningCourses", "page": "/ELearning/StudentElearning",
        "method": "GET", "parse": parse_files,
        "tracked": ("name",),
        "on_new": file_on_new, "on_change": lambda it, old, new: None,
    },
    {
        "key": "grades", "plural": "الدرجات",
        "url": "/GradeBook/StudentAssignmentsAndQuizes", "page": "/GradeBook/StudentGradeBook",
        "method": "POST", "parse": parse_grades,
        "tracked": ("grade", "max"),
        "on_new": grade_on_new, "on_change": grade_on_change,
        "summary": lambda items: f" منهم {sum(1 for i in items.values() if i.get('grade') is not None)} فيهم درجة",
    },
    {
        "key": "final_results", "plural": "النتيجة النهائية",
        "url": "/FinalResult/StudentResult", "page": "/FinalResult/Results",
        "method": "POST", "parse": parse_final_results,
        "tracked": ("name", "grade", "status", "sgpa", "cgpa", "reason"),
        "on_new": fr_on_new, "on_change": fr_on_change,
    },
]


def fetch_json(session, mon):
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": urljoin(BASE + "/", mon["page"]),
    }
    if mon["method"] == "POST":
        headers["Content-Type"] = "application/json; charset=utf-8"

    def get():
        r = session.request(mon["method"], urljoin(BASE + "/", mon["url"]), headers=headers, timeout=TIMEOUT)
        r.raise_for_status()
        return r

    r = with_retry(get, label=f"fetch {mon['key']}")
    try:
        data = r.json()
    except ValueError:
        head = re.sub(r"\s+", " ", r.text[:120])
        raise RuntimeError(f"response is not JSON (session problem?) status={r.status_code} starts: {head!r}")
    if data == -1:
        raise RuntimeError("session died (-1)")
    if data is None:
        raise RuntimeError("empty response")
    return data


def check_api(session, state, mon):
    items = mon["parse"](fetch_json(session, mon))
    current = {i: {k: it.get(k) for k in mon["tracked"]} for i, it in items.items()}
    store = state.setdefault("api", {})
    print(f"{mon['key']}: {len(items)} items")

    if mon["key"] not in store:  # first time: save silently as baseline
        extra = mon["summary"](items) if "summary" in mon else ""
        telegram(f"✅ <b>بدأت مراقبة {esc(mon['plural'])}</b>\n{LINE}\n📦 العدد الحالي: {len(current)}{esc(extra)}")
        store[mon["key"]] = current
        return items

    old_all = store[mon["key"]]
    events = []
    for i, it in items.items():
        old = old_all.get(i)
        event = mon["on_new"](it) if old is None else mon["on_change"](it, old, current[i])
        if event:
            events.append(event)

    if events:
        parts = [f"🔔 <b>تحديث في {esc(mon['plural'])}</b>  ({len(events)})"]
        parts += events[:MAX_EVENTS]
        if len(events) > MAX_EVENTS:
            parts.append(f"... و{len(events) - MAX_EVENTS} كمان")
        link = urljoin(BASE + "/", mon["page"])
        parts.append(f'🔗 <a href="{html.escape(link)}">فتح الصفحة</a>')
        telegram_long("\n\n".join(parts))
    store[mon["key"]] = {**old_all, **current}
    return items


# ------------------------------------------- reports, reminders, Telegram commands
def telegram_long(text, limit=3800):
    chunk = ""
    for line in text.split("\n"):
        if chunk and len(chunk) + len(line) + 1 > limit:
            telegram(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        telegram(chunk)


def num(x):
    try:
        return f"{float(x):g}"
    except (TypeError, ValueError):
        return str(x)


def score(g, mx):
    if g is None:
        return "--"
    if g == "":
        return "اتصحح"
    return f"{num(g)} / {num(mx)}" if mx not in (None, "") else num(g)


def passed_mark(p):
    return " ✔ ناجح" if p == 1 else " ✖ راسب" if p == 0 else ""


def time_text(it):
    if it["state"] == "upcoming":
        return f"⏳ يفتح {fmt_dt(it['start'])}"
    if it["state"] == "closed":
        return "🔒 مقفول" + (f"\n📅 اتقفل: {fmt_dt(it['end'])}" if parse_dt(it.get("end")) else "")
    return closes_text(it["remaining"], it.get("end"))


def by_course(items):
    out = {}
    for it in items.values():
        out.setdefault(it["course"], []).append(it)
    return out


def report_assignments(items):
    if not items:
        return "📝 <b>الاسيمنتات</b>\n" + LINE + "\nمفيش اسيمنتات متسجلة."
    lines = [f"📝 <b>حالة الاسيمنتات</b>  ({len(items)})", LINE]
    for course, its in by_course(items).items():
        lines += ["", f"📚 <b>{esc(course)}</b>"]
        for it in its:
            if it["submitted"]:
                status = "✅ اتسلّم" + (" (متأخر)" if it["late"] else "")
                if it["grade"] is None:
                    grade = "لسه ماتصححش"
                else:
                    grade = f"{score(it['grade'], it['max'])}{passed_mark(it['passed'])}"
            else:
                status, grade = "❌ لسه ماتسلمش", None
            lines.append(f"▫️ <b>{esc(it['name'])}</b>")
            lines.append(f"    {esc(status)}")
            if grade:
                lines.append(f"    🎯 الدرجة: {esc(grade)}")
            lines.append("    " + esc(time_text(it)).replace("\n", "\n    "))
    return "\n".join(lines)


def report_quizzes(items):
    if not items:
        return "🧪 <b>الكويزات</b>\n" + LINE + "\nمفيش كويزات متسجلة."
    lines = [f"🧪 <b>حالة الكويزات</b>  ({len(items)})", LINE]
    for course, its in by_course(items).items():
        lines += ["", f"📚 <b>{esc(course)}</b>"]
        for it in its:
            if it["inprogress"]:
                status = "⏳ محاولة شغالة"
            elif it["attempts"] == 0:
                status = "❌ لسه ماتحلش"
            else:
                status = f"✅ اتحل (محاولات: {it['attempts']})"
            lines.append(f"▫️ <b>{esc(it['name'])}</b>")
            lines.append(f"    {esc(status)}")
            if it["grade"] is not None:
                lines.append(f"    🎯 الدرجة: {esc(score(it['grade'], it['max']) + passed_mark(it['passed']))}")
            lines.append("    " + esc(time_text(it)).replace("\n", "\n    "))
    return "\n".join(lines)


def report_grades(items):
    if not items:
        return "📊 <b>الدرجات</b>\n" + LINE + "\nمفيش درجات متسجلة لسه."
    lines = ["📊 <b>الدرجات</b>", LINE]
    for course, its in by_course(items).items():
        graded = [i for i in its if i.get("grade") is not None]
        lines += ["", f"📚 <b>{esc(course)}</b>"]
        for i in graded:
            extra = f" ({i['percent']})" if i.get("percent") not in (None, "") else ""
            state = f" · {i['status']}" if i.get("status") not in (None, "") else ""
            lines.append(f"▫️ {esc(i['name'])}\n    🎯 <b>{esc(score(i['grade'], i['max']))}</b>{esc(extra)}{esc(state)}")
        if len(its) > len(graded):
            lines.append(f"    (و{len(its) - len(graded)} لسه من غير درجة)")
    return "\n".join(lines)


def report_meetings(items):
    opened = [i for i in items.values() if i["state"] == "open"]
    upcoming = [i for i in items.values() if i["state"] == "upcoming"]
    closed = sum(1 for i in items.values() if i["state"] == "closed")
    lines = ["🎥 <b>الميتنجات</b>", LINE]
    if opened:
        lines += ["", "🔴 <b>مفتوح دلوقتي</b>"]
        lines += [f"▫️ <b>{esc(i['name'])}</b>\n    📚 {esc(i['course'])}\n    {esc(i['status']).replace(chr(10), chr(10) + '    ')}" for i in opened]
    if upcoming:
        lines += ["", "⏳ <b>جاي</b>"]
        lines += [f"▫️ <b>{esc(i['name'])}</b>\n    📚 {esc(i['course'])}\n    {esc(i['status']).replace(chr(10), chr(10) + '    ')}" for i in upcoming]
    if not opened and not upcoming:
        lines += ["", "مفيش ميتنجات مفتوحة أو جاية."]
    if closed:
        lines += ["", f"(و{closed} ميتنج خلصوا)"]
    return "\n".join(lines)


def report_todo(fresh):
    todo_a = [i for i in fresh["assignments"].values() if i["pending"]]
    todo_q = [i for i in fresh["quizzes"].values() if i["pending"]]
    live = [i for i in fresh["meetings"].values() if i["state"] == "open"]
    soon = [i for i in fresh["meetings"].values() if i["state"] == "upcoming"][:3]
    lines = ["📌 <b>المطلوب دلوقتي</b>", LINE]

    def block(title, its, status_key=None):
        out = ["", f"<b>{title}</b>"]
        for i in its:
            when = i["status"] if status_key else time_text(i)
            out.append(f"▫️ <b>{esc(i['name'])}</b>\n    📚 {esc(i['course'])}\n    {esc(when).replace(chr(10), chr(10) + '    ')}")
        return out

    if todo_a:
        lines += block("📝 اسيمنتات مفتوحة وماتسلمتش", todo_a)
    if todo_q:
        lines += block("🧪 كويزات مفتوحة وماتحلتش", todo_q)
    if live:
        lines += block("🔴 ميتنجات مفتوحة دلوقتي", live, "status")
    if not (todo_a or todo_q or live):
        lines += ["", "✅ مفيش حاجة مطلوبة دلوقتي."]
    if soon:
        lines += block("⏳ ميتنجات جاية", soon, "status")
    return "\n".join(lines)


HELP_TEXT = (
    "🤖 <b>الأوامر المتاحة</b>\n" + LINE + "\n"
    "📌 /todo\n    المطلوب دلوقتي\n"
    "📝 /assignments\n    حالة الاسيمنتات (اتسلّمت؟ اتصححت؟)\n"
    "🧪 /quizzes\n    حالة الكويزات\n"
    "📊 /grades\n    كل الدرجات اللي نزلت\n"
    "🎥 /meetings\n    الميتنجات\n\n"
    "⏱ الرد بيوصل بعد نص دقيقة تقريبًا."
)
UNKNOWN_TEXT = "❓ <b>مش فاهم الأمر ده</b>\nاكتب /help عشان تشوف الأوامر."
LOAD_FAIL_TEXT = "⚠️ <b>ما قدرتش أحمّل البيانات من الموقع دلوقتي</b>\nجرّب كمان شوية."

BOT_COMMANDS = [
    {"command": "todo", "description": "المطلوب دلوقتي"},
    {"command": "assignments", "description": "حالة الاسيمنتات"},
    {"command": "quizzes", "description": "حالة الكويزات"},
    {"command": "grades", "description": "كل الدرجات"},
    {"command": "meetings", "description": "الميتنجات"},
    {"command": "help", "description": "قايمة الأوامر"},
]

ALIASES = {
    "grades": "grades", "درجات": "grades", "الدرجات": "grades",
    "assignments": "assignments", "اسيمنتات": "assignments", "الاسيمنتات": "assignments", "واجبات": "assignments",
    "quizzes": "quizzes", "كويزات": "quizzes", "الكويزات": "quizzes",
    "meetings": "meetings", "ميتنجات": "meetings", "الميتنجات": "meetings",
    "todo": "todo", "المطلوب": "todo", "مطلوب": "todo",
    "help": "help", "start": "help", "مساعدة": "help",
}

# command -> (data it needs, how to build the reply)
REPORTS = {
    "grades": (("grades",), lambda f: report_grades(f["grades"])),
    "assignments": (("assignments",), lambda f: report_assignments(f["assignments"])),
    "quizzes": (("quizzes",), lambda f: report_quizzes(f["quizzes"])),
    "meetings": (("meetings",), lambda f: report_meetings(f["meetings"])),
    "todo": (("assignments", "quizzes", "meetings"), report_todo),
}


def tg_updates(offset):
    params = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if offset is not None:
        params["offset"] = offset
    r = requests.get(
        f"https://api.telegram.org/bot{env('TG_TOKEN')}/getUpdates", params=params, timeout=TIMEOUT
    )
    r.raise_for_status()
    return r.json().get("result", [])


def set_bot_commands():
    r = requests.post(
        f"https://api.telegram.org/bot{env('TG_TOKEN')}/setMyCommands",
        json={"commands": BOT_COMMANDS},
        timeout=TIMEOUT,
    )
    r.raise_for_status()


def webhook_active():
    r = requests.get(f"https://api.telegram.org/bot{env('TG_TOKEN')}/getWebhookInfo", timeout=TIMEOUT)
    r.raise_for_status()
    return bool(r.json().get("result", {}).get("url"))


def command_of(text):
    words = (text or "").strip().lstrip("/").split()
    return ALIASES.get(words[0].split("@")[0].lower()) if words else None


def handle_commands(state, fresh):
    if with_retry(webhook_active):  # commands arrive through the relay (worker.js) and run on their own
        return
    if "_tg_offset" not in state:  # first time: ignore old chat history, show the menu
        old = with_retry(tg_updates, None)
        state["_tg_offset"] = max((u["update_id"] for u in old), default=0) + 1
        try:
            set_bot_commands()
        except Exception as e:
            print(f"setMyCommands failed: {e}")
        with_retry(telegram, "✅ <b>الأوامر اتفعلت</b>\n\n" + HELP_TEXT)
        return

    owner = env("TG_CHAT_ID")
    for u in with_retry(tg_updates, state["_tg_offset"]):
        state["_tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != owner:  # only answer the owner
            save(state)
            continue
        cmd = command_of(msg.get("text"))
        if cmd is None:
            with_retry(telegram, UNKNOWN_TEXT)
        elif cmd == "help":
            with_retry(telegram, HELP_TEXT)
        else:
            needs, build = REPORTS[cmd]
            if all(k in fresh for k in needs):
                with_retry(telegram_long, build(fresh))
            else:
                with_retry(telegram, LOAD_FAIL_TEXT)
        save(state)


def run_command(text):
    """Triggered by the relay the moment you send a command on Telegram."""
    cmd = command_of(text)
    if cmd is None:
        telegram(UNKNOWN_TEXT)
        return
    if cmd == "help":
        telegram(HELP_TEXT)
        return
    needs, build = REPORTS[cmd]
    by_key = {m["key"]: m for m in API_MONITORS}
    try:
        session = requests.Session()
        session.headers["User-Agent"] = UA
        login(session)
        fresh = {k: by_key[k]["parse"](fetch_json(session, by_key[k])) for k in needs}
    except (Exception, SystemExit) as e:  # login() exits on a wrong password
        log_error("telegram command", e) if isinstance(e, Exception) else print(f"ERROR [telegram command] {e}")
        telegram(LOAD_FAIL_TEXT)
        sys.exit(1)
    telegram_long(build(fresh))


REMIND_HOURS = (24, 3)


def parse_remaining(text):
    """'2 days 3 hours' / '05:30:00' / Arabic -> timedelta, or None if the format is unknown."""
    if not text:
        return None
    t = str(text).lower()
    total, found = 0, False
    for pattern, secs in (
        (r"(\d+)\s*(?:days?|d\b|يوم|أيام|ايام)", 86400),
        (r"(\d+)\s*(?:hours?|hrs?|h\b|ساعة|ساعات|ساعه)", 3600),
        (r"(\d+)\s*(?:minutes?|mins?|m\b|دقيقة|دقائق|دقيقه)", 60),
    ):
        for m in re.finditer(pattern, t):
            total += int(m.group(1)) * secs
            found = True
    for word, secs in (("يومين", 172800), ("ساعتين", 7200), ("دقيقتين", 120)):
        if word in t:
            total += secs
            found = True
    if found:
        return timedelta(seconds=total)
    m = re.search(r"(\d+):(\d{2})(?::(\d{2}))?", t)
    if m:
        return timedelta(hours=int(m.group(1)), minutes=int(m.group(2)), seconds=int(m.group(3) or 0))
    return None


def check_reminders(state, fresh):
    sent_all = state.setdefault("reminders", {})
    seen = set()
    for key, label, todo in (("assignments", "اسيمنت", "ماتسلمش"), ("quizzes", "كويز", "ماتحلش")):
        for iid, it in (fresh.get(key) or {}).items():
            if not it.get("pending"):
                continue
            rid = f"{key}:{iid}"
            seen.add(rid)
            left = parse_remaining(it.get("remaining"))
            if left is None:
                continue
            hours = left.total_seconds() / 3600
            reached = [h for h in REMIND_HOURS if hours <= h]
            sent = sent_all.get(rid, [])
            if reached and any(h not in sent for h in reached):
                tight = "3 ساعات" if min(reached) == 3 else "24 ساعة"
                telegram(
                    card(
                        f"⏰ تذكير: باقي أقل من {tight} على قفل {label} و{todo}",
                        ("📚", it["course"]),
                        ("📝", it["name"]),
                        ("🟢 يقفل بعد:", remaining_ar(it["remaining"], it.get("end"))),
                        ("📅 الميعاد:", fmt_dt(it["end"]) if parse_dt(it.get("end")) else None),
                    )
                )
                sent_all[rid] = sorted(set(sent) | set(reached))
    # forget finished items, but only for lists we actually loaded this run
    loaded = tuple(f"{k}:" for k in ("assignments", "quizzes") if k in fresh)
    for rid in list(sent_all):
        if rid.startswith(loaded) and rid not in seen:
            del sent_all[rid]


# ------------------------------------------------- optional generic pages
def clean(text):
    return re.sub(r"\s+", " ", text).strip()


def extract_items(html, selector, ignore=()):
    """Return {hash: text} for every table row on a page."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    items = {}
    for row in soup.select(selector):
        if row.find("tr"):
            continue
        cells = [clean(c.get_text(" ")) for c in row.find_all("td")]
        cells = [c for c in cells if c] or [clean(row.get_text(" "))]
        text = " | ".join(cells)
        for pattern in ignore:
            text = re.sub(pattern, "", text, flags=re.I)
        text = clean(text)
        if text:
            items[hashlib.sha1(text.encode("utf-8")).hexdigest()] = text
    return items


def check_page(session, state, index, page):
    name = page["name"]
    url = urljoin(BASE + "/", page["url"])
    r = with_retry(lambda: session.get(url, timeout=TIMEOUT), label=f"page {name}")
    r.raise_for_status()
    if "txtPass" in r.text:
        raise RuntimeError("redirected to login page")

    if page.get("dump") and name not in state.get("_dumped", []):
        raw = r.text.replace(env("DULMS_USER"), "USER_ID")
        telegram_file(f"page_{index}.html", raw.encode("utf-8"), f"{index}. {name}\n{url}")
        state.setdefault("_dumped", []).append(name)

    items = extract_items(r.text, page.get("selector", "tr"), page.get("ignore", []))
    if name not in state:
        state[name] = sorted(items)
        telegram(f"✅ <b>بدأت مراقبة «{esc(name)}»</b>\n{LINE}\n📦 العدد الحالي: {len(items)}")
        return
    old = set(state[name])
    new = [t for h, t in items.items() if h not in old]
    if new:
        lines = [f"🔔 <b>جديد في {esc(name)}</b>  ({len(new)})", LINE]
        lines += [f"▫️ {esc(t[:300])}" for t in new[:MAX_EVENTS]]
        lines.append(f'🔗 <a href="{html.escape(url)}">فتح الصفحة</a>')
        telegram("\n".join(lines))
    state[name] = sorted(old | set(items))


# ------------------------------------------------------------------ main
def main():
    command = os.environ.get("TG_TEXT", "").strip()
    if command:  # a command from Telegram: answer it and stop (state is not touched)
        run_command(command)
        return

    pages = json.loads(PAGES_FILE.read_text(encoding="utf-8")) if PAGES_FILE.exists() else []
    first_run = not STATE_FILE.exists()
    state = {} if first_run else json.loads(STATE_FILE.read_text(encoding="utf-8"))

    session = requests.Session()
    session.headers["User-Agent"] = UA
    try:
        login(session)
    except SystemExit:
        raise
    except Exception as e:
        log_error("login", e)
        sys.exit(1)
    if first_run:
        telegram("✅ <b>تسجيل الدخول نجح وتليجرام شغال</b>")

    failures = []
    fresh = {}
    for mon in API_MONITORS:
        if over_budget():
            print(f"::warning::time budget used up, skipping {mon['key']} until the next run")
            failures.append(f"{mon['key']} (skipped: time budget)")
            continue
        try:
            fresh[mon["key"]] = check_api(session, state, mon)
            save(state)
        except Exception as e:  # keep checking the rest
            failures.append(mon["key"])
            log_error(mon["key"], e)

    for step in (check_reminders, handle_commands):
        try:
            step(state, fresh)
            save(state)
        except Exception as e:
            failures.append(step.__name__)
            log_error(step.__name__, e)

    for index, page in enumerate(pages, 1):
        if over_budget():
            failures.append(f"{page.get('name')} (skipped: time budget)")
            continue
        try:
            check_page(session, state, index, page)
            save(state)
        except Exception as e:
            failures.append(str(page.get("name")))
            log_error(str(page.get("name")), e)

    # changes once a month -> one small commit, keeps GitHub's schedule alive
    state["_heartbeat"] = datetime.now(timezone.utc).strftime("%Y-%m")
    save(state)
    took = time.monotonic() - RUN_START
    print(f"SUMMARY took={took:.1f}s ok={len(API_MONITORS) - len(failures)} failed={failures or 'none'}")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
