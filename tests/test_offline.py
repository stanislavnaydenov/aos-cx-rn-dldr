"""Offline tests: a synthetic HPE site served by a fake client; no network access."""

import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aos_cx_rn_dldr as rn  # noqa: E402
from lxml import html  # noqa: E402

BASE = "/techdocs/AOS-CX/Consolidated_RNs/6300-6400 Release Notes/"
BRANCH = BASE + "aos-cx-10-16-xx/"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
LAST_MODIFIED = "Mon, 14 Dec 2026 09:30:00 GMT"


def url(path):
    return rn.official_url(rn.PORTAL, path)


def page(title, body="", children=(), head_title=None):
    links = "".join(f'<li><a href="{href}">{text}</a></li>' for text, href in children)
    nav = f'<nav class="wh_child_links"><ul>{links}</ul></nav>' if children else ""
    return (f"<html><head><title>{head_title or title}</title></head><body>"
            f'<div class="wh_topic_content"><main><article><h1>{title}</h1>{body}</article></main>{nav}</div>'
            "</body></html>").encode()


def issue_table(rows, headers=("Category", "Bug ID", "Description")):
    head = "".join(f"<th>{h}</th>" for h in headers)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"


def row(category, bug, text, rowspan=None):
    span = f' rowspan="{rowspan}"' if rowspan else ""
    first = f"<td{span}>{category}</td>" if category is not None else ""
    return f"<tr>{first}<td>{bug}</td><td><p><strong>Symptom:</strong> {text}</p></td></tr>"


def site():
    pages = {
        rn.PORTAL + "models/products.json": (json.dumps(
            {"products": [{"id": "aoscx", "config": "models/aoscx/product.json"}]}).encode(), "application/json"),
        rn.PORTAL + "models/aoscx/product.json": (json.dumps({"resources": [{
            "id": "release-notes", "source": {"type": "platform-map", "map": {
                "6300": BASE + "index.html", "6400": BASE + "index.html",
                "10040": "/techdocs/AOS-CX/Consolidated_RNs/9300S-10040 Release Notes/index.html",
                "bad key!": BASE + "index.html",
            }}}]}).encode(), "application/json"),
        BASE + "index.html": (page("Welcome", '<a href="aos-cx-10-16-xx/aos-cx-10-16-xx.html">AOS-CX 10.16.xx</a>',
                                   head_title="AOS-CX 6300/6300L/6400 Release Notes"), "text/html"),
        BRANCH + "aos-cx-10-16-xx.html": (page("AOS-CX 10.16.xx", children=[
            ("10.16.1040", "10-16-1040.html"), ("10.16.1060", "10-16-1060.html")]), "text/html"),
        BRANCH + "10-16-1060.html": (page("10.16.1060", children=[
            ("Overview", "overview-1060.html"), ("Enhancements", "enh-1060.html"),
            ("Resolved Issues", "resolved-1060.html"), ("Known Issues", "known-1060.html")]), "text/html"),
        BRANCH + "overview-1060.html": (page(
            "Overview",
            '<p id="intro">Lead <!-- hidden -->kept tail</p><script>alert(1)</script>'
            '<p onclick="x()">Click <a href="resolved-1060.html#r1">see fixes</a></p>'
            '<img src="img/logo.png" alt="logo"><img src="https://evil.example/x.png">',
            children=[("Version history", "history-1060.html")]), "text/html"),
        BRANCH + "history-1060.html": (page("Version history", "<p>10.16.1060 released.</p>"), "text/html"),
        BRANCH + "img/logo.png": (PNG, "image/png"),
        BRANCH + "enh-1060.html": (page("Enhancements", "<p>New thing in 1060.</p>"), "text/html"),
        BRANCH + "resolved-1060.html": (page("Resolved Issues", '<p id="r1">Fixed:</p>' + issue_table([
            row("Classifier", "434235", "IPv6 ACL entries not programmed", rowspan=2),
            row(None, "434236", "Classifier counter wrong"),
            row("Central", "434203", "Location override fails"),
            row("ACL", "434235", "Second HPE wording for the same bug"),
        ])), "text/html"),
        BRANCH + "known-1060.html": (page("Known Issues", issue_table([
            row("CDP", "431448", "CDP neighbor information is not learned")])), "text/html"),
        BRANCH + "10-16-1040.html": (page("10.16.1040", children=[
            ("Enhancements", "enh-1040.html"), ("Resolved Issues", "resolved-1040.html")]), "text/html"),
        BRANCH + "enh-1040.html": (page("Enhancements", "<p>New thing in 1040.</p>"), "text/html"),
        BRANCH + "resolved-1040.html": (page("Resolved Issues", issue_table([
            row("Central", "434203", "Location override fails (old wording)"),
            row("LACP", "400001", "LAG flaps"),
        ], headers=("Category", "Bug ID", "Status"))), "text/html"),
    }
    return {url(path): value for path, value in pages.items()}


class FakeClient:
    json = rn.HPEClient.json
    page = rn.HPEClient.page

    def __init__(self, pages=None, workers=2):
        self.pages = pages if pages is not None else site()
        self.workers = workers
        self.requests = []

    def get(self, address, limit=rn.MAX_PAGE_BYTES, ttl=None):
        address = rn.official_url(rn.PORTAL, address)
        self.requests.append(address)
        if address not in self.pages:
            raise rn.DownloadError(f"HTTP 404 from HPE: {address}")
        return self.pages[address]


def run_main(argv, client=None):
    client = client or FakeClient()
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rn.main(argv + ["--no-input"], client_factory=lambda args: client)
    return code, out.getvalue(), err.getvalue(), client


class UrlTests(unittest.TestCase):
    def test_official_url(self):
        self.assertEqual(url(BASE + "index.html"),
                         "https://arubanetworking.hpe.com/techdocs/AOS-CX/Consolidated_RNs/6300-6400%20Release%20Notes/index.html")
        for bad in ("https://evil.example/techdocs/x", "http://arubanetworking.hpe.com/techdocs/x",
                    "/techdocs/a/../../etc", "/other/x"):
            with self.subTest(bad=bad), self.assertRaises(rn.DownloadError):
                url(bad)
        with self.assertRaises(rn.DownloadError):
            rn.official_url(rn.PORTAL, "/techdocs/aruba-web-portal-ux/x", rn.RN_PATH)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = rn.series_catalog(FakeClient())

    def test_shared_series_and_aliases(self):
        self.assertNotIn("bad key!", self.catalog)
        for name in ("6300", "6400", "6410", "6405", "6300L", "CX 6400", "Aruba CX 6300M", "6300-6400"):
            with self.subTest(name=name):
                series = rn.resolve_platform(name, self.catalog)
                self.assertEqual(series.slug, "6300-6400")
                self.assertEqual(series.platforms, ("6300", "6400"))
        self.assertEqual(rn.resolve_platform("9300S", self.catalog).slug, "9300S-10040")
        with self.assertRaises(rn.DownloadError):
            rn.resolve_platform("7777", self.catalog)

    def test_list(self):
        code, out, _, _ = run_main(["--list"])
        self.assertEqual(code, 0)
        self.assertIn("6300, 6400  (series: 6300-6400)", out)
        self.assertIn("10040  (series: 9300S-10040)", out)
        code, out, _, _ = run_main(["--list", "-p", "6410", "--version", "10.16"])
        self.assertEqual(out.split(), ["10.16.1060", "10.16.1040"])


class SanitizeTests(unittest.TestCase):
    def test_comment_tail_and_dangerous_content(self):
        article = html.fragment_fromstring(
            '<article><p>Lead <!-- c -->tail</p><script>x</script><custom id="k">kept</custom>'
            '<span>a<!-- c --></span>b</article>')
        rn.clean_topic(article)
        markup = html.tostring(article, encoding="unicode")
        self.assertIn("Lead tail", markup)
        self.assertIn("ab", article.text_content())
        self.assertNotIn("script", markup)
        self.assertIn('<span id="k">kept</span>', markup)


class IssueTests(unittest.TestCase):
    def topic(self, body):
        return rn.Topic("https://x", "Resolved Issues", 1, html.fragment_fromstring(f"<article>{body}</article>"))

    def test_rowspan_and_mislabeled_headers(self):
        rows = [row("Classifier", "1001", "a", rowspan=2), row(None, "1002", "b"), row("LACP", "1003, 1004", "c")]
        for headers in (("Category", "Bug ID", "Description"), ("Category", "Bug ID", "Status"),
                        ("Category", "Summary", "Description")):
            with self.subTest(headers=headers):
                issues = rn.extract_issues(self.topic(issue_table(rows, headers)), "10.16.1060", "resolved")
                self.assertEqual([(i.category, i.bug_ids) for i in issues],
                                 [("Classifier", ("1001",)), ("Classifier", ("1002",)), ("LACP", ("1003", "1004"))])
                self.assertTrue(issues[0].description.startswith("Symptom: a"))

    def test_other_tables_ignored(self):
        body = "<table><tr><th>Browser</th><th>Version</th></tr><tr><td>Edge</td><td>41</td></tr></table>"
        self.assertEqual(rn.extract_issues(self.topic(body), "10.16.1060", "resolved"), [])

    def test_matcher(self):
        issue = rn.Issue("10.16.1060", "known", "VSX-Sync", ("432380",), "VLAN is not synced after IDL flap", "u")
        self.assertTrue(rn.make_matcher("432380")(issue))
        self.assertTrue(rn.make_matcher("1, 432380")(issue))
        self.assertFalse(rn.make_matcher("43238")(issue))
        self.assertTrue(rn.make_matcher("vsx idl")(issue))
        self.assertFalse(rn.make_matcher("vsx lacp")(issue))
        self.assertTrue(rn.make_matcher(r"idl\s+flap", regex=True)(issue))
        with self.assertRaises(rn.DownloadError):
            rn.make_matcher("(", regex=True)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_download_html(self):
        code, out, err, client = run_main(["-p", "6410", "--version", "10.16.1060", "--output-dir", str(self.root)])
        self.assertEqual(code, 0, err)
        path = self.root / "6300-6400" / "AOS-CX-6300-6400-10.16.1060-Release-Notes.html"
        self.assertEqual(out.strip(), str(path.resolve()))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        markup = path.read_text("utf-8")
        document = html.document_fromstring(markup)
        self.assertEqual(document.findtext(".//title"), "AOS-CX 10.16.1060 Release Notes — 6300/6300L/6400")
        self.assertIn("Lead kept tail", " ".join(document.text_content().split()))
        self.assertFalse(document.xpath("//script | //@onclick"))
        self.assertEqual(len(document.xpath('//tr[starts-with(@id, "bug-")]')), 5)
        self.assertTrue(document.xpath('//img[starts-with(@src, "data:image/png;base64,")]'))
        self.assertFalse(document.xpath('//img[contains(@src, "evil")]'))
        ids = set(document.xpath("//@id"))
        internal = [href[1:] for href in document.xpath("//a/@href") if href.startswith("#")]
        self.assertTrue(internal)
        self.assertTrue(set(internal) <= ids)
        toc = [" ".join(a.text_content().split()) for a in document.xpath("//nav//a")]
        self.assertEqual(toc, ["Overview", "Version history", "Enhancements", "Resolved Issues", "Known Issues"])
        self.assertIn("Image could not be embedded", err)
        self.assertNotIn(url("/techdocs/AOS-CX/Consolidated_RNs/9300S-10040 Release Notes/index.html"), client.requests)
        index = (self.root / "index.html").read_text("utf-8")
        self.assertIn('href="6300-6400/AOS-CX-6300-6400-10.16.1060-Release-Notes.html"', index)

    def test_branch_uses_newest_build_in_batch_mode(self):
        code, out, err, _ = run_main(["-p", "6400", "--version", "10.16", "--output-dir", str(self.root)])
        self.assertEqual(code, 0, err)
        self.assertIn("10.16.1060", out)
        self.assertIn("Using the newest build", err)

    def test_foreign_index_is_kept(self):
        (self.root / "index.html").write_text("mine")
        code, _, err, _ = run_main(["-p", "6400", "--version", "10.16.1060", "--output-dir", str(self.root)])
        self.assertEqual(code, 0, err)
        self.assertEqual((self.root / "index.html").read_text(), "mine")

    def test_unknown_build(self):
        code, _, err, _ = run_main(["-p", "6400", "--version", "10.16.9999", "--output-dir", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("Build 10.16.9999 is not listed", err)

    def test_delta(self):
        pages = site()
        pages[url(BRANCH + "aos-cx-10-16-xx.html")] = (page("AOS-CX 10.16.xx", children=[
            ("10.16.1030", "10-16-1030.html"), ("10.16.1040", "10-16-1040.html"),
            ("10.16.1060", "10-16-1060.html")]), "text/html")
        client = FakeClient(pages)
        code, out, err, _ = run_main(["-p", "6400", "--from", "10.16.1030", "--version", "10.16.1060",
                                      "--output-dir", str(self.root)], client)
        self.assertEqual(code, 0, err)
        self.assertIn("4 resolved issue(s)", err)
        self.assertNotIn(url(BRANCH + "overview-1060.html"), client.requests)
        path = self.root / "6300-6400" / "AOS-CX-6300-6400-10.16.1030-to-10.16.1060-Delta.html"
        document = html.document_fromstring(path.read_bytes())
        rows = document.xpath('//table[contains(@class, "merged")]/tbody/tr')
        merged = {r.xpath("./td[2]")[0].text_content(): r for r in rows}
        self.assertEqual(len(rows), 4)
        self.assertEqual(sorted(merged), ["400001", "434203", "434235", "434236"])
        both = merged["434203"]
        self.assertEqual(both.xpath("./td[4]")[0].text_content(), "10.16.1040, 10.16.1060")
        self.assertIn("Location override fails", both.text_content())
        self.assertNotIn("old wording", both.text_content())
        twice = merged["434235"]
        self.assertEqual(twice.xpath("./td[1]")[0].text_content(), "Classifier / ACL")
        self.assertIn("Second HPE wording", twice.text_content())
        self.assertEqual(twice.xpath("./td[4]")[0].text_content(), "10.16.1060")
        self.assertEqual(len(document.xpath('//*[@id="bug-434203"]')), 1)
        text = " ".join(document.text_content().split())
        self.assertIn("New thing in 1040", text)
        self.assertIn("CDP neighbor information", text)

    def test_delta_other_branch_rejected(self):
        code, _, err, _ = run_main(["-p", "6400", "--from", "10.15.1000", "--version", "10.16.1060"])
        self.assertEqual(code, 1)
        self.assertIn("different branches", err)


class SearchTests(unittest.TestCase):
    def test_bug_search_json(self):
        code, out, err, client = run_main(["-p", "6400", "--search", "434203", "--json"])
        self.assertEqual(code, 0, err)
        found = json.loads(out)
        self.assertEqual([(item["build"], item["section"]) for item in found],
                         [("10.16.1040", "Resolved Issues"), ("10.16.1060", "Resolved Issues")])
        self.assertNotIn(url(BRANCH + "overview-1060.html"), client.requests)

    def test_keyword_search_table(self):
        code, out, _, _ = run_main(["-p", "6400", "--version", "10.16.1060", "--search", "cdp neighbor"])
        self.assertEqual(code, 0)
        self.assertIn("1 match(es)", out)
        self.assertIn("Bug 431448: known in 10.16.1060", out)


class ValidationTests(unittest.TestCase):
    def test_invalid_combinations(self):
        for argv in (["--version", "10.16.x"], ["--from", "10.16"], ["--from", "10.16.1030", "--version", "10.16"],
                     ["--list", "--search", "x"], ["--json"], ["--regex"], ["--offline", "--no-cache"],
                     ["--workers", "9"], ["--search", "x", "--format", "pdf"],
                     ["--all", "--version", "10.16.1060"], ["--all", "--search", "x"],
                     ["--all", "--from", "10.16.1030", "--version", "10.16.1060"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                rn.main(argv, client_factory=lambda args: FakeClient())


class CacheTests(unittest.TestCase):
    def test_roundtrip_revalidation_stamp_and_integrity(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = rn.Cache(folder)
            address = url(BASE + "index.html")
            cache.store(address, b"body", "text/html", LAST_MODIFIED)
            entry = cache.load(address)
            self.assertEqual((entry.body, entry.content_type, entry.last_modified), (b"body", "text/html", LAST_MODIFIED))
            meta, body = cache._paths(address)
            self.assertEqual(stat.S_IMODE(body.stat().st_mode), 0o600)
            old = json.loads(meta.read_text())
            old["fetched"] = time.time() - 3600
            meta.write_text(json.dumps(old))
            cache.mark_fresh(address, cache.load(address))
            self.assertLess(time.time() - cache.load(address).fetched, 60)
            self.assertEqual(cache.load(address).last_modified, LAST_MODIFIED)
            body.write_bytes(b"tampered")
            self.assertIsNone(cache.load(address))
            self.assertIsNone(cache.load(url(BASE + "missing.html")))


class FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}

    def iter_content(self):
        yield self.body

    def close(self):
        pass


class FakeSession:
    def __init__(self, responses):
        self.responses, self.sent = list(responses), []

    def get(self, address, headers=None, **kwargs):
        self.sent.append(dict(headers or {}))
        return self.responses.pop(0)


class HPEClientTests(unittest.TestCase):
    def setUp(self):
        if importlib.util.find_spec("curl_cffi") is None:
            self.skipTest("curl_cffi is not installed")
        self.temp = tempfile.TemporaryDirectory()
        self.cache = rn.Cache(self.temp.name)
        self.address = url(BASE + "index.html")

    def tearDown(self):
        self.temp.cleanup()

    def client(self, responses, **kwargs):
        client = rn.HPEClient(self.cache, workers=1, **kwargs)
        client._local.session = FakeSession(responses)
        return client

    def test_conditional_get_and_counters(self):
        first = self.client([FakeResponse(200, b"v1", {"content-type": "text/html; charset=utf-8",
                                                        "last-modified": LAST_MODIFIED})])
        self.assertEqual(first.get(self.address), (b"v1", "text/html"))
        self.assertNotIn("If-Modified-Since", first._local.session.sent[0])
        self.assertEqual((first.downloaded, first.not_modified), (1, 0))

        second = self.client([FakeResponse(304)])
        self.assertEqual(second.get(self.address), (b"v1", "text/html"))
        self.assertEqual(second._local.session.sent[0]["If-Modified-Since"], LAST_MODIFIED)
        self.assertEqual((second.downloaded, second.not_modified), (0, 1))
        self.assertIn("1 unchanged (HTTP 304), 0 downloaded", rn.network_summary(second))

        fresh = self.client([])
        self.assertEqual(fresh.get(self.address, ttl=rn.TTL_SEARCH), (b"v1", "text/html"))
        self.assertEqual(fresh.cache_hits, 1)

        forced = self.client([FakeResponse(200, b"v2", {"last-modified": "bogus\r\nX-Evil: 1"})], refresh=True)
        self.assertEqual(forced.get(self.address, ttl=rn.TTL_SEARCH)[0], b"v2")
        self.assertEqual(self.cache.load(self.address).last_modified, "")

        offline = self.client([], offline=True)
        self.assertEqual(offline.get(self.address)[0], b"v2")
        with self.assertRaises(rn.DownloadError):
            offline.get(url(BASE + "missing.html"))

    def test_unexpected_304_and_cancel(self):
        client = self.client([FakeResponse(304)])
        with self.assertRaisesRegex(rn.DownloadError, "HTTP 304"):
            client.get(self.address)
        client.cancel()
        with self.assertRaisesRegex(rn.DownloadError, "Cancelled"):
            client.get(self.address)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.folder = self.root / "6300-6400"

    def tearDown(self):
        self.temp.cleanup()

    def stamps(self):
        return {path.name: path.stat().st_mtime_ns for path in self.folder.iterdir()}

    def test_fingerprint_ignores_generation_time(self):
        one = '<p class="meta">Local copy generated 2026-12-15 10:00 UTC by aos-cx-rn-dldr 2.1.0 from HPE</p>'
        two = one.replace("10:00", "11:30")
        self.assertEqual(rn.fingerprint(one), rn.fingerprint(two))
        self.assertNotEqual(rn.fingerprint(one), rn.fingerprint(one.replace("HPE", "HPE Aruba")))

    def test_all_builds_then_up_to_date_then_updated(self):
        argv = ["-p", "6400", "--version", "10.16", "--all", "--output-dir", str(self.root)]
        code, out, err, _ = run_main(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual([Path(line).name for line in out.split()], [
            "AOS-CX-6300-6400-10.16.1060-Release-Notes.html", "AOS-CX-6300-6400-10.16.1040-Release-Notes.html"])
        self.assertIn("[1/2] 10.16.1060: saved", err)
        self.assertIn("Done: 2 new, 0 updated, 0 up to date.", err)
        manifest = json.loads((self.folder / rn.MANIFEST_NAME).read_text())
        self.assertEqual(len(manifest["documents"]), 2)
        before = self.stamps()
        index_before = (self.root / "index.html").stat().st_mtime_ns

        code, out, err, _ = run_main(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.split()), 2)
        self.assertIn("10.16.1040: up to date", err)
        self.assertIn("Done: 0 new, 0 updated, 2 up to date.", err)
        self.assertEqual(self.stamps(), before)
        self.assertEqual((self.root / "index.html").stat().st_mtime_ns, index_before)

        pages = site()
        pages[url(BRANCH + "enh-1040.html")] = (page("Enhancements", "<p>Republished text.</p>"), "text/html")
        (self.folder / "AOS-CX-6300-6400-10.16.1060-Release-Notes.html").unlink()
        code, _, err, _ = run_main(argv, FakeClient(pages))
        self.assertEqual(code, 0, err)
        self.assertIn("10.16.1040: updated", err)
        self.assertIn("Done: 1 new, 1 updated, 0 up to date.", err)
        self.assertIn("Republished text",
                      (self.folder / "AOS-CX-6300-6400-10.16.1040-Release-Notes.html").read_text("utf-8"))

    def test_all_continues_after_a_failed_build(self):
        pages = site()
        del pages[url(BRANCH + "10-16-1040.html")]
        code, out, err, _ = run_main(["-p", "6400", "--version", "10.16", "--all", "--output-dir", str(self.root)],
                                     FakeClient(pages))
        self.assertEqual(code, 1)
        self.assertIn("10.16.1060-Release-Notes.html", out)
        self.assertIn("[2/2] 10.16.1040: failed", err)
        self.assertIn("1 of 2 builds failed: 10.16.1040", err)


class ModelTests(unittest.TestCase):
    def choices(self):
        return [rn.Choice("a", "Alpha"), rn.Choice("b", "Beta", disabled="no"), rn.Choice("c", "Gamma", hint="h")]

    def test_select_navigation(self):
        model = rn.SelectModel("Pick", self.choices())
        self.assertIsNone(model.handle("down"))
        self.assertEqual(model.choices[model.cursor].value, "c")  # disabled Beta is skipped
        model.handle("down")
        self.assertEqual(model.choices[model.cursor].value, "a")  # wraps around
        model.handle("k")
        self.assertIsNone(model.handle("left"))
        self.assertEqual(model.message, "This is the first question.")
        self.assertEqual(model.handle("enter"), ("accept", "c"))
        self.assertEqual(model.handle("right"), ("accept", "c"))
        self.assertEqual(model.handle("esc"), ("cancel", None))
        self.assertEqual(rn.SelectModel("Pick", self.choices(), can_back=True).handle("left"), ("back", None))
        self.assertEqual(rn.SelectModel("Pick", self.choices(), default="c").handle("enter"), ("accept", "c"))
        text = [line for _, line in model.lines()]
        self.assertIn("> Gamma  (h)", text)
        self.assertIn("  - Beta (not selectable: no)", text)
        with self.assertRaises(rn.DownloadError):
            rn.SelectModel("Pick", [rn.Choice("x", "X", disabled="no")])

    def test_multi_select(self):
        model = rn.SelectModel("Builds", self.choices(), multiple=True, noun="build")
        model.handle("enter")
        self.assertIn("Select at least one build", model.message)
        model.handle(" ")
        model.handle("j")
        model.handle(" ")
        self.assertEqual(model.handle("enter"), ("accept", ["a", "c"]))
        model.handle("a")
        self.assertEqual(model.checked, set())
        model.handle("a")
        self.assertEqual(model.handle("enter"), ("accept", ["a", "c"]))
        self.assertEqual(rn.SelectModel("B", self.choices(), multiple=True, default=["c"]).handle("enter"),
                         ("accept", ["c"]))

    def test_window(self):
        model = rn.SelectModel("Many", [rn.Choice(n, f"item {n}") for n in range(30)])
        model.handle("end")
        text = [line for _, line in model.lines(80, 8)]
        self.assertLessEqual(len(text), 8)
        self.assertIn("> item 29", text)
        self.assertTrue(any("earlier choices" in line for line in text))
        model.handle("home")
        model.handle("pgdn")
        self.assertGreater(model.cursor, 1)

    def test_text(self):
        model = rn.TextModel("Build", validate=lambda v: None if v.startswith("10.") else "Bad")
        for key in "9x":
            model.handle(key)
        model.handle("backspace")
        self.assertIsNone(model.handle("enter"))
        self.assertEqual(model.message, "Bad")
        model.handle("ctrl-u")
        for key in "10.16":
            model.handle(key)
        self.assertEqual(model.handle("enter"), ("accept", "10.16"))
        self.assertEqual(rn.TextModel("x", can_back=True).handle("left"), ("back", None))

    @unittest.skipIf(os.name == "nt", "select() on pipes needs POSIX")
    def test_read_key(self):
        cases = {b"\x1b[A": "up", b"\x1bOB": "down", b"\x1b[D": "left", b"\x1b[5~": "pgup", b"\x1b": "esc",
                 b"\r": "enter", b"\x7f": "backspace", b"\x03": "ctrl-c", b" ": " ", b"j": "j",
                 "й".encode(): "й", b"": "ctrl-d"}
        for data, name in cases.items():
            reader, writer = os.pipe()
            try:
                os.write(writer, data)
                if not data:
                    os.close(writer)
                with self.subTest(data=data):
                    self.assertEqual(rn.read_key(reader), name)
            finally:
                os.close(reader)
                if data:
                    os.close(writer)

    def test_plain_ui(self):
        out = io.StringIO()
        ui = rn.PlainUI(io.StringIO("9\n2\n3\n1,3\n\nb\n"), out)
        self.assertEqual(ui.select("Pick", self.choices()), "c")  # 9 is out of range, 2 is disabled
        self.assertEqual(ui.select("Pick", self.choices(), multiple=True), ["a", "c"])
        self.assertEqual(ui.select("Pick", self.choices(), default="a"), "a")
        ui.can_back = True
        with self.assertRaises(rn.GoBack):
            ui.select("Pick", self.choices())
        self.assertIn("(not selectable: no)", out.getvalue())
        self.assertEqual(rn.parse_numbers("1, 3-4", 5), [1, 3, 4])
        self.assertIsNone(rn.parse_numbers("0", 5))


class ScriptedUI:
    """Answers questions from a script of (title, answer); answer BACK presses Left."""

    interactive = True
    BACK = object()

    def __init__(self, script):
        self.script, self.asked = list(script), []
        self.can_back, self.used, self.prompts, self.retracted = False, False, 0, 0

    def _next(self, title, can_back):
        self.used = True
        self.asked.append(title)
        expected, answer = self.script.pop(0)
        assert expected == title, f"asked {title!r}, script expected {expected!r}"
        if answer is self.BACK:
            assert can_back, f"{title}: Left would not go back here"
            raise rn.GoBack
        return answer

    def select(self, title, choices, default=None, multiple=False, back=None, noun="item"):
        answer = self._next(title, self.can_back if back is None else back)
        by_label = {choice.label: choice for choice in choices}
        picked = [by_label[label] for label in (answer if multiple else [answer])]
        assert not any(choice.disabled for choice in picked), answer
        self.prompts += 1
        values = [choice.value for choice in picked]
        return values if multiple else values[0]

    def text(self, title, default="", validate=None, back=None):
        answer = self._next(title, self.can_back if back is None else back)
        problem = validate(answer) if validate else None
        assert not problem, problem
        self.prompts += 1
        return answer

    def status(self, text):
        pass

    def retract(self):
        self.retracted += 1

    def commit(self):
        pass

    def close(self):
        pass


class WizardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_wizard(self, script, argv=(), client=None):
        ui = ScriptedUI(script)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rn.main(list(argv) + ["--output-dir", str(self.root)],
                           client_factory=lambda args: client or FakeClient(), ui=ui)
        self.assertFalse(ui.script, f"unused answers: {ui.script}")
        return code, out.getvalue(), err.getvalue(), ui

    def test_back_and_all_builds(self):
        back = ScriptedUI.BACK
        code, out, err, ui = self.run_wizard([
            ("Task", "Download release notes (HTML/PDF)"),
            ("Switch series", "6300, 6400"),
            ("Firmware branch", back),
            ("Switch series", "6300, 6400"),
            ("Firmware branch", "10.16"),
            ("Builds", "All 2 builds of 10.16"),
            ("Output format", back),
            ("Builds", "Choose builds..."),
            ("Select builds", ["10.16.1040"]),
            ("Output format", "HTML"),
        ])
        self.assertEqual(code, 0, err)
        self.assertEqual(ui.retracted, 2)
        self.assertEqual([Path(line).name for line in out.split()], ["AOS-CX-6300-6400-10.16.1040-Release-Notes.html"])

    def test_first_question_cannot_go_back(self):
        with self.assertRaises(AssertionError):
            self.run_wizard([("Firmware branch", ScriptedUI.BACK)], ["-p", "6400"])

    def test_delta_with_typed_source(self):
        pages = site()
        pages[url(BRANCH + "aos-cx-10-16-xx.html")] = (page("AOS-CX 10.16.xx", children=[
            ("10.16.1040", "10-16-1040.html"), ("10.16.1060", "10-16-1060.html")]), "text/html")
        code, out, err, _ = self.run_wizard([
            ("Task", "Upgrade delta: resolved issues between two builds of one branch"),
            ("Switch series", "6300, 6400"),
            ("Firmware branch", "10.16"),
            ("Target build (upgrade to)", "10.16.1060"),
            ("Current build (upgrade from)", "Other build (type it)..."),
            ("Current build (upgrade from)", "10.16.1030"),
            ("Output format", "HTML"),
        ], client=FakeClient(pages))
        self.assertEqual(code, 0, err)
        self.assertIn("10.16.1030-to-10.16.1060-Delta.html", out)

    def test_search_scope(self):
        code, out, err, _ = self.run_wizard([
            ("Task", "Search bug IDs or keywords in Resolved/Known Issues"),
            ("Bug ID(s) or keywords", "434203"),
            ("Switch series", "6300, 6400"),
            ("Search scope", "Branch 10.16"),
        ])
        self.assertEqual(code, 0, err)
        self.assertIn("2 match(es)", out)


class PdfTests(unittest.TestCase):
    def test_missing_chrome_path(self):
        with self.assertRaises(rn.DownloadError):
            rn.find_chrome("/nonexistent/chrome")

    @unittest.skipUnless(os.environ.get("RN_PDF") == "1", "set RN_PDF=1 to render PDFs")
    def test_render_engines(self):
        markup = rn.html_document("Test", [], [(1, "a", "A")], '<section id="a"><h2>A</h2><p>Body</p></section>')
        for engine in ("weasyprint", "chrome"):
            with self.subTest(engine=engine):
                try:
                    data = rn.render_pdf(markup, engine)
                except rn.DownloadError as exc:
                    self.skipTest(str(exc))
                self.assertTrue(data.startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
