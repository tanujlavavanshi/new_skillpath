import os
import csv
import io
import json
import math
import sqlite3
import time
import secrets
import smtplib
from email.message import EmailMessage
from urllib.parse import urlencode
from datetime import date, datetime, timedelta
from functools import wraps
from concurrent.futures import ThreadPoolExecutor

import requests
from dotenv import load_dotenv
from flask import (
    Flask, render_template, request, redirect, session,
    url_for, flash, jsonify, Response
)
from itsdangerous import URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)  # correct https links behind Render

GID = os.environ.get("GOOGLE_CLIENT_ID")
GSEC = os.environ.get("GOOGLE_CLIENT_SECRET")
KEY = os.environ.get("GEMINI_API_KEY", "")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
USE_SEARCH = os.environ.get("USE_SEARCH") == "1"  # live Google Search needs a paid Gemini tier
DBURL = os.environ.get("DATABASE_URL")
DBFILE = os.environ.get("DB_PATH", "users.db")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


# ---------------- STEP 1: database ----------------
def q(sql, args=(), one=False):
    if DBURL:
        import psycopg2
        import psycopg2.extras
        con = psycopg2.connect(DBURL)
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        sql = sql.replace("?", "%s")
    else:
        con = sqlite3.connect(DBFILE)
        con.row_factory = sqlite3.Row
        cur = con.cursor()
    try:
        cur.execute(sql, args if args else None)
        rows = cur.fetchall() if cur.description else []
        con.commit()
    finally:
        con.close()
    return (rows[0] if rows else None) if one else rows


pk_type = "SERIAL PRIMARY KEY" if DBURL else "INTEGER PRIMARY KEY AUTOINCREMENT"
q(f"CREATE TABLE IF NOT EXISTS users(id {pk_type}, name TEXT, email TEXT UNIQUE, pw TEXT)")
q(
    f"CREATE TABLE IF NOT EXISTS reports("
    f"id {pk_type}, uid INTEGER, token TEXT UNIQUE, role TEXT, company TEXT, "
    f"pct INTEGER, shared INTEGER DEFAULT 0, created TEXT, data TEXT)"
)
q(
    "CREATE TABLE IF NOT EXISTS pending_tests("
    "id TEXT PRIMARY KEY, uid INTEGER, profile TEXT, questions TEXT, created TEXT)"
)


def ensure_column(table, col, col_def):
    if DBURL:
        q(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {col_def}")
    else:
        cols = [r["name"] for r in q(f"PRAGMA table_info({table})")]
        if col not in cols:
            q(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")


for _col, _def in [
    ("role", "TEXT DEFAULT 'user'"),
    ("suspended", "INTEGER DEFAULT 0"),
    ("created_at", "TEXT"),
    ("target_role", "TEXT"),
    ("target_company", "TEXT"),
    ("years_exp", "TEXT"),
    ("skills", "TEXT"),
    ("streak_count", "INTEGER DEFAULT 0"),
    ("last_quiz_date", "TEXT"),
]:
    ensure_column("users", _col, _def)

q(
    f"CREATE TABLE IF NOT EXISTS ai_logs("
    f"id {pk_type}, uid INTEGER, action TEXT, model TEXT, status TEXT, "
    f"latency_ms INTEGER, error_msg TEXT, created_at TEXT)"
)
q(
    f"CREATE TABLE IF NOT EXISTS audit_logs("
    f"id {pk_type}, admin_id INTEGER, admin_email TEXT, action TEXT, "
    f"target_type TEXT, target_id TEXT, details TEXT, created_at TEXT)"
)
q(
    f"CREATE TABLE IF NOT EXISTS question_bank("
    f"id {pk_type}, role TEXT, skill TEXT, question TEXT, options TEXT, "
    f"answer INTEGER, why TEXT, status TEXT DEFAULT 'pending', times_used INTEGER DEFAULT 0, created_at TEXT)"
)
q(
    f"CREATE TABLE IF NOT EXISTS feedback("
    f"id {pk_type}, uid INTEGER, user_email TEXT, report_token TEXT, rating INTEGER, "
    f"category TEXT, message TEXT, status TEXT DEFAULT 'open', admin_reply TEXT, created_at TEXT)"
)
q(
    f"CREATE TABLE IF NOT EXISTS announcements("
    f"id {pk_type}, title TEXT, message TEXT, level TEXT DEFAULT 'info', active INTEGER DEFAULT 1, created_at TEXT)"
)
q("CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY, value TEXT)")


def get_setting(key, default=""):
    row = q("SELECT value FROM app_settings WHERE key=?", (key,), one=True)
    return row["value"] if row else default


def set_setting(key, value):
    if DBURL:
        q(
            "INSERT INTO app_settings(key, value) VALUES(?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (key, str(value)),
        )
    else:
        q("INSERT OR REPLACE INTO app_settings(key, value) VALUES(?, ?)", (key, str(value)))


def bootstrap_admin():
    if not ADMIN_EMAIL:
        return
    u = q("SELECT * FROM users WHERE email=?", (ADMIN_EMAIL,), one=True)
    if u:
        if u["role"] != "admin":
            q("UPDATE users SET role='admin' WHERE id=?", (u["id"],))
    elif ADMIN_PASSWORD and len(ADMIN_PASSWORD) >= 6:
        q(
            "INSERT INTO users(name, email, pw, role, created_at) VALUES(?,?,?,?,?)",
            ("Admin", ADMIN_EMAIL, generate_password_hash(ADMIN_PASSWORD), "admin", date.today().isoformat()),
        )


bootstrap_admin()


# ---------------- STEP 2: the AI ----------------
AI_HTTP = requests.Session()


def log_ai_call(uid, action, model, status, latency_ms, error_msg=""):
    try:
        q(
            "INSERT INTO ai_logs(uid, action, model, status, latency_ms, error_msg, created_at) VALUES(?,?,?,?,?,?,?)",
            (uid, action, model, status, latency_ms, (error_msg or "")[:300], datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")),
        )
    except Exception:
        pass


def parse_ai_json(text):
    start_idx = text.find("{")
    end_idx = text.rfind("}")
    if start_idx == -1 or end_idx == -1:
        raise ValueError("No JSON object in AI response")
    raw = text[start_idx:end_idx + 1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        import re
        cleaned = re.sub(r",\s*([}\]])", r"\1", raw)
        return json.loads(cleaned)


def ask_ai(prompt, search=False, action="general", uid=None):
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    if search:
        body["tools"] = [{"google_search": {}}]
    else:
        body["generationConfig"] = {"responseMimeType": "application/json"}
    primary_model = get_setting("gemini_model", MODEL) or MODEL
    models = list(dict.fromkeys([
        primary_model,
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-flash-latest",
        "gemini-flash-lite-latest",
    ]))
    last = ""
    for model in models:
        t0 = time.perf_counter()
        try:
            r = AI_HTTP.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": KEY},
                json=body,
                timeout=25,
            )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            if r.ok:
                text = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                parsed = parse_ai_json(text)
                log_ai_call(uid, action, model, "success", latency_ms)
                return parsed
            last = f"{r.status_code}: {r.text[:200]}"
            log_ai_call(uid, action, model, "error", latency_ms, last)
            if r.status_code not in (404, 429, 500, 503):
                raise RuntimeError(last)
        except RuntimeError:
            raise
        except Exception as exc:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            last = str(exc)[:200]
            log_ai_call(uid, action, model, "error", latency_ms, last)
        time.sleep(0.5)
    raise RuntimeError(last)


def save_questions_to_bank(role, questions):
    today = date.today().isoformat()
    for qq in questions:
        q_text = (qq.get("q") or "").strip()
        if not q_text:
            continue
        exists = q("SELECT id FROM question_bank WHERE question=?", (q_text,), one=True)
        if not exists:
            q(
                "INSERT INTO question_bank(role, skill, question, options, answer, why, status, times_used, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    role,
                    qq.get("skill", "General"),
                    q_text,
                    json.dumps(qq.get("options", [])),
                    int(qq.get("answer", 0)),
                    qq.get("why", ""),
                    "pending",
                    0,
                    today,
                ),
            )


def make_test(p, uid=None):
    reused = []
    if get_setting("reuse_approved_questions", "1") == "1":
        approved = q("SELECT * FROM question_bank WHERE status='approved' ORDER BY times_used ASC LIMIT 60")
        skills_lower = {s.strip().lower() for s in p.get("skills", [])}
        role_lower = (p.get("role") or "").strip().lower()
        for row in approved:
            if len(reused) >= 10:
                break
            sk = (row["skill"] or "").lower()
            rl = (row["role"] or "").lower()
            if sk in skills_lower or (role_lower and role_lower in rl):
                reused.append(
                    {
                        "skill": row["skill"],
                        "q": row["question"],
                        "options": json.loads(row["options"]),
                        "answer": row["answer"],
                        "why": row["why"] or "",
                    }
                )
                q("UPDATE question_bank SET times_used = times_used + 1 WHERE id=?", (row["id"],))

    needed = 10 - len(reused)
    if needed <= 0:
        return reused[:10]
    fresh = ask_ai(
        f"""You are a technical interviewer. Write {needed} multiple-choice questions to test a candidate for the role "{p['role']}" at "{p['company']}".
The candidate says they know: {', '.join(p['skills'])}. Experience: {p['years']} years.
Cover the claimed skills AND the most important skills for the role. Mix easy, medium and hard. Exactly one option is correct.
Return JSON only: {{"questions":[{{"skill":"short topic name","q":"question","options":["A","B","C","D"],"answer":0,"why":"one line explanation"}}]}}""",
        action="generate_test",
        uid=uid,
    )["questions"]
    save_questions_to_bank(p["role"], fresh)
    return (reused + fresh)[:10]


def make_report(p, topics, score, uid=None):
    web = (
        "Use Google Search to find current, real resources and what this company really asks for. Only include URLs you actually found."
        if USE_SEARCH
        else "Only include well-known, stable URLs (official docs, MDN, freeCodeCamp, GeeksforGeeks, Coursera, YouTube channels)."
    )
    res = "; ".join(f"{t['skill']}: {t['pct']}% ({t['status']})" for t in topics)
    try:
        return ask_ai(
            f"""A candidate wants to become "{p['role']}" at "{p['company']}". Experience: {p['years']} years. Claimed skills: {', '.join(p['skills'])}.
Their test result was {score}% overall. Per topic: {res}. "overconfident" means they answered wrongly while sure.
Be honest and specific. If you are unsure what this company wants, say so. {web}
Break the "roadmap" into 5 to 6 sequential, bite-sized milestone phases (e.g. Week 1: Blind Spot Repair, Week 2: Core Concepts, Week 3: Applied Patterns, Week 4: Mini-Project / System Depth, Week 5: Speed & Edge Cases, Week 6: Mock Interviews), with 2 to 3 concrete tasks per phase.
Return JSON only: {{"readiness_percent":0,"verdict":"one sentence","summary":"3 sentences","strengths":["..."],
"missing_skills":[{{"skill":"","why":"","priority":"High"}}],"company_note":"what this company usually looks for in this role",
"roadmap":[{{"phase":"Week 1","focus":"","tasks":["..."],"resources":[{{"title":"","url":""}}]}}],"interview_tips":["..."]}}""",
            search=USE_SEARCH,
            action="generate_report",
            uid=uid,
        )
    except Exception:
        weak = [t for t in topics if t["status"] in ("weak", "overconfident")]
        strong = [t["skill"] for t in topics if t["status"] == "strong"]
        return {
            "readiness_percent": score,
            "verdict": f"You scored {score}% for {p['role']} at {p['company']}. Focus on repairing blind spots before interviewing.",
            "summary": f"Your diagnostic evaluated {len(topics)} core topics for {p['role']}. "
                       f"You demonstrated strength in {', '.join(strong) if strong else 'foundational concepts'}, "
                       f"while {len(weak)} topic(s) need targeted revision.",
            "strengths": strong or ["Completed full diagnostic assessment"],
            "missing_skills": [
                {
                    "skill": t["skill"],
                    "why": f"Scored {t['pct']}% ({t['status']}) during diagnostic.",
                    "priority": "High" if t["status"] == "overconfident" else "Medium",
                }
                for t in weak
            ],
            "company_note": f"{p['company']} typically evaluates depth in core fundamentals, problem solving, and practical trade-offs for {p['role']}.",
            "roadmap": [
                {
                    "phase": "Week 1: Blind Spot Repair",
                    "focus": weak[0]["skill"] if weak else "Core Fundamentals",
                    "tasks": [f"Review explanations for {t['skill']} in Answer Review" for t in weak[:2]] or ["Review missed questions"],
                    "resources": [],
                },
                {
                    "phase": "Week 2: Applied Practice",
                    "focus": "Hands-on Drills",
                    "tasks": ["Practice 5-10 targeted exercises on weak topics", "Use Blind-Spot Flashcards daily"],
                    "resources": [],
                },
                {
                    "phase": "Week 3: Mock & Calibration",
                    "focus": "Confidence Alignment",
                    "tasks": ["Take the Daily Revision Quiz", f"Retake the {p['role']} diagnostic"],
                    "resources": [],
                },
            ],
            "interview_tips": [
                "Explain your reasoning step-by-step and state assumptions clearly.",
                "Double-check edge cases when you feel highly confident.",
            ],
        }


def live(url):
    try:
        c = requests.head(url, timeout=2, allow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}).status_code
        return c < 400 or c in (403, 405, 429)
    except Exception:
        return False


def clean_links(rep):
    res = [r for ph in rep.get("roadmap", []) for r in ph.get("resources", [])]
    if not res:
        return
    with ThreadPoolExecutor(8) as ex:
        ok = list(ex.map(lambda r: live(r.get("url", "")), res))
    dead = {id(r) for r, k in zip(res, ok) if not k}
    for ph in rep.get("roadmap", []):
        ph["resources"] = [r for r in ph.get("resources", []) if id(r) not in dead]


# ---------------- STEP 3: forgetting-curve & calibration ----------------
def revision(status):
    """Return Ebbinghaus forgetting-curve revision dates (recall threshold 70%)."""
    S = {"overconfident": 1, "weak": 2}.get(status, 0)
    t, out = 0, []
    for _ in range(3 if S else 0):
        t += -S * math.log(0.7)
        out.append((date.today() + timedelta(days=math.ceil(t))).strftime("%d %b"))
        S *= 2.5
    return out


def compute_calibration(review):
    """Compute confidence-vs-accuracy matrix from question review items."""
    high_right = sum(1 for item in review if item.get("conf") == "High" and item.get("ok"))
    high_wrong = sum(1 for item in review if item.get("conf") == "High" and not item.get("ok"))
    low_right = sum(1 for item in review if item.get("conf") != "High" and item.get("ok"))
    low_wrong = sum(1 for item in review if item.get("conf") != "High" and not item.get("ok"))
    total = len(review) or 1
    aligned = high_right + low_wrong
    return {
        "pct": round(100 * aligned / total),
        "high_right": high_right,
        "high_wrong": high_wrong,
        "low_right": low_right,
        "low_wrong": low_wrong,
        "total": len(review),
        "correct": high_right + low_right,
        "unanswered": sum(1 for item in review if item.get("chosen") is None),
    }


def roadmap_task_total(rep):
    return sum(len(ph.get("tasks", [])) for ph in rep.get("roadmap", []))


def ensure_multi_step_roadmap(data):
    """Ensure every roadmap has at least 5 distinct milestones for the curved journey."""
    rep = data.setdefault("rep", {})
    roadmap = rep.get("roadmap") or []
    if len(roadmap) >= 5:
        return False

    old_done = set(data.get("completed_tasks", []))
    expanded = []

    # 1. Split multi-task phases into focused sub-milestones
    for p_idx, ph in enumerate(roadmap):
        tasks = ph.get("tasks") or []
        resources = ph.get("resources") or []
        phase_label = ph.get("phase") or f"Phase {p_idx + 1}"
        focus = ph.get("focus") or "Focused Practice"

        if len(tasks) <= 1 or len(roadmap) + len(tasks) - 1 < 5 and len(tasks) > 1:
            if len(tasks) > 1:
                for t_idx, task in enumerate(tasks):
                    expanded.append(
                        {
                            "phase": f"{phase_label} · Step {t_idx + 1}",
                            "focus": focus if t_idx == 0 else f"{focus} (Practice)",
                            "tasks": [(task, f"{p_idx}-{t_idx}")],
                            "resources": resources if t_idx == 0 else [],
                        }
                    )
            else:
                expanded.append(
                    {
                        "phase": phase_label,
                        "focus": focus,
                        "tasks": [(tasks[0], f"{p_idx}-0")] if tasks else [],
                        "resources": resources,
                    }
                )
        else:
            expanded.append(
                {
                    "phase": phase_label,
                    "focus": focus,
                    "tasks": [(t, f"{p_idx}-{t_idx}") for t_idx, t in enumerate(tasks)],
                    "resources": resources,
                }
            )

    # 2. If still under 5 milestones, add targeted gap & mock milestones from report data
    if len(expanded) < 5:
        for m in rep.get("missing_skills", []):
            if len(expanded) >= 5:
                break
            skill = m.get("skill", "").strip()
            why = m.get("why", "").strip()
            if skill:
                expanded.append(
                    {
                        "phase": f"Milestone {len(expanded) + 1} · {m.get('priority', 'Focus')} Gap",
                        "focus": f"Strengthen {skill}",
                        "tasks": [
                            (f"Review core concepts of {skill}: {why}" if why else f"Review core concepts of {skill}", None),
                            (f"Solve 3 targeted practice exercises on {skill}", None),
                        ],
                        "resources": [],
                    }
                )

    weak_topics = [t for t in data.get("topics", []) if t.get("plan")]
    if len(expanded) < 5 and weak_topics:
        expanded.append(
            {
                "phase": f"Milestone {len(expanded) + 1} · Recall Drill",
                "focus": "Spaced-Repetition Checkpoints",
                "tasks": [
                    (f"Revise {t['skill']} ({t['status']}) on {', '.join(t['plan'])}", None)
                    for t in weak_topics[:3]
                ],
                "resources": [],
            }
        )

    tips = rep.get("interview_tips") or []
    if len(expanded) < 6 and tips:
        company = data.get("p", {}).get("company", "target company")
        expanded.append(
            {
                "phase": f"Milestone {len(expanded) + 1} · Final Stretch",
                "focus": f"{company} Mock Interview Prep",
                "tasks": [(tip, None) for tip in tips[:3]],
                "resources": [],
            }
        )

    new_done = []
    final_roadmap = []
    for new_p_idx, ph in enumerate(expanded):
        clean_tasks = []
        for new_t_idx, (text, old_tid) in enumerate(ph["tasks"]):
            clean_tasks.append(text)
            if old_tid and old_tid in old_done:
                new_done.append(f"{new_p_idx}-{new_t_idx}")
        final_roadmap.append(
            {
                "phase": ph["phase"],
                "focus": ph["focus"],
                "tasks": clean_tasks,
                "resources": ph["resources"],
            }
        )

    rep["roadmap"] = final_roadmap
    data["completed_tasks"] = sorted(set(new_done))
    return True


# ---------------- STEP 4: helpers & auth ----------------
def get_csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(24)
    return session["_csrf"]


def verify_csrf():
    token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    return bool(token and session.get("_csrf") and secrets.compare_digest(token, session["_csrf"]))


def log_audit(action, target_type="", target_id="", details=""):
    u = q("SELECT email FROM users WHERE id=?", (session.get("uid"),), one=True) if "uid" in session else None
    q(
        "INSERT INTO audit_logs(admin_id, admin_email, action, target_type, target_id, details, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            session.get("uid"),
            u["email"] if u else "system",
            action,
            target_type,
            str(target_id),
            details,
            datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )


def is_google_enabled():
    return bool(GID) and get_setting("google_signin_enabled", "1" if GID else "0") == "1"


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if "uid" not in session:
            return redirect(url_for("home"))
        u = q("SELECT id, suspended, role FROM users WHERE id=?", (session["uid"],), one=True)
        if not u or u["suspended"]:
            session.clear()
            flash("Your account is suspended or unavailable.", "error")
            return redirect(url_for("home"))
        session["role"] = u["role"] or "user"
        return f(*a, **k)

    return w


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if "uid" not in session:
            return redirect(url_for("home"))
        u = q("SELECT id, role, suspended FROM users WHERE id=?", (session["uid"],), one=True)
        if not u or u["suspended"] or (u["role"] or "user") != "admin":
            flash("Administrator access is required for that section.", "error")
            return redirect(url_for("setup") if u and not u["suspended"] else url_for("home"))
        session["role"] = "admin"
        return f(*a, **k)

    return w


@app.context_processor
def inject_globals():
    pending_q = q("SELECT COUNT(*) AS c FROM question_bank WHERE status='pending'", one=True)["c"]
    open_fb = q("SELECT COUNT(*) AS c FROM feedback WHERE status='open'", one=True)["c"]
    anns = q("SELECT id, title, message, level FROM announcements WHERE active=1 ORDER BY id DESC")
    return {
        "current_user": (
            {
                "uid": session.get("uid"),
                "name": session.get("name"),
                "role": session.get("role", "user"),
            }
            if "uid" in session
            else None
        ),
        "google_enabled": is_google_enabled(),
        "csrf_token": get_csrf_token(),
        "active_announcements": anns,
        "admin_counts": {"pending_questions": pending_q, "open_feedback": open_fb},
    }


@app.route("/")
def home():
    if "uid" in session:
        if session.get("role") == "admin":
            return redirect(url_for("admin_dashboard"))
        return redirect(url_for("setup"))
    return render_template("home.html", google=is_google_enabled())


def start(u):
    if u["suspended"]:
        flash("Your account has been suspended. Please contact an administrator.", "error")
        return redirect(url_for("home"))
    role = u["role"] or "user"
    session["uid"], session["name"], session["role"] = u["id"], u["name"], role
    if role == "admin":
        return redirect(url_for("admin_dashboard"))
    return redirect(url_for("setup"))


@app.post("/signup")
def signup():
    f = request.form
    name = f["name"].strip()
    email = f["email"].strip().lower()
    pw = f["password"]
    if not name:
        flash("Please enter your name.", "error")
        return redirect("/")
    if len(pw) < 6:
        flash("Password must be at least 6 characters.", "error")
        return redirect("/")
    role = "admin" if (ADMIN_EMAIL and email == ADMIN_EMAIL) else "user"
    try:
        q(
            "INSERT INTO users(name,email,pw,role,created_at) VALUES(?,?,?,?,?)",
            (name, email, generate_password_hash(pw), role, date.today().isoformat()),
        )
    except Exception:
        flash("That email is already registered. Please log in.", "error")
        return redirect("/")
    return start(q("SELECT * FROM users WHERE email=?", (email,), one=True))


@app.post("/login")
def login():
    email = request.form["email"].strip().lower()
    u = q("SELECT * FROM users WHERE email=?", (email,), one=True)
    if u and u["pw"] and check_password_hash(u["pw"], request.form["password"]):
        return start(u)
    if u and not u["pw"]:
        flash("This account uses Google Sign-In. Continue with Google or set a password via Forgot Password.", "error")
        return redirect("/")
    flash("Wrong email or password.", "error")
    return redirect("/")


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")


# ---------------- STEP 5: assessment flow ----------------
@app.route("/setup", methods=["GET", "POST"])
@login_required
def setup():
    if request.method == "POST":
        f = request.form
        session["profile"] = {
            "role": f["role"].strip(),
            "company": f["company"].strip() or "a top company",
            "years": f.get("years") or "0",
            "skills": [s.strip() for s in f.get("skills", "").split(",") if s.strip()] or ["none yet"],
        }
        return redirect(url_for("test"))
    prof = session.get("profile")
    if not prof:
        u = q("SELECT target_role, target_company, years_exp, skills FROM users WHERE id=?", (session["uid"],), one=True)
        if u and (u["target_role"] or u["skills"]):
            prof = {
                "role": u["target_role"] or "",
                "company": u["target_company"] or "",
                "years": u["years_exp"] or "0",
                "skills": [s.strip() for s in (u["skills"] or "").split(",") if s.strip()],
            }
    return render_template("setup.html", p=prof or {})


@app.route("/test", methods=["GET", "POST"])
@login_required
def test():
    p, uid = session.get("profile"), session["uid"]
    if not p:
        return redirect(url_for("setup"))

    if request.method == "GET":
        limit = int(get_setting("daily_test_limit", "5") or 0)
        if limit > 0 and session.get("role") != "admin":
            today_count = q(
                "SELECT COUNT(*) AS c FROM reports WHERE uid=? AND created=?",
                (uid, date.today().isoformat()),
                one=True,
            )["c"]
            if today_count >= limit:
                flash(f"Daily diagnostic limit reached ({limit}/day) to protect free-tier AI quota. Try Daily Revision Quiz or Flashcards!", "error")
                return redirect(url_for("revision_quiz"))
        try:
            qs = make_test(p, uid=uid)
        except Exception as e:
            flash(f"The AI could not create your test ({str(e)[:250]}). Check your API key and try again.", "error")
            return redirect(url_for("setup"))
        test_id = secrets.token_urlsafe(12)
        q("DELETE FROM pending_tests WHERE uid=?", (uid,))
        q(
            "INSERT INTO pending_tests(id,uid,profile,questions,created) VALUES(?,?,?,?,?)",
            (test_id, uid, json.dumps(p), json.dumps(qs), date.today().isoformat()),
        )
        session["test_id"] = test_id
        return render_template("test.html", qs=qs, p=p, test_id=test_id)

    test_id = request.form.get("test_id") or session.get("test_id")
    row = q("SELECT * FROM pending_tests WHERE id=? AND uid=?", (test_id, uid), one=True) if test_id else None
    if not row:
        flash("Your assessment session expired. Starting a fresh test.", "info")
        return redirect(url_for("test"))

    p = json.loads(row["profile"])
    qs = json.loads(row["questions"])

    stats, review = {}, []
    for i, qq in enumerate(qs):
        a = request.form.get(f"a{i}")
        conf = request.form.get(f"c{i}", "Low")
        chosen = None if a is None or a == "" else int(a)
        ok = chosen is not None and chosen == qq["answer"]
        review.append(
            {
                "skill": qq["skill"],
                "q": qq["q"],
                "options": qq["options"],
                "answer": qq["answer"],
                "chosen": chosen,
                "conf": conf,
                "ok": bool(ok),
                "why": qq.get("why", ""),
            }
        )
        s = stats.setdefault(qq["skill"], {"ok": 0, "n": 0, "over": 0})
        s["n"] += 1
        s["ok"] += int(ok)
        s["over"] += int(not ok and conf == "High")

    topics = []
    for name, s in stats.items():
        pct = round(100 * s["ok"] / s["n"])
        st = "strong" if pct >= 70 else ("overconfident" if s["over"] else "weak")
        topics.append({"skill": name, "pct": pct, "status": st, "plan": revision(st)})

    score = round(100 * sum(s["ok"] for s in stats.values()) / len(qs))
    calibration = compute_calibration(review)

    try:
        rep = make_report(p, topics, score, uid=uid)
        clean_links(rep)
    except Exception as e:
        flash(f"The AI could not build your report ({str(e)[:250]}). Please try again.", "error")
        return redirect(url_for("setup"))

    try:
        pct = max(0, min(100, int(rep.get("readiness_percent", score))))
    except (TypeError, ValueError):
        pct = score

    token = secrets.token_urlsafe(9)
    payload = {
        "p": p,
        "rep": rep,
        "topics": topics,
        "pct": pct,
        "score": score,
        "review": review,
        "calibration": calibration,
        "completed_tasks": [],
    }
    ensure_multi_step_roadmap(payload)
    q(
        "INSERT INTO reports(uid,token,role,company,pct,shared,created,data) VALUES(?,?,?,?,?,?,?,?)",
        (uid, token, p["role"], p["company"], pct, 0, date.today().isoformat(), json.dumps(payload)),
    )
    q("DELETE FROM pending_tests WHERE id=?", (test_id,))
    session.pop("test_id", None)
    return redirect(url_for("report", token=token))


# ---------------- STEP 6: report, review, progress, share, pdf/ics ----------------
def load_report_or_404(token):
    r = q("SELECT * FROM reports WHERE token=?", (token,), one=True)
    mine = bool(r) and session.get("uid") == r["uid"]
    if not r or not (mine or r["shared"]):
        return None, None, False
    data = json.loads(r["data"])
    changed = False
    if "calibration" not in data:
        data["calibration"] = compute_calibration(data.get("review", []))
        changed = True
    if "completed_tasks" not in data:
        data["completed_tasks"] = []
        changed = True
    if ensure_multi_step_roadmap(data):
        changed = True
    if changed:
        q("UPDATE reports SET data=? WHERE id=?", (json.dumps(data), r["id"]))
    return r, data, mine


@app.route("/report/<token>")
def report(token):
    r, data, mine = load_report_or_404(token)
    if not r:
        return render_template("not_found.html"), 404
    total_tasks = roadmap_task_total(data.get("rep", {}))
    completed_count = len(data.get("completed_tasks", []))
    return render_template(
        "result.html",
        mine=mine,
        shared=bool(r["shared"]),
        token=token,
        created=r["created"],
        link=url_for("report", token=token, _external=True),
        total_tasks=total_tasks,
        completed_count=completed_count,
        **data,
    )


@app.route("/report/<token>/review")
def review_page(token):
    r, data, mine = load_report_or_404(token)
    if not r:
        return render_template("not_found.html"), 404
    skills = sorted({item.get("skill", "General") for item in data.get("review", [])})
    return render_template(
        "review.html",
        mine=mine,
        shared=bool(r["shared"]),
        token=token,
        created=r["created"],
        skills=skills,
        **data,
    )


@app.post("/report/<token>/progress")
@login_required
def update_progress(token):
    r = q("SELECT * FROM reports WHERE token=? AND uid=?", (token, session["uid"]), one=True)
    if not r:
        return jsonify({"ok": False, "error": "Report not found"}), 404
    body = request.get_json(silent=True) or {}
    task_id = str(body.get("task_id", ""))
    done = bool(body.get("done"))
    data = json.loads(r["data"])
    completed = set(data.get("completed_tasks", []))
    if task_id:
        if done:
            completed.add(task_id)
        else:
            completed.discard(task_id)
    data["completed_tasks"] = sorted(completed)
    q("UPDATE reports SET data=? WHERE id=?", (json.dumps(data), r["id"]))
    total = roadmap_task_total(data.get("rep", {}))
    pct = round(100 * len(completed) / total) if total else 0
    return jsonify({"ok": True, "completed": len(completed), "total": total, "pct": pct})


@app.post("/report/<token>/share")
@login_required
def share(token):
    q("UPDATE reports SET shared = 1 - shared WHERE token=? AND uid=?", (token, session["uid"]))
    r = q("SELECT shared FROM reports WHERE token=? AND uid=?", (token, session["uid"]), one=True)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(
            {
                "ok": bool(r),
                "shared": bool(r["shared"]) if r else False,
                "link": url_for("report", token=token, _external=True),
            }
        )
    return redirect(url_for("report", token=token))


@app.post("/report/<token>/delete")
@login_required
def delete_report(token):
    q("DELETE FROM reports WHERE token=? AND uid=?", (token, session["uid"]))
    flash("Assessment report removed from your history.", "info")
    return redirect(url_for("history"))


@app.route("/report/<token>/retake")
@login_required
def retake_report(token):
    r = q("SELECT data FROM reports WHERE token=? AND uid=?", (token, session["uid"]), one=True)
    if not r:
        flash("Report not found.", "error")
        return redirect(url_for("history"))
    data = json.loads(r["data"])
    session["profile"] = data["p"]
    return redirect(url_for("test"))


@app.route("/report/<token>/calendar.ics")
def export_ics(token):
    r, data, _ = load_report_or_404(token)
    if not r:
        return "This report is private or does not exist.", 404
    base_year = datetime.strptime(r["created"], "%Y-%m-%d").year
    created_date = datetime.strptime(r["created"], "%Y-%m-%d").date()
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//SkillPath//Spaced Repetition//EN",
        "CALSCALE:GREGORIAN",
    ]
    p = data.get("p", {})
    for t in data.get("topics", []):
        for idx, d_str in enumerate(t.get("plan", []), 1):
            try:
                parsed = datetime.strptime(f"{d_str} {base_year}", "%d %b %Y").date()
                if parsed < created_date:
                    parsed = parsed.replace(year=base_year + 1)
            except ValueError:
                continue
            dt = parsed.strftime("%Y%m%d")
            uid_val = f"skillpath-{token}-{t['skill'].replace(' ', '_')}-{idx}@skillpath"
            summary = f"SkillPath Revision ({idx}/3): {t['skill']} — {p.get('role', 'Interview Prep')}"
            desc = f"Topic status: {t['status']} ({t['pct']}%). Target: {p.get('role')} at {p.get('company')}."
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:{uid_val}",
                    f"DTSTART;VALUE=DATE:{dt}",
                    f"SUMMARY:{summary}",
                    f"DESCRIPTION:{desc}",
                    "END:VEVENT",
                ]
            )
    lines.append("END:VCALENDAR")
    filename = f"skillpath-revision-{token}.ics"
    return Response(
        "\r\n".join(lines),
        mimetype="text/calendar",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ---------------- STEP 7: history & progress analytics ----------------
@app.route("/history")
@login_required
def history():
    raw_rows = q(
        "SELECT id, token, role, company, pct, shared, created, data FROM reports WHERE uid=? ORDER BY id ASC",
        (session["uid"],),
    )
    enriched = []
    prev_by_role = {}
    skill_totals = {}

    for row in raw_rows:
        try:
            d = json.loads(row["data"])
        except Exception:
            d = {}
        topics = d.get("topics", [])
        rep = d.get("rep", {})
        completed_tasks = len(d.get("completed_tasks", []))
        total_tasks = roadmap_task_total(rep)
        role_key = row["role"].strip().lower()
        prev_pct = prev_by_role.get(role_key)
        delta = (row["pct"] - prev_pct) if prev_pct is not None else None
        prev_by_role[role_key] = row["pct"]

        for t in topics:
            st = skill_totals.setdefault(t["skill"], {"sum": 0, "n": 0, "last": t["pct"]})
            st["sum"] += t["pct"]
            st["n"] += 1
            st["last"] = t["pct"]

        enriched.append(
            {
                "id": row["id"],
                "token": row["token"],
                "role": row["role"],
                "company": row["company"],
                "pct": row["pct"],
                "score": d.get("score", row["pct"]),
                "shared": bool(row["shared"]),
                "created": row["created"],
                "delta": delta,
                "strong_count": sum(1 for t in topics if t.get("status") == "strong"),
                "weak_count": sum(1 for t in topics if t.get("status") in ("weak", "overconfident")),
                "roadmap_pct": round(100 * completed_tasks / total_tasks) if total_tasks else 0,
                "completed_tasks": completed_tasks,
                "total_tasks": total_tasks,
            }
        )

    chart_data = enriched[-12:]  # chronological for SVG progress curve
    rows_desc = list(reversed(enriched))
    avg_pct = round(sum(r["pct"] for r in enriched) / len(enriched)) if enriched else 0
    best_pct = max((r["pct"] for r in enriched), default=0)
    latest_delta = (enriched[-1]["pct"] - enriched[-2]["pct"]) if len(enriched) >= 2 else None

    skill_summary = sorted(
        [
            {"skill": k, "avg": round(v["sum"] / v["n"]), "last": v["last"], "n": v["n"]}
            for k, v in skill_totals.items()
        ],
        key=lambda x: x["avg"],
        reverse=True,
    )[:8]

    return render_template(
        "history.html",
        rows=rows_desc,
        chart_data=chart_data,
        avg_pct=avg_pct,
        best_pct=best_pct,
        latest_delta=latest_delta,
        skill_summary=skill_summary,
    )


# ---------------- STEP 8: password reset & Google OAuth ----------------
def send_mail(to, subject, body):
    host = os.environ.get("SMTP_HOST")
    if not host:
        print(f"\n[EMAIL NOT CONFIGURED] To: {to}\n{subject}\n{body}\n", flush=True)
        return
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = os.environ["SMTP_USER"], to, subject
    m.set_content(body)
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", 587)), timeout=20) as s:
        s.starttls()
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(m)


def signer():
    return URLSafeTimedSerializer(app.secret_key, salt="pw-reset")


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        if q("SELECT id FROM users WHERE email=?", (email,), one=True):
            try:
                reset_url = url_for("reset", token=signer().dumps(email), _external=True)
                send_mail(email, "Reset your SkillPath password", f"Open this link within 1 hour:\n{reset_url}")
            except Exception as e:
                print("Email failed:", e)
        flash("If that email is registered, a reset link has been sent.", "info")
        return redirect("/")
    return render_template("forgot.html")


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset(token):
    try:
        email = signer().loads(token, max_age=3600)
    except Exception:
        flash("That reset link is invalid or has expired.", "error")
        return redirect(url_for("forgot"))
    if request.method == "POST":
        if len(request.form["password"]) < 6:
            flash("Password must be at least 6 characters.", "error")
            return redirect(request.url)
        q("UPDATE users SET pw=? WHERE email=?", (generate_password_hash(request.form["password"]), email))
        flash("Password updated. Please log in.", "success")
        return redirect("/")
    return render_template("reset.html")


@app.route("/auth/google")
def google_start():
    if not is_google_enabled():
        flash("Google sign-in is not configured yet in .env (GOOGLE_CLIENT_ID).", "error")
        return redirect("/")
    session["oauth"] = secrets.token_urlsafe(16)
    return redirect(
        "https://accounts.google.com/o/oauth2/v2/auth?"
        + urlencode(
            {
                "client_id": GID,
                "redirect_uri": url_for("google_cb", _external=True),
                "response_type": "code",
                "scope": "openid email profile",
                "state": session["oauth"],
                "prompt": "select_account",
            }
        )
    )


@app.route("/auth/google/callback")
def google_cb():
    if request.args.get("state") != session.pop("oauth", None) or "code" not in request.args:
        flash("Google sign-in failed. Please try again.", "error")
        return redirect("/")
    try:
        t = requests.post(
            "https://oauth2.googleapis.com/token",
            timeout=20,
            data={
                "code": request.args["code"],
                "client_id": GID,
                "client_secret": GSEC,
                "redirect_uri": url_for("google_cb", _external=True),
                "grant_type": "authorization_code",
            },
        ).json()
        if "access_token" not in t:
            raise ValueError("Missing access token")
        info = requests.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": "Bearer " + t["access_token"]},
            timeout=20,
        ).json()
    except Exception:
        flash("Google sign-in failed. Please try again.", "error")
        return redirect("/")
    email = (info.get("email") or "").lower()
    if not email or not info.get("email_verified"):
        flash("Google did not return a verified email.", "error")
        return redirect("/")
    u = q("SELECT * FROM users WHERE email=?", (email,), one=True)
    if not u:
        g_role = "admin" if (ADMIN_EMAIL and email == ADMIN_EMAIL) else "user"
        q(
            "INSERT INTO users(name,email,pw,role,created_at) VALUES(?,?,?,?,?)",
            (info.get("name") or email.split("@")[0], email, "", g_role, date.today().isoformat()),
        )
        u = q("SELECT * FROM users WHERE email=?", (email,), one=True)
    return start(u)




# ---------------- STEP 9: user extras (profile, revision, flashcards, planner, feedback) ----------------
def collect_wrong_questions(uid, limit=50):
    rows = q("SELECT data FROM reports WHERE uid=? ORDER BY id DESC LIMIT 10", (uid,))
    items, seen = [], set()
    for r in rows:
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        for item in d.get("review", []):
            if not item.get("ok") and item.get("q") and item["q"] not in seen:
                seen.add(item["q"])
                items.append(item)
                if len(items) >= limit:
                    return items
    return items


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    uid = session["uid"]
    if request.method == "POST":
        if not verify_csrf():
            flash("Invalid security token. Please try again.", "error")
            return redirect(url_for("profile"))
        action = request.form.get("action")
        if action == "delete_account":
            if session.get("role") == "admin":
                flash("Admins cannot self-delete from profile.", "error")
                return redirect(url_for("profile"))
            q("DELETE FROM reports WHERE uid=?", (uid,))
            q("DELETE FROM pending_tests WHERE uid=?", (uid,))
            q("DELETE FROM feedback WHERE uid=?", (uid,))
            q("DELETE FROM users WHERE id=?", (uid,))
            session.clear()
            flash("Your account and all data have been deleted.", "info")
            return redirect(url_for("home"))
        name = request.form.get("name", "").strip()
        if not name:
            flash("Name cannot be empty.", "error")
            return redirect(url_for("profile"))
        q(
            "UPDATE users SET name=?, target_role=?, target_company=?, years_exp=?, skills=? WHERE id=?",
            (
                name,
                request.form.get("target_role", "").strip(),
                request.form.get("target_company", "").strip(),
                request.form.get("years_exp", "0").strip(),
                request.form.get("skills", "").strip(),
                uid,
            ),
        )
        session["name"] = name
        flash("Profile updated.", "success")
        return redirect(url_for("profile"))

    user = q("SELECT * FROM users WHERE id=?", (uid,), one=True)
    fb_items = q("SELECT * FROM feedback WHERE uid=? ORDER BY id DESC LIMIT 10", (uid,))
    return render_template("profile.html", user=user, feedback_items=fb_items)


@app.post("/feedback")
@login_required
def submit_feedback():
    if not verify_csrf():
        flash("Invalid security token.", "error")
        return redirect(request.referrer or url_for("profile"))
    uid = session["uid"]
    u = q("SELECT email FROM users WHERE id=?", (uid,), one=True)
    msg = request.form.get("message", "").strip()
    if not msg:
        flash("Please enter a message.", "error")
        return redirect(request.referrer or url_for("profile"))
    rating_raw = request.form.get("rating")
    rating = int(rating_raw) if rating_raw and rating_raw.isdigit() else None
    q(
        "INSERT INTO feedback(uid, user_email, report_token, rating, category, message, status, created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            uid,
            u["email"] if u else "",
            request.form.get("report_token", "").strip(),
            rating,
            request.form.get("category", "General"),
            msg,
            "open",
            datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    flash("Thank you! Your feedback has been sent to the admin inbox.", "success")
    return redirect(request.referrer or url_for("profile"))


@app.route("/revision", methods=["GET", "POST"])
@login_required
def revision_quiz():
    uid = session["uid"]
    u = q("SELECT streak_count, last_quiz_date FROM users WHERE id=?", (uid,), one=True)
    streak = u["streak_count"] or 0
    if request.method == "POST":
        if not verify_csrf():
            flash("Invalid security token.", "error")
            return redirect(url_for("revision_quiz"))
        items = []
        idx = 0
        while f"q_payload_{idx}" in request.form:
            qq = json.loads(request.form[f"q_payload_{idx}"])
            chosen_raw = request.form.get(f"a{idx}")
            chosen = int(chosen_raw) if chosen_raw is not None and chosen_raw.isdigit() else None
            qq["ok"] = chosen == qq["answer"]
            items.append(qq)
            idx += 1
        correct = sum(1 for it in items if it["ok"])
        today_str = date.today().isoformat()
        yesterday_str = (date.today() - timedelta(days=1)).isoformat()
        last_dt = u["last_quiz_date"]
        if last_dt != today_str:
            streak = (streak + 1) if last_dt == yesterday_str else 1
            q("UPDATE users SET streak_count=?, last_quiz_date=? WHERE id=?", (streak, today_str, uid))
        return render_template("revision.html", streak=streak, results={"correct": correct, "total": len(items), "items": items}, questions=[])

    pool = collect_wrong_questions(uid, limit=25)[:5]
    questions = []
    for item in pool:
        payload = json.dumps(
            {
                "skill": item.get("skill", "General"),
                "q": item["q"],
                "options": item["options"],
                "answer": item["answer"],
                "why": item.get("why", ""),
            }
        )
        questions.append({**item, "payload": payload})
    return render_template("revision.html", streak=streak, questions=questions, results=None)


@app.route("/flashcards")
@login_required
def flashcards():
    pool = collect_wrong_questions(session["uid"], limit=40)
    cards = []
    for item in pool:
        opts = item.get("options") or []
        ans_idx = item.get("answer", 0)
        ans_text = opts[ans_idx] if 0 <= ans_idx < len(opts) else ""
        cards.append(
            {
                "skill": item.get("skill", "General"),
                "q": item.get("q", ""),
                "conf": item.get("conf", "Low"),
                "answer_text": ans_text,
                "why": item.get("why", ""),
            }
        )
    skills = sorted({c["skill"] for c in cards})
    return render_template("flashcards.html", cards=cards, skills=skills)


@app.route("/planner")
@login_required
def planner():
    hours = max(2, min(60, request.args.get("hours", 8, type=int)))
    weeks = max(1, min(12, request.args.get("weeks", 4, type=int)))
    latest = q("SELECT data FROM reports WHERE uid=? ORDER BY id DESC LIMIT 1", (session["uid"],), one=True)
    plan = []
    if latest:
        d = json.loads(latest["data"])
        topics = sorted(d.get("topics", []), key=lambda t: t.get("pct", 100))
        if not topics:
            topics = [{"skill": "Core Interview Prep", "status": "weak"}]
        for w in range(1, weeks + 1):
            slots = []
            per_slot = round(hours / min(3, len(topics)), 1)
            for idx in range(min(3, len(topics))):
                t = topics[(w - 1 + idx) % len(topics)]
                act = "Blind-spot repair & drills" if t.get("status") != "strong" else "Timed mock practice"
                slots.append({"skill": t["skill"], "activity": act, "hrs": per_slot})
            plan.append({"week": w, "focus": slots[0]["skill"] if slots else "Review", "hours": hours, "slots": slots})
    return render_template("planner.html", hours=hours, weeks=weeks, plan=plan)




# ---------------- STEP 10: Admin Console ----------------
def aggregate_admin_calibration():
    rows = q("SELECT data FROM reports")
    cal = {"high_right": 0, "high_wrong": 0, "low_right": 0, "low_wrong": 0}
    for r in rows:
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        c = d.get("calibration") or {}
        for k in cal:
            cal[k] += int(c.get(k, 0))
    return cal


@app.route("/admin")
@admin_required
def admin_dashboard():
    today_str = date.today().isoformat()
    total_users = q("SELECT COUNT(*) AS c FROM users", one=True)["c"]
    suspended_users = q("SELECT COUNT(*) AS c FROM users WHERE suspended=1", one=True)["c"]
    total_reports = q("SELECT COUNT(*) AS c FROM reports", one=True)["c"]
    tests_today = q("SELECT COUNT(*) AS c FROM reports WHERE created=?", (today_str,), one=True)["c"]
    avg_row = q("SELECT AVG(pct) AS a FROM reports", one=True)
    avg_readiness = round(avg_row["a"] or 0)

    ai_total = q("SELECT COUNT(*) AS c FROM ai_logs", one=True)["c"]
    ai_ok = q("SELECT COUNT(*) AS c FROM ai_logs WHERE status='success'", one=True)["c"]
    ai_success_rate = round(100 * ai_ok / ai_total) if ai_total else 100

    days = [(date.today() - timedelta(days=i)) for i in range(13, -1, -1)]
    rep_counts = {r["created"]: r["c"] for r in q("SELECT created, COUNT(*) AS c FROM reports GROUP BY created")}
    usr_counts = {r["created_at"]: r["c"] for r in q("SELECT created_at, COUNT(*) AS c FROM users WHERE created_at IS NOT NULL GROUP BY created_at")}
    daily_series = []
    daily_max = 1
    for dt in days:
        ds = dt.isoformat()
        t_c = rep_counts.get(ds, 0)
        u_c = usr_counts.get(ds, 0)
        daily_max = max(daily_max, t_c, u_c)
        daily_series.append({"date": ds, "label": dt.strftime("%d %b"), "tests": t_c, "signups": u_c})

    pct_rows = q("SELECT pct FROM reports")
    r_low = sum(1 for r in pct_rows if (r["pct"] or 0) < 40)
    r_mid = sum(1 for r in pct_rows if 40 <= (r["pct"] or 0) < 70)
    r_high = sum(1 for r in pct_rows if (r["pct"] or 0) >= 70)
    r_max = max(1, r_low, r_mid, r_high)

    qb_approved = q("SELECT COUNT(*) AS c FROM question_bank WHERE status='approved'", one=True)["c"]
    qb_pending = q("SELECT COUNT(*) AS c FROM question_bank WHERE status='pending'", one=True)["c"]
    qb_flagged = q("SELECT COUNT(*) AS c FROM question_bank WHERE status='flagged'", one=True)["c"]
    qb_total = qb_approved + qb_pending + qb_flagged

    return render_template(
        "admin/dashboard.html",
        kpis={
            "total_users": total_users,
            "suspended_users": suspended_users,
            "total_reports": total_reports,
            "tests_today": tests_today,
            "avg_readiness": avg_readiness,
            "ai_calls": ai_total,
            "ai_success_rate": ai_success_rate,
        },
        daily_series=daily_series,
        daily_max=daily_max,
        cal=aggregate_admin_calibration(),
        readiness_buckets=[
            {"label": "Needs Focus (<40%)", "count": r_low, "pct": round(100 * r_low / r_max), "color": "#9E3B33"},
            {"label": "Developing (40-69%)", "count": r_mid, "pct": round(100 * r_mid / r_max), "color": "#D4AF37"},
            {"label": "Ready (70-100%)", "count": r_high, "pct": round(100 * r_high / r_max), "color": "#2E6F56"},
        ],
        qb_counts={"approved": qb_approved, "pending": qb_pending, "flagged": qb_flagged, "total": qb_total},
        recent_ai=q("SELECT * FROM ai_logs ORDER BY id DESC LIMIT 6"),
        recent_audit=q("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 6"),
    )


@app.route("/admin/insights")
@admin_required
def admin_insights():
    top_roles = q(
        "SELECT role, COUNT(*) AS cnt, ROUND(AVG(pct)) AS avg_pct FROM reports GROUP BY role ORDER BY cnt DESC LIMIT 8"
    )
    top_companies = q(
        "SELECT company, COUNT(*) AS cnt, ROUND(AVG(pct)) AS avg_pct FROM reports GROUP BY company ORDER BY cnt DESC LIMIT 8"
    )
    topic_map = {}
    for r in q("SELECT data FROM reports"):
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        for t in d.get("topics", []):
            sk = t.get("skill", "General")
            entry = topic_map.setdefault(sk, {"skill": sk, "weak_cnt": 0, "total": 0, "sum": 0})
            entry["total"] += 1
            entry["sum"] += t.get("pct", 0)
            if t.get("status") in ("weak", "overconfident"):
                entry["weak_cnt"] += 1
    weak_topics = sorted(
        [{**v, "avg_pct": round(v["sum"] / v["total"]) if v["total"] else 0} for v in topic_map.values()],
        key=lambda x: x["weak_cnt"],
        reverse=True,
    )[:10]
    cal = aggregate_admin_calibration()
    total_answers = sum(cal.values())
    overconf_pct = round(100 * cal["high_wrong"] / total_answers, 1) if total_answers else 0
    return render_template(
        "admin/insights.html",
        top_roles=top_roles,
        top_companies=top_companies,
        weak_topics=weak_topics,
        cal=cal,
        total_answers=total_answers,
        overconf_pct=overconf_pct,
        max_role_cnt=max([r["cnt"] for r in top_roles], default=1),
        max_weak_cnt=max([t["weak_cnt"] for t in weak_topics], default=1),
    )


@app.route("/admin/users")
@admin_required
def admin_users():
    search = request.args.get("q", "").strip().lower()
    role_filter = request.args.get("role", "").strip()
    status_filter = request.args.get("status", "").strip()
    rows = q(
        "SELECT u.*, (SELECT COUNT(*) FROM reports r WHERE r.uid = u.id) AS report_count "
        "FROM users u ORDER BY u.id DESC"
    )
    filtered = []
    for u in rows:
        if search and search not in (u["name"] or "").lower() and search not in (u["email"] or "").lower():
            continue
        if role_filter and (u["role"] or "user") != role_filter:
            continue
        if status_filter == "suspended" and not u["suspended"]:
            continue
        if status_filter == "active" and u["suspended"]:
            continue
        filtered.append(u)
    return render_template(
        "admin/users.html",
        users=filtered,
        search=search,
        role_filter=role_filter,
        status_filter=status_filter,
    )


@app.post("/admin/users/<int:uid>/action")
@admin_required
def admin_user_action(uid):
    if not verify_csrf():
        flash("Invalid security token.", "error")
        return redirect(url_for("admin_users"))
    if uid == session["uid"]:
        flash("You cannot modify your own active admin account here.", "error")
        return redirect(url_for("admin_users"))
    u = q("SELECT * FROM users WHERE id=?", (uid,), one=True)
    if not u:
        flash("User not found.", "error")
        return redirect(url_for("admin_users"))
    action = request.form.get("action")
    if action == "toggle_suspend":
        new_val = 0 if u["suspended"] else 1
        q("UPDATE users SET suspended=? WHERE id=?", (new_val, uid))
        log_audit("suspend_user" if new_val else "unsuspend_user", "user", uid, u["email"])
        flash(f"Updated suspension status for {u['email']}.", "success")
    elif action == "toggle_role":
        new_role = "user" if (u["role"] or "user") == "admin" else "admin"
        q("UPDATE users SET role=? WHERE id=?", (new_role, uid))
        log_audit("change_role", "user", uid, f"{u['email']} -> {new_role}")
        flash(f"{u['email']} role set to {new_role}.", "success")
    elif action == "reset_pw":
        try:
            reset_url = url_for("reset", token=signer().dumps(u["email"]), _external=True)
            send_mail(u["email"], "Reset your SkillPath password", f"Open this link within 1 hour:\n{reset_url}")
            log_audit("trigger_password_reset", "user", uid, u["email"])
            flash(f"Password reset link generated for {u['email']}.", "success")
        except Exception as e:
            flash(f"Could not send reset email: {e}", "error")
    elif action == "delete":
        q("DELETE FROM reports WHERE uid=?", (uid,))
        q("DELETE FROM pending_tests WHERE uid=?", (uid,))
        q("DELETE FROM feedback WHERE uid=?", (uid,))
        q("DELETE FROM users WHERE id=?", (uid,))
        log_audit("delete_user", "user", uid, u["email"])
        flash(f"Deleted user {u['email']}.", "info")
    return redirect(url_for("admin_users"))


@app.route("/admin/reports")
@admin_required
def admin_reports():
    filt = request.args.get("filter", "all")
    where = "WHERE r.shared=1" if filt == "shared" else ""
    reports = q(
        f"SELECT r.id, r.token, r.role, r.company, r.pct, r.shared, r.created, "
        f"u.name AS user_name, u.email AS user_email "
        f"FROM reports r LEFT JOIN users u ON u.id = r.uid {where} ORDER BY r.id DESC"
    )
    all_c = q("SELECT COUNT(*) AS c FROM reports", one=True)["c"]
    shared_c = q("SELECT COUNT(*) AS c FROM reports WHERE shared=1", one=True)["c"]
    return render_template("admin/reports.html", reports=reports, filt=filt, counts={"all": all_c, "shared": shared_c})


@app.post("/admin/reports/<int:rid>/action")
@admin_required
def admin_report_action(rid):
    if not verify_csrf():
        flash("Invalid security token.", "error")
        return redirect(url_for("admin_reports"))
    r = q("SELECT id, token, role, company FROM reports WHERE id=?", (rid,), one=True)
    if not r:
        flash("Report not found.", "error")
        return redirect(url_for("admin_reports"))
    action = request.form.get("action")
    if action == "unshare":
        q("UPDATE reports SET shared=0 WHERE id=?", (rid,))
        log_audit("unshare_report", "report", rid, f"token={r['token']}")
        flash("Report set to private.", "success")
    elif action == "delete":
        q("DELETE FROM reports WHERE id=?", (rid,))
        log_audit("delete_report", "report", rid, f"{r['role']} at {r['company']}")
        flash("Report deleted.", "info")
    return redirect(url_for("admin_reports"))


@app.route("/admin/questions")
@admin_required
def admin_questions():
    status = request.args.get("status", "all")
    where = "" if status == "all" else "WHERE status=?"
    args = () if status == "all" else (status,)
    rows = q(f"SELECT * FROM question_bank {where} ORDER BY id DESC LIMIT 100", args)
    questions = [{**dict(r), "options_list": json.loads(r["options"])} for r in rows]
    counts = {
        "all": q("SELECT COUNT(*) AS c FROM question_bank", one=True)["c"],
        "pending": q("SELECT COUNT(*) AS c FROM question_bank WHERE status='pending'", one=True)["c"],
        "approved": q("SELECT COUNT(*) AS c FROM question_bank WHERE status='approved'", one=True)["c"],
        "flagged": q("SELECT COUNT(*) AS c FROM question_bank WHERE status='flagged'", one=True)["c"],
    }
    return render_template("admin/questions.html", questions=questions, status=status, counts=counts)


@app.post("/admin/questions/<int:qid>/action")
@admin_required
def admin_question_action(qid):
    if not verify_csrf():
        flash("Invalid security token.", "error")
        return redirect(url_for("admin_questions"))
    action = request.form.get("action")
    if action == "approve":
        q("UPDATE question_bank SET status='approved' WHERE id=?", (qid,))
        log_audit("approve_question", "question", qid, "approved")
        flash("Question approved for reuse.", "success")
    elif action == "flag":
        q("UPDATE question_bank SET status='flagged' WHERE id=?", (qid,))
        log_audit("flag_question", "question", qid, "flagged")
        flash("Question flagged.", "info")
    elif action == "delete":
        q("DELETE FROM question_bank WHERE id=?", (qid,))
        log_audit("delete_question", "question", qid, "deleted")
        flash("Question deleted.", "info")
    elif action == "edit":
        opts = [request.form.get(f"opt{i}", "").strip() for i in range(4)]
        ans = int(request.form.get("answer", 0))
        q(
            "UPDATE question_bank SET question=?, options=?, answer=?, why=? WHERE id=?",
            (request.form.get("question", "").strip(), json.dumps(opts), ans, request.form.get("why", "").strip(), qid),
        )
        log_audit("edit_question", "question", qid, "edited")
        flash("Question updated.", "success")
    return redirect(request.referrer or url_for("admin_questions"))


@app.route("/admin/feedback")
@admin_required
def admin_feedback():
    items = q("SELECT * FROM feedback ORDER BY id DESC")
    return render_template("admin/feedback.html", items=items)


@app.post("/admin/feedback/<int:fid>/action")
@admin_required
def admin_feedback_action(fid):
    if not verify_csrf():
        flash("Invalid security token.", "error")
        return redirect(url_for("admin_feedback"))
    action = request.form.get("action")
    reply = request.form.get("reply", "").strip()
    new_status = "open" if action == "reopen" else "resolved"
    q("UPDATE feedback SET status=?, admin_reply=? WHERE id=?", (new_status, reply, fid))
    log_audit("update_feedback", "feedback", fid, f"status={new_status}")
    flash("Feedback updated.", "success")
    return redirect(url_for("admin_feedback"))


@app.route("/admin/announcements", methods=["GET", "POST"])
@admin_required
def admin_announcements():
    if request.method == "POST":
        if not verify_csrf():
            flash("Invalid security token.", "error")
            return redirect(url_for("admin_announcements"))
        action = request.form.get("action")
        if action == "create":
            q(
                "INSERT INTO announcements(title, message, level, active, created_at) VALUES(?,?,?,?,?)",
                (
                    request.form.get("title", "").strip(),
                    request.form.get("message", "").strip(),
                    request.form.get("level", "info"),
                    1,
                    date.today().isoformat(),
                ),
            )
            log_audit("create_announcement", "announcement", "", request.form.get("title", ""))
            flash("Announcement published.", "success")
        elif action == "toggle":
            aid = request.form.get("aid")
            q("UPDATE announcements SET active = 1 - active WHERE id=?", (aid,))
            log_audit("toggle_announcement", "announcement", aid, "toggled")
        elif action == "delete":
            aid = request.form.get("aid")
            q("DELETE FROM announcements WHERE id=?", (aid,))
            log_audit("delete_announcement", "announcement", aid, "deleted")
        return redirect(url_for("admin_announcements"))
    return render_template("admin/announcements.html", items=q("SELECT * FROM announcements ORDER BY id DESC"))


@app.route("/admin/ai-monitor")
@admin_required
def admin_ai_monitor():
    logs = q("SELECT * FROM ai_logs ORDER BY id DESC LIMIT 100")
    total = q("SELECT COUNT(*) AS c FROM ai_logs", one=True)["c"]
    ok = q("SELECT COUNT(*) AS c FROM ai_logs WHERE status='success'", one=True)["c"]
    avg_lat = q("SELECT AVG(latency_ms) AS a FROM ai_logs", one=True)["a"]
    quota = q("SELECT COUNT(*) AS c FROM ai_logs WHERE error_msg LIKE ?", ("%429%",), one=True)["c"]
    return render_template(
        "admin/ai_monitor.html",
        logs=logs,
        stats={
            "total": total,
            "success_rate": round(100 * ok / total) if total else 100,
            "avg_latency": round(avg_lat or 0),
            "quota_errors": quota,
        },
    )


@app.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    if request.method == "POST":
        if not verify_csrf():
            flash("Invalid security token.", "error")
            return redirect(url_for("admin_settings"))
        set_setting("gemini_model", request.form.get("gemini_model", MODEL))
        set_setting("daily_test_limit", request.form.get("daily_test_limit", "5"))
        set_setting("google_signin_enabled", "1" if request.form.get("google_signin_enabled") else "0")
        set_setting("reuse_approved_questions", "1" if request.form.get("reuse_approved_questions") else "0")
        log_audit("update_settings", "settings", "global", f"model={request.form.get('gemini_model')}")
        flash("Platform settings saved.", "success")
        return redirect(url_for("admin_settings"))
    settings = {
        "gemini_model": get_setting("gemini_model", MODEL),
        "daily_test_limit": get_setting("daily_test_limit", "5"),
        "google_signin_enabled": get_setting("google_signin_enabled", "1" if GID else "0"),
        "reuse_approved_questions": get_setting("reuse_approved_questions", "1"),
    }
    return render_template("admin/settings.html", settings=settings)


@app.route("/admin/audit")
@admin_required
def admin_audit():
    return render_template("admin/audit.html", logs=q("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 200"))


@app.route("/admin/export/<kind>")
@admin_required
def admin_export(kind):
    buf = io.StringIO()
    w = csv.writer(buf)
    if kind == "users":
        w.writerow(["id", "name", "email", "role", "suspended", "streak_count", "created_at"])
        for u in q("SELECT id, name, email, role, suspended, streak_count, created_at FROM users ORDER BY id"):
            w.writerow([u["id"], u["name"], u["email"], u["role"], u["suspended"], u["streak_count"], u["created_at"]])
    elif kind == "reports":
        w.writerow(["id", "uid", "role", "company", "readiness_pct", "shared", "created"])
        for r in q("SELECT id, uid, role, company, pct, shared, created FROM reports ORDER BY id"):
            w.writerow([r["id"], r["uid"], r["role"], r["company"], r["pct"], r["shared"], r["created"]])
    elif kind == "analytics":
        w.writerow(["id", "action", "model", "status", "latency_ms", "error_msg", "created_at"])
        for l in q("SELECT id, action, model, status, latency_ms, error_msg, created_at FROM ai_logs ORDER BY id DESC"):
            w.writerow([l["id"], l["action"], l["model"], l["status"], l["latency_ms"], l["error_msg"], l["created_at"]])
    else:
        return "Unknown export type", 404
    log_audit("export_csv", "export", kind, f"{kind}.csv")
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=skillpath_{kind}.csv"},
    )


if __name__ == "__main__":
    app.run(debug=True)
