from __future__ import annotations

import html
import re
from typing import NamedTuple

import pytest
import respx

SETTINGS = {
    "NUVEI_MERCHANT_ID": "test-merchant",
    "NUVEI_MERCHANT_SITE_ID": "test-site",
    "NUVEI_SECRET_KEY": "test-secret",
    "NUVEI_ENVIRONMENT": "test",
    "NUVEI_NOTIFICATION_URL": "https://shop.example.com/webhooks/payment",
}


class Page(NamedTuple):
    status: int
    text: str

    @property
    def order_status(self) -> str:
        return re.search(r'id="status">([^<]+)<', self.text)[1]


class Shop:
    """A browser for the app. The tests only use this, so they are the same for every framework."""

    def __init__(self, client, second: Shop | None = None):
        self.client = client
        self.second = second  # for a request that arrives while the first one is still running

    def get(self, path: str) -> Page:
        return self._page(self.client.get(path))

    def post(self, path: str, data: dict | bytes | None = None, headers: dict | None = None) -> Page:
        content_type = "application/x-www-form-urlencoded"
        response = self.client.post(path, data=data, headers=headers, content_type=content_type, follow_redirects=True)
        return self._page(response)

    def _page(self, response) -> Page:
        return Page(response.status_code, html.unescape(response.get_data(as_text=True)))


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.sqlite3"))


@pytest.fixture
def nuvei():
    """Nuvei's sandbox, replaced by canned answers. A call without one fails the test."""
    with respx.mock(base_url="https://ppp-test.nuvei.com/ppp/api/v1/", assert_all_called=False) as router:
        yield router


@pytest.fixture
def shop(nuvei):
    from app import create_app

    app = create_app()
    yield Shop(app.test_client(), second=Shop(app.test_client()))
    app.extensions["nuvei"].close()
