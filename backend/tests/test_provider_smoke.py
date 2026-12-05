"""Phase B.4: provider smoke classification and failure_kind diagnostics."""

from __future__ import annotations

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from app.evaluation.provider_smoke import (
    AUTHENTICATION_FAILURE,
    CONNECTION_REFUSED,
    PROVIDER_SUCCESS,
    classify_bridge_http_error,
    probe_tcp,
    run_provider_smoke,
)
from app.services.llm.base import LLMProviderError
from app.services.llm.cursor_bridge import BridgeServer
from app.services.llm.cursor_provider import CursorProvider
from app.services.llm.openrouter_provider import OpenRouterProvider


class FailureKindTests(unittest.TestCase):
    def test_connection_refused_kind(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CURSOR_BRIDGE_URL": "http://127.0.0.1:9",
                "CURSOR_BRIDGE_TOKEN": "bridge-token-value-xx",
            },
            clear=False,
        ):
            provider = CursorProvider(model="auto", timeout=2)
            with self.assertRaises(LLMProviderError) as caught:
                provider.generate("system", "user question", 16)
            self.assertEqual(str(caught.exception), "the model provider is unavailable")
            self.assertEqual(caught.exception.failure_kind, CONNECTION_REFUSED)

    def test_short_token_is_authentication_failure(self) -> None:
        with patch.dict(
            os.environ,
            {"CURSOR_BRIDGE_URL": "http://127.0.0.1:8765", "CURSOR_BRIDGE_TOKEN": "short"},
            clear=False,
        ):
            provider = CursorProvider(model="auto", timeout=2)
            with self.assertRaises(LLMProviderError) as caught:
                provider.generate("system", "user question", 16)
            self.assertEqual(caught.exception.failure_kind, AUTHENTICATION_FAILURE)

    def test_http_401_kind(self) -> None:
        import urllib.error

        err = urllib.error.HTTPError("http://127.0.0.1/x", 401, "no", hdrs=None, fp=None)
        self.assertEqual(classify_bridge_http_error(err), AUTHENTICATION_FAILURE)


class TcpProbeTests(unittest.TestCase):
    def test_closed_port_is_connection_refused(self) -> None:
        result = probe_tcp("127.0.0.1", 9, timeout=0.5)
        self.assertEqual(result.status, CONNECTION_REFUSED)


class BridgeAuthRegressionTests(unittest.TestCase):
    def test_wrong_token_rejected_without_running_cli(self) -> None:
        def runner(command, cwd, timeout):
            raise AssertionError("cli must not run for unauthorized requests")

        server = BridgeServer(("127.0.0.1", 0), "bridge-token-value", "agent", "auto", 5, runner)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with patch.dict(
                os.environ,
                {
                    "CURSOR_BRIDGE_URL": f"http://127.0.0.1:{port}",
                    "CURSOR_BRIDGE_TOKEN": "wrong-token-value!!",
                },
                clear=False,
            ):
                provider = CursorProvider(model="auto", timeout=5)
                with self.assertRaises(LLMProviderError) as caught:
                    provider.generate("system", "user question", 16)
                self.assertEqual(caught.exception.failure_kind, AUTHENTICATION_FAILURE)
        finally:
            server.shutdown()


class SmokeConfigTests(unittest.TestCase):
    def test_smoke_reports_redacted_config_without_secrets(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CURSOR_BRIDGE_URL": "http://127.0.0.1:9",
                "CURSOR_BRIDGE_TOKEN": "bridge-token-value-xx",
                "LLM_PROVIDER": "cursor",
            },
            clear=False,
        ):
            report = run_provider_smoke(include_generate=False)
        blob = json.dumps(report)
        self.assertNotIn("bridge-token-value-xx", blob)
        self.assertEqual(report["config"]["bridge_token_configured"], True)
        self.assertEqual(report["stages"][1]["status"], CONNECTION_REFUSED)


class EnvExampleQuotingTests(unittest.TestCase):
    def test_app_name_is_quoted_in_env_example(self) -> None:
        from pathlib import Path

        text = Path(__file__).resolve().parents[2].joinpath(".env.example").read_text()
        line = next(row for row in text.splitlines() if row.startswith("APP_NAME="))
        value = line.split("=", 1)[1]
        self.assertTrue(value.startswith('"') and value.endswith('"'), msg=line)


class SandboxModeTests(unittest.TestCase):
    def test_native_sandbox_env_still_passes_sandbox_flag(self) -> None:
        from app.services.llm.cursor_bridge import ask_command

        with patch.dict(os.environ, {"CURSOR_SANDBOX": "native"}, clear=False):
            command = ask_command("agent", "auto", "/tmp/ws", "prompt")
        self.assertIn("--sandbox", command)
        self.assertEqual(command[command.index("--sandbox") + 1], "native")

    def test_disabled_sandbox_omits_flag(self) -> None:
        from app.services.llm.cursor_bridge import ask_command

        with patch.dict(os.environ, {"CURSOR_SANDBOX": "disabled"}, clear=False):
            command = ask_command("agent", "auto", "/tmp/ws", "prompt")
        self.assertNotIn("--sandbox", command)


class OpenRouterProviderTests(unittest.TestCase):
    def test_http_429_is_classified_as_rate_limited(self):
        import urllib.error

        error = urllib.error.HTTPError(
            "https://openrouter.ai/api/v1/chat/completions",
            429,
            "Too Many Requests",
            hdrs=None,
            fp=None,
        )

        provider = OpenRouterProvider(
            model="openrouter/free",
            api_key="test-key",
        )

        with patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(LLMProviderError) as caught:
                provider.generate("system", "question", 100)

        self.assertEqual(caught.exception.failure_kind, "RATE_LIMITED")
        self.assertEqual(
            str(caught.exception),
            "the model provider is unavailable",
        )




if __name__ == "__main__":
    unittest.main()
