"""The owner channel follows every registered project and gives each a topic."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from continuity_plane import owner_channel as oc
from continuity_plane.collaboration_registry import register_project

try:
    from tests.test_a39_owner_presentation import ModernClient
except ImportError:  # run from the tests directory
    from test_a39_owner_presentation import ModernClient

OWNER = 4242


class FollowAllProjectsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for project in ("main-app", "web-portal", "docs-site"):
            (self.root / project).mkdir()
            register_project(self.root, project_id=project, control_root=self.root / project)
        self.client = ModernClient()
        self.channel = oc.OwnerChannel(
            self.client,
            {"owner_id": OWNER, "projects": ["main-app", "*"], "recipient": "claude-opus"},
            self.root,
        )

    def test_configured_projects_stay_first_and_the_rest_follow(self):
        self.assertEqual(self.channel.projects, ["main-app", "docs-site", "web-portal"])

    def test_a_project_registered_later_gets_a_topic(self):
        self.assertTrue(self.channel.setup_topics({"has_topics_enabled": True}))
        self.assertEqual(sorted(self.client.topics_made), ["docs-site", "main-app", "web-portal"])
        (self.root / "new-service").mkdir()
        register_project(self.root, project_id="new-service", control_root=self.root / "new-service")
        self.assertEqual(self.channel.refresh_projects(), ["new-service"])
        self.assertIn("new-service", self.channel.topics)
        self.assertEqual(self.client.topics_made[-1], "new-service")
        # A second refresh creates nothing new.
        self.assertEqual(self.channel.refresh_projects(), [])
        self.assertEqual(len(self.client.topics_made), 4)

    def test_a_send_for_a_new_project_is_accepted_and_lands_in_its_topic(self):
        self.channel.setup_topics({"has_topics_enabled": True})
        (self.root / "late").mkdir()
        register_project(self.root, project_id="late", control_root=self.root / "late")
        self.channel.notify("hello", project="late")
        self.assertEqual(self.client.threads[-1], self.channel.topics["late"])

    def test_a_fixed_list_stays_fixed(self):
        channel = oc.OwnerChannel(
            ModernClient(), {"owner_id": OWNER, "projects": ["docs-site"], "recipient": "x"}, self.root,
        )
        self.assertEqual(channel.projects, ["docs-site"])
        self.assertEqual(channel.refresh_projects(), [])

    def test_configure_accepts_all(self):
        document = oc.configure(self.root, owner_id=None, token_file=None,
                                projects=["main-app", "all"], recipient="claude-opus")
        self.assertEqual(document["projects"], ["main-app", "*"])


if __name__ == "__main__":
    unittest.main()
