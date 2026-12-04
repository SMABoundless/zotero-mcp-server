"""Start the server over stdio, list its tools and call one.

Offline: the Zotero client is replaced by a stub. Runs on mcp 1.x and 2.x.
"""

import json
import os
import pathlib
import select
import subprocess
import sys
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = ['add_article', 'add_item_to_collection', 'add_multiple_articles', 'create_collection', 'get_collection_items', 'get_collections', 'get_item_details', 'get_recent_items', 'search_library']
COMMANDS = [['server.py']]
# Runs the server with the Zotero client's search replaced by one canned item
STUBBED = [
    "-c",
    "import asyncio, server\n"
    "server.zot.items = lambda **kw: [{'key': 'ABCD1234', 'data': {'title': 'A stubbed title', "
    "'itemType': 'journalArticle', 'date': '2024', 'creators': [{'lastName': 'Doe', 'firstName': 'J'}]}}]\n"
    "asyncio.run(server.main())",
]
ENV = {'ZOTERO_API_KEY': 'test', 'ZOTERO_USER_ID': '1'}


def request(command, method, params):
    env = dict(os.environ, **ENV)
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.Popen(
        [sys.executable, *command],
        cwd=ROOT,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def send(message):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def reply(request_id, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if select.select([proc.stdout], [], [], 0.5)[0]:
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("id") == request_id:
                    return message
            elif proc.poll() is not None:
                break
        proc.kill()
        raise AssertionError("no reply from the server:\n" + proc.stderr.read()[-2000:])

    try:
        send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "startup-test", "version": "0"},
            },
        })
        reply(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": method, "params": params})
        return reply(2)["result"]
    finally:
        proc.kill()
        proc.communicate()


class StartupTest(unittest.TestCase):
    def test_lists_its_tools(self):
        for command in COMMANDS:
            with self.subTest(command=command):
                tools = request(command, "tools/list", {})["tools"]
                self.assertEqual(sorted(tool["name"] for tool in tools), EXPECTED_TOOLS)
                for tool in tools:
                    self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_calls_a_tool(self):
        result = request(STUBBED, "tools/call", {"name": "search_library", "arguments": {"query": "anything"}})
        text = result["content"][0]["text"]
        self.assertIn("Found 1 item(s)", text)
        self.assertIn("A stubbed title", text)
        self.assertFalse(result.get("isError", False))

    def test_reports_a_failed_call_as_text(self):
        failing = [STUBBED[0], STUBBED[1].replace("lambda **kw: [", "lambda **kw: 1 / 0 or [")]
        result = request(failing, "tools/call", {"name": "search_library", "arguments": {"query": "anything"}})
        self.assertIn("Error: division by zero", result["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
