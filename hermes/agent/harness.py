"""
Entry point for local checks of a Generic agent image by apollo-agent's image harness
(`scripts/harness/check_agent_image.py --target egress` in apollo-agent, see its
`docs/image-harness.md`).

Inside the container, the harness runs `python -c` to import this module and serve `build_app()`
with the standard library's WSGI server on 127.0.0.1 only, then sends it operations the way Monte
Carlo would, including real database connections. The service is built as `main.py` builds it but
never started: it does not connect to Monte Carlo, and results are returned in the HTTP response
instead of being pushed.

The execute endpoint is unauthenticated and runs any operation it is sent with the credentials it
is sent: it must never be served by the image's own command, or exposed outside the container.

Importing this module has no side effects; everything happens in `build_app()`.
"""

import json
import os
import uuid
from typing import Any

from flask import Flask, Response, request

from apollo.agent.logging_utils import LoggingUtils
from apollo.common.agent.serde import AgentSerializer, decode_dictionary
from apollo.egress.agent.config.config_manager import ConfigurationManager
from apollo.egress.agent.config.local_config import LocalConfig
from apollo.egress.agent.utils.utils import init_logging

from hermes.agent.custom_build import apply_custom_build_selection
from hermes.agent.service.on_prem_service import OnPremService

HEALTH_PATH = "/api/v1/test/health"
EXECUTE_PATH_PREFIX = "/api/v1/agent/execute/"


def _json_response(body: Any, status: int = 200) -> Response:
    # Results can hold values plain JSON can't (dates, bytes): serialized as when pushed.
    return Response(
        json.dumps(body, cls=AgentSerializer),
        status=status,
        mimetype="application/json",
    )


def build_app() -> Flask:
    """
    Builds the service as `main.py` does, without starting it, and a Flask app serving its
    health and its execute operations.
    """
    instance_id = str(uuid.uuid4())
    # As in main.py: the agent's logs on the container's output, at INFO. Never shipped to
    # Monte Carlo.
    init_logging(instance_id=instance_id)
    os.environ["MCD_IN_PROCESS_LOGS_ENABLED"] = "false"
    # Before the service and its agent read the selection, as in main.py.
    apply_custom_build_selection()
    service = OnPremService(
        config_manager=ConfigurationManager(persistence=LocalConfig(prefix="MCD")),
        logging_utils=LoggingUtils(),
        instance_id=instance_id,
    )

    app = Flask(__name__)

    @app.get(HEALTH_PATH)
    def health() -> Response:
        return _json_response(
            service.health_information(trace_id=request.args.get("trace_id"))
        )

    @app.post(f"{EXECUTE_PATH_PREFIX}<connection_type>/<operation_name>")
    def execute(connection_type: str, operation_name: str) -> Response:
        """
        Runs an operation as the egress service runs one from Monte Carlo, minus pushing the
        result: always 200, with the result or the error the service would push.
        """
        body = request.get_json(silent=True) or {}
        try:
            result = service._internal_execute_agent_operation(
                decode_dictionary(
                    {
                        "path": request.path,
                        "credentials": body.get("credentials") or {},
                        "operation": body.get("operation"),
                    }
                )
            )
        except Exception as exc:
            result = service._result_for_exception(exc)
        return _json_response(result)

    def not_found(_: Exception) -> Response:
        return _json_response({"error": "Not found"}, status=404)

    # Anything else, including a known path with another method.
    app.register_error_handler(404, not_found)
    app.register_error_handler(405, not_found)
    return app
