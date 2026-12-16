from pathlib import Path
import unittest


class ReleaseDockerConfigTests(unittest.TestCase):
    def test_private_docker_state_does_not_disable_service_sandbox(self):
        root = Path(__file__).resolve().parents[1]
        config = (root / "deploy/release-agent-docker.conf").read_text()
        self.assertIn("StateDirectory=team-manage-release-docker", config)
        self.assertIn("StateDirectoryMode=0700", config)
        self.assertIn("Environment=DOCKER_CONFIG=/var/lib/team-manage-release-docker", config)
        self.assertNotIn("ProtectHome=false", config)
        self.assertNotIn("ProtectSystem=false", config)
        self.assertNotIn("CapabilityBoundingSet", config)
