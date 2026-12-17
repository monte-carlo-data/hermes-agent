import os
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch

from apollo.agent.custom_build import CustomBuild

from hermes.agent.harness import build_app
from hermes.agent.service.on_prem_service import OnPremService

_NO_OP = {"target": "__utils", "method": "build_dict", "kwargs": {"ok": True}}
_OPERATION = {"trace_id": "fake-trace", "commands": [_NO_OP]}


class HarnessTests(TestCase):
    """The real service, never started: nothing here talks to Monte Carlo."""

    def setUp(self):
        # build_app sets environment variables: restore them after each test.
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MCD_INTEGRATIONS", None)
        start = patch.object(OnPremService, "start")
        self._start = start.start()
        self.addCleanup(start.stop)
        # init_logging replaces the root logger's handlers: keep pytest's.
        init_logging = patch("hermes.agent.harness.init_logging")
        self._init_logging = init_logging.start()
        self.addCleanup(init_logging.stop)

    def _client(self):
        return build_app().test_client()

    def test_health_answers(self):
        response = self._client().get("/api/v1/test/health?trace_id=t-1")
        self.assertEqual(200, response.status_code)
        self.assertEqual("Generic", response.json["platform"])
        self.assertEqual("t-1", response.json["trace_id"])

    def test_a_no_op_command_returns_its_result(self):
        # http: its client makes no connection when it is built.
        response = self._client().post(
            "/api/v1/agent/execute/http/run_no_op",
            json={"credentials": {}, "operation": _OPERATION},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual({"ok": True}, response.json["__mcd_result__"])

    @patch(
        "hermes.agent.custom_build.get_custom_build",
        return_value=CustomBuild(integrations=("postgres",)),
    )
    def test_a_connection_type_the_image_was_not_built_with_is_refused(self, _):
        response = self._client().post(
            "/api/v1/agent/execute/snowflake/run_no_op",
            json={"credentials": {}, "operation": _OPERATION},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual("postgres", os.environ["MCD_INTEGRATIONS"])
        self.assertEqual(
            "IntegrationNotAvailableError", response.json["__mcd_error_type__"]
        )

    @patch(
        "hermes.agent.service.on_prem_service.CredentialsFactory.get_credentials_service",
        side_effect=RuntimeError("fake credentials failure"),
    )
    def test_a_credentials_failure_is_answered_as_the_service_would_push_it(self, _):
        response = self._client().post(
            "/api/v1/agent/execute/postgres/run_no_op",
            json={"credentials": {"fake": "value"}, "operation": {}},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual({"__mcd_error__": "fake credentials failure"}, response.json)

    def test_the_service_is_never_started(self):
        client = self._client()
        client.get("/api/v1/test/health")
        client.post(
            "/api/v1/agent/execute/postgres/run_no_op",
            json={"credentials": {}, "operation": _OPERATION},
        )
        self._start.assert_not_called()

    def test_logs_are_initialized_as_in_main_with_the_service_instance_id(self):
        with patch("hermes.agent.harness.OnPremService") as service_class:
            build_app()
        self._init_logging.assert_called_once_with(
            instance_id=service_class.call_args.kwargs["instance_id"]
        )

    def test_in_process_log_shipping_is_off(self):
        os.environ["MCD_IN_PROCESS_LOGS_ENABLED"] = "true"
        build_app()
        self.assertEqual("false", os.environ["MCD_IN_PROCESS_LOGS_ENABLED"])

    def test_other_routes_are_not_found(self):
        client = self._client()
        for method, path in [
            ("get", "/api/v1/test/healthcheck"),
            ("post", "/api/v1/test/reachability"),
            ("get", "/api/v1/agent/execute/postgres/run_no_op"),
            ("post", "/api/v1/agent/execute/postgres"),
            ("post", "/"),
        ]:
            with self.subTest(method=method, path=path):
                response = getattr(client, method)(path)
                self.assertEqual(404, response.status_code)
                self.assertEqual({"error": "Not found"}, response.json)


def test_importing_the_module_has_no_side_effects():
    # A fresh interpreter: this test module has already imported it.
    code = """
import os
from unittest.mock import patch
import hermes.agent.service.on_prem_service as s
with patch.object(s.OnPremService, "__init__", side_effect=AssertionError("built")), \\
        patch.object(s.OnPremService, "start", side_effect=AssertionError("started")):
    import hermes.agent.harness
assert "MCD_IN_PROCESS_LOGS_ENABLED" not in os.environ
assert "MCD_INTEGRATIONS" not in os.environ
import logging
assert not logging.root.handlers, logging.root.handlers
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("MCD_IN_PROCESS_LOGS_ENABLED", "MCD_INTEGRATIONS")
    }
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
