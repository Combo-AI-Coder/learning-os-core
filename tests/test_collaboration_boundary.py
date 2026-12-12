from __future__ import annotations

import unittest
from pathlib import Path

import yaml

from scripts.validate_learning_os import instance_expected_types

ROOT = Path(__file__).resolve().parents[1]


class CollaborationBoundaryTests(unittest.TestCase):
    def test_project_design_handoff_is_not_runtime_routed(self):
        config = yaml.safe_load((ROOT / "config/core.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("project_handoff", config["protocol"])
        self.assertFalse((ROOT / "protocol/project-handoff-policy.md").exists())

        runtime_core = (ROOT / "protocol/runtime-core.md").read_text(encoding="utf-8")
        self.assertNotIn("project-handoff-policy.md", runtime_core)
        self.assertNotIn("materialized project-design lineage", runtime_core)

    def test_split_bootstrap_does_not_reference_legacy_project_config(self):
        naming = (ROOT / "protocol/conversation-naming-policy.md").read_text(encoding="utf-8")
        runtime_core = (ROOT / "protocol/runtime-core.md").read_text(encoding="utf-8")
        self.assertNotIn("config/project.yaml", naming)
        self.assertNotIn("config/project.yaml", runtime_core)
        self.assertIn("config/core.yaml", naming)

    def test_default_learning_names_are_descriptive_without_number_allocation(self):
        config = yaml.safe_load((ROOT / "config/core.yaml").read_text(encoding="utf-8"))
        routing = config["chat_routing"]
        behavior = routing["conversation_name_behavior"]
        self.assertEqual(list(instance_expected_types(behavior["sequence_registry"])),
                         ["conversation_sequence_registry"])
        self.assertFalse(behavior["allocate_sequence_by_default"])
        self.assertEqual(set(routing["suggested_names"]), set(routing["numbered_suggested_names"]))
        for role, plain in routing["suggested_names"].items():
            with self.subTest(role=role):
                self.assertNotIn("<Cxx>", plain)
                self.assertEqual(plain + " | <Cxx>", routing["numbered_suggested_names"][role])
        self.assertFalse(behavior["allocation_grants_writer_authority"])
        self.assertTrue(behavior["fail_closed_on_allocation_error"])

    def test_ordinary_turn_metadata_is_not_forced(self):
        config = yaml.safe_load((ROOT / "config/core.yaml").read_text(encoding="utf-8"))
        self.assertEqual("on_request_or_material_traceability_need",
                         config["runtime"]["turn_metadata_visibility"]["ordinary_reply"])
        self.assertTrue(config["time"]["require_reliable_source"])

    def test_core_governance_contract(self):
        config = yaml.safe_load((ROOT / "config/core.yaml").read_text(encoding="utf-8"))
        self.assertEqual(["validate"], config["governance"]["core_mutation"]["required_checks"])

    def test_language_models_curriculum_is_available(self):
        config = yaml.safe_load((ROOT / "config/core.yaml").read_text(encoding="utf-8"))
        domain = "modern-language-models"
        self.assertIn(domain, config["domains"]["reusable_bases"])
        curriculum = yaml.safe_load((ROOT / "domains" / domain / "curriculum.yaml").read_text(encoding="utf-8"))
        self.assertEqual(curriculum["domain"]["id"], domain)
        self.assertTrue(curriculum["nodes"])

    def test_remaining_core_protocols_do_not_own_project_collaboration(self):
        for relative in (
            "protocol/persistence-policy.md",
            "protocol/schema.md",
            "protocol/repository-governance-policy.md",
        ):
            with self.subTest(relative=relative):
                text = (ROOT / relative).read_text(encoding="utf-8")
                self.assertNotIn("project-handoff-policy.md", text)


if __name__ == "__main__":
    unittest.main()
