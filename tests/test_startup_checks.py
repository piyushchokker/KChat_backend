"""Startup check runner tests use injected probes and never call live vendors."""

import unittest

from app.core.startup_checks import run_startup_checks


class StartupCheckRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_reports_healthy_and_unhealthy_dependencies(self):
        async def healthy():
            return None

        async def unhealthy():
            raise RuntimeError("not reachable")

        report = await run_startup_checks({"database": healthy, "queue": unhealthy})
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["healthy"], 1)
        self.assertEqual(report["services"]["database"]["status"], "healthy")
        self.assertEqual(report["services"]["queue"]["status"], "unhealthy")


if __name__ == "__main__":
    unittest.main()
