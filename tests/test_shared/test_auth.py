"""
Test shared functions related to authentication
"""

import importlib
import os
import unittest
from unittest.mock import mock_open, patch


class TestAPIKey(unittest.TestCase):
    """Test the API key"""

    # The mocked TOML file
    CREDENTIALS = b"""
    [default]
    api_key = "RUNPOD_API_KEY"
    """

    @patch("builtins.open", new_callable=mock_open, read_data=CREDENTIALS)
    @patch("runpod.cli.groups.config.functions.os.path.exists", return_value=True)
    def test_use_file_credentials(self, _mock_exists, mock_file):
        """
        Test that the API key is read from the credentials file
        """
        import runpod  # pylint: disable=import-outside-toplevel

        # the env var outranks file credentials; clear it so the file wins
        with patch.dict(os.environ):
            os.environ.pop("RUNPOD_API_KEY", None)
            importlib.reload(runpod)
            # api_key resolves on first read; read it while the env is cleared
            self.assertEqual(runpod.api_key, "RUNPOD_API_KEY")
        assert mock_file.called
