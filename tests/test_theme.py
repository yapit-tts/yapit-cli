import json

import httpx
import pytest

from yapit import cli

THEME = {"mode": "dark", "colours": {"background": "#101010", "text": "#f0f0f0"}}


@pytest.fixture
def server(monkeypatch):
    """Answers every request with `server.answer`, or raises it, and keeps the requests."""

    class Server:
        answer: httpx.Response | Exception = httpx.Response(200, content=b"null")

        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    stub = Server()
    stub.requests: list[httpx.Request] = []

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: stub(request))
    monkeypatch.setenv("YAPIT_TOKEN", "yapit_secret")
    monkeypatch.setenv("YAPIT_BASE_URL", "https://yapit.test")
    return stub


@pytest.fixture
def yapit(monkeypatch):
    """Runs a command line."""

    def run(*args: str) -> None:
        monkeypatch.setattr("sys.argv", ["yapit", *args])
        cli.main()

    return run


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_a_theme_is_sent_as_the_reader_of_the_token(server, yapit, tmp_path, capsys, monkeypatch, source):
    server.answer = httpx.Response(200, json={**THEME, "faint": ["`text` is faint on `surface`"]})
    for name in ("file", "stdin"):
        (tmp_path / name).write_bytes(b"caf\xe9 from " + name.encode())
    monkeypatch.setattr("sys.stdin", (tmp_path / "stdin").open(encoding="utf-8"))

    yapit("set-theme", str(tmp_path / "file") if source == "file" else "-")

    (request,) = server.requests
    assert request.method == "PUT"
    assert request.url == "https://yapit.test/api/v1/users/me/theme"
    assert request.headers["authorization"] == "Bearer yapit_secret"
    assert json.loads(request.content) == {"text": f"caf\ufffd from {source}"}
    err = capsys.readouterr().err
    assert "warning: `text` is faint on `surface`" in err
    assert "Theme set" in err


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            httpx.Response(
                422, json={"detail": {"code": "THEME_REFUSED", "message": "`text: red` is bad.\nMissing: `error`."}}
            ),
            "error: `text: red` is bad.\nMissing: `error`.\n",
        ),
        (httpx.Response(404, json={"detail": "Not Found"}), "server at https://yapit.test is too old to keep a custom theme"),
        (httpx.Response(401, json={"detail": "not authenticated"}), "requires sign-in"),
        (
            httpx.Response(502, text="<html>"),
            "https://yapit.test/api/v1/users/me/theme answered 502 Bad Gateway",
        ),
        (httpx.ConnectError("refused"), "cannot reach https://yapit.test"),
    ],
    ids=["refused theme", "server without the route", "no sign-in", "proxy without a server", "server out of reach"],
)
def test_a_failure_says_why_and_exits_non_zero(server, yapit, tmp_path, capsys, monkeypatch, answer, said):
    server.answer = answer
    if said == "requires sign-in":
        monkeypatch.delenv("YAPIT_TOKEN")
    file = tmp_path / "theme.txt"
    file.write_text("text: red")

    with pytest.raises(SystemExit) as stopped:
        yapit("set-theme", str(file))

    assert stopped.value.code == 1
    assert said in capsys.readouterr().err


def test_the_theme_that_is_set_is_printed_as_set_theme_reads_it(server, yapit, capsys):
    server.answer = httpx.Response(200, json={**THEME, "set_at": "2026-12-26T00:00:00+00:00"})

    yapit("get-theme")
    assert capsys.readouterr().out == "mode: dark\nbackground: #101010\ntext: #f0f0f0\n"
    (request,) = server.requests
    assert (request.method, request.url) == ("GET", "https://yapit.test/api/v1/users/me/theme")
    assert request.headers["authorization"] == "Bearer yapit_secret"

    yapit("get-theme", "--json")
    assert json.loads(capsys.readouterr().out) == THEME


def test_no_theme_set_is_empty_stdout_or_null(server, yapit, capsys):
    yapit("get-theme")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "No custom theme" in captured.err

    yapit("get-theme", "--json")
    assert capsys.readouterr().out == "null\n"
