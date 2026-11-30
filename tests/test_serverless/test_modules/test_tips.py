"""Tests for runpod.serverless.modules.rp_tips.py"""

import unittest
from unittest.mock import patch

from runpod.serverless.modules.rp_tips import check_return_size


class TestTips(unittest.TestCase):
    """Tests for the Tips module"""

    @patch("runpod.serverless.modules.rp_tips.log.tip")
    def test_check_return_size_small(self, mock_log):
        """
        Tests check_return_size function with a small return_body
        """
        check_return_size("a" * 10)  # A small string

        # Ensure that the log.tip function was not called, as the return_body is small
        mock_log.assert_not_called()

    @patch("runpod.serverless.modules.rp_tips.log.tip")
    def test_check_return_size_large(self, mock_log):
        """
        Tests check_return_size function with a large return_body
        """
        check_return_size("a" * 30_000_000)  # A large string (over 20 MB)

        # Ensure that the log.tip function was called, as the return_body is large
        mock_log.assert_called()

    @patch("runpod.serverless.modules.rp_tips.log.tip")
    def test_check_return_size_measures_nested_payload(self, mock_log):
        """
        The size is the serialized payload, not the shallow container size.
        """
        check_return_size({"output": "a" * 30_000_000})

        mock_log.assert_called_once()

    @patch("runpod.serverless.modules.rp_tips.log.tip")
    def test_check_return_size_small_nested_payload(self, mock_log):
        """A small dict payload does not trigger the tip."""
        check_return_size({"output": "a" * 10})

        mock_log.assert_not_called()

    @patch("runpod.serverless.modules.rp_tips.log.tip")
    def test_check_return_size_just_over_limit(self, mock_log):
        """A body a few KB over the limit triggers the tip despite display rounding."""
        # json.dumps adds 2 quote bytes: 20_001_000 bytes rounds to 20.0 MB.
        check_return_size("a" * 20_000_998)

        mock_log.assert_called_once()

    @patch("runpod.serverless.modules.rp_tips.log.tip")
    def test_check_return_size_at_limit(self, mock_log):
        """A body exactly at the limit does not trigger the tip."""
        check_return_size("a" * 19_999_998)

        mock_log.assert_not_called()

    @patch("runpod.serverless.modules.rp_tips.log.tip")
    def test_check_return_size_uses_encoded_bytes(self, mock_log):
        """Multi-byte characters count by bytes sent, not characters."""
        # 8M characters * 3 bytes = 24 MB on the wire, 8M characters in memory.
        check_return_size({"output": "\u20ac" * 8_000_000})

        mock_log.assert_called_once()

    @patch("runpod.serverless.modules.rp_tips.log")
    def test_check_return_size_never_raises(self, mock_log):
        """An unserializable body must not break the caller."""
        check_return_size({"output": object()})

        mock_log.tip.assert_not_called()

    @patch("runpod.serverless.modules.rp_tips.log.tip", side_effect=RuntimeError)
    def test_check_return_size_swallows_tip_failure(self, _mock_tip):
        """A failing logger must not break the caller."""
        check_return_size({"output": "a" * 30_000_000})
