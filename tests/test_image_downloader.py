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


def _image(markdown: str):
    inline = MarkdownIt().parse(markdown)[1]
    return inline.children[0]


@pytest.mark.parametrize("title", TITLES)
def test_requests_destination_without_title_and_keeps_title(title, requested, tmp_path):
    source = f"![alt]({URL} {title})"
    expected_title = _image(source).attrs["title"]

    out = cli._make_image_downloader("doc", "https://yapit.md", tmp_path)(source)

    assert requested == [URL]
    img = _image(out)
    assert img.attrs["src"] == "./doc-1.png"
    assert img.attrs["title"] == expected_title
    assert (tmp_path / "doc-1.png").read_bytes() == b"png"


def test_repeated_image_keeps_its_title(requested, tmp_path):
    out = cli._make_image_downloader("doc", "https://yapit.md", tmp_path)(f'![a]({URL})\n\n![b]({URL} "t")')

    assert requested == [URL]
    assert _image(out.split("\n\n")[1]).attrs == {"src": "./doc-1.png", "alt": "", "title": "t"}


def test_destination_with_balanced_parens(requested, tmp_path):
    cli._make_image_downloader("doc", "https://yapit.md", tmp_path)("![a](https://example.com/a_(b).png)")

    assert requested == ["https://example.com/a_(b).png"]


def test_escaped_destination_is_requested_unescaped(requested, tmp_path):
    source = r"![a](https://upload.wikimedia.org/x/Mantle_\(geology\).png)"

    out = cli._make_image_downloader("doc", "https://yapit.md", tmp_path)(source)

    assert requested == ["https://upload.wikimedia.org/x/Mantle_(geology).png"]
    assert _image(out).attrs["src"] == "./doc-1.png"
