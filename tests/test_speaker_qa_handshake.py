"""The isolated QA launch reads capabilities only from its private pipe."""
from io import BytesIO, StringIO
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.speaker_qa_fixture import private_vault_handshake


class SpeakerQAHandshakeTest(unittest.TestCase):
    def test_vault_only_is_the_unchanged_default_and_match_needs_explicit_second_line(self):
        token = "a" * 43
        for data, match in ((b"", False), (token.encode() + b"\n", False),
                            (token.encode() + b"\nmatch-qa-v1\n", True)):
            with patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: False, buffer=BytesIO(data))):
                self.assertEqual(private_vault_handshake("serve"), (token if data else "", match))
        # Maintenance never consumes a runtime token or its lab selector.
        with patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: False)):
            self.assertEqual(private_vault_handshake("fixture"), ("", False))

    def test_live_requires_separate_token_and_explicit_match_preamble(self):
        vault, live = "a" * 43, "b" * 43
        data = f"{vault}\nmatch-qa-v1\nlive-match-qa-v1:{live}\n".encode()
        with patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: False, buffer=BytesIO(data))):
            self.assertEqual(private_vault_handshake("serve", include_live=True), (vault, True, live))
        for bad in (data.replace(live.encode(), vault.encode()), data.replace(b"match-qa-v1\n", b""), data+b"x"):
            with patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: False, buffer=BytesIO(bad))):
                with self.assertRaises(SystemExit):
                    private_vault_handshake("serve", include_live=True)

    def test_invalid_or_extra_handshake_fails_without_printing_a_capability(self):
        for data in (b"match-qa-v1\n", b"b" * 43 + b"\nmatch-qa-v2\n", b"b" * 43 + b"\nmatch-qa-v1\n\n"):
            stderr = StringIO()
            with patch.object(sys, "stderr", stderr), patch.object(
                    sys, "stdin", SimpleNamespace(isatty=lambda: False, buffer=BytesIO(data))):
                with self.assertRaises(SystemExit):
                    private_vault_handshake("serve")
            self.assertIn("invalid private vault handshake", stderr.getvalue())
            self.assertNotIn("b" * 43, stderr.getvalue())
