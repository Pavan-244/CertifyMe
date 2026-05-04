import hashlib
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, current_app, g, jsonify, redirect, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash


EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
RESET_SUCCESS_MESSAGE = (
    "If an account exists for that email, a password reset link has been generated."
)
CATEGORY_LABELS = {
    "technology": "Technology",
    "business": "Business",
    "design": "Design",
    "marketing": "Marketing",
    "data": "Data Science",
    "data science": "Data Science",
    "other": "Other",
}
CATEGORY_VALUES = {
    "Technology": "technology",
    "Business": "business",
    "Design": "design",
    "Marketing": "marketing",
    "Data Science": "data",
    "Other": "other",
}


def utc_now():
    return datetime.now(timezone.utc)


def iso_now():
    return utc_now().isoformat(timespec="seconds")


def normalize_email(email):
    return (email or "").strip().lower()


def is_valid_email(email):
    return bool(EMAIL_RE.match(email or ""))


def create_app(test_config=None):
    app = Flask(__name__, static_folder=None)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-key-change-me"),
        DATABASE=os.path.join(app.instance_path, "admin_portal.sqlite3"),
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )

    if test_config:
        app.config.update(test_config)

    os.makedirs(app.instance_path, exist_ok=True)

    with app.app_context():
        init_db()

    @app.teardown_appcontext
    def close_db(error=None):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.get("/")
    def index():
        return redirect("/sky/admin.html")

    @app.get("/sky/<path:filename>")
    def sky_assets(filename):
        return send_from_directory("sky", filename)

    @app.post("/api/auth/signup")
    def signup():
        payload = request.get_json(silent=True) or {}
        full_name = (payload.get("full_name") or "").strip()
        email = normalize_email(payload.get("email"))
        password = payload.get("password") or ""
        confirm_password = payload.get("confirm_password") or ""

        if not full_name or not email or not password or not confirm_password:
            return api_error("All fields are required.", 400)
        if not is_valid_email(email):
            return api_error("Please enter a valid email address.", 400)
        if len(password) < 8:
            return api_error("Password must be at least 8 characters.", 400)
        if password != confirm_password:
            return api_error("Passwords do not match.", 400)

        db = get_db()
        existing = db.execute("SELECT id FROM admins WHERE email = ?", (email,)).fetchone()
        if existing:
            return api_error("Account already exists.", 409)

        db.execute(
            """
            INSERT INTO admins (full_name, email, password_hash, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (full_name, email, generate_password_hash(password), iso_now()),
        )
        db.commit()
        return jsonify({"message": "Account created successfully."}), 201

    @app.post("/api/auth/login")
    def login():
        payload = request.get_json(silent=True) or {}
        email = normalize_email(payload.get("email"))
        password = payload.get("password") or ""
        remember_me = bool(payload.get("remember_me"))

        if not email or not password:
            return api_error("Invalid email or password", 401)

        admin = get_db().execute(
            "SELECT * FROM admins WHERE email = ?",
            (email,),
        ).fetchone()

        if not admin or not check_password_hash(admin["password_hash"], password):
            return api_error("Invalid email or password", 401)

        session.clear()
        session["admin_id"] = admin["id"]
        session.permanent = remember_me
        return jsonify({"admin": row_to_admin(admin)})

    @app.get("/api/auth/me")
    @login_required
    def current_admin():
        return jsonify({"admin": row_to_admin(request.admin)})

    @app.post("/api/auth/logout")
    def logout():
        session.clear()
        return jsonify({"message": "Signed out successfully."})

    @app.post("/api/auth/forgot-password")
    def forgot_password():
        payload = request.get_json(silent=True) or {}
        email = normalize_email(payload.get("email"))

        if not email or not is_valid_email(email):
            return api_error("Please enter a valid email address.", 400)

        db = get_db()
        admin = db.execute("SELECT id, email FROM admins WHERE email = ?", (email,)).fetchone()
        if admin:
            token = secrets.token_urlsafe(32)
            token_hash = hash_token(token)
            expires_at = utc_now() + timedelta(hours=1)
            db.execute(
                """
                INSERT INTO reset_tokens (admin_id, token_hash, expires_at, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    admin["id"],
                    token_hash,
                    expires_at.isoformat(timespec="seconds"),
                    iso_now(),
                ),
            )
            db.commit()
            reset_link = f"{request.host_url.rstrip('/')}/reset-password/{token}"
            log_reset_link(email, reset_link, expires_at)

        return jsonify({"message": RESET_SUCCESS_MESSAGE})

    @app.get("/reset-password/<token>")
    def reset_password_link(token):
        token_hash = hash_token(token)
        row = get_db().execute(
            """
            SELECT reset_tokens.expires_at, admins.email
            FROM reset_tokens
            JOIN admins ON admins.id = reset_tokens.admin_id
            WHERE reset_tokens.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()

        if not row:
            return clear_reset_page("Invalid reset link.")

        expires_at = datetime.fromisoformat(row["expires_at"])
        if expires_at < utc_now():
            return clear_reset_page("This reset link has expired. Please request a new reset link.")

        return clear_reset_page(
            "This reset link is valid. Password update form is not required for this task."
        )

    @app.get("/api/opportunities")
    @login_required
    def list_opportunities():
        rows = get_db().execute(
            """
            SELECT * FROM opportunities
            WHERE admin_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (request.admin["id"],),
        ).fetchall()
        return jsonify({"opportunities": [row_to_opportunity(row) for row in rows]})

    @app.post("/api/opportunities")
    @login_required
    def create_opportunity():
        opportunity, error = validate_opportunity_payload(request.get_json(silent=True) or {})
        if error:
            return api_error(error, 400)

        db = get_db()
        cursor = db.execute(
            """
            INSERT INTO opportunities (
                admin_id, name, duration, start_date, description, skills_json,
                category, future_opportunities, maximum_applicants, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.admin["id"],
                opportunity["name"],
                opportunity["duration"],
                opportunity["start_date"],
                opportunity["description"],
                json.dumps(opportunity["skills"]),
                opportunity["category"],
                opportunity["future_opportunities"],
                opportunity["maximum_applicants"],
                iso_now(),
                iso_now(),
            ),
        )
        db.commit()
        row = db.execute("SELECT * FROM opportunities WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return jsonify({"opportunity": row_to_opportunity(row)}), 201

    @app.get("/api/opportunities/<int:opportunity_id>")
    @login_required
    def get_opportunity(opportunity_id):
        row = get_owned_opportunity(opportunity_id)
        if not row:
            return api_error("Opportunity not found.", 404)
        return jsonify({"opportunity": row_to_opportunity(row)})

    @app.put("/api/opportunities/<int:opportunity_id>")
    @login_required
    def update_opportunity(opportunity_id):
        existing = get_owned_opportunity(opportunity_id)
        if not existing:
            return api_error("Opportunity not found.", 404)

        opportunity, error = validate_opportunity_payload(request.get_json(silent=True) or {})
        if error:
            return api_error(error, 400)

        db = get_db()
        db.execute(
            """
            UPDATE opportunities
            SET name = ?, duration = ?, start_date = ?, description = ?,
                skills_json = ?, category = ?, future_opportunities = ?,
                maximum_applicants = ?, updated_at = ?
            WHERE id = ? AND admin_id = ?
            """,
            (
                opportunity["name"],
                opportunity["duration"],
                opportunity["start_date"],
                opportunity["description"],
                json.dumps(opportunity["skills"]),
                opportunity["category"],
                opportunity["future_opportunities"],
                opportunity["maximum_applicants"],
                iso_now(),
                opportunity_id,
                request.admin["id"],
            ),
        )
        db.commit()
        row = get_owned_opportunity(opportunity_id)
        return jsonify({"opportunity": row_to_opportunity(row)})

    @app.delete("/api/opportunities/<int:opportunity_id>")
    @login_required
    def delete_opportunity(opportunity_id):
        existing = get_owned_opportunity(opportunity_id)
        if not existing:
            return api_error("Opportunity not found.", 404)

        db = get_db()
        db.execute(
            "DELETE FROM opportunities WHERE id = ? AND admin_id = ?",
            (opportunity_id, request.admin["id"]),
        )
        db.commit()
        return jsonify({"message": "Opportunity deleted successfully."})

    return app


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS admins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS reset_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (admin_id) REFERENCES admins (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS opportunities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            duration TEXT NOT NULL,
            start_date TEXT NOT NULL,
            description TEXT NOT NULL,
            skills_json TEXT NOT NULL,
            category TEXT NOT NULL,
            future_opportunities TEXT NOT NULL,
            maximum_applicants INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (admin_id) REFERENCES admins (id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_opportunities_admin_id
        ON opportunities (admin_id);
        """
    )
    db.commit()


def api_error(message, status_code):
    return jsonify({"error": message}), status_code


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        admin_id = session.get("admin_id")
        if not admin_id:
            return api_error("Authentication required.", 401)

        admin = get_db().execute("SELECT * FROM admins WHERE id = ?", (admin_id,)).fetchone()
        if not admin:
            session.clear()
            return api_error("Authentication required.", 401)

        request.admin = admin
        return view(*args, **kwargs)

    return wrapped


def row_to_admin(row):
    return {
        "id": row["id"],
        "full_name": row["full_name"],
        "email": row["email"],
    }


def row_to_opportunity(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "duration": row["duration"],
        "start_date": row["start_date"],
        "description": row["description"],
        "skills": json.loads(row["skills_json"] or "[]"),
        "category": row["category"],
        "category_value": CATEGORY_VALUES.get(row["category"], "other"),
        "future_opportunities": row["future_opportunities"],
        "maximum_applicants": row["maximum_applicants"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def validate_opportunity_payload(payload):
    name = (payload.get("name") or "").strip()
    duration = (payload.get("duration") or "").strip()
    start_date = (payload.get("start_date") or "").strip()
    description = (payload.get("description") or "").strip()
    future_opportunities = (payload.get("future_opportunities") or "").strip()
    category_raw = (payload.get("category") or "").strip()
    category = CATEGORY_LABELS.get(category_raw.lower())

    skills_raw = payload.get("skills")
    if isinstance(skills_raw, list):
        skills = [str(skill).strip() for skill in skills_raw if str(skill).strip()]
    elif isinstance(skills_raw, str):
        skills = [skill.strip() for skill in skills_raw.split(",") if skill.strip()]
    else:
        skills = []

    maximum_applicants_raw = payload.get("maximum_applicants")
    maximum_applicants = None
    if maximum_applicants_raw not in (None, ""):
        try:
            maximum_applicants = int(maximum_applicants_raw)
        except (TypeError, ValueError):
            return None, "Maximum Applicants must be a number."
        if maximum_applicants <= 0:
            return None, "Maximum Applicants must be greater than zero."

    if not name:
        return None, "Opportunity Name is required."
    if not duration:
        return None, "Duration is required."
    if not start_date:
        return None, "Start Date is required."
    if not description:
        return None, "Description is required."
    if not skills:
        return None, "Skills to Gain is required."
    if not category:
        return None, "Category is required."
    if not future_opportunities:
        return None, "Future Opportunities is required."

    return {
        "name": name,
        "duration": duration,
        "start_date": start_date,
        "description": description,
        "skills": skills,
        "category": category,
        "future_opportunities": future_opportunities,
        "maximum_applicants": maximum_applicants,
    }, None


def get_owned_opportunity(opportunity_id):
    return get_db().execute(
        """
        SELECT * FROM opportunities
        WHERE id = ? AND admin_id = ?
        """,
        (opportunity_id, request.admin["id"]),
    ).fetchone()


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def log_reset_link(email, reset_link, expires_at):
    current_app.logger.info(
        "Password reset link for %s: %s (expires %s)",
        email,
        reset_link,
        expires_at.isoformat(timespec="seconds"),
    )
    log_path = os.path.join(current_app.instance_path, "reset_links.log")
    with open(log_path, "a", encoding="utf-8") as log_file:
        log_file.write(
            f"{iso_now()} email={email} expires={expires_at.isoformat(timespec='seconds')} "
            f"link={reset_link}\n"
        )


def clear_reset_page(message):
    return (
        "<!doctype html>"
        "<html lang='en'>"
        "<head><meta charset='utf-8'><title>Password Reset</title></head>"
        "<body style='font-family: Arial, sans-serif; padding: 40px;'>"
        f"<h1>Password Reset</h1><p>{message}</p>"
        "</body></html>"
    )


app = create_app()


if __name__ == "__main__":
    app.run(debug=True)
