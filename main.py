import csv
import hashlib
import io
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

DB_PATH = os.getenv("CINEMADESK_DB", "cinemadesk.db")
CLEANUP_BUFFER_MINUTES = 15

app = FastAPI(title="CinemaDesk", version="0.1.0")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS films (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                genre TEXT NOT NULL,
                duration_min INTEGER NOT NULL CHECK (duration_min > 0),
                age_rating TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS halls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                rows_count INTEGER NOT NULL CHECK (rows_count > 0),
                seats_per_row INTEGER NOT NULL CHECK (seats_per_row > 0)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                film_id INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
                hall_id INTEGER NOT NULL REFERENCES halls(id) ON DELETE CASCADE,
                start_time TEXT NOT NULL,
                price REAL NOT NULL CHECK (price >= 0)
            );

            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                row_num INTEGER NOT NULL CHECK (row_num > 0),
                seat_num INTEGER NOT NULL CHECK (seat_num > 0),
                buyer_name TEXT NOT NULL,
                sold_at TEXT NOT NULL,
                UNIQUE (session_id, row_num, seat_num)
            );

            CREATE TABLE IF NOT EXISTS staff (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                login TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('cashier', 'admin'))
            );
            """
        )

        # Seed initial data if empty
        if conn.execute("SELECT COUNT(*) FROM halls").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO halls (name, rows_count, seats_per_row) VALUES (?, ?, ?)",
                [("Зал 1 (IMAX)", 5, 8), ("Зал 2 (Комфорт)", 4, 6)],
            )

        if conn.execute("SELECT COUNT(*) FROM staff").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO staff (login, password_hash, role) VALUES (?, ?, ?)",
                [
                    ("admin", hash_password("admin123"), "admin"),
                    ("cashier", hash_password("cashier123"), "cashier"),
                ],
            )

        if conn.execute("SELECT COUNT(*) FROM films").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO films (title, genre, duration_min, age_rating) VALUES (?, ?, ?, ?)",
                [
                    ("Интерстеллар", "Фантастика", 169, "12+"),
                    ("Дюна: Часть вторая", "Фантастика", 166, "16+"),
                    ("Головоломка 2", "Мультфильм", 96, "6+"),
                ],
            )

        if conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0:
            today = datetime.now().strftime("%Y-%m-%d")
            conn.executemany(
                "INSERT INTO sessions (film_id, hall_id, start_time, price) VALUES (?, ?, ?, ?)",
                [
                    (1, 1, f"{today}T14:00", 450.0),
                    (2, 1, f"{today}T18:00", 520.0),
                    (3, 2, f"{today}T15:30", 350.0),
                ],
            )

        conn.commit()
    finally:
        conn.close()


init_db()


class FilmCreate(BaseModel):
    title: str = Field(..., min_length=1)
    genre: str = Field(..., min_length=1)
    duration_min: int = Field(..., gt=0)
    age_rating: str = Field(..., min_length=2)


class SessionCreate(BaseModel):
    film_id: int
    hall_id: int
    start_time: str  # ISO YYYY-MM-DDTHH:MM
    price: float = Field(..., ge=0)


class TicketCreate(BaseModel):
    session_id: int
    row_num: int = Field(..., gt=0)
    seat_num: int = Field(..., gt=0)
    buyer_name: str = Field(..., min_length=1)


class LoginRequest(BaseModel):
    login: str
    password: str


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "CinemaDesk"}


@app.post("/api/auth/login")
def login(payload: LoginRequest):
    conn = get_conn()
    try:
        user = conn.execute(
            "SELECT id, login, password_hash, role FROM staff WHERE login = ?",
            (payload.login,),
        ).fetchone()
        if not user or user["password_hash"] != hash_password(payload.password):
            raise HTTPException(status_code=401, detail="Неверный логин или пароль")
        return {"id": user["id"], "login": user["login"], "role": user["role"]}
    finally:
        conn.close()


@app.get("/api/films")
def list_films():
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM films ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/films", status_code=201)
def create_film(film: FilmCreate):
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO films (title, genre, duration_min, age_rating) VALUES (?, ?, ?, ?)",
            (film.title.strip(), film.genre.strip(), film.duration_min, film.age_rating.strip()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM films WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@app.get("/api/halls")
def list_halls():
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM halls ORDER BY id").fetchall()
        return [
            {**dict(r), "total_seats": r["rows_count"] * r["seats_per_row"]}
            for r in rows
        ]
    finally:
        conn.close()


@app.get("/api/sessions")
def list_sessions(date: Optional[str] = Query(default=None, description="YYYY-MM-DD")):
    conn = get_conn()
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
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/sessions", status_code=201)
def create_session(payload: SessionCreate):
    try:
        new_start = datetime.fromisoformat(payload.start_time)
    except ValueError:
        raise HTTPException(status_code=400, detail="Неверный формат времени (ожидается YYYY-MM-DDTHH:MM)")

    conn = get_conn()
    try:
        film = conn.execute("SELECT * FROM films WHERE id = ?", (payload.film_id,)).fetchone()
        if not film:
            raise HTTPException(status_code=404, detail="Фильм не найден")
        hall = conn.execute("SELECT * FROM halls WHERE id = ?", (payload.hall_id,)).fetchone()
        if not hall:
            raise HTTPException(status_code=404, detail="Зал не найден")

        new_end = new_start + timedelta(minutes=film["duration_min"] + CLEANUP_BUFFER_MINUTES)

        existing = conn.execute(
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

        cur = conn.execute(
            "INSERT INTO sessions (film_id, hall_id, start_time, price) VALUES (?, ?, ?, ?)",
            (payload.film_id, payload.hall_id, payload.start_time, payload.price),
        )
        conn.commit()
        created = conn.execute("SELECT * FROM sessions WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(created)
    finally:
        conn.close()


@app.get("/api/sessions/{session_id}/seats")
def get_session_seats(session_id: int):
    conn = get_conn()
    try:
        sess = conn.execute(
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

        sold = conn.execute(
            "SELECT row_num, seat_num FROM tickets WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        occupied = [{"row": r["row_num"], "seat": r["seat_num"]} for r in sold]
        return {**dict(sess), "occupied": occupied}
    finally:
        conn.close()


@app.post("/api/tickets", status_code=201)
def sell_ticket(payload: TicketCreate):
    conn = get_conn()
    try:
        sess = conn.execute(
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
            cur = conn.execute(
                """
                INSERT INTO tickets (session_id, row_num, seat_num, buyer_name, sold_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (payload.session_id, payload.row_num, payload.seat_num, payload.buyer_name.strip(), sold_at),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="Это место на выбранный сеанс уже продано")

        ticket = conn.execute("SELECT * FROM tickets WHERE id = ?", (cur.lastrowid,)).fetchone()
        return {**dict(ticket), "price": sess["price"]}
    finally:
        conn.close()


@app.get("/api/reports/revenue")
def report_revenue():
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT f.id, f.title,
                   COUNT(t.id) AS tickets_sold,
                   COALESCE(SUM(s.price), 0) AS total_revenue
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
        conn.close()


@app.get("/api/reports/occupancy")
def report_occupancy():
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT s.id AS session_id, f.title AS film_title, h.name AS hall_name,
                   s.start_time,
                   (h.rows_count * h.seats_per_row) AS total_seats,
                   COUNT(t.id) AS sold_seats
            FROM sessions s
            JOIN films f ON f.id = s.film_id
            JOIN halls h ON h.id = s.hall_id
            LEFT JOIN tickets t ON t.session_id = s.id
            GROUP BY s.id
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
        conn.close()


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
