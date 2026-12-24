import pytest
from fastapi.testclient import TestClient

from main import app, get_conn, init_db


@pytest.fixture(scope="session")
def client():
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(autouse=True)
def clean_db(client):
    db = get_conn()
    try:
        db.execute("TRUNCATE tickets, sessions, films, halls, staff RESTART IDENTITY CASCADE;")
        db.commit()
    finally:
        db.close()
    init_db()
