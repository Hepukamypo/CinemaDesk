import csv
import hashlib
import io
import os
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Optional

import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

DB_PATH = os.getenv("CINEMADESK_DB", "cinemadesk.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
IS_PG = DATABASE_URL.startswith("postgres")
CLEANUP_BUFFER_MINUTES = 15

app = FastAPI(title="CinemaDesk", version="0.2.0")


class DBWrapper:
    """Unified wrapper for SQLite and PostgreSQL connections."""

    def __init__(self, conn, is_pg: bool):
        self.conn = conn
        self.is_pg = is_pg

    def _q(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.is_pg else sql

    def execute(self, sql: str, params: tuple = ()):
        cur = self.conn.cursor()
        cur.execute(self._q(sql), params)
        return cur

    def executemany(self, sql: str, seq):
        cur = self.conn.cursor()
        cur.executemany(self._q(sql), seq)
        return cur

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()


def get_conn() -> DBWrapper:
    if IS_PG:
        last_err = None
        for _ in range(15):
            try:
                conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
                return DBWrapper(conn, True)
            except Exception as exc:
                last_err = exc
                time.sleep(1)
        raise RuntimeError(f"Cannot connect to PostgreSQL: {last_err}")
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return DBWrapper(conn, False)


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def init_db() -> None:
    db = get_conn()
    try:
        pk = "SERIAL PRIMARY KEY" if db.is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
        stmts = [
            f"""
            CREATE TABLE IF NOT EXISTS films (
                id {pk},
                title TEXT NOT NULL,
                genre TEXT NOT NULL,
                duration_min INTEGER NOT NULL CHECK (duration_min > 0),
                age_rating TEXT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS halls (
                id {pk},
                name TEXT NOT NULL UNIQUE,
                rows_count INTEGER NOT NULL CHECK (rows_count > 0),
                seats_per_row INTEGER NOT NULL CHECK (seats_per_row > 0)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS sessions (
                id {pk},
                film_id INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
                hall_id INTEGER NOT NULL REFERENCES halls(id) ON DELETE CASCADE,
                start_time TEXT NOT NULL,
                price REAL NOT NULL CHECK (price >= 0)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS tickets (
                id {pk},
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                row_num INTEGER NOT NULL CHECK (row_num > 0),
                seat_num INTEGER NOT NULL CHECK (seat_num > 0),
                buyer_name TEXT NOT NULL,
                sold_at TEXT NOT NULL,
                UNIQUE (session_id, row_num, seat_num)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS staff (
                id {pk},
                login TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('cashier', 'admin'))
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS promocodes (
                id {pk},
                code TEXT NOT NULL UNIQUE,
                discount_percent INTEGER NOT NULL CHECK (discount_percent > 0 AND discount_percent <= 100)
            )
            """,
        ]
        for s in stmts:
            db.execute(s)

        def count_rows(table: str) -> int:
            row = db.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()
            return row["cnt"]

        if count_rows("halls") == 0:
            db.executemany(
                "INSERT INTO halls (name, rows_count, seats_per_row) VALUES (?, ?, ?)",
                [("Зал 1 (IMAX)", 5, 8), ("Зал 2 (Комфорт)", 4, 6)],
            )

        if count_rows("staff") == 0:
            db.executemany(
                "INSERT INTO staff (login, password_hash, role) VALUES (?, ?, ?)",
                [
                    ("admin", hash_password("admin123"), "admin"),
                    ("cashier", hash_password("cashier123"), "cashier"),
                ],
            )

        if count_rows("films") == 0:
            db.executemany(
                "INSERT INTO films (title, genre, duration_min, age_rating) VALUES (?, ?, ?, ?)",
                [
                    ("Интерстеллар", "Фантастика", 169, "12+"),
                    ("Дюна: Часть вторая", "Фантастика", 166, "16+"),
                    ("Головоломка 2", "Мультфильм", 96, "6+"),
                ],
            )

        if count_rows("sessions") == 0:
            today = datetime.now().strftime("%Y-%m-%d")
            db.executemany(
                "INSERT INTO sessions (film_id, hall_id, start_time, price) VALUES (?, ?, ?, ?)",
                [
                    (1, 1, f"{today}T14:00", 450.0),
                    (2, 1, f"{today}T18:00", 520.0),
                    (3, 2, f"{today}T15:30", 350.0),
                ],
            )

        db.commit()
    finally:
        db.close()


init_db()


class FilmCreate(BaseModel):
    title: str = Field(..., min_length=1)
    genre: str = Field(..., min_length=1)
    duration_min: int = Field(..., gt=0)
    age_rating: str = Field(..., min_length=2)


class SessionCreate(BaseModel):
    film_id: int
    hall_id: int
    start_time: str
    price: float = Field(..., ge=0)


class TicketCreate(BaseModel):
    session_id: int
    row_num: int = Field(..., gt=0)
    seat_num: int = Field(..., gt=0)
    buyer_name: str = Field(..., min_length=1)


class LoginRequest(BaseModel):
    login: str
    password: str


def insert_and_fetch(db: DBWrapper, table: str, insert_sql: str, params: tuple) -> dict:
    if db.is_pg:
        row = db.execute(f"{insert_sql} RETURNING *", params).fetchone()
        db.commit()
        return dict(row)
    cur = db.execute(insert_sql, params)
    db.commit()
    row = db.execute(f"SELECT * FROM {table} WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "CinemaDesk", "db": "postgresql" if IS_PG else "sqlite"}


@app.get("/api/info")
def info():
    """Return application metadata and current release version."""
    return {"service": "CinemaDesk", "version": "0.2.1", "status": "ok"}


@app.post("/api/auth/login")
def login(payload: LoginRequest):
    db = get_conn()
    try:
        user = db.execute(
            "SELECT id, login, password_hash, role FROM staff WHERE login = ?",
            (payload.login,),
        ).fetchone()
        if not user or user["password_hash"] != hash_password(payload.password):
            raise HTTPException(status_code=401, detail="Неверный логин или пароль")
        return {"id": user["id"], "login": user["login"], "role": user["role"]}
    finally:
        db.close()


@app.get("/api/films")
def list_films():
    db = get_conn()
    try:
        rows = db.execute("SELECT * FROM films ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        db.close()


@app.post("/api/films", status_code=201)
def create_film(film: FilmCreate):
    db = get_conn()
    try:
        return insert_and_fetch(
            db,
            "films",
            "INSERT INTO films (title, genre, duration_min, age_rating) VALUES (?, ?, ?, ?)",
            (film.title.strip(), film.genre.strip(), film.duration_min, film.age_rating.strip()),
        )
    finally:
        db.close()


@app.get("/api/halls")
def list_halls():
    db = get_conn()
    try:
        rows = db.execute("SELECT * FROM halls ORDER BY id").fetchall()
        return [{**dict(r), "total_seats": r["rows_count"] * r["seats_per_row"]} for r in rows]
    finally:
        db.close()


@app.get("/api/sessions")
def list_sessions(date: Optional[str] = Query(default=None, description="YYYY-MM-DD")):
    db = get_conn()
    try:
        query = """
            SELECT s.id, s.start_time, s.price,
                   f.id AS film_id, f.title AS film_title, f.genre, f.duration_min, f.age_rating,
                   h.id AS hall_id, h.name AS hall_name, h.rows_count, h.seats_per_row
            FROM sessions s
            JOIN films f ON f.id = s.film_id
            JOIN halls h ON h.id = s.hall_id
        """
        params: tuple = ()
        if date:
            query += " WHERE substr(s.start_time, 1, 10) = ?"
            params = (date,)
        query += " ORDER BY s.start_time ASC"
        rows = db.execute(query, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        db.close()


@app.post("/api/sessions", status_code=201)
def create_session(payload: SessionCreate):
    try:
        new_start = datetime.fromisoformat(payload.start_time)
    except ValueError:
        raise HTTPException(status_code=400, detail="Неверный формат времени (ожидается YYYY-MM-DDTHH:MM)")

    db = get_conn()
    try:
        film = db.execute("SELECT * FROM films WHERE id = ?", (payload.film_id,)).fetchone()
        if not film:
            raise HTTPException(status_code=404, detail="Фильм не найден")
        hall = db.execute("SELECT * FROM halls WHERE id = ?", (payload.hall_id,)).fetchone()
        if not hall:
            raise HTTPException(status_code=404, detail="Зал не найден")

        new_end = new_start + timedelta(minutes=film["duration_min"] + CLEANUP_BUFFER_MINUTES)

        existing = db.execute(
            """
            SELECT s.id, s.start_time, f.title, f.duration_min
            FROM sessions s
            JOIN films f ON f.id = s.film_id
            WHERE s.hall_id = ?
            """,
            (payload.hall_id,),
        ).fetchall()

        for row in existing:
            ex_start = datetime.fromisoformat(row["start_time"])
            ex_end = ex_start + timedelta(minutes=row["duration_min"] + CLEANUP_BUFFER_MINUTES)
            if new_start < ex_end and ex_start < new_end:
                raise HTTPException(
                    status_code=409,
                    detail=f"Пересечение по залу с сеансом #{row['id']} («{row['title']}», начало {row['start_time']}) с учётом перерыва {CLEANUP_BUFFER_MINUTES} мин.",
                )

        return insert_and_fetch(
            db,
            "sessions",
            "INSERT INTO sessions (film_id, hall_id, start_time, price) VALUES (?, ?, ?, ?)",
            (payload.film_id, payload.hall_id, payload.start_time, payload.price),
        )
    finally:
        db.close()


@app.get("/api/sessions/{session_id}/seats")
def get_session_seats(session_id: int):
    db = get_conn()
    try:
        sess = db.execute(
            """
            SELECT s.id, s.start_time, s.price, f.title, f.age_rating,
                   h.name AS hall_name, h.rows_count, h.seats_per_row
            FROM sessions s
            JOIN films f ON f.id = s.film_id
            JOIN halls h ON h.id = s.hall_id
            WHERE s.id = ?
            """,
            (session_id,),
        ).fetchone()
        if not sess:
            raise HTTPException(status_code=404, detail="Сеанс не найден")

        sold = db.execute(
            "SELECT row_num, seat_num FROM tickets WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        occupied = [{"row": r["row_num"], "seat": r["seat_num"]} for r in sold]
        return {**dict(sess), "occupied": occupied}
    finally:
        db.close()


@app.post("/api/tickets", status_code=201)
def sell_ticket(payload: TicketCreate):
    db = get_conn()
    try:
        sess = db.execute(
            """
            SELECT s.id, s.price, h.rows_count, h.seats_per_row
            FROM sessions s
            JOIN halls h ON h.id = s.hall_id
            WHERE s.id = ?
            """,
            (payload.session_id,),
        ).fetchone()
        if not sess:
            raise HTTPException(status_code=404, detail="Сеанс не найден")

        if payload.row_num > sess["rows_count"] or payload.seat_num > sess["seats_per_row"]:
            raise HTTPException(
                status_code=400,
                detail=f"Место не существует (в зале {sess['rows_count']} рядов по {sess['seats_per_row']} мест)",
            )

        sold_at = datetime.now().isoformat(timespec="seconds")
        try:
            ticket = insert_and_fetch(
                db,
                "tickets",
                "INSERT INTO tickets (session_id, row_num, seat_num, buyer_name, sold_at) VALUES (?, ?, ?, ?, ?)",
                (payload.session_id, payload.row_num, payload.seat_num, payload.buyer_name.strip(), sold_at),
            )
        except (sqlite3.IntegrityError, psycopg2.IntegrityError):
            db.conn.rollback()
            raise HTTPException(status_code=409, detail="Это место на выбранный сеанс уже продано")

        return {**ticket, "price": sess["price"]}
    finally:
        db.close()


@app.get("/api/reports/revenue")
def report_revenue():
    db = get_conn()
    try:
        rows = db.execute(
            """
            SELECT f.id, f.title,
                   COUNT(t.id) AS tickets_sold,
                   COALESCE(SUM(CASE WHEN t.id IS NOT NULL THEN s.price ELSE 0 END), 0) AS total_revenue
            FROM films f
            LEFT JOIN sessions s ON s.film_id = f.id
            LEFT JOIN tickets t ON t.session_id = s.id
            GROUP BY f.id, f.title
            ORDER BY total_revenue DESC
            """
        ).fetchall()
        items = [dict(r) for r in rows]
        grand_total = sum(item["total_revenue"] for item in items)
        return {"items": items, "grand_total": grand_total}
    finally:
        db.close()


@app.get("/api/reports/occupancy")
def report_occupancy():
    db = get_conn()
    try:
        rows = db.execute(
            """
            SELECT s.id AS session_id, f.title AS film_title, h.name AS hall_name,
                   s.start_time,
                   (h.rows_count * h.seats_per_row) AS total_seats,
                   COUNT(t.id) AS sold_seats
            FROM sessions s
            JOIN films f ON f.id = s.film_id
            JOIN halls h ON h.id = s.hall_id
            LEFT JOIN tickets t ON t.session_id = s.id
            GROUP BY s.id, f.title, h.name, s.start_time, h.rows_count, h.seats_per_row
            ORDER BY s.start_time
            """
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["occupancy_percent"] = round((d["sold_seats"] / d["total_seats"]) * 100, 1) if d["total_seats"] else 0.0
            result.append(d)
        return result
    finally:
        db.close()


@app.get("/api/reports/revenue.csv")
def export_revenue_csv():
    data = report_revenue()
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["Фильм", "Продано билетов", "Выручка (руб.)"])
    for item in data["items"]:
        writer.writerow([item["title"], item["tickets_sold"], item["total_revenue"]])
    writer.writerow(["ИТОГО", "", data["grand_total"]])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue().encode("utf-8-sig")]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=revenue_report.csv"},
    )


class PromocodeIn(BaseModel):
    code: str = Field(..., min_length=1)
    discount_percent: int = Field(..., gt=0, le=100)


@app.post("/api/promocodes")
def create_promocode(payload: PromocodeIn):
    db = get_conn()
    try:
        try:
            row = insert_and_fetch(
                db,
                "promocodes",
                "INSERT INTO promocodes (code, discount_percent) VALUES (?, ?)",
                (payload.code.strip().upper(), payload.discount_percent),
            )
        except (sqlite3.IntegrityError, psycopg2.IntegrityError):
            db.conn.rollback()
            raise HTTPException(status_code=409, detail="Промокод уже существует")
        return row
    finally:
        db.close()


@app.get("/api/promocodes")
def list_promocodes():
    db = get_conn()
    try:
        rows = db.execute("SELECT id, code, discount_percent FROM promocodes ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        db.close()


@app.get("/", response_class=HTMLResponse)
def index():
    return """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <title>CinemaDesk — Кинотеатр</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; max-width: 960px; margin: 24px auto; padding: 0 16px; background: #f6f7fb; color: #1f2937; }
    h1 { margin-bottom: 4px; }
    .sub { color: #6b7280; margin-bottom: 20px; }
    .card { background: #fff; border-radius: 10px; padding: 16px 20px; margin-bottom: 16px; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
    table { width: 100%; border-collapse: collapse; margin-top: 8px; }
    th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #e5e7eb; }
    th { background: #f3f4f6; }
    button { background: #2563eb; color: #fff; border: none; border-radius: 6px; padding: 7px 12px; cursor: pointer; }
    button:hover { background: #1d4ed8; }
    .seat { display: inline-block; width: 32px; height: 32px; margin: 3px; line-height: 32px; text-align: center; border-radius: 5px; cursor: pointer; font-size: 12px; }
    .free { background: #dcfce7; color: #166534; border: 1px solid #86efac; }
    .busy { background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; cursor: not-allowed; }
    input, select { padding: 6px 8px; border: 1px solid #d1d5db; border-radius: 6px; margin-right: 6px; }
    .msg { margin-top: 8px; font-weight: 500; }
  </style>
</head>
<body>
  <h1>CinemaDesk</h1>
  <div class="sub">Афиша, расписание сеансов и продажа билетов</div>

  <div class="card">
    <h2>Афиша сеансов</h2>
    <table>
      <thead><tr><th>Фильм</th><th>Жанр</th><th>Возраст</th><th>Зал</th><th>Начало</th><th>Цена</th><th></th></tr></thead>
      <tbody id="sessions-body"></tbody>
    </table>
  </div>

  <div class="card" id="hall-card" style="display:none;">
    <h2 id="hall-title">Схема зала</h2>
    <input id="buyer" placeholder="ФИО покупателя" value="Иванов И.И." />
    <div id="seats-grid" style="margin-top: 12px;"></div>
    <div id="ticket-msg" class="msg"></div>
  </div>

  <div class="card">
    <h2>Сводка по сборам</h2>
    <div id="revenue-box"></div>
    <p style="margin-top:10px;"><a href="/api/reports/revenue.csv">Скачать отчёт (CSV)</a> | <a href="/docs" target="_blank">Swagger API</a></p>
  </div>

  <script>
    let currentSessionId = null;

    async function loadAll() {
      const res = await fetch('/api/sessions');
      const sessions = await res.json();
      const tb = document.getElementById('sessions-body');
      tb.innerHTML = sessions.map(s => `
        <tr>
          <td><b>${s.film_title}</b> (${s.duration_min} мин)</td>
          <td>${s.genre}</td>
          <td>${s.age_rating}</td>
          <td>${s.hall_name}</td>
          <td>${s.start_time.replace('T', ' ')}</td>
          <td>${s.price} ₽</td>
          <td><button onclick="openSeats(${s.id})">Выбрать место</button></td>
        </tr>
      `).join('');

      const revRes = await fetch('/api/reports/revenue');
      const rev = await revRes.json();
      document.getElementById('revenue-box').innerHTML =
        rev.items.map(i => `<div>${i.title}: <b>${i.tickets_sold}</b> бил., <b>${i.total_revenue} ₽</b></div>`).join('') +
        `<div style="margin-top:6px;"><b>Итого: ${rev.grand_total} ₽</b></div>`;
    }

    async function openSeats(sessionId) {
      currentSessionId = sessionId;
      const res = await fetch(`/api/sessions/${sessionId}/seats`);
      const data = await res.json();
      document.getElementById('hall-card').style.display = 'block';
      document.getElementById('hall-title').innerText = `${data.title} (${data.age_rating}) — ${data.hall_name}`;
      const busySet = new Set(data.occupied.map(o => `${o.row}-${o.seat}`));
      let html = '';
      for (let r = 1; r <= data.rows_count; r++) {
        html += `<div>Ряд ${r}: `;
        for (let s = 1; s <= data.seats_per_row; s++) {
          const isBusy = busySet.has(`${r}-${s}`);
          html += `<span class="seat ${isBusy ? 'busy' : 'free'}" onclick="${isBusy ? '' : `buy(${r},${s})`}">${s}</span>`;
        }
        html += '</div>';
      }
      document.getElementById('seats-grid').innerHTML = html;
      document.getElementById('ticket-msg').innerText = '';
    }

    async function buy(row, seat) {
      const buyer = document.getElementById('buyer').value.trim() || 'Покупатель';
      const res = await fetch('/api/tickets', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session_id: currentSessionId, row_num: row, seat_num: seat, buyer_name: buyer})
      });
      const msgEl = document.getElementById('ticket-msg');
      if (res.ok) {
        msgEl.style.color = '#166534';
        msgEl.innerText = `Билет оформлен: ряд ${row}, место ${seat}`;
        await openSeats(currentSessionId);
        await loadAll();
      } else {
        const err = await res.json();
        msgEl.style.color = '#991b1b';
        msgEl.innerText = err.detail || 'Ошибка';
      }
    }

    loadAll();
  </script>
</body>
</html>
"""
