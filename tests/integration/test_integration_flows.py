from datetime import datetime


def test_create_film_and_list_sessions(client):
    film_resp = client.post(
        "/api/films",
        json={"title": "Начало", "genre": "Триллер", "duration_min": 148, "age_rating": "12+"},
    )
    assert film_resp.status_code == 201
    created = film_resp.json()
    assert created["title"] == "Начало"

    films = client.get("/api/films").json()
    assert any(f["id"] == created["id"] and f["title"] == "Начало" for f in films)

    today = datetime.now().strftime("%Y-%m-%d")
    sessions = client.get(f"/api/sessions?date={today}").json()
    assert len(sessions) == 3


def test_session_overlap_rejected(client):
    today = datetime.now().strftime("%Y-%m-%d")
    # Сеанс 1 в Зале 1 начинается в 14:00 и длится 169 + 15 мин (до 17:04).
    conflict = client.post(
        "/api/sessions",
        json={"film_id": 2, "hall_id": 1, "start_time": f"{today}T16:00", "price": 500.0},
    )
    assert conflict.status_code == 409


def test_sell_ticket_and_duplicate_seat_rejected(client):
    first = client.post(
        "/api/tickets",
        json={"session_id": 1, "row_num": 1, "seat_num": 1, "buyer_name": "Иван"},
    )
    assert first.status_code == 201
    assert first.json()["price"] == 450.0

    duplicate = client.post(
        "/api/tickets",
        json={"session_id": 1, "row_num": 1, "seat_num": 1, "buyer_name": "Пётр"},
    )
    assert duplicate.status_code == 409

    out_of_bounds = client.post(
        "/api/tickets",
        json={"session_id": 1, "row_num": 99, "seat_num": 99, "buyer_name": "Ольга"},
    )
    assert out_of_bounds.status_code == 400


def test_reports_revenue_and_occupancy_with_real_db(client):
    client.post("/api/tickets", json={"session_id": 1, "row_num": 1, "seat_num": 1, "buyer_name": "Анна"})
    client.post("/api/tickets", json={"session_id": 1, "row_num": 1, "seat_num": 2, "buyer_name": "Борис"})

    rev = client.get("/api/reports/revenue").json()
    assert rev["grand_total"] == 900.0
    film1 = next(item for item in rev["items"] if item["id"] == 1)
    assert film1["tickets_sold"] == 2
    assert film1["total_revenue"] == 900.0

    occ = client.get("/api/reports/occupancy").json()
    sess1 = next(item for item in occ if item["session_id"] == 1)
    assert sess1["sold_seats"] == 2
    assert sess1["total_seats"] == 40
    assert sess1["occupancy_percent"] == 5.0


def test_reports_revenue_csv_export(client):
    client.post("/api/tickets", json={"session_id": 1, "row_num": 2, "seat_num": 3, "buyer_name": "Елена"})

    resp = client.get("/api/reports/revenue.csv")
    assert resp.status_code == 200
    assert "text/csv" in resp.headers["content-type"]
    assert "Фильм;Продано билетов;Выручка (руб.)" in resp.text
    assert "Интерстеллар;1;450" in resp.text
    assert "ИТОГО;;450" in resp.text
