from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from main import app


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def mock_db():
    with patch("main.get_conn") as get_conn_mock:
        db = MagicMock()
        db.is_pg = False
        get_conn_mock.return_value = db
        yield get_conn_mock, db
