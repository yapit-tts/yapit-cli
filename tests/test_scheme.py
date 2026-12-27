import json

import httpx
import pytest

from yapit import cli

SCHEME = {"mode": "dark", "colours": {"background": "#101010", "text": "#f0f0f0"}}


@pytest.fixture
def server(monkeypatch):
    """Answers every request with `server.answer`, and keeps the requests."""

    class Server:
        answer = httpx.Response(200, content=b"null")

        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.answer

    stub = Server()
    stub.requests: list[httpx.Request] = []

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: stub(request))
    monkeypatch.setenv("YAPIT_TOKEN", "yapit_secret")
    monkeypatch.setenv("YAPIT_BASE_URL", "https://yapit.test")
    return stub


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_a_scheme_is_sent_as_the_reader_of_the_token(server, tmp_path, capsys, monkeypatch, source):
    server.answer = httpx.Response(200, json={**SCHEME, "faint": ["`text` is faint on `surface`"]})
    file = tmp_path / "scheme.txt"
    file.write_text("mode: dark\n")
    monkeypatch.setattr("sys.stdin", file.open())
    monkeypatch.setattr("sys.argv", ["yapit", "set-scheme", str(file) if source == "file" else "-"])

    cli.main()

    (request,) = server.requests
    assert request.method == "PUT"
    assert request.url == "https://yapit.test/api/v1/users/me/scheme"
    assert request.headers["authorization"] == "Bearer yapit_secret"
    assert json.loads(request.content) == {"text": "mode: dark\n"}
    err = capsys.readouterr().err
    assert "warning: `text` is faint on `surface`" in err
    assert "Scheme set" in err


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            httpx.Response(
                422, json={"detail": {"code": "SCHEME_REFUSED", "message": "`text: red` is bad.\nMissing: `error`."}}
            ),
            "error: `text: red` is bad.\nMissing: `error`.\n",
        ),
        (httpx.Response(404, json={"detail": "Not Found"}), "too old"),
        (httpx.Response(401, json={"detail": "not authenticated"}), "requires sign-in"),
        (httpx.Response(502, text="<html>"), "502 Bad Gateway"),
    ],
    ids=["refused scheme", "server without the route", "no sign-in", "server that is down"],
)
def test_a_failure_says_why_and_exits_non_zero(server, tmp_path, capsys, monkeypatch, answer, said):
    server.answer = answer
    if answer.status_code == 401:
        monkeypatch.delenv("YAPIT_TOKEN")
    file = tmp_path / "scheme.txt"
    file.write_text("text: red")

    with pytest.raises(SystemExit) as stopped:
        cli.cmd_set_scheme(cli.SetSchemeArgs(str(file)))

    assert stopped.value.code == 1
    assert said in capsys.readouterr().err


def test_the_scheme_that_is_set_is_printed_as_set_scheme_reads_it(server, capsys):
    server.answer = httpx.Response(200, json={**SCHEME, "set_at": "2026-12-26T00:00:00+00:00"})

    cli.cmd_get_scheme(cli.GetSchemeArgs())
    assert capsys.readouterr().out == "mode: dark\nbackground: #101010\ntext: #f0f0f0\n"

    cli.cmd_get_scheme(cli.GetSchemeArgs(json=True))
    assert json.loads(capsys.readouterr().out) == SCHEME


def test_no_scheme_set_is_empty_stdout_or_null(server, capsys):
    cli.cmd_get_scheme(cli.GetSchemeArgs())
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "No custom scheme" in captured.err

    cli.cmd_get_scheme(cli.GetSchemeArgs(json=True))
    assert capsys.readouterr().out == "null\n"
