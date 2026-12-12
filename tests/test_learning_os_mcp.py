"""Exercise the stdio protocol through the public subprocess entry point."""

from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from scripts.local_learning_os import LocalLearningOS


SERVER = Path(__file__).resolve().parents[1] / "scripts" / "learning_os_mcp.py"
NAMES = {"list_learning_state", "get_learning_context", "init_topic", "append_subtopic",
         "save_checkpoint", "record_evidence", "read_evidence", "reconcile_knowledge", "remove_knowledge_claim"}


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
    def test_authored_milestones_survive_cli_and_mcp_restarts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ref = dict(type="curriculum_node", domain="modern-language-models", id="training.pretraining")
        basis = {"method": "held-out comparison", "criterion": "justify the loss ordering"}
        milestone = dict(id="compare", title="Compare losses", curriculum_refs=[ref], completion_basis=basis)

        def mcp(request):
            reply = subprocess.run([sys.executable, "-X", "utf8", str(SERVER), "--instance", str(root)],
                                   input=json.dumps(request) + "\n", encoding="utf-8",
                                   capture_output=True, check=True, timeout=15)
            return json.loads(reply.stdout)["result"]

        def call(name, **args):
            reply = mcp(_request("tools/call", 1, name=name, arguments=args))
            self.assertFalse(reply.get("isError"), reply)
            return json.loads(reply["content"][0]["text"])

        def cli(*args):
            reply = subprocess.run([sys.executable, "-X", "utf8", str(SERVER.with_name("los_cli.py")),
                                    "--instance", str(root), "--json", *args],
                                   encoding="utf-8", capture_output=True, check=True, timeout=15)
            return json.loads(reply.stdout)

        tools = mcp(_request("tools/list", 1))["tools"]
        schema = next(t["inputSchema"] for t in tools if t["name"] == "init_topic")
        fields = schema["properties"]["milestones"]["items"]["properties"]
        self.assertIn({"type": "object"}, fields["completion_basis"]["anyOf"])
        reference = fields["curriculum_refs"]["items"]
        self.assertCountEqual(reference["required"], ref)
        self.assertEqual(reference["properties"]["type"]["const"], ref["type"])
        self.assertFalse(reference["additionalProperties"])
        append = next(t["inputSchema"] for t in tools if t["name"] == "append_subtopic")
        self.assertCountEqual(append["required"], ["topic", "subtopic", "subtopic_title", "objective"])
        self.assertNotIn("completion_basis", append["properties"]["milestones"]["items"]["properties"])

        for writer in ("cli", "mcp"):
            with self.subTest(writer=writer):
                topic = "predictions-" + writer
                if writer == "cli":
                    cli("init-topic", topic, "Predictions", "Compare losses", "--subtopic", "loss",
                        "--milestones", json.dumps([milestone]))
                    context = call("get_learning_context", topic=topic, subtopic="loss")
                else:
                    call("init_topic", topic=topic, title="Predictions", purpose="Compare losses",
                         subtopic="loss", milestones=[milestone])
                    context = cli("context", topic, "loss")
                parent, = context["topic_plan"]["plan"]["milestones"]
                unit, = context["subtopic_plan"]["plan"]["milestones"]
                self.assertEqual(parent["completion_basis"], basis)
                self.assertNotIn("curriculum_refs", parent)
                self.assertEqual(unit["curriculum_refs"], [ref])
                self.assertNotIn("completion_basis", unit)
                asset, = context["curriculum_assets"]
                self.assertEqual(asset["reference_id"], ref["id"])
                self.assertEqual(asset["node_id"], ref["id"])
                self.assertEqual(asset["curriculum_path"], "domains/modern-language-models/curriculum.yaml")
                curriculum = yaml.safe_load((SERVER.parents[1] / asset["curriculum_path"]).read_text(encoding="utf-8"))
                self.assertTrue(any(edge["from"] == "probability.logits_softmax_cross_entropy"
                                    and edge["to"] == asset["node_id"] and edge["relation"] == "requires"
                                    for edge in curriculum["edges"]))
                links = [dict(id="rank", title="Rank losses", curriculum_refs=[ref])]
                if writer == "cli":
                    cli("append-subtopic", topic, "ranking", "Ranking", "Rank predictions",
                        "--milestones", json.dumps(links))
                    added = call("get_learning_context", topic=topic, subtopic="ranking")
                else:
                    call("append_subtopic", topic=topic, subtopic="ranking", subtopic_title="Ranking",
                         objective="Rank predictions", milestones=links)
                    added = cli("context", topic, "ranking")
                self.assertEqual(added["goal"], context["goal"])
                self.assertEqual(added["topic_plan"], context["topic_plan"])
                self.assertEqual(added["subtopic_definition"]["subtopic"]["title"], "Ranking")
                plan = added["subtopic_plan"]["plan"]
                self.assertEqual(plan["objective"], "Rank predictions")
                self.assertEqual(plan["milestones"][0]["curriculum_refs"], [ref])
                self.assertEqual(added["curriculum_assets"], context["curriculum_assets"])
        self.assertTrue(cli("validate")["ok"])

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
            call(6, "save_checkpoint", **unit, return_point="Compare angles", expected_revision=1),
            call(7, "record_evidence", **unit, summary="Explained an angle", concept="angles"),
            call(8, "reconcile_knowledge", domain="geometry", concept="angles", capability="explanation",
                 state="provisional", confidence="medium", basis_summary="One observation"),
            call(9, "get_learning_context", topic="geometry"),
            call(10, "get_learning_context", topic="../escape"),
            call(11, "init_topic", **unit, title="Duplicate", purpose="Duplicate"),
            call(12, "init_topic", **unit, title="Bad boolean", purpose="Bad boolean", auto_commit="yes"),
            call(13, "missing_tool"),
            call(14, "save_checkpoint", **unit, return_point="Stale focus", expected_revision=1),
            call(15, "save_checkpoint", **unit, return_point="Missing revision"),
            call(16, "save_checkpoint", **unit, return_point="Invalid revision", expected_revision=True),
            call(17, "list_learning_state"),
        ]
        payload = b"".join(
            _frame(json.dumps(message, ensure_ascii=False, indent=2 if framed and index != 2 else None).encode("utf-8"),
                   not framed if index == 2 else framed)
            for index, message in enumerate(messages)
        )
        if framed:
            payload = b"Content-Type: application/json; charset=utf-8\r\n" + payload
        payload += _frame(b"{invalid JSON", framed) + _frame(b'{"jsonrpc":"2.0","id":18,"method":"ping"}', framed)
        process = subprocess.run(command, input=payload, capture_output=True, timeout=30, env=env)
        self.assertEqual(process.returncode, 0, process.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(process.stderr, b"")
        output = BytesIO(process.stdout)
        responses = []
        for index in range(len(messages) + 1):
            line = output.readline()
            if (not framed if index == 1 else framed):
                self.assertTrue(line.startswith(b"Content-Length: "), line)
                size = int(line.split(b":", 1)[1])
                self.assertEqual(output.readline(), b"\r\n")
                line = output.read(size)
                self.assertEqual(len(line), size)
            responses.append(json.loads(line))
        self.assertEqual(output.read(), b"")
        self.assertEqual([item["id"] for item in responses], [*range(1, 18), None, 18])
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
            if tool["name"] in {"save_checkpoint", "remove_knowledge_claim"}:
                self.assertIn("expected_revision", tool["inputSchema"]["required"])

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
        for request_id, message in [
            (10, "slug"), (11, "already exists"), (12, "boolean"), (13, "Unknown tool"),
            (14, "Stale progress revision: expected 1, found 2"), (15, "expected_revision"), (16, "positive integer"),
        ]:
            self.assertTrue(results[request_id]["isError"])
            self.assertIn(message, results[request_id]["content"][0]["text"])
        summary = result(17)["topics"][0]["subtopics"][0]
        self.assertEqual(summary["progress_revision"], 2)
        self.assertEqual(summary["focus"], "Compare angles")
        self.assertEqual(responses[-2]["error"]["code"], -32700)
        self.assertEqual(results[18], {})

    def test_reconcile_knowledge_rejects_incompatible_evidence(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        engine = LocalLearningOS(root)
        engine.init_topic("geometry", "Geometry", "Compare figures", subtopic="triangles", domain="geometry")
        support, challenge = [
            engine.record_evidence("geometry", "triangles", summary="Synthetic observation",
                                   concept="angles", direction=side)["evidence_id"]
            for side in ("support", "challenge")
        ]
        claim = dict(domain="geometry", concept="angles", capability="explanation", expected_revision=0,
                     state="provisional", confidence="medium", basis_summary="Synthetic judgment")
        attempts = [
            (dict(domain="algebra", support_evidence_refs=[support]), "does not exactly target"),
            (dict(concept="sides", support_evidence_refs=[support]), "does not exactly target"),
            (dict(capability="derivation", support_evidence_refs=[support]), "does not exactly target"),
            (dict(support_evidence_refs=[challenge]), "direction 'challenge' cannot populate support"),
            (dict(challenge_evidence_refs=[support]), "direction 'support' cannot populate challenge"),
            (dict(support_evidence_refs=[support], challenge_evidence_refs=[challenge]), None),
        ]
        messages = [_request("initialize", 1), _request("notifications/initialized")]
        messages.extend(
            _request("tools/call", request_id, name="reconcile_knowledge", arguments=claim | changes)
            for request_id, (changes, _) in enumerate(attempts, start=2)
        )
        process = subprocess.run(
            [sys.executable, "-X", "utf8", str(SERVER), "--instance", str(root)],
            input=b"".join(_frame(json.dumps(message).encode("utf-8"), False) for message in messages),
            capture_output=True, check=True, timeout=30,
        )
        responses = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual([response["id"] for response in responses], list(range(1, len(messages))))
        for (_, error), response in zip(attempts, responses[1:], strict=True):
            result = response["result"]
            self.assertEqual(result.get("isError", False), error is not None)
            text = result["content"][0]["text"]
            if error is None:
                self.assertEqual(json.loads(text)["revision"], 1)
            else:
                self.assertIn(error, text)

    def test_local_first_use_resume_and_withdrawal_across_restarts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "instance"

        def exchange(*calls):
            messages = [_request("initialize", 1)]
            messages.extend(_request("tools/call", i, name=name, arguments=args)
                            for i, (name, args) in enumerate(calls, start=2))
            process = subprocess.run(
                [sys.executable, "-X", "utf8", str(SERVER), "--instance", str(root)],
                input=b"".join(_frame(json.dumps(message).encode("utf-8"), False) for message in messages),
                capture_output=True, check=True, timeout=30,
            )
            replies = [json.loads(line)["result"] for line in process.stdout.splitlines()[1:]]
            self.assertEqual(len(replies), len(calls))
            return [r["content"][0]["text"] if r.get("isError") else json.loads(r["content"][0]["text"])
                    for r in replies]

        topic = dict(topic="lm-predictions", title="Prediction and context", domain="modern-language-models",
                     purpose="Explain why a likely next token need not be true. Compare two prompts.")
        unit = dict(topic=topic["topic"], subtopic="plausible-continuations")
        detour = dict(unit, subtopic="token-vocabulary")
        read = {"topic": topic["topic"], "recent_evidence_limit": 0}
        point = "Compare river-bank and money-bank prompts."
        created, = exchange(("init_topic", topic))
        self.assertIn("Goal recorded", created["message"])
        self.assertIsNone(created["checkpoint_target"])
        self.assertIn("append_subtopic", created["next_action"])
        started, saved, _ = exchange(
            ("append_subtopic", dict(unit, subtopic_title="Continuations", objective="Compare prompts")),
            ("save_checkpoint", dict(unit, expected_revision=1, return_point=point, ready_next=[point])),
            ("init_topic", topic | detour | {"allow_existing_topic": True}),
        )
        self.assertEqual(started["checkpoint_target"], unit)
        self.assertIn("Choose one small task", started["next_action"])
        overview, explicit, independent = exchange(("get_learning_context", read),
                                                    ("get_learning_context", read | unit),
                                                    ("get_learning_context", read | detour))
        self.assertIsNone(overview["subtopic"])
        self.assertEqual(overview["primary_resume"]["ready_next"], [point])
        self.assertEqual(explicit["subtopic_progress"], saved["progress"])
        self.assertEqual(independent["subtopic_progress"]["resume"], {"return_point": None, "ready_next": []})
        self.assertNotIn("primary_resume", independent)
        self.assertEqual(explicit["goal"]["goal"]["purpose"]["value"], topic["purpose"])

        engine = LocalLearningOS(root)
        identity = dict(domain=topic["domain"], concept="representation.tokens_and_context",
                        capability="conceptual_structure")
        support = engine.record_evidence(**unit, **identity, summary="Explained contextual representation",
                                         direction="support")["evidence_id"]
        other = dict(identity, capability="explanation")
        parallel = engine.record_evidence(**unit, **other, summary="Explained output eligibility",
                                          direction="support")["evidence_id"]
        for target, cited in ((identity, support), (other, parallel)):
            engine.reconcile_knowledge(**target, state="provisional", confidence="medium",
                                       basis_summary="One explanation", support_evidence_refs=[cited])
        report = engine.record_evidence(**unit, **identity, direction="neutral",
                                        summary="Learner says the earlier explanation came from a worked hint.")
        evidence_ids = [support, parallel, report["evidence_id"]]
        before = [(root / "evidence" / f"{evidence_id}.yaml").read_bytes() for evidence_id in evidence_ids]
        stale, removed, repeated, reopened, absent = exchange(
            ("remove_knowledge_claim", dict(identity, expected_revision=1)),
            ("remove_knowledge_claim", dict(identity, expected_revision=2)),
            ("remove_knowledge_claim", dict(identity, expected_revision=3)),
            ("read_evidence", dict(evidence_id=support)),
            ("read_evidence", dict(evidence_id="missing")),
        )
        self.assertIn("Stale knowledge revision", stale)
        self.assertIn("Unknown knowledge claim", repeated)
        self.assertEqual(removed["revision"], 3)
        self.assertTrue(reopened["found"])
        self.assertFalse(absent["found"])
        after, = exchange(("get_learning_context", read))
        claims = after["knowledge"][identity["domain"]]["concepts"][identity["concept"]]["capabilities"]
        self.assertEqual(set(claims), {"explanation"})
        self.assertEqual(claims["explanation"]["evidence_refs"]["support"], [parallel])
        self.assertEqual(before, [(root / "evidence" / f"{evidence_id}.yaml").read_bytes()
                                  for evidence_id in evidence_ids])
        self.assertTrue(engine.validate_instance_local()["ok"])

        progress_path = root / f"topics/{unit['topic']}/subtopics/{unit['subtopic']}/progress.yaml"
        progress_path.write_text(yaml.safe_dump(dict(saved["progress"], schema_version="0.5")), encoding="utf-8")
        progress_bytes = progress_path.read_bytes()
        unsupported, = exchange(("save_checkpoint", dict(unit, expected_revision=2, return_point="Different focus")))
        self.assertIn("state schema_version '0.5' is unsupported", unsupported)
        self.assertEqual(progress_path.read_bytes(), progress_bytes)

    def test_newline_delimited_stdio(self):
        self.exchange(False)

    def test_content_length_stdio(self):
        self.exchange(True)
