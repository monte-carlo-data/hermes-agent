import os
from unittest import TestCase
from unittest.mock import Mock, patch

from apollo.agent.clouds import ImageCloud
from apollo.agent.custom_build import CustomBuild
from apollo.egress.agent.config.config_manager import ConfigurationManager
from apollo.egress.agent.config.local_config import LocalConfig
from apollo.egress.agent.service.operations_runner import Operation

from hermes.agent.service.on_prem_service import OnPremService


class OnPremServiceTests(TestCase):
    def setUp(self):
        self._config_manager = ConfigurationManager(
            persistence=LocalConfig(prefix="MCD")
        )
        self._logging_utils = Mock()
        # Disable in-process log shipping for the bulk of these tests so
        # construction doesn't attach a real log handler to the root logger.
        # The dedicated logs-wiring tests opt back in explicitly.
        with patch.dict("os.environ", {"MCD_IN_PROCESS_LOGS_ENABLED": "false"}):
            self._service = OnPremService(
                config_manager=self._config_manager, logging_utils=self._logging_utils
            )

    @patch("hermes.agent.service.on_prem_service.Agent.validate_tcp_open_connection")
    def test_network_open(self, open_connection_mock):
        self._service._execute_scheduled_operation(
            Operation(
                operation_id="1234",
                event={
                    "path": "/api/v1/test/network/open",
                    "operation": {
                        "host": "localhost",
                        "port": "8081",
                        "timeout": "10",
                        "trace_id": "1234",
                    },
                    "credentials": {},
                },
            )
        )
        open_connection_mock.assert_called_once_with(
            host="localhost", port_str="8081", trace_id="1234", timeout_str="10"
        )

    @patch("hermes.agent.service.on_prem_service.Agent.validate_http_connection")
    def test_network_http(self, http_connection_mock):
        self._service._execute_scheduled_operation(
            Operation(
                operation_id="5678",
                event={
                    "path": "/api/v1/test/network/http",
                    "operation": {
                        "url": "https://example.com",
                        "include_response": "true",
                        "timeout": "30",
                        "trace_id": "5678",
                    },
                    "credentials": {},
                },
            )
        )
        http_connection_mock.assert_called_once_with(
            url="https://example.com",
            include_response_str="true",
            timeout_str="30",
            trace_id="5678",
        )

    @patch("hermes.agent.service.on_prem_service.Agent.get_connection_manifests")
    def test_connection_manifests(self, get_manifests_mock):
        self._service._execute_scheduled_operation(
            Operation(
                operation_id="9012",
                event={
                    "path": "/api/v1/agent/custom-connectors/manifests",
                    "operation": {
                        "trace_id": "9012",
                    },
                },
            )
        )
        get_manifests_mock.assert_called_once_with("9012")

    @patch("hermes.agent.service.on_prem_service.Agent.get_supported_connector_types")
    def test_supported_connector_types(self, get_types_mock):
        self._service._execute_scheduled_operation(
            Operation(
                operation_id="3456",
                event={
                    "path": "/api/v1/agent/connectors/types",
                    "operation": {
                        "trace_id": "3456",
                    },
                },
            )
        )
        get_types_mock.assert_called_once_with("3456")

    @patch(
        "hermes.agent.service.on_prem_service.Agent.validate_self_hosted_credentials"
    )
    def test_validate_self_hosted_credentials_routes_to_agent(self, validate_mock):
        # The handler parses connection_type from the path and forwards the
        # raw credentials envelope to the agent. Guarding, fetching, and
        # schema validation are owned by the agent so there is only one
        # implementation across the Flask and egress entry points.
        validate_mock.return_value = Mock(result={"valid": True})

        envelope = {
            "self_hosted_credentials_type": "aws_secrets_manager",
            "aws_secret": "arn:aws:secretsmanager:us-east-1:1:secret:x",
        }
        self._service._execute_scheduled_operation(
            Operation(
                operation_id="7890",
                event={
                    "path": "/api/v1/self-hosted-credentials/validate/snowflake",
                    "credentials": envelope,
                    "operation": {"trace_id": "7890"},
                },
            )
        )
        validate_mock.assert_called_once_with(
            connection_type="snowflake",
            credentials=envelope,
            trace_id="7890",
        )

    def _build_service_with_env(self, **env):
        base = {
            "MCD_IN_PROCESS_LOGS_ENABLED": "true",
            "MCD_IN_PROCESS_LOGS_LEVEL": "INFO",
            "MCD_IN_PROCESS_LOGS_INCLUDE_EXTRA": "false",
        }
        with patch.dict("os.environ", {**base, **env}):
            return OnPremService(
                config_manager=self._config_manager,
                logging_utils=self._logging_utils,
            )

    @patch(
        "hermes.agent.service.on_prem_service.setup_in_process_log_shipping",
        autospec=True,
    )
    def test_in_process_logs_enabled_wires_logs_service(self, setup_mock):
        # Drives the activation branch of _build_logs_service: when
        # MCD_IN_PROCESS_LOGS_ENABLED=true, setup_in_process_log_shipping must
        # be called and its return value stored on the parent _logs_service.
        import logging

        sentinel_logs_service = Mock()
        setup_mock.return_value = sentinel_logs_service
        service = self._build_service_with_env(MCD_IN_PROCESS_LOGS_LEVEL="WARNING")
        setup_mock.assert_called_once_with(level=logging.WARNING, include_extra=False)
        self.assertIs(service._logs_service, sentinel_logs_service)

    @patch(
        "hermes.agent.service.on_prem_service.setup_in_process_log_shipping",
        autospec=True,
    )
    def test_in_process_logs_include_extra_opt_in(self, setup_mock):
        # Shipping the operation payload with every log multiplies backend log
        # volume, so it is off unless MCD_IN_PROCESS_LOGS_INCLUDE_EXTRA=true.
        import logging

        setup_mock.return_value = Mock()
        self._build_service_with_env(MCD_IN_PROCESS_LOGS_INCLUDE_EXTRA="TRUE")
        setup_mock.assert_called_once_with(level=logging.INFO, include_extra=True)

    @patch(
        "hermes.agent.service.on_prem_service.setup_in_process_log_shipping",
        autospec=True,
    )
    def test_in_process_logs_default_is_enabled(self, setup_mock):
        # When MCD_IN_PROCESS_LOGS_ENABLED is unset, log shipping must still
        # activate — Docker users without an explicit override should get logs
        # out of the box. The previous "false" default left them silent.
        sentinel_logs_service = Mock()
        setup_mock.return_value = sentinel_logs_service
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("MCD_IN_PROCESS_LOGS_ENABLED", None)
            service = OnPremService(
                config_manager=self._config_manager,
                logging_utils=self._logging_utils,
            )
        setup_mock.assert_called_once()
        self.assertIs(service._logs_service, sentinel_logs_service)

    @patch(
        "hermes.agent.service.on_prem_service.setup_in_process_log_shipping",
        autospec=True,
    )
    def test_in_process_logs_explicitly_disabled(self, setup_mock):
        # The opt-out path: anyone who genuinely doesn't want log shipping can
        # still suppress it with MCD_IN_PROCESS_LOGS_ENABLED=false.
        service = self._build_service_with_env(MCD_IN_PROCESS_LOGS_ENABLED="false")
        setup_mock.assert_not_called()
        self.assertIsNone(service._logs_service)

    # ------------------------------------------------------------------
    # Login token provider wiring
    # ------------------------------------------------------------------

    @patch("hermes.agent.service.on_prem_service.build_login_token_provider")
    def test_login_token_provider_comes_from_the_factory(self, mock_build):
        # Which provider gets chosen for a given environment is covered in
        # tests/test_login_token_provider_factory.py. What matters here is that
        # the service asks the factory and installs what it returns.
        mock_build.return_value = Mock()
        with patch.dict("os.environ", {"MCD_IN_PROCESS_LOGS_ENABLED": "false"}):
            service = OnPremService(
                config_manager=self._config_manager,
                logging_utils=self._logging_utils,
            )
        mock_build.assert_called_once_with(
            backend_service_url="https://artemis.getmontecarlo.com:443"
        )
        self.assertIs(service._login_token_provider, mock_build.return_value)

    # ------------------------------------------------------------------
    # Custom (slim) builds in health
    # ------------------------------------------------------------------

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch("hermes.agent.service.on_prem_service.get_custom_build", return_value=None)
    def test_health_of_a_full_image_has_no_custom_build(self, *_):
        health = self._service.health_information()
        self.assertNotIn("platform_info", health)
        self.assertNotIn("warnings", health)
        self.assertEqual("true", health["env"]["MCD_AGENT_IS_REMOTE_UPGRADABLE"])

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_of_a_custom_image_reports_its_integrations(self, mock_get, _):
        mock_get.return_value = CustomBuild(integrations=("postgres", "snowflake"))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake,postgres"}):
            health = self._service.health_information(trace_id="t-1")
        self.assertEqual(
            {
                "custom_build": True,
                "custom_build_integrations": ["postgres", "snowflake"],
                "custom_build_serving": ["postgres", "snowflake"],
            },
            health["platform_info"],
        )
        # A custom image cannot be upgraded remotely, reported as the existing flag reads.
        self.assertEqual("false", health["env"]["MCD_AGENT_IS_REMOTE_UPGRADABLE"])
        self.assertNotIn("warnings", health)
        self.assertEqual("t-1", health["trace_id"])

    @patch(
        "hermes.agent.service.on_prem_service.selection_warnings",
        return_value=["MCD_INTEGRATIONS lists unknown integrations, ignored: nope"],
    )
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_reports_custom_build_and_selection_problems(self, mock_get, _):
        mock_get.return_value = CustomBuild(
            integrations=("snowflake",),
            problems=("Custom build marker lists unknown integrations: other",),
        )
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake,nope"}):
            health = self._service.health_information()
        self.assertEqual(
            [
                "MCD_INTEGRATIONS lists unknown integrations, ignored: nope",
                "Custom build marker lists unknown integrations: other",
            ],
            health["warnings"],
        )

    def test_health_of_the_real_full_image_path(self):
        # No patches: the installed agent has no custom build marker.
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": ""}):
            health = self._service.health_information()
        self.assertNotIn("platform_info", health)
        self.assertNotIn("warnings", health)

    @patch(
        "hermes.agent.service.on_prem_service.selection_warnings",
        side_effect=RuntimeError("boom"),
    )
    @patch(
        "hermes.agent.service.on_prem_service.get_custom_build",
        side_effect=RuntimeError("boom"),
    )
    def test_health_answers_when_custom_build_info_fails(self, *_):
        with patch(
            "hermes.agent.service.on_prem_service.CUSTOM_BUILD_MARKER_PATH"
        ) as marker:
            marker.exists.return_value = False
            health = self._service.health_information()
        self.assertEqual("Generic", health["platform"])
        self.assertNotIn("platform_info", health)
        self.assertEqual(2, len(health["warnings"]))

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch(
        "hermes.agent.service.on_prem_service.get_custom_build",
        side_effect=RuntimeError("boom"),
    )
    def test_health_fails_closed_when_the_marker_exists_but_cannot_be_read(self, *_):
        with patch(
            "hermes.agent.service.on_prem_service.CUSTOM_BUILD_MARKER_PATH"
        ) as marker:
            marker.exists.return_value = True
            health = self._service.health_information()
        self.assertTrue(health["platform_info"]["custom_build"])
        self.assertEqual([], health["platform_info"]["custom_build_integrations"])
        self.assertEqual("false", health["env"]["MCD_AGENT_IS_REMOTE_UPGRADABLE"])
        self.assertTrue(any("custom build" in w for w in health["warnings"]))

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_warns_when_a_custom_image_serves_every_integration(
        self, mock_get, _
    ):
        # The selection was never applied (or the deployment set `all`): the process serves
        # integrations the image does not have.
        mock_get.return_value = CustomBuild(integrations=("snowflake",))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": ""}):
            health = self._service.health_information()
        self.assertEqual(["all"], health["platform_info"]["custom_build_serving"])
        self.assertEqual(
            [
                "This image was built with snowflake only, but serves: all."
                " Unset MCD_INTEGRATIONS or set it to integrations the image has."
            ],
            health["warnings"],
        )

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_warns_when_a_custom_image_serves_one_it_lacks(self, mock_get, _):
        mock_get.return_value = CustomBuild(integrations=("snowflake",))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake,postgres"}):
            health = self._service.health_information()
        self.assertEqual(
            ["postgres", "snowflake"], health["platform_info"]["custom_build_serving"]
        )
        self.assertEqual(1, len(health["warnings"]))
        self.assertIn("serves: postgres, snowflake", health["warnings"][0])

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_accepts_a_narrower_selection_on_a_custom_image(self, mock_get, _):
        mock_get.return_value = CustomBuild(integrations=("postgres", "snowflake"))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake"}):
            health = self._service.health_information()
        self.assertEqual(["snowflake"], health["platform_info"]["custom_build_serving"])
        self.assertNotIn("warnings", health)

    # ------------------------------------------------------------------
    # The cloud of a custom image in health
    # ------------------------------------------------------------------

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch(
        "hermes.agent.service.on_prem_service.get_image_cloud",
        return_value=ImageCloud(name="gcp"),
    )
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_of_a_custom_image_reports_its_cloud(self, mock_get, *_):
        mock_get.return_value = CustomBuild(integrations=("snowflake",))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake"}):
            health = self._service.health_information()
        self.assertEqual("gcp", health["platform_info"]["custom_build_cloud"])
        self.assertNotIn("warnings", health)

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch(
        "hermes.agent.service.on_prem_service.get_image_cloud",
        return_value=ImageCloud(
            name="none",
            problems=("Custom build cloud marker names an unknown cloud: 'mars'",),
        ),
    )
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_reports_cloud_marker_problems(self, mock_get, *_):
        mock_get.return_value = CustomBuild(integrations=("snowflake",))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake"}):
            health = self._service.health_information()
        self.assertEqual("none", health["platform_info"]["custom_build_cloud"])
        self.assertEqual(
            ["Custom build cloud marker names an unknown cloud: 'mars'"],
            health["warnings"],
        )

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch(
        "hermes.agent.service.on_prem_service.get_image_cloud",
        return_value=None,
    )
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_of_a_custom_image_without_a_cloud_marker_has_no_cloud(
        self, mock_get, *_
    ):
        # Built at an apollo-agent ref from before the cloud split: every cloud's SDKs are core.
        mock_get.return_value = CustomBuild(integrations=("snowflake",))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake"}):
            health = self._service.health_information()
        self.assertNotIn("custom_build_cloud", health["platform_info"])
        self.assertNotIn("warnings", health)

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch(
        "hermes.agent.service.on_prem_service.get_image_cloud",
        return_value=ImageCloud(name="gcp", problems=("cloud problem",)),
    )
    @patch("hermes.agent.service.on_prem_service.get_custom_build", return_value=None)
    def test_health_of_a_full_image_reports_no_cloud(self, *_):
        health = self._service.health_information()
        self.assertNotIn("platform_info", health)
        self.assertNotIn("warnings", health)

    @patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[])
    @patch(
        "hermes.agent.service.on_prem_service.get_image_cloud",
        side_effect=RuntimeError("boom"),
    )
    @patch("hermes.agent.service.on_prem_service.get_custom_build")
    def test_health_answers_when_the_cloud_cannot_be_read(self, mock_get, *_):
        mock_get.return_value = CustomBuild(integrations=("snowflake",))
        with patch.dict("os.environ", {"MCD_INTEGRATIONS": "snowflake"}):
            health = self._service.health_information()
        self.assertTrue(health["platform_info"]["custom_build"])
        self.assertNotIn("custom_build_cloud", health["platform_info"])
        self.assertEqual(
            ["Failed to read the custom build cloud: boom"], health["warnings"]
        )


# An apollo-agent from before the cloud split (APOLLO_AGENT_REF older than 1.16.0) has no
# apollo.agent.clouds and no PLATFORM_INFO_KEY_CUSTOM_BUILD_CLOUD: the service must still import
# and report the custom build, without a cloud. A fresh interpreter, so the blocked module does
# not leak into the other tests.
_WITHOUT_CLOUDS = r"""
import os, sys, json, logging
from unittest.mock import patch
logging.basicConfig(level=logging.INFO)
# apollo-agent's own modules (1.16.0 here) load first; then hermes sees what v1.15.9 has.
import apollo.agent.agent, apollo.credentials.factory
sys.modules["apollo.agent.clouds"] = None  # import raises ImportError, as at v1.15.9
import apollo.agent.custom_build as custom_build
del custom_build.PLATFORM_INFO_KEY_CUSTOM_BUILD_CLOUD
from apollo.agent.custom_build import CustomBuild
os.environ["MCD_IN_PROCESS_LOGS_ENABLED"] = "false"
os.environ["MCD_INTEGRATIONS"] = "snowflake"
from apollo.egress.agent.config.config_manager import ConfigurationManager
from apollo.egress.agent.config.local_config import LocalConfig
from hermes.agent.service.on_prem_service import OnPremService
service = OnPremService(
    config_manager=ConfigurationManager(persistence=LocalConfig(prefix="MCD")),
    logging_utils=None,
)
with patch(
    "hermes.agent.service.on_prem_service.get_custom_build",
    return_value=CustomBuild(integrations=("snowflake",)),
), patch("hermes.agent.service.on_prem_service.selection_warnings", return_value=[]):
    health = service.health_information()
print("@@" + json.dumps({"platform_info": health.get("platform_info"),
                         "warnings": health.get("warnings")}))
"""


def test_health_without_apollo_cloud_support():
    import json
    import subprocess
    import sys
    from pathlib import Path

    proc = subprocess.run(
        [sys.executable, "-c", _WITHOUT_CLOUDS],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=Path(__file__).resolve().parent.parent,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    # The log states the fact and the error, not a cause it cannot know.
    assert (
        "apollo-agent cloud support could not be imported (expected before 1.16.0):"
        " health reports no cloud: import of apollo.agent.clouds halted" in proc.stderr
    )
    line = [l for l in proc.stdout.splitlines() if l.startswith("@@")][-1]
    found = json.loads(line[2:])
    assert found == {
        "platform_info": {
            "custom_build": True,
            "custom_build_integrations": ["snowflake"],
            "custom_build_serving": ["snowflake"],
        },
        "warnings": None,
    }
