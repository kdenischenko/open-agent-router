from urllib.parse import unquote, urlsplit

import pytest

from helpers import BASE_URL
from test_web_dashboard import authenticated_client, csrf_from


def test_theme_login(client):
    assert 'data-theme="system"' in client.get("/login").text
    for origin in ("", BASE_URL + ".invalid", "null"):
        response = client.post("/theme", headers={"origin": origin}, data={"theme": "dark"})
        assert response.status_code == 403
    response = client.post(
        "/theme",
        headers={"referer": BASE_URL + "/login"},
        data={"theme": "dark", "return_to": "/login"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    cookie = response.headers["set-cookie"].lower()
    for part in ("ar_theme=dark", "httponly", "samesite=lax", "path=/", "max-age=31536000"):
        assert part in cookie
    assert "domain=" not in cookie and "secure" not in cookie
    page = client.get("/login").text
    assert 'data-theme="dark"' in page
    assert 'value="dark" aria-pressed="true"' in page


@pytest.mark.parametrize("origin", [BASE_URL, BASE_URL.replace("http:", "https:")])
def test_theme_login_accepts_matching_host_through_proxy(client, origin):
    response = client.post(
        "/theme", headers={"origin": origin}, data={"theme": "dark"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert client.cookies["ar_theme"] == "dark"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"referer": "https://[broken"},
        {"referer": "not a URL"},
        {"origin": "http://127.0.0.1:8788"},
        {"origin": "ftp://" + urlsplit(BASE_URL).netloc},
        {"origin": BASE_URL + "/login"},
        {"origin": "null", "referer": BASE_URL + "/login"},
        {"origin": "", "referer": BASE_URL + "/login"},
    ],
)
def test_theme_login_rejects_invalid_source(client, headers):
    response = client.post("/theme", headers=headers, data={"theme": "dark"})
    assert response.status_code == 403
    assert "ar_theme" not in client.cookies


@pytest.mark.parametrize(
    "target", ["/%2F%2Fevil.example", "/%5Cevil.example", "/%0D%0Aevil.example", "/café"]
)
def test_theme_return_is_local(client, target):
    response = client.post(
        "/theme",
        headers={"origin": BASE_URL},
        data={"theme": "light", "return_to": target},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert not urlsplit(location).netloc
    assert unquote(location) == (target if target == "/café" else "/")


def test_invalid_preference_follows_system(client):
    client.cookies.set("ar_theme", "other")
    page = client.get("/login").text
    assert 'data-theme="system"' in page
    assert 'value="system" aria-pressed="true"' in page
    assert page.count('aria-pressed="true"') == 1


def test_theme_session(client, tokens):
    authenticated_client(client, tokens)
    csrf = csrf_from(client.get("/"))
    data = {"theme": "light", "return_to": "/jobs?q=test"}
    assert client.post("/theme", data=data, headers={"origin": BASE_URL}).status_code == 403
    data["csrf"] = csrf
    response = client.post("/theme", data=data, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs?q=test"
    assert 'data-theme="light"' in client.get("/jobs").text
    assert client.post("/theme", data=data | {"theme": "other"}).status_code == 400
    assert client.cookies["ar_theme"] == "light"
    for path in ("//example.org", "/\\example.org", "https://example.org", "/\t/evil"):
        response = client.post("/theme", data=data | {"return_to": path}, follow_redirects=False)
        assert response.headers["location"] == "/"
    client.post("/theme", data=data | {"theme": "system"}, follow_redirects=False)
    assert "ar_theme" not in client.cookies
