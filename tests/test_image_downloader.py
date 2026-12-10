import threading

import httpx
import pytest
from markdown_it import MarkdownIt

from yapit import cli

TITLES = ['"Endless &quot;Forms&quot;"', "'single'", "(parens)"]
URL = "https://example.com/img/hero.png"


@pytest.fixture
def requested(monkeypatch):
    urls: list[str] = []

    def fake_get(url, **_):
        urls.append(url)
        return httpx.Response(200, content=b"png", request=httpx.Request("GET", url))

    monkeypatch.setattr(cli.httpx, "get", fake_get)
    return urls


def _download(markdown: str, tmp_path) -> str:
    return cli.download_document_images([markdown], "doc", "https://yapit.md", tmp_path)[0]


def _image(markdown: str):
    inline = MarkdownIt().parse(markdown)[1]
    return inline.children[0]


@pytest.mark.parametrize("title", TITLES)
def test_requests_destination_without_title_and_keeps_title(title, requested, tmp_path):
    source = f"![alt]({URL} {title})"
    expected_title = _image(source).attrs["title"]

    out = _download(source, tmp_path)

    assert requested == [URL]
    img = _image(out)
    assert img.attrs["src"] == "./doc-1.png"
    assert img.attrs["title"] == expected_title
    assert (tmp_path / "doc-1.png").read_bytes() == b"png"


def test_repeated_image_keeps_its_title(requested, tmp_path):
    out = _download(f'![a]({URL})\n\n![b]({URL} "t")', tmp_path)

    assert requested == [URL]
    assert _image(out.split("\n\n")[1]).attrs == {"src": "./doc-1.png", "alt": "", "title": "t"}


def test_destination_with_balanced_parens(requested, tmp_path):
    _download("![a](https://example.com/a_(b).png)", tmp_path)

    assert requested == ["https://example.com/a_(b).png"]


def test_escaped_destination_is_requested_unescaped(requested, tmp_path):
    source = r"![a](https://upload.wikimedia.org/x/Mantle_\(geology\).png)"

    out = _download(source, tmp_path)

    assert requested == ["https://upload.wikimedia.org/x/Mantle_(geology).png"]
    assert _image(out).attrs["src"] == "./doc-1.png"


def test_numbers_follow_document_order_and_failures_keep_markdown(monkeypatch, tmp_path, capsys):
    first_may_finish = threading.Event()
    urls = [f"https://example.com/{n}.png" for n in range(4)]

    def fake_get(url, **_):
        if url == urls[0]:
            assert first_may_finish.wait(5)
        if url == urls[3]:
            first_may_finish.set()
        status = 404 if url == urls[1] else 200
        return httpx.Response(status, content=url.encode(), request=httpx.Request("GET", url))

    monkeypatch.setattr(cli.httpx, "get", fake_get)
    main = "\n\n".join(f"![{n}]({url})" for n, url in enumerate(urls[:3]))
    annotated = f"![x]({urls[3]})\n\n![y]({urls[0]})"

    out_main, out_annotated = cli.download_document_images([main, annotated], "doc", "https://yapit.md", tmp_path)

    assert out_main == f"![0](./doc-1.png)\n\n![1]({urls[1]})\n\n![2](./doc-3.png)"
    assert out_annotated == "![x](./doc-4.png)\n\n![y](./doc-1.png)"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["doc-1.png", "doc-3.png", "doc-4.png"]
    assert (tmp_path / "doc-1.png").read_bytes() == urls[0].encode()
    err = capsys.readouterr().err
    assert f"failed to download image {urls[1]}" in err
    assert "images: 4/4" in err
