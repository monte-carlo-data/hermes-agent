"""
Custom (slim) Generic agent images: images built with only some integrations
(docs/slim-generic-agent.md).

The build writes apollo-agent's custom build marker (`apollo/agent/custom_build` in the installed
package) and nothing else: no environment variable in the image configuration, so the default
image's configuration is the same as before selections existed. apollo-agent decides what it
serves from the `MCD_INTEGRATIONS` environment variable, so at start-up hermes sets it from the
marker, unless the deployment already sets it.
"""

import logging
import os

from apollo.agent.custom_build import get_custom_build
from apollo.agent.integrations import MCD_INTEGRATIONS_ENV_VAR

logger = logging.getLogger(__name__)


def apply_custom_build_selection() -> None:
    """On a custom image, serve only the integrations it was built with."""
    if os.getenv(MCD_INTEGRATIONS_ENV_VAR, "").strip():
        return
    custom_build = get_custom_build()
    if custom_build and custom_build.integrations:
        selection = ",".join(custom_build.integrations)
        os.environ[MCD_INTEGRATIONS_ENV_VAR] = selection
        logger.info(f"Custom agent image, serving only: {selection}")
