"""Tests for the SSH commands of the CLI."""

import os
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from runpod.cli.groups.ssh.commands import add_key, list_keys


class TestSSHCommands(unittest.TestCase):
    """Tests for the SSH commands of the CLI."""

    def test_list_keys(self):
        """Test the list_keys command."""
        runner = CliRunner()
        with patch(
            "runpod.cli.groups.ssh.commands.get_user_pub_keys",
            return_value=[
                {"name": "key1", "type": "RSA", "fingerprint": "fp1"},
                {"name": "key2", "type": "DSA", "fingerprint": "fp2"},
            ],
        ) as mock_get_keys:

            result = runner.invoke(list_keys)

            self.assertIn("key1", result.output)
            self.assertIn("key2", result.output)

            assert mock_get_keys.called

    def test_add_key_without_params(self):
        """Test the add_key command without parameters."""
        runner = CliRunner()
        with patch(
            "runpod.cli.groups.ssh.commands.generate_ssh_key_pair"
        ) as mock_gen_key, patch(
            "runpod.cli.groups.ssh.commands.click.prompt", return_value="TestKey"
        ) as mock_prompt, patch(
            "runpod.cli.groups.ssh.commands.click.confirm", return_value=True
        ) as mock_confirm:  # pylint: disable=line-too-long

            result = runner.invoke(add_key, [])

            self.assertIn("The key has been added to your account.", result.output)
            mock_gen_key.assert_called_once_with("TestKey")
            assert mock_prompt.called
            assert mock_confirm.called

    def test_add_key_with_key(self):
        """Test the add_key command with --key."""
        runner = CliRunner()
        with patch("runpod.cli.groups.ssh.commands.add_ssh_key") as mock_add:
            result = runner.invoke(add_key, ["--key", "ssh-ed25519 AAAA test"])

            self.assertEqual(result.exit_code, 0)
            self.assertIn("The key has been added to your account.", result.output)
            mock_add.assert_called_once_with("ssh-ed25519 AAAA test")

    def test_add_key_with_key_file(self):
        """Test the add_key command with --key-file."""
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = os.path.join(tmp_dir, "id.pub")
            with open(path, "w", encoding="UTF-8") as key_handle:
                key_handle.write("ssh-ed25519 AAAA test\n")

            with patch("runpod.cli.groups.ssh.commands.add_ssh_key") as mock_add:
                result = runner.invoke(add_key, ["--key-file", path])

        self.assertEqual(result.exit_code, 0)
        self.assertIn("The key has been added to your account.", result.output)
        mock_add.assert_called_once_with("ssh-ed25519 AAAA test")

    def test_add_key_with_both_flags(self):
        """Test the add_key command with --key and --key-file."""
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = os.path.join(tmp_dir, "id.pub")
            with open(path, "w", encoding="UTF-8") as key_handle:
                key_handle.write("ssh-ed25519 AAAA test\n")

            with patch("runpod.cli.groups.ssh.commands.add_ssh_key") as mock_add:
                result = runner.invoke(
                    add_key, ["--key", "ssh-ed25519 AAAA", "--key-file", path]
                )

        self.assertEqual(result.exit_code, 2)
        self.assertIn("use either --key or --key-file", result.output)
        mock_add.assert_not_called()

    def test_add_key_with_missing_file(self):
        """Test the add_key command with a key file that does not exist."""
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch("runpod.cli.groups.ssh.commands.add_ssh_key") as mock_add:
                result = runner.invoke(
                    add_key, ["--key-file", os.path.join(tmp_dir, "missing.pub")]
                )

        self.assertEqual(result.exit_code, 2)
        self.assertIn("Invalid value", result.output)
        mock_add.assert_not_called()

    def test_add_key_with_empty_file(self):
        """Test the add_key command with an empty key file."""
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = os.path.join(tmp_dir, "empty.pub")
            with open(path, "w", encoding="UTF-8"):
                pass

            with patch("runpod.cli.groups.ssh.commands.add_ssh_key") as mock_add:
                result = runner.invoke(add_key, ["--key-file", path])

        self.assertEqual(result.exit_code, 1)
        self.assertIn("is empty", result.output)
        mock_add.assert_not_called()
