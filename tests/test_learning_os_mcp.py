"""Exercise the stdio protocol through the public subprocess entry point."""

from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SERVER = Path(__file__).resolve().parents[1] / "scripts" / "learning_os_mcp.py"
NAMES = {"list_learning_state", "get_learning_context", "init_topic",
         "save_checkpoint", "record_evidence", "reconcile_knowledge"}


def _request(method, request_id=None, **params):
    request = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        request["id"] = request_id
    if params:
        request["params"] = params
    return request


def _frame(payload, framed):
    if framed:
        return f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
    return payload + b"\n"


class LearningOSMCPTest(unittest.TestCase):
    def exchange(self, framed):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = str(Path(directory) / "instance")
        command = [sys.executable, "-X", "utf8", str(SERVER)]
        if framed:
            command += ["--instance", root]
        env = {**os.environ, "LEARNING_OS_INSTANCE_DIR": root}
        unit = dict(topic="geometry", subtopic="triangles")

        def call(request_id, name, **arguments):
            return _request("tools/call", request_id, name=name, arguments=arguments)

        messages = [
            _request("initialize", 1, protocolVersion="2024-11-05", capabilities={},
                     clientInfo={"name": "synthetic", "version": "1"}),
            _request("notifications/initialized"),
            _request("ping", 2),
            _request("tools/list", 3),
            call(4, "list_learning_state"),
            call(5, "init_topic", **unit, title="Géométrie", purpose="Compare figures", domain="geometry"),
            call(6, "save_checkpoint", **unit, return_point="Compare angles"),
            call(7, "record_evidence", **unit, summary="Explained an angle", concept="angles"),
            call(8, "reconcile_knowledge", domain="geometry", concept="angles", capability="explanation",
                 state="provisional", confidence="medium", basis_summary="One observation"),
            call(9, "get_learning_context", topic="geometry"),
            call(10, "get_learning_context", topic="../escape"),
            call(11, "init_topic", **unit, title="Duplicate", purpose="Duplicate"),
            call(12, "init_topic", **unit, title="Bad boolean", purpose="Bad boolean", auto_commit="yes"),
            call(13, "missing_tool"),
            _request("ping", 14),
        ]
        payload = b"".join(
            _frame(json.dumps(message, ensure_ascii=False, indent=2 if framed and index != 2 else None).encode("utf-8"),
                   not framed if index == 2 else framed)
            for index, message in enumerate(messages)
        )
        if framed:
            payload = b"Content-Type: application/json; charset=utf-8\r\n" + payload
        payload += _frame(b"{invalid JSON", framed) + _frame(b'{"jsonrpc":"2.0","id":15,"method":"ping"}', framed)
        process = subprocess.run(command, input=payload, capture_output=True, timeout=30, env=env)
        self.assertEqual(process.returncode, 0, process.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(process.stderr, b"")
        output = BytesIO(process.stdout)
        responses = []
        for index in range(16):
            line = output.readline()
            if (not framed if index == 1 else framed):
                self.assertTrue(line.startswith(b"Content-Length: "), line)
                size = int(line.split(b":", 1)[1])
                self.assertEqual(output.readline(), b"\r\n")
                line = output.read(size)
                self.assertEqual(len(line), size)
            responses.append(json.loads(line))
        self.assertEqual(output.read(), b"")
        self.assertEqual([item["id"] for item in responses], [*range(1, 15), None, 15])
        self.assertTrue(all(item["jsonrpc"] == "2.0" for item in responses))
        results = {item["id"]: item["result"] for item in responses if "result" in item}
        self.assertEqual(results[1]["protocolVersion"], "2024-11-05")
        self.assertEqual(results[1]["capabilities"], {"tools": {}})
        self.assertEqual(results[1]["serverInfo"]["name"], "learning-os-local")
        self.assertEqual(results[2], {})
        self.assertEqual({tool["name"] for tool in results[3]["tools"]}, NAMES)
        for tool in results[3]["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])

        def result(request_id):
            self.assertFalse(results[request_id].get("isError"), results[request_id])
            return json.loads(results[request_id]["content"][0]["text"])

        self.assertFalse(result(4)["initialized"])
        self.assertEqual(result(5)["subtopic"], "triangles")
        self.assertEqual(result(6)["progress"]["resume"]["return_point"]["focus"], "Compare angles")
        self.assertEqual(result(8)["revision"], 1)
        context = result(9)
        self.assertEqual(context["goal"]["topic"]["title"], "Géométrie")
        self.assertEqual(context["recent_evidence"][0]["id"], result(7)["evidence_id"])
        self.assertIn("geometry", context["knowledge"])
        for request_id, message in [(10, "slug"), (11, "already exists"), (12, "boolean"), (13, "Unknown tool")]:
            self.assertTrue(results[request_id]["isError"])
            self.assertIn(message, results[request_id]["content"][0]["text"])
        self.assertEqual(results[14], {})
        self.assertEqual(responses[-2]["error"]["code"], -32700)
        self.assertEqual(results[15], {})

    def test_newline_delimited_stdio(self):
        self.exchange(False)

    def test_content_length_stdio(self):
        self.exchange(True)
