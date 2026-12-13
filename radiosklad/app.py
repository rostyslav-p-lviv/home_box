"""Радіосклад: облік радіодеталей, плат і модулів.

Один процес, SQLite, файли (фото, даташити) у каталозі даних.
Запуск:  python3 app.py serve        (порт з RADIOSKLAD_PORT, типово 8080)
Бекап:   python3 app.py backup DIR   (зручно для cron)
Пароль:  python3 app.py set-password  (якщо забули пароль входу)
"""
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import date, datetime
from urllib.parse import urlparse

from datetime import timedelta

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, send_file, send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

try:
    from PIL import Image, ImageOps
except ImportError:  # фото зберігаються як є, без стиснення
    Image = None

APP_VERSION = "1.1.0"
SCHEMA_VERSION = 1
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("RADIOSKLAD_DATA") or (
    "/var/lib/radiosklad" if os.path.isdir("/var/lib/radiosklad") else os.path.join(BASE_DIR, "data"))
DB_PATH = os.path.join(DATA_DIR, "radiosklad.db")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
PHOTO_DIR = os.path.join(UPLOAD_DIR, "photos")
FILE_DIR = os.path.join(UPLOAD_DIR, "files")
AUTO_BACKUP_DIR = os.path.join(DATA_DIR, "backups")
MAX_UPLOAD_MB = int(os.environ.get("RADIOSKLAD_MAX_UPLOAD_MB", "200"))
# Старий спосіб (до 1.1.0): пароль у змінній середовища. Якщо в базі пароля ще
# немає, він стане початковим паролем входу.
ENV_PASSWORD = os.environ.get("RADIOSKLAD_PASSWORD", "")
MIN_PASSWORD = 6

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)


# ---------------------------------------------------------------- база даних

def ensure_dirs():
    for d in (DATA_DIR, PHOTO_DIR, FILE_DIR, AUTO_BACKUP_DIR):
        os.makedirs(d, exist_ok=True)


def connect(path=DB_PATH):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    # SQLite вміє без регістру лише латиницю; ці дві функції працюють і з кирилицею.
    con.create_function("ulower", 1, lambda v: v.lower() if isinstance(v, str) else v,
                        deterministic=True)
    con.create_collation("UNOCASE", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    return con


def init_db():
    ensure_dirs()
    con = connect()
    with open(os.path.join(BASE_DIR, "schema.sql"), encoding="utf-8") as f:
        con.executescript(f.read())
    con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),))
    con.commit()
    con.close()


def secret_key():
    path = os.path.join(DATA_DIR, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    with open(path) as f:
        return f.read().strip()


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


def q(sql, args=(), one=False):
    cur = db().execute(sql, args)
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


# ---------------------------------------------------------------- захист

def get_meta(key, con=None):
    row = (con or db()).execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_password(new_password, con=None):
    con = con or db()
    con.execute("INSERT INTO meta(key, value) VALUES ('password_hash', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (generate_password_hash(new_password),))
    # Новий "епох" пароля: старі сесії на інших пристроях стають недійсними.
    con.execute("INSERT INTO meta(key, value) VALUES ('session_epoch', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (secrets.token_hex(8),))
    con.commit()


# Проста затримка після невдалих спроб входу (у пам'яті процесу).
_failed = {}


def too_many_attempts(ip):
    count, last = _failed.get(ip, (0, 0.0))
    return count >= 5 and time.time() - last < 60


def note_failure(ip):
    count, last = _failed.get(ip, (0, 0.0))
    if time.time() - last > 600:
        count = 0
    _failed[ip] = (count + 1, time.time())


PUBLIC_ENDPOINTS = {"login", "setup", "static"}


@app.before_request
def guard():
    # Простий захист від CSRF: POST тільки з цього ж сайту.
    if request.method == "POST":
        origin = request.headers.get("Origin") or request.headers.get("Referer")
        if origin and urlparse(origin).netloc != request.host:
            abort(403)
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if not get_meta("password_hash"):
        return redirect(url_for("setup"))
    if not session.get("auth") or session.get("epoch") != get_meta("session_epoch"):
        session.clear()
        if request.path.startswith("/api/"):
            abort(401)
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
    return None


def safe_next(target):
    return target if target and target.startswith("/") and not target.startswith("//") else url_for("parts_list")


def start_session(remember):
    session.clear()
    session["auth"] = True
    session["epoch"] = get_meta("session_epoch")
    session.permanent = bool(remember)


@app.route("/login", methods=["GET", "POST"])
def login():
    if not get_meta("password_hash"):
        return redirect(url_for("setup"))
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if too_many_attempts(ip):
            flash("Забагато невдалих спроб. Зачекайте хвилину.", "error")
        elif check_password_hash(get_meta("password_hash"), request.form.get("password", "")):
            _failed.pop(ip, None)
            start_session(request.form.get("remember"))
            return redirect(safe_next(request.args.get("next")))
        else:
            note_failure(ip)
            time.sleep(0.5)
            flash("Неправильний пароль", "error")
    return render_template("login.html", mode="login")


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if get_meta("password_hash"):
        return redirect(url_for("login"))
    if request.method == "POST":
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        if len(pw) < MIN_PASSWORD:
            flash(f"Пароль має бути щонайменше {MIN_PASSWORD} символів", "error")
        elif pw != pw2:
            flash("Паролі не збігаються", "error")
        else:
            set_password(pw)
            start_session(True)
            flash("Пароль створено. Його можна змінити в розділі «Налаштування».", "ok")
            return redirect(url_for("parts_list"))
    return render_template("login.html", mode="setup")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        old = request.form.get("old", "")
        pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
        if not check_password_hash(get_meta("password_hash"), old):
            flash("Поточний пароль неправильний", "error")
        elif len(pw) < MIN_PASSWORD:
            flash(f"Новий пароль має бути щонайменше {MIN_PASSWORD} символів", "error")
        elif pw != pw2:
            flash("Нові паролі не збігаються", "error")
        else:
            set_password(pw)
            start_session(True)
            flash("Пароль змінено. На інших пристроях треба буде увійти знову.", "ok")
            return redirect(url_for("settings"))
    return render_template("settings.html")


# ---------------------------------------------------------------- допоміжне

def to_int(value, default=0, minimum=None):
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if minimum is not None and n < minimum:
        return default
    return n


def to_float(value, default=0.0):
    try:
        n = float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def form(name, default=""):
    return (request.form.get(name) or default).strip()


def save_photo(file_storage):
    """Зберігає фото (стискає до 1600px, якщо є Pillow). Повертає ім'я файлу або None."""
    if not file_storage or not file_storage.filename:
        return None
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in PHOTO_EXT:
        flash("Фото має бути JPG, PNG, WEBP або GIF", "error")
        return None
    if Image is not None and ext != ".gif":
        try:
            img = Image.open(file_storage.stream)
            img = ImageOps.exif_transpose(img)
            img.thumbnail((1600, 1600))
            name = uuid.uuid4().hex + ".jpg"
            if img.mode not in ("RGB", "L"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
                img = bg
            img.save(os.path.join(PHOTO_DIR, name), "JPEG", quality=85, optimize=True)
            return name
        except Exception:
            flash("Не вдалося прочитати фото", "error")
            return None
    name = uuid.uuid4().hex + ext
    file_storage.save(os.path.join(PHOTO_DIR, name))
    return name


def remove_photo(name):
    if name:
        try:
            os.remove(os.path.join(PHOTO_DIR, os.path.basename(name)))
        except FileNotFoundError:
            pass


def safe_url(url):
    url = url.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!//|\d)", url):
        return None  # javascript:, mailto: тощо
    if url and "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    return url if p.scheme in ("http", "https") and p.netloc else None


def containers_all():
    return q("SELECT * FROM containers ORDER BY name COLLATE UNOCASE")


def categories_all():
    return [r["category"] for r in q(
        "SELECT DISTINCT category FROM parts WHERE category <> '' ORDER BY category COLLATE UNOCASE")]


def add_stock(con, part_id, container_id, qty):
    con.execute("""INSERT INTO stock(part_id, container_id, qty) VALUES (?, ?, ?)
                   ON CONFLICT(part_id, container_id) DO UPDATE SET qty = qty + excluded.qty""",
                (part_id, container_id, qty))


def take_stock(con, part_id, container_id, qty):
    """Знімає qty з контейнера. Повертає False, якщо не вистачає."""
    row = con.execute("SELECT qty FROM stock WHERE part_id=? AND container_id=?",
                      (part_id, container_id)).fetchone()
    if not row or row["qty"] < qty:
        return False
    if row["qty"] == qty:
        con.execute("DELETE FROM stock WHERE part_id=? AND container_id=?", (part_id, container_id))
    else:
        con.execute("UPDATE stock SET qty = qty - ? WHERE part_id=? AND container_id=?",
                    (qty, part_id, container_id))
    return True


def log_move(con, part_id, kind, qty, from_c=None, to_c=None, invoice_id=None, note=""):
    con.execute("""INSERT INTO movements(part_id, from_container_id, to_container_id, qty, kind,
                   invoice_id, note) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (part_id, from_c, to_c, qty, kind, invoice_id, note))


@app.template_filter("money")
def money(v):
    return f"{(v or 0):,.2f}".replace(",", " ")


@app.template_filter("filesize")
def filesize(n):
    n = n or 0
    for unit in ("Б", "КБ", "МБ"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} ГБ"


@app.context_processor
def inject():
    return {"app_version": APP_VERSION}


# ---------------------------------------------------------------- медіа

@app.route("/media/photo/<path:name>")
def media_photo(name):
    return send_from_directory(PHOTO_DIR, os.path.basename(name), max_age=86400 * 30)


@app.route("/media/file/<int:file_id>")
def media_file(file_id):
    f = q("SELECT * FROM part_files WHERE id=?", (file_id,), one=True) or abort(404)
    as_attachment = request.args.get("download") == "1"
    return send_from_directory(FILE_DIR, f["stored"], download_name=f["title"],
                               as_attachment=as_attachment)


# ---------------------------------------------------------------- деталі

@app.route("/")
def parts_list():
    search = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    container = to_int(request.args.get("container"), 0)
    low = request.args.get("low") == "1"
    sql = """SELECT p.*, COALESCE(SUM(s.qty), 0) AS total,
                    GROUP_CONCAT(c.name || ' × ' || s.qty, ', ') AS places
             FROM parts p
             LEFT JOIN stock s ON s.part_id = p.id
             LEFT JOIN containers c ON c.id = s.container_id
             WHERE 1=1"""
    args = []
    if search:
        like = f"%{search.lower()}%"
        sql += (" AND (ulower(p.name) LIKE ? OR ulower(p.model) LIKE ?"
                " OR ulower(p.category) LIKE ? OR ulower(p.description) LIKE ?)")
        args += [like, like, like, like]
    if category:
        sql += " AND p.category = ?"
        args.append(category)
    if container:
        sql += " AND p.id IN (SELECT part_id FROM stock WHERE container_id = ?)"
        args.append(container)
    sql += " GROUP BY p.id"
    if low:
        sql += " HAVING total <= p.min_qty"
    sql += " ORDER BY p.name COLLATE UNOCASE"
    parts = q(sql, args)
    return render_template("parts.html", parts=parts, search=search, category=category,
                           container=container, low=low, categories=categories_all(),
                           containers=containers_all())


@app.route("/parts/new", methods=["GET", "POST"])
def part_new():
    if request.method == "POST":
        pid = create_part_from_form()
        if pid:
            flash("Картку створено", "ok")
            return redirect(url_for("part_view", part_id=pid))
    return render_template("part_form.html", part=None, categories=categories_all())


def create_part_from_form(prefix=""):
    name = form(prefix + "name")
    if not name:
        flash("Вкажіть назву деталі", "error")
        return None
    photo = save_photo(request.files.get(prefix + "photo"))
    con = db()
    cur = con.execute("""INSERT INTO parts(name, model, category, description, photo, min_qty)
                         VALUES (?, ?, ?, ?, ?, ?)""",
                      (name, form(prefix + "model"), form(prefix + "category"),
                       form(prefix + "description"), photo,
                       to_int(request.form.get(prefix + "min_qty"), 0, 0)))
    con.commit()
    return cur.lastrowid


@app.route("/parts/<int:part_id>")
def part_view(part_id):
    part = q("SELECT * FROM parts WHERE id=?", (part_id,), one=True) or abort(404)
    stock = q("""SELECT s.*, c.name, c.location FROM stock s JOIN containers c ON c.id = s.container_id
                 WHERE s.part_id=? ORDER BY c.name COLLATE UNOCASE""", (part_id,))
    files = q("SELECT * FROM part_files WHERE part_id=? ORDER BY title COLLATE UNOCASE", (part_id,))
    links = q("SELECT * FROM part_links WHERE part_id=? ORDER BY id", (part_id,))
    history = q("""SELECT m.*, cf.name AS from_name, ct.name AS to_name, i.number AS inv_number
                   FROM movements m
                   LEFT JOIN containers cf ON cf.id = m.from_container_id
                   LEFT JOIN containers ct ON ct.id = m.to_container_id
                   LEFT JOIN invoices i ON i.id = m.invoice_id
                   WHERE m.part_id=? ORDER BY m.id DESC LIMIT 50""", (part_id,))
    total = sum(s["qty"] for s in stock)
    return render_template("part_view.html", part=part, stock=stock, files=files, links=links,
                           history=history, total=total, containers=containers_all())


@app.route("/parts/<int:part_id>/edit", methods=["GET", "POST"])
def part_edit(part_id):
    part = q("SELECT * FROM parts WHERE id=?", (part_id,), one=True) or abort(404)
    if request.method == "POST":
        name = form("name")
        if not name:
            flash("Вкажіть назву деталі", "error")
        else:
            photo = part["photo"]
            new_photo = save_photo(request.files.get("photo"))
            if new_photo or request.form.get("remove_photo"):
                remove_photo(photo)
                photo = new_photo
            con = db()
            con.execute("""UPDATE parts SET name=?, model=?, category=?, description=?, photo=?,
                           min_qty=?, updated_at=datetime('now','localtime') WHERE id=?""",
                        (name, form("model"), form("category"), form("description"), photo,
                         to_int(request.form.get("min_qty"), 0, 0), part_id))
            con.commit()
            flash("Збережено", "ok")
            return redirect(url_for("part_view", part_id=part_id))
    return render_template("part_form.html", part=part, categories=categories_all())


@app.route("/parts/<int:part_id>/delete", methods=["POST"])
def part_delete(part_id):
    part = q("SELECT * FROM parts WHERE id=?", (part_id,), one=True) or abort(404)
    if q("SELECT 1 FROM invoice_items WHERE part_id=? LIMIT 1", (part_id,), one=True):
        flash("Деталь є в накладних, її не можна видалити. Спершу приберіть її з накладних.", "error")
        return redirect(url_for("part_view", part_id=part_id))
    files = q("SELECT stored FROM part_files WHERE part_id=?", (part_id,))
    con = db()
    con.execute("DELETE FROM parts WHERE id=?", (part_id,))
    con.commit()
    remove_photo(part["photo"])
    for f in files:
        try:
            os.remove(os.path.join(FILE_DIR, f["stored"]))
        except FileNotFoundError:
            pass
    flash(f"Картку «{part['name']}» видалено", "ok")
    return redirect(url_for("parts_list"))


@app.route("/parts/<int:part_id>/files", methods=["POST"])
def part_file_add(part_id):
    q("SELECT 1 FROM parts WHERE id=?", (part_id,), one=True) or abort(404)
    con = db()
    added = 0
    for fs in request.files.getlist("files"):
        if not fs or not fs.filename:
            continue
        title = os.path.basename(fs.filename.replace("\\", "/"))[:200] or "file"
        ext = os.path.splitext(title)[1].lower()[:10]
        stored = uuid.uuid4().hex + ext
        path = os.path.join(FILE_DIR, stored)
        fs.save(path)
        con.execute("INSERT INTO part_files(part_id, title, stored, size) VALUES (?, ?, ?, ?)",
                    (part_id, title, stored, os.path.getsize(path)))
        added += 1
    con.commit()
    flash(f"Додано файлів: {added}" if added else "Файл не вибрано", "ok" if added else "error")
    return redirect(url_for("part_view", part_id=part_id) + "#files")


@app.route("/files/<int:file_id>/delete", methods=["POST"])
def part_file_delete(file_id):
    f = q("SELECT * FROM part_files WHERE id=?", (file_id,), one=True) or abort(404)
    con = db()
    con.execute("DELETE FROM part_files WHERE id=?", (file_id,))
    con.commit()
    try:
        os.remove(os.path.join(FILE_DIR, f["stored"]))
    except FileNotFoundError:
        pass
    flash("Файл видалено", "ok")
    return redirect(url_for("part_view", part_id=f["part_id"]) + "#files")


@app.route("/parts/<int:part_id>/links", methods=["POST"])
def part_link_add(part_id):
    q("SELECT 1 FROM parts WHERE id=?", (part_id,), one=True) or abort(404)
    url = safe_url(form("url"))
    if not url:
        flash("Посилання має починатися з http:// або https://", "error")
    else:
        con = db()
        con.execute("INSERT INTO part_links(part_id, title, url) VALUES (?, ?, ?)",
                    (part_id, form("title") or urlparse(url).netloc, url))
        con.commit()
    return redirect(url_for("part_view", part_id=part_id) + "#links")


@app.route("/links/<int:link_id>/delete", methods=["POST"])
def part_link_delete(link_id):
    link = q("SELECT * FROM part_links WHERE id=?", (link_id,), one=True) or abort(404)
    con = db()
    con.execute("DELETE FROM part_links WHERE id=?", (link_id,))
    con.commit()
    return redirect(url_for("part_view", part_id=link["part_id"]) + "#links")


@app.route("/parts/<int:part_id>/move", methods=["POST"])
def part_move(part_id):
    from_c = to_int(request.form.get("from"))
    to_c = to_int(request.form.get("to"))
    qty = to_int(request.form.get("qty"), 0, 1)
    if not qty or not from_c or not to_c or from_c == to_c:
        flash("Оберіть різні контейнери і кількість більше нуля", "error")
        return redirect(url_for("part_view", part_id=part_id))
    con = db()
    if not take_stock(con, part_id, from_c, qty):
        con.rollback()
        flash("У контейнері немає стільки штук", "error")
        return redirect(url_for("part_view", part_id=part_id))
    add_stock(con, part_id, to_c, qty)
    log_move(con, part_id, "move", qty, from_c, to_c, note=form("note"))
    con.commit()
    flash("Переміщено", "ok")
    return redirect(url_for("part_view", part_id=part_id))


@app.route("/parts/<int:part_id>/writeoff", methods=["POST"])
def part_writeoff(part_id):
    from_c = to_int(request.form.get("from"))
    qty = to_int(request.form.get("qty"), 0, 1)
    con = db()
    if not qty or not from_c or not take_stock(con, part_id, from_c, qty):
        con.rollback()
        flash("Неможливо списати: перевірте контейнер і кількість", "error")
        return redirect(url_for("part_view", part_id=part_id))
    log_move(con, part_id, "out", qty, from_c, None, note=form("note"))
    con.commit()
    flash(f"Списано {qty} шт.", "ok")
    return redirect(url_for("part_view", part_id=part_id))


@app.route("/api/parts")
def api_parts():
    term = request.args.get("q", "").strip()
    like = f"%{term.lower()}%"
    rows = q("""SELECT p.id, p.name, p.model, p.category, p.photo,
                       COALESCE((SELECT SUM(qty) FROM stock WHERE part_id = p.id), 0) AS total
                FROM parts p
                WHERE ulower(p.name) LIKE ? OR ulower(p.model) LIKE ? OR ulower(p.category) LIKE ?
                ORDER BY p.name COLLATE UNOCASE LIMIT 20""", (like, like, like))
    return jsonify([dict(r) for r in rows])


# ---------------------------------------------------------------- контейнери

@app.route("/containers")
def containers_list():
    rows = q("""SELECT c.*, COUNT(s.part_id) AS kinds, COALESCE(SUM(s.qty), 0) AS pieces
                FROM containers c LEFT JOIN stock s ON s.container_id = c.id
                GROUP BY c.id ORDER BY c.name COLLATE UNOCASE""")
    return render_template("containers.html", containers=rows)


@app.route("/containers/new", methods=["GET", "POST"])
@app.route("/containers/<int:container_id>/edit", methods=["GET", "POST"])
def container_form(container_id=None):
    c = None
    if container_id:
        c = q("SELECT * FROM containers WHERE id=?", (container_id,), one=True) or abort(404)
    if request.method == "POST":
        name = form("name")
        if not name:
            flash("Вкажіть назву контейнера", "error")
        else:
            con = db()
            try:
                if c:
                    photo = c["photo"]
                    new_photo = save_photo(request.files.get("photo"))
                    if new_photo or request.form.get("remove_photo"):
                        remove_photo(photo)
                        photo = new_photo
                    con.execute("UPDATE containers SET name=?, location=?, description=?, photo=? WHERE id=?",
                                (name, form("location"), form("description"), photo, c["id"]))
                    cid = c["id"]
                else:
                    cur = con.execute("INSERT INTO containers(name, location, description, photo) VALUES (?, ?, ?, ?)",
                                      (name, form("location"), form("description"),
                                       save_photo(request.files.get("photo"))))
                    cid = cur.lastrowid
                con.commit()
                flash("Збережено", "ok")
                return redirect(url_for("container_view", container_id=cid))
            except sqlite3.IntegrityError:
                con.rollback()
                flash("Контейнер з такою назвою вже є", "error")
    return render_template("container_form.html", c=c)


@app.route("/containers/<int:container_id>")
def container_view(container_id):
    c = q("SELECT * FROM containers WHERE id=?", (container_id,), one=True) or abort(404)
    items = q("""SELECT p.*, s.qty FROM stock s JOIN parts p ON p.id = s.part_id
                 WHERE s.container_id=? ORDER BY p.name COLLATE UNOCASE""", (container_id,))
    others = [x for x in containers_all() if x["id"] != container_id]
    return render_template("container_view.html", c=c, items=items, others=others)


@app.route("/containers/<int:container_id>/move", methods=["POST"])
def container_move(container_id):
    """Переміщує вибрані деталі (усю кількість або вказану) в інший контейнер."""
    to_c = to_int(request.form.get("to"))
    ids = [to_int(x) for x in request.form.getlist("part")]
    if not to_c or to_c == container_id or not ids:
        flash("Оберіть деталі і контейнер призначення", "error")
        return redirect(url_for("container_view", container_id=container_id))
    con = db()
    moved = 0
    for pid in ids:
        row = con.execute("SELECT qty FROM stock WHERE part_id=? AND container_id=?",
                          (pid, container_id)).fetchone()
        if not row:
            continue
        qty = to_int(request.form.get(f"qty_{pid}"), row["qty"], 1)
        qty = min(qty, row["qty"])
        take_stock(con, pid, container_id, qty)
        add_stock(con, pid, to_c, qty)
        log_move(con, pid, "move", qty, container_id, to_c)
        moved += 1
    con.commit()
    flash(f"Переміщено позицій: {moved}", "ok")
    return redirect(url_for("container_view", container_id=container_id))


@app.route("/containers/<int:container_id>/delete", methods=["POST"])
def container_delete(container_id):
    c = q("SELECT * FROM containers WHERE id=?", (container_id,), one=True) or abort(404)
    if q("SELECT 1 FROM stock WHERE container_id=? LIMIT 1", (container_id,), one=True):
        flash("Контейнер не порожній. Спершу перемістіть деталі.", "error")
        return redirect(url_for("container_view", container_id=container_id))
    if q("SELECT 1 FROM invoice_items WHERE container_id=? LIMIT 1", (container_id,), one=True):
        flash("Контейнер згадано в накладних, його не можна видалити.", "error")
        return redirect(url_for("container_view", container_id=container_id))
    con = db()
    con.execute("DELETE FROM containers WHERE id=?", (container_id,))
    con.commit()
    remove_photo(c["photo"])
    flash("Контейнер видалено", "ok")
    return redirect(url_for("containers_list"))


# ---------------------------------------------------------------- накладні

@app.route("/invoices")
def invoices_list():
    rows = q("""SELECT i.*, COUNT(it.id) AS lines, COALESCE(SUM(it.qty), 0) AS pieces,
                       COALESCE(SUM(it.qty * it.price), 0) AS total
                FROM invoices i LEFT JOIN invoice_items it ON it.invoice_id = i.id
                GROUP BY i.id ORDER BY i.date DESC, i.id DESC""")
    return render_template("invoices.html", invoices=rows)


@app.route("/invoices/new", methods=["POST"])
def invoice_new():
    con = db()
    n = con.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] + 1
    last_c = con.execute("SELECT default_container_id FROM invoices ORDER BY id DESC LIMIT 1").fetchone()
    cur = con.execute("INSERT INTO invoices(number, date, default_container_id) VALUES (?, ?, ?)",
                      (f"ПН-{n:04d}", date.today().isoformat(), last_c[0] if last_c else None))
    con.commit()
    return redirect(url_for("invoice_view", invoice_id=cur.lastrowid))


def load_invoice(invoice_id):
    return q("SELECT * FROM invoices WHERE id=?", (invoice_id,), one=True) or abort(404)


def require_draft(inv):
    if inv["status"] != "draft":
        flash("Накладна вже проведена. Щоб змінити її, скасуйте проведення.", "error")
        return False
    return True


@app.route("/invoices/<int:invoice_id>")
def invoice_view(invoice_id):
    inv = load_invoice(invoice_id)
    items = q("""SELECT it.*, p.name, p.model, p.photo, c.name AS container_name
                 FROM invoice_items it JOIN parts p ON p.id = it.part_id
                 JOIN containers c ON c.id = it.container_id
                 WHERE it.invoice_id=? ORDER BY it.id""", (invoice_id,))
    total = sum(i["qty"] * i["price"] for i in items)
    return render_template("invoice_view.html", inv=inv, items=items, total=total,
                           containers=containers_all(), categories=categories_all())


@app.route("/invoices/<int:invoice_id>/header", methods=["POST"])
def invoice_header(invoice_id):
    inv = load_invoice(invoice_id)
    if require_draft(inv):
        con = db()
        con.execute("""UPDATE invoices SET number=?, date=?, supplier=?, note=?, default_container_id=?
                       WHERE id=?""",
                    (form("number"), form("date") or date.today().isoformat(), form("supplier"),
                     form("note"), to_int(request.form.get("default_container_id")) or None, invoice_id))
        con.commit()
        flash("Збережено", "ok")
    return redirect(url_for("invoice_view", invoice_id=invoice_id))


def item_container(inv):
    cid = to_int(request.form.get("container_id")) or inv["default_container_id"]
    if not cid or not q("SELECT 1 FROM containers WHERE id=?", (cid,), one=True):
        return None
    return cid


@app.route("/invoices/<int:invoice_id>/items", methods=["POST"])
def invoice_item_add(invoice_id):
    """Додає рядок: або існуючу деталь (part_id), або нову картку (mode=new)."""
    inv = load_invoice(invoice_id)
    back = redirect(url_for("invoice_view", invoice_id=invoice_id))
    if not require_draft(inv):
        return back
    cid = item_container(inv)
    if not cid:
        flash("Оберіть контейнер, куди покласти деталі (або створіть його в розділі «Контейнери»)", "error")
        return back
    qty = to_int(request.form.get("qty"), 0, 1)
    if not qty:
        flash("Кількість має бути більше нуля", "error")
        return back
    price = to_float(request.form.get("price"))
    if request.form.get("mode") == "new":
        part_id = create_part_from_form("new_")
        if not part_id:
            return back
    else:
        part_id = to_int(request.form.get("part_id"))
        if not q("SELECT 1 FROM parts WHERE id=?", (part_id,), one=True):
            flash("Оберіть деталь зі списку пошуку", "error")
            return back
    con = db()
    con.execute("INSERT INTO invoice_items(invoice_id, part_id, container_id, qty, price) VALUES (?, ?, ?, ?, ?)",
                (invoice_id, part_id, cid, qty, price))
    con.commit()
    flash("Позицію додано", "ok")
    return back


@app.route("/invoices/<int:invoice_id>/items/<int:item_id>", methods=["POST"])
def invoice_item_update(invoice_id, item_id):
    inv = load_invoice(invoice_id)
    if require_draft(inv):
        con = db()
        if request.form.get("delete"):
            con.execute("DELETE FROM invoice_items WHERE id=? AND invoice_id=?", (item_id, invoice_id))
        else:
            qty = to_int(request.form.get("qty"), 0, 1)
            cid = to_int(request.form.get("container_id"))
            if qty and cid:
                con.execute("""UPDATE invoice_items SET qty=?, price=?, container_id=?
                               WHERE id=? AND invoice_id=?""",
                            (qty, to_float(request.form.get("price")), cid, item_id, invoice_id))
        con.commit()
    return redirect(url_for("invoice_view", invoice_id=invoice_id))


@app.route("/invoices/<int:invoice_id>/post", methods=["POST"])
def invoice_post(invoice_id):
    inv = load_invoice(invoice_id)
    if not require_draft(inv):
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    con = db()
    items = con.execute("SELECT * FROM invoice_items WHERE invoice_id=?", (invoice_id,)).fetchall()
    if not items:
        flash("Накладна порожня", "error")
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    for it in items:
        add_stock(con, it["part_id"], it["container_id"], it["qty"])
        log_move(con, it["part_id"], "in", it["qty"], None, it["container_id"], invoice_id)
    con.execute("UPDATE invoices SET status='posted', posted_at=datetime('now','localtime') WHERE id=?",
                (invoice_id,))
    con.commit()
    flash("Накладну проведено, деталі додано на склад", "ok")
    return redirect(url_for("invoice_view", invoice_id=invoice_id))


@app.route("/invoices/<int:invoice_id>/unpost", methods=["POST"])
def invoice_unpost(invoice_id):
    inv = load_invoice(invoice_id)
    if inv["status"] != "posted":
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    con = db()
    items = con.execute("""SELECT it.*, p.name, c.name AS cname FROM invoice_items it
                           JOIN parts p ON p.id = it.part_id JOIN containers c ON c.id = it.container_id
                           WHERE invoice_id=?""", (invoice_id,)).fetchall()
    for it in items:
        if not take_stock(con, it["part_id"], it["container_id"], it["qty"]):
            con.rollback()
            flash(f"Не можна скасувати: у «{it['cname']}» вже немає {it['qty']} шт. «{it['name']}» "
                  "(їх перемістили або списали).", "error")
            return redirect(url_for("invoice_view", invoice_id=invoice_id))
        log_move(con, it["part_id"], "unpost", it["qty"], it["container_id"], None, invoice_id)
    con.execute("UPDATE invoices SET status='draft', posted_at=NULL WHERE id=?", (invoice_id,))
    con.commit()
    flash("Проведення скасовано, накладна знову чернетка", "ok")
    return redirect(url_for("invoice_view", invoice_id=invoice_id))


@app.route("/invoices/<int:invoice_id>/delete", methods=["POST"])
def invoice_delete(invoice_id):
    inv = load_invoice(invoice_id)
    if not require_draft(inv):
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    con = db()
    con.execute("DELETE FROM invoices WHERE id=?", (invoice_id,))
    con.commit()
    flash("Чернетку видалено", "ok")
    return redirect(url_for("invoices_list"))


# ---------------------------------------------------------------- історія

@app.route("/history")
def history():
    rows = q("""SELECT m.*, p.name AS part_name, cf.name AS from_name, ct.name AS to_name,
                       i.number AS inv_number
                FROM movements m JOIN parts p ON p.id = m.part_id
                LEFT JOIN containers cf ON cf.id = m.from_container_id
                LEFT JOIN containers ct ON ct.id = m.to_container_id
                LEFT JOIN invoices i ON i.id = m.invoice_id
                ORDER BY m.id DESC LIMIT 300""")
    return render_template("history.html", rows=rows)


# ---------------------------------------------------------------- бекапи

def make_backup(dest_path):
    """Пише zip: radiosklad.db (консистентна копія), uploads/, manifest.json."""
    ensure_dirs()
    with tempfile.TemporaryDirectory() as tmp:
        snap = os.path.join(tmp, "radiosklad.db")
        src = connect()
        dst = sqlite3.connect(snap)
        src.backup(dst)
        dst.close()
        src.close()
        manifest = {"app": "radiosklad", "app_version": APP_VERSION,
                    "schema_version": SCHEMA_VERSION,
                    "created": datetime.now().isoformat(timespec="seconds")}
        with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            z.write(snap, "radiosklad.db")
            for sub in ("photos", "files"):
                d = os.path.join(UPLOAD_DIR, sub)
                for name in sorted(os.listdir(d)):
                    p = os.path.join(d, name)
                    if os.path.isfile(p):
                        z.write(p, f"uploads/{sub}/{name}", compress_type=zipfile.ZIP_STORED
                                if os.path.splitext(name)[1].lower() in PHOTO_EXT | {".pdf", ".zip"}
                                else zipfile.ZIP_DEFLATED)
    return dest_path


def backup_name():
    return f"radiosklad-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"


@app.route("/backup")
def backup_page():
    autos = []
    for name in sorted(os.listdir(AUTO_BACKUP_DIR), reverse=True):
        p = os.path.join(AUTO_BACKUP_DIR, name)
        if name.endswith(".zip"):
            autos.append({"name": name, "size": os.path.getsize(p)})
    stats = {
        "parts": q("SELECT COUNT(*) AS n FROM parts", one=True)["n"],
        "containers": q("SELECT COUNT(*) AS n FROM containers", one=True)["n"],
        "invoices": q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"],
        "files": q("SELECT COUNT(*) AS n FROM part_files", one=True)["n"],
    }
    return render_template("backup.html", autos=autos, stats=stats)


@app.route("/backup/export")
def backup_export():
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    tmp.close()
    make_backup(tmp.name)
    data = open(tmp.name, "rb")
    os.unlink(tmp.name)  # файл лишається відкритим до кінця відповіді
    return send_file(data, mimetype="application/zip", as_attachment=True,
                     download_name=backup_name())


@app.route("/backup/auto/<name>")
def backup_auto_download(name):
    return send_from_directory(AUTO_BACKUP_DIR, os.path.basename(name), as_attachment=True)


def restore_from_zip(zip_path):
    """Перевіряє архів і замінює ним поточні дані. Кидає ValueError з поясненням."""
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        if "manifest.json" not in names or "radiosklad.db" not in names:
            raise ValueError("Це не бекап Радіоскладу (немає manifest.json або radiosklad.db)")
        manifest = json.loads(z.read("manifest.json"))
        if manifest.get("app") != "radiosklad":
            raise ValueError("Це не бекап Радіоскладу")
        if int(manifest.get("schema_version", 0)) > SCHEMA_VERSION:
            raise ValueError("Бекап зроблено новішою версією програми. Оновіть програму.")
        with tempfile.TemporaryDirectory(dir=DATA_DIR) as tmp:
            os.makedirs(os.path.join(tmp, "uploads", "photos"))
            os.makedirs(os.path.join(tmp, "uploads", "files"))
            for n in names:
                if n == "radiosklad.db":
                    target = os.path.join(tmp, "radiosklad.db")
                elif n.startswith(("uploads/photos/", "uploads/files/")) and not n.endswith("/"):
                    sub, base = n.split("/")[1], os.path.basename(n)
                    if not base or base.startswith(".") or base != n.split("/", 2)[2]:
                        continue  # відкидаємо підозрілі шляхи
                    target = os.path.join(tmp, "uploads", sub, base)
                else:
                    continue
                with z.open(n) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            test = connect(os.path.join(tmp, "radiosklad.db"))
            try:
                ok = test.execute("PRAGMA integrity_check").fetchone()[0]
                test.execute("SELECT COUNT(*) FROM parts").fetchone()
            except sqlite3.DatabaseError:
                ok = "bad"
            finally:
                test.close()
            if ok != "ok":
                raise ValueError("База даних у бекапі пошкоджена")
            # Страховка: поточні дані зберігаємо в автобекап перед заміною.
            make_backup(os.path.join(AUTO_BACKUP_DIR, "before-import-" + backup_name()))
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(DB_PATH + suffix)
                except FileNotFoundError:
                    pass
            shutil.move(os.path.join(tmp, "radiosklad.db"), DB_PATH)
            shutil.rmtree(UPLOAD_DIR, ignore_errors=True)
            shutil.move(os.path.join(tmp, "uploads"), UPLOAD_DIR)
    init_db()  # додасть таблиці, яких могло не бути в старішому бекапі


@app.route("/backup/import", methods=["POST"])
def backup_import():
    fs = request.files.get("backup")
    if not fs or not fs.filename:
        flash("Оберіть zip-файл бекапу", "error")
        return redirect(url_for("backup_page"))
    if request.form.get("confirm") != "yes":
        flash("Підтвердіть, що поточні дані буде замінено", "error")
        return redirect(url_for("backup_page"))
    close_db(None)
    with tempfile.NamedTemporaryFile(suffix=".zip", dir=DATA_DIR, delete=False) as tmp:
        fs.save(tmp)
    try:
        restore_from_zip(tmp.name)
        start_session(True)  # пароль і сесії тепер з бекапу: лишаємо поточного користувача в системі
        flash("Бекап відновлено. Попередні дані збережено в автобекапі нижче.", "ok")
    except (ValueError, zipfile.BadZipFile, json.JSONDecodeError) as e:
        flash(f"Не вдалося відновити: {e}", "error")
    finally:
        os.unlink(tmp.name)
    return redirect(url_for("backup_page"))


@app.errorhandler(413)
def too_large(e):
    flash(f"Файл завеликий (максимум {MAX_UPLOAD_MB} МБ)", "error")
    return redirect(request.referrer or url_for("parts_list"))


# ---------------------------------------------------------------- запуск

def bootstrap():
    init_db()
    app.secret_key = secret_key()
    if ENV_PASSWORD:
        con = connect()
        if not get_meta("password_hash", con):
            set_password(ENV_PASSWORD, con)
        con.close()


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    bootstrap()
    if cmd == "serve":
        host = os.environ.get("RADIOSKLAD_HOST", "0.0.0.0")
        port = int(os.environ.get("RADIOSKLAD_PORT", "8080"))
        try:
            from waitress import serve
        except ImportError:
            print("waitress не встановлено, запускаю вбудований сервер Flask")
            app.run(host=host, port=port)
            return
        print(f"Радіосклад {APP_VERSION}: http://{host}:{port}  дані: {DATA_DIR}")
        serve(app, host=host, port=port, threads=8, max_request_body_size=app.config["MAX_CONTENT_LENGTH"])
    elif cmd == "backup":
        dest_dir = argv[2] if len(argv) > 2 else AUTO_BACKUP_DIR
        keep = int(argv[3]) if len(argv) > 3 else 0
        os.makedirs(dest_dir, exist_ok=True)
        path = make_backup(os.path.join(dest_dir, backup_name()))
        print(path)
        if keep > 0:  # прибрати старі, лишити останні keep
            old = sorted(f for f in os.listdir(dest_dir) if f.startswith("radiosklad-backup-"))
            for f in old[:-keep]:
                os.remove(os.path.join(dest_dir, f))
    elif cmd == "set-password":
        import getpass
        pw = argv[2] if len(argv) > 2 else getpass.getpass("Новий пароль: ")
        if len(pw) < MIN_PASSWORD:
            print(f"Пароль має бути щонайменше {MIN_PASSWORD} символів")
            sys.exit(1)
        con = connect()
        set_password(pw, con)
        con.close()
        print("Пароль змінено")
    elif cmd == "restore" and len(argv) > 2:
        restore_from_zip(argv[2])
        print("Відновлено")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv)
else:
    bootstrap()
