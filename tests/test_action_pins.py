"""모든 워크플로의 액션을 커밋 SHA 로 고정한다 (2026-W50 보안 점검 M2·M3, S3).

태그가 다시 지정되면 텔레그램 토큰과 쓰기 가능한 GITHUB_TOKEN 을 받는 잡에서 다른 코드가
돈다. 버전은 주석으로 남기고, 갱신은 Dependabot(월 1회·PR 1개·메이저 무시)으로 한다.
"""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


class ActionPinTests(unittest.TestCase):
    def test_every_action_is_pinned_to_a_full_sha_with_version_comment(self):
        self.assertTrue(WORKFLOWS)
        seen = 0
        for path in WORKFLOWS:
            for value in re.findall(r"^\s*(?:-\s*)?uses:\s*(.+)$", path.read_text(encoding="utf-8"), re.M):
                seen += 1
                self.assertRegex(value.strip(), r"^[\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+(?:\.\d+)*$", path.name)
        self.assertGreaterEqual(seen, 6)

    def test_dependabot_updates_actions_monthly_with_one_pr_and_no_major(self):
        text = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
        self.assertIn('package-ecosystem: "github-actions"', text)
        self.assertIn('interval: "monthly"', text)
        self.assertIn("open-pull-requests-limit: 1", text)
        self.assertIn("version-update:semver-major", text)


if __name__ == "__main__":
    unittest.main()
