"""Model families: UI cards go only to the families the owner allows."""

from __future__ import annotations

import sys
import unittest

from continuity_plane import model_constraints as mc
from continuity_plane.collaboration_registry import CollaborationRegistryError
from continuity_plane.worker_dispatch import configure, dispatch

try:
    from tests.test_dispatch_worktree_guard import WorktreeGuardBase
except ImportError:  # run from the tests directory
    from test_dispatch_worktree_guard import WorktreeGuardBase

PROFILES = {
    "alpha": {"provider": "custom", "provider_model": "vendor/gpt-9-alpha"},
    "beta": {"provider": "codex", "provider_model": "sol"},
    "chat": {"provider": "custom", "provider_model": "zai/glm-9"},
    "vision": {"provider": "antigravity", "provider_model": "gemini-9-neon"},
    "poet": {"provider": "antigravity", "provider_model": "claude-sonnet-9"},
    "native": {"provider": "claude", "provider_model": "default"},
    "deep": {"provider": "custom", "provider_model": "deepseek/flash"},
}


class FamilyTest(unittest.TestCase):
    def test_families_come_from_the_called_model_not_the_adapter_name(self):
        families = {name: mc.family_of(PROFILES, name) for name in PROFILES}
        self.assertEqual(families, {"alpha": "gpt", "beta": "gpt", "chat": "glm", "vision": "gemini",
                                    "poet": "claude", "native": "claude", "deep": "deepseek"})

    def test_ui_domain_prefers_gemini_and_claude_without_forbidding_others(self):
        constraints = mc.effective({"domains": ["ui"]})
        self.assertEqual(constraints["prefer_families"], ["gemini", "claude"])
        self.assertTrue(mc.allowed(constraints, PROFILES, "alpha"))
        self.assertEqual(mc.preferred(constraints, PROFILES, ["alpha", "vision", "chat", "poet"]), ["vision", "poet"])
        self.assertEqual(mc.preferred(constraints, PROFILES, ["alpha", "chat"]), ["alpha", "chat"])
        self.assertIn("interface work", mc.preference_warning(constraints, PROFILES, "alpha"))
        self.assertIsNone(mc.preference_warning(constraints, PROFILES, "vision"))
        self.assertIsNone(mc.effective({"domains": ["backend"]}))

    def test_only_families_is_a_hard_limit(self):
        constraints = mc.effective({"model_constraints": mc.validate(None, [], ["gemini", "claude"])})
        self.assertFalse(mc.allowed(constraints, PROFILES, "alpha"))
        with self.assertRaisesRegex(ValueError, "gpt model; this card allows only gemini, claude"):
            mc.require(constraints, PROFILES, "alpha", "this card")

    def test_explicit_families_win_and_are_validated(self):
        own = mc.validate(None, [], ["deepseek"])
        self.assertEqual(mc.effective({"domains": ["ui"], "model_constraints": own})["only_families"], ["deepseek"])
        with self.assertRaises(ValueError):
            mc.validate(None, [], ["mystery"])


class UiDispatchTest(WorktreeGuardBase):
    def setUp(self):
        super().setUp()
        argv = [sys.executable, "-c", "pass", "{prompt}"]
        configure(self.data, model="gptish", provider="custom", provider_model="vendor/gpt-9", argv=argv)
        configure(self.data, model="glmish", provider="custom", provider_model="zai/glm-9", argv=argv)
        configure(self.data, model="geminiish", provider="custom", provider_model="gemini-9-neon", argv=argv)

    def test_a_ui_card_warns_on_gpt_and_glm_and_prefers_gemini_fallbacks(self):
        worktree = self.make_worktree("task")
        self.card(worktree=worktree, domains=["ui"])
        for model in ("gptish", "glmish"):
            preview = dispatch(self.root, data_root=self.data, project_id="sample", task_id="task",
                               model=model, dry_run=True)
            self.assertEqual(preview["status"], "preview")
            self.assertIn("interface work", preview["model_preference_warning"])
        preview = dispatch(self.root, data_root=self.data, project_id="sample", task_id="task",
                           model="geminiish", dry_run=True)
        self.assertNotIn("model_preference_warning", preview)

    def test_cli_sets_families_on_a_card(self):
        self.card(worktree=self.make_worktree("task"))
        code, out, err = self.entry("collaboration", "task", "update", "--data-root", str(self.data),
                                    "--project-id", "sample", "--task-id", "task", "--actor", "worker",
                                    "--only-family", "gemini")
        self.assertEqual(code, 0, err)
        with self.assertRaises((ValueError, CollaborationRegistryError)):
            dispatch(self.root, data_root=self.data, project_id="sample", task_id="task",
                     model="gptish", dry_run=True)


if __name__ == "__main__":
    unittest.main()
