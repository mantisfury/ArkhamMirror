import unittest

from promotion import parse_inputs, validate_refs, validate_run


class PromotionTests(unittest.TestCase):
    def test_inputs(self):
        self.assertEqual(parse_inputs("v2.3.0", "123/2"), (123, 2))
        for tag, run in [("latest", "123/1"), ("v2.0.1-rc", "123/1"),
                         ("v2.0.1", "123"), ("v2.0.1", "123/0")]:
            with self.subTest(tag=tag, run=run), self.assertRaises(ValueError):
                parse_inputs(tag, run)

    def test_run(self):
        expected = (2, "owner/repo", "abc", 123, 1)
        run = dict(id=123, run_attempt=1, workflow_id=2, head_sha="abc", head_branch="main",
                   head_repository={"full_name": "owner/repo"}, status="completed",
                   conclusion="success", event="push")
        validate_run(run, *expected)
        validate_run(dict(run, event="workflow_dispatch"), *expected)
        for k, value in dict(id=124, run_attempt=2, head_sha="stale", head_branch="feature",
                             workflow_id=3, event="pull_request", status="queued", conclusion="failure",
                             head_repository={"full_name": "fork/repo"}).items():
            with self.subTest(k=k), self.assertRaises(ValueError):
                validate_run({**run, k: value}, *expected)

    def test_refs(self):
        base = "abc refs/heads/main\n"
        validate_refs(base + "abc refs/tags/v2.3.0", "v2.3.0", "abc")
        validate_refs(base + "def refs/tags/v2.3.0\nabc refs/tags/v2.3.0^{}", "v2.3.0", "abc")
        for refs in [base, base + "def refs/tags/v2.3.0", "def refs/heads/main\nabc refs/tags/v2.3.0"]:
            with self.assertRaises(ValueError):
                validate_refs(refs, "v2.3.0", "abc")


if __name__ == "__main__":
    unittest.main()
