import re
from pathlib import Path

import pytest

from voiceqa.capture import ConsoleEntry, NetworkCall, PageError
from voiceqa.store import PNG_SIGNATURE, RunStore, StoreError
from voiceqa.viewer import CSP, PAGE

PNG = PNG_SIGNATURE + b"fake image data"
XSS = "<script>alert(1)</script>"


def html_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.html"))


def hostile_run(project: Path) -> RunStore:
    store = RunStore(project)
    run = store.start(f"buy a mug {XSS}", f"dev {XSS}")
    call = NetworkCall(
        1,
        100.0,
        "POST",
        "http://127.0.0.1/api/orders",
        "fetch",
        1,
        {},
        request_body={"note": XSS},
        status=201,
        response_headers={},
        response_body={"title": XSS, "items": list(range(2000))},
        finished=100.25,
    )
    run.add_step(
        f"Click {XSS}",
        dispatched=99.0,
        settled=101.0,
        calls=[call],
        console=[ConsoleEntry(100.0, 1, "error", f"console {XSS}", f"{XSS}.js")],
        errors=[PageError(100.1, 1, f"page {XSS}", f"at {XSS}")],
        screenshots=[PNG],
        error=f"covered by {XSS}",
    )
    run.add_screenshot(PNG, "crawl")
    run.add_check(
        f"consistency: total {XSS}",
        "fail",
        expected=XSS,
        actual={"total": XSS},
        evidence=["api/001-post-api-orders.json", "javascript:alert(1)", "../../../etc/passwd"],
    )
    run.add_check("ui: fine", "pass")
    run.end("failed", f"summary {XSS}")
    return store


def test_the_run_page_has_every_section_and_links_its_own_files(tmp_path: Path) -> None:
    store = hostile_run(tmp_path)
    [info] = store.list()
    page = (info.path / PAGE).read_text()
    for heading in (
        "Checks",
        "Steps",
        "Other screenshots",
        "API calls",
        "Console errors and page errors",
        "Report",
        "Files",
    ):
        assert f"<h2>{heading}</h2>" in page, heading
    assert f'content="{CSP}"' in page
    assert '<a href="../../index.html">All runs</a>' in page
    shots = re.findall(r'<img src="([^"]+)"', page)
    assert shots == ["screenshots/001-click-script-alert-1-script.png", "screenshots/002-crawl.png"]
    hrefs = re.findall(r'href="([^"]+)"', page)
    assert "api/001-post-api-orders.json" in hrefs
    for href in hrefs:
        if href != "../../index.html":
            assert (info.path / href).is_file(), href
    assert "javascript:" not in "".join(hrefs)
    assert "[... " in page  # the long response body is capped
    assert '<span class="badge fail">failed</span>' in page
    assert "201" in page
    assert "250.0 ms" in page


def test_every_captured_value_is_escaped_in_every_page(tmp_path: Path) -> None:
    store = hostile_run(tmp_path)
    store.write_index_page()
    pages = html_files(store.runs_root)
    assert [p.name for p in pages] == [PAGE, PAGE]
    for path in pages:
        text = path.read_text()
        assert "<script" not in text.lower(), path
        assert "<style>" in text  # inline CSS only
        # Nothing is loaded from elsewhere: every link and image is a relative path.
        assert all(":" not in url for url in re.findall(r'(?:src|href)="([^"]*)"', text))
    run_page = pages[1].read_text()
    for shown in (
        "buy a mug &lt;script&gt;",  # goal
        "dev &lt;script&gt;",  # environment
        "Click &lt;script&gt;",  # step
        "covered by &lt;script&gt;",  # step error
        "console &lt;script&gt;",  # console text
        "page &lt;script&gt;",  # page error
        "total &lt;script&gt;",  # check
        "&quot;note&quot;: &quot;&lt;script&gt;",  # API request body
        "&quot;title&quot;: &quot;&lt;script&gt;",  # API response body
        "summary &lt;script&gt;",  # summary
        "- Goal: buy a mug &lt;script&gt;alert(1)&lt;/script&gt;",  # report.md
    ):
        assert shown in run_page, shown


def test_the_index_lists_every_project_newest_first_and_prune_removes_runs(
    tmp_path: Path, runs_dir: Path
) -> None:
    shop, blog = tmp_path / "shop", tmp_path / "blog"
    shop.mkdir()
    blog.mkdir()
    shop_store, blog_store = RunStore(shop), RunStore(blog)
    ids = [shop_store.start(f"shop {n}", "dev").end("passed").id for n in range(3)]
    unfinished = blog_store.start("blog draft", "dev")
    blog_store.start("blog", "staging").end("stopped")

    index = (runs_dir / PAGE).read_text()
    assert index.index("<h2>blog</h2>") < index.index("<h2>shop</h2>")
    assert [index.index(f"shop/{i}/index.html") for i in ids[::-1]] == sorted(
        index.index(f"shop/{i}/index.html") for i in ids
    )
    assert "blog draft" in index
    assert f"blog/{unfinished.id}/" not in index  # no page until the run ends
    assert "unfinished" in index

    assert shop_store.prune(keep=1) == ids[:2]
    index = (runs_dir / PAGE).read_text()
    assert ids[0] not in index
    assert ids[1] not in index
    assert f"shop/{ids[2]}/index.html" in index


def test_pages_are_not_written_through_a_symlink(tmp_path: Path, runs_dir: Path) -> None:
    store = RunStore(tmp_path)
    store.start("one", "dev").end("passed")
    target = tmp_path.parent / f"{tmp_path.name}-target.html"
    target.write_text("keep")
    (runs_dir / PAGE).unlink()
    (runs_dir / PAGE).symlink_to(target)
    with pytest.raises(StoreError, match="symlink"):
        store.start("two", "dev").end("passed")
    assert target.read_text() == "keep"

    run = store.start("three", "dev")
    (run.path / PAGE).symlink_to(target)
    with pytest.raises(StoreError, match="outside the run folder"):
        run.end("passed")
    assert target.read_text() == "keep"


def test_a_run_folder_with_broken_files_still_renders(tmp_path: Path) -> None:
    from voiceqa.viewer import render_run

    folder = tmp_path / "20261201T101010000Z-abcdef"
    (folder / "steps").mkdir(parents=True)
    (folder / "steps" / "001-x.json").write_text("{not json")
    (folder / "checks.json").write_text('{"not": "a list"}')
    (folder / "run.json").write_text("[]")
    page = render_run(folder)
    assert "No steps recorded." in page
    assert "No checks recorded." in page
    assert "No report yet." in page


def test_the_checks_table_keeps_badges_and_evidence_whole_and_empty_cells_empty(
    tmp_path: Path,
) -> None:
    store = hostile_run(tmp_path)
    page = store.list()[0].path.joinpath(PAGE).read_text()
    checks = page.split("<h2>Checks</h2>", 1)[1].split("<h2>", 1)[0]
    assert "<pre>" not in checks
    assert '<td class="fit"><span class="badge pass">pass</span></td>' in checks
    assert '<td class="main">ui: fine</td><td></td><td></td><td class="fit"></td>' in checks
    assert (
        '<ul class="files"><li><a href="api/001-post-api-orders.json">'
        "api/001-post-api-orders.json</a></li><li>javascript:alert(1)</li>"
    ) in checks
    assert "&quot;total&quot;: &quot;&lt;script&gt;" in checks  # values on one line, escaped
    assert "white-space:nowrap}" in page
    assert "overflow-wrap:anywhere" not in page.split("table.urls td", 1)[0]
