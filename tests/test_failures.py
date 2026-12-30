"""What the tools say when Zotero refuses, fails or does not answer.

Offline: pyzotero runs for real against a small local server that stands in for
api.zotero.org and is told how to answer each create request.
"""

import asyncio
import http.server
import json
import os
import pathlib
import socket
import sys
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
os.environ.setdefault("ZOTERO_API_KEY", "not-a-key")
os.environ.setdefault("ZOTERO_USER_ID", "424242")
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


class FakeZotero(http.server.BaseHTTPRequestHandler):
    """Answers reads with `reads`, and the nth create request with `writes[n]`.

    An answer is a (status, body) pair, "drop" (hang up without answering),
    "hang" (answer too late) or a set of positions to refuse. Creates beyond
    the end of `writes` succeed.
    """

    reads = (200, {})
    writes = []
    received = []

    def do_GET(self):
        self.answer(*type(self).reads)

    def do_POST(self):
        items = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        cls = type(self)
        n = len(cls.received)
        cls.received.append(items)
        how = cls.writes[n] if n < len(cls.writes) else set()
        if how == "drop":
            self.close_connection = True
        elif how == "hang":
            time.sleep(1)
            self.close_connection = True
        elif isinstance(how, set):
            self.answer(200, {
                "successful": {str(i): {"key": f"KEY{i}"} for i in range(len(items)) if i not in how},
                "unchanged": {},
                "failed": {str(i): {"code": 400, "message": "'title' is too long"} for i in how},
            })
        else:
            self.answer(*how)

    def answer(self, status, body):
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class FailuresTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeZotero)
        cls.http.daemon_threads = True
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def setUp(self):
        FakeZotero.reads, FakeZotero.writes, FakeZotero.received = (200, {}), [], []
        # A new client each time, so no template or rate limit carries over
        server.zot = server.zotero.Zotero("424242", "user", "not-a-key")
        server.zot.endpoint = f"http://127.0.0.1:{self.http.server_port}"
        self.addCleanup(server.zot.client.close)

    def call(self, tool, /, **arguments):
        text = asyncio.run(server.call_tool(tool, arguments))[0].text
        for private in ("424242", "not-a-key", "127.0.0.1"):
            self.assertNotIn(private, text)
        return text

    def add(self, count):
        return self.call("add_multiple_articles", articles=[{"title": f"Paper {i + 1}"} for i in range(count)])

    # ── Batches ───────────────────────────────────────────────────────────────

    def test_a_full_success_reads_as_before(self):
        self.assertEqual(
            self.add(60),
            "✓ Added 60 of 60 article(s) to Zotero.\n  Paper 1; Paper 2; Paper 3; Paper 4 … and 56 more",
        )
        self.assertEqual([len(batch) for batch in FakeZotero.received], [50, 10])

    def test_a_lost_answer_says_what_is_saved_and_what_is_unknown(self):
        FakeZotero.writes = [set(), "drop"]
        text = self.add(120)
        self.assertIn("Added 50 of 120 article(s) to Zotero, then stopped.", text)
        self.assertIn("Articles 1 to 50: saved. Do not send these again", text)
        self.assertIn("Articles 51 to 100: may or may not have been saved.", text)
        self.assertIn("Articles 101 to 120: not saved.", text)
        self.assertNotIn("✓", text)
        self.assertEqual(len(FakeZotero.received), 2)

    def test_a_timed_out_batch_is_unknown_too(self):
        FakeZotero.writes = [set(), "hang"]
        server.zot.client.timeout = 0.3
        text = self.add(51)
        self.assertIn("Zotero did not answer in time.", text)
        self.assertIn("Articles 1 to 50: saved.", text)
        self.assertIn("Article 51: may or may not have been saved.", text)

    def test_a_server_error_is_unknown_too(self):
        FakeZotero.writes = [set(), (502, "<html>Bad gateway</html>")]
        text = self.add(60)
        self.assertIn("(HTTP 502)", text)
        self.assertNotIn("<html>", text)
        self.assertIn("Articles 51 to 60: may or may not have been saved.", text)

    def test_a_refused_batch_was_not_saved(self):
        FakeZotero.writes = [set(), (403, "Write access denied")]
        text = self.add(120)
        self.assertIn("Zotero refused the request (HTTP 403: Write access denied).", text)
        self.assertIn("Articles 1 to 50: saved.", text)
        self.assertIn("Articles 51 to 120: not saved.", text)
        self.assertNotIn("may or may not", text)

    def test_a_rate_limited_batch_was_not_saved(self):
        limited = (429, "Rate limit exceeded")
        FakeZotero.writes = [set(), limited]
        text = self.add(60)
        self.assertIn("limiting how fast requests can be made", text)
        self.assertIn("Articles 51 to 60: not saved.", text)

    def test_a_first_batch_that_fails_claims_nothing_saved(self):
        FakeZotero.writes = [(403, "Write access denied")]
        text = self.add(60)
        self.assertIn("Added 0 of 60", text)
        self.assertIn("Articles 1 to 60: not saved.", text)
        self.assertNotIn("Do not send", text)

    def test_names_the_articles_zotero_refused(self):
        FakeZotero.writes = [{2}, {0}]
        text = self.add(60)
        self.assertTrue(text.startswith("Added 58 of 60 article(s) to Zotero."), text)
        self.assertIn("Zotero refused 2:", text)
        self.assertIn("3. Paper 3: 'title' is too long", text)
        self.assertIn("51. Paper 51: 'title' is too long", text)

    def test_a_refused_article_is_not_called_saved_when_a_later_batch_fails(self):
        FakeZotero.writes = [{2}, "drop"]
        text = self.add(60)
        self.assertIn("Added 49 of 60", text)
        self.assertIn("Articles 1 to 50: saved, except those refused below.", text)
        self.assertIn("3. Paper 3: 'title' is too long", text)

    def test_a_failure_before_the_first_batch_saved_nothing(self):
        FakeZotero.reads = (500, "oops")
        text = self.add(60)
        self.assertIn("(HTTP 500)", text)
        self.assertIn("Nothing was saved.", text)
        self.assertEqual(FakeZotero.received, [])

    # ── Single writes ─────────────────────────────────────────────────────────

    def test_one_article(self):
        for how, expected in [
            ("drop", "The article may or may not have been saved: check with get_recent_items"),
            ((403, "Write access denied"), "Nothing was saved."),
            ({0}, "Zotero did not add this article: 'title' is too long"),
        ]:
            with self.subTest(how=how):
                FakeZotero.writes, FakeZotero.received = [how], []
                self.assertIn(expected, self.call("add_article", title="A paper"))

    def test_one_collection(self):
        for how, expected in [
            ("drop", "The collection may or may not have been saved: check with get_collections"),
            ((403, "Write access denied"), "Nothing was saved."),
            ({0}, "Zotero did not create this collection: 'title' is too long"),
        ]:
            with self.subTest(how=how):
                FakeZotero.writes, FakeZotero.received = [how], []
                self.assertIn(expected, self.call("create_collection", name="Reading"))

    # ── Reads ─────────────────────────────────────────────────────────────────

    def test_reads(self):
        for reads, expected in [
            ((403, "Forbidden"), "Check ZOTERO_API_KEY"),
            ((404, "Not found"), "Zotero has nothing with that key in this library (HTTP 404)."),
            ((500, "oops"), "Zotero had a problem of its own (HTTP 500)."),
            ((200, "<html>Down for maintenance</html>"), "Zotero sent an answer that could not be read."),
        ]:
            with self.subTest(reads=reads):
                FakeZotero.reads = reads
                text = self.call("get_item_details", item_key="ABCD1234")
                self.assertIn(expected, text)
                self.assertNotIn("saved", text)

    def test_no_connection(self):
        with socket.socket() as unused:  # a port that nothing listens on once this closes
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
        server.zot.endpoint = f"http://127.0.0.1:{port}"
        text = self.call("search_library", query="jazz")
        self.assertEqual(text, "Could not connect to Zotero. Check the network connection.")
        self.assertIn("Nothing was saved.", self.add(2))


if __name__ == "__main__":
    unittest.main()
