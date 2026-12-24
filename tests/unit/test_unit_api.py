from main import hash_password


def test_health_and_info_ok(client):
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "ok"
    assert health_resp.json()["service"] == "CinemaDesk"

    info_resp = client.get("/api/info")
    assert info_resp.status_code == 200
    assert info_resp.json() == {"service": "CinemaDesk", "version": "0.2.1", "status": "ok"}


def test_login_success_and_invalid_password(client, mock_db):
    _, db = mock_db
    db.execute.return_value.fetchone.return_value = {
        "id": 1,
        "login": "admin",
        "password_hash": hash_password("correct-pass"),
        "role": "admin",
    }

    ok_resp = client.post("/api/auth/login", json={"login": "admin", "password": "correct-pass"})
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"id": 1, "login": "admin", "role": "admin"}

    bad_resp = client.post("/api/auth/login", json={"login": "admin", "password": "wrong-pass"})
    assert bad_resp.status_code == 401


def test_create_film_validation_error(client, mock_db):
    get_conn_mock, _ = mock_db

    resp = client.post(
        "/api/films",
        json={"title": "Тест", "genre": "Драма", "duration_min": -10, "age_rating": "12+"},
    )
    assert resp.status_code == 422
    get_conn_mock.assert_not_called()


def test_list_halls_calculates_total_seats(client, mock_db):
    _, db = mock_db
    db.execute.return_value.fetchall.return_value = [
        {"id": 1, "name": "Зал 1 (IMAX)", "rows_count": 5, "seats_per_row": 8},
        {"id": 2, "name": "Зал 2 (Комфорт)", "rows_count": 4, "seats_per_row": 6},
    ]

    resp = client.get("/api/halls")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    assert data[0]["total_seats"] == 40
    assert data[1]["total_seats"] == 24


def test_report_revenue_grand_total(client, mock_db):
    _, db = mock_db
    db.execute.return_value.fetchall.return_value = [
        {"id": 1, "title": "Интерстеллар", "tickets_sold": 2, "total_revenue": 900.0},
        {"id": 3, "title": "Головоломка 2", "tickets_sold": 2, "total_revenue": 700.0},
    ]

    resp = client.get("/api/reports/revenue")
    assert resp.status_code == 200
    body = resp.json()
    assert body["grand_total"] == 1600.0
    assert len(body["items"]) == 2
