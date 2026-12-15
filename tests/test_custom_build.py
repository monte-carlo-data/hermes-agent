import os
from unittest import TestCase
from unittest.mock import patch

from apollo.agent.custom_build import CustomBuild

from hermes.agent.custom_build import apply_custom_build_selection

_GET = "hermes.agent.custom_build.get_custom_build"


class ApplyCustomBuildSelectionTests(TestCase):
    @patch(_GET, return_value=None)
    def test_a_full_image_sets_nothing(self, _):
        with patch.dict(os.environ, {}, clear=True):
            apply_custom_build_selection()
            self.assertNotIn("MCD_INTEGRATIONS", os.environ)

    @patch(_GET, return_value=CustomBuild(integrations=("postgres", "snowflake")))
    def test_a_custom_image_serves_its_integrations(self, _):
        with patch.dict(os.environ, {}, clear=True):
            apply_custom_build_selection()
            self.assertEqual("postgres,snowflake", os.environ["MCD_INTEGRATIONS"])

    @patch(_GET, return_value=CustomBuild(integrations=("snowflake",)))
    def test_an_explicit_selection_is_kept(self, _):
        with patch.dict(os.environ, {"MCD_INTEGRATIONS": "snowflake"}, clear=True):
            apply_custom_build_selection()
            self.assertEqual("snowflake", os.environ["MCD_INTEGRATIONS"])

    @patch(_GET, return_value=CustomBuild(integrations=(), problems=("empty",)))
    def test_a_broken_marker_sets_nothing(self, _):
        # Health reports the problem; the drivers that are missing are refused anyway.
        with patch.dict(os.environ, {}, clear=True):
            apply_custom_build_selection()
            self.assertNotIn("MCD_INTEGRATIONS", os.environ)
