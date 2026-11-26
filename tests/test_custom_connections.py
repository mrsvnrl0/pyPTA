"""Custom OpenAI-compatible endpoints: validated URLs, encrypted persistence, bounded requests."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from adaptive_crypto.ai_prompts import DEFAULT_MARKET_PROMPT
from adaptive_crypto.ai_providers import ProviderError, ai_request
from adaptive_crypto.connection_credentials import ConnectionCredentials, custom_endpoint_url, environment_ai
from adaptive_crypto.core import DataError
from adaptive_crypto.market_brief_provider import grounded_brief


def fake_protector(data, decrypt=False):
    """Reversible fixture encryption; never invokes Windows or live credentials."""
    marker = b"fixture-encrypted:"
    if decrypt:
        if not data.startswith(marker):
            raise ValueError("Not fixture ciphertext")
        return base64.b64decode(data[len(marker):], validate=True)
    return marker + base64.b64encode(data)


CONFIG = {"provider": "custom", "model": "glm-4.7", "api_key": "fixture-custom-key",
          "base_url": "https://api.haimaker.ai/v1", "prompt": None}


def completion(text="BTC is steady in the supplied observations."):
    return {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}]}


class CustomEndpointValidationTests(unittest.TestCase):
    def test_accepts_https_and_normalizes_trailing_slash(self):
        self.assertEqual(custom_endpoint_url(" https://api.haimaker.ai/v1/ "), "https://api.haimaker.ai/v1")
        self.assertEqual(custom_endpoint_url("https://gateway.example.com"), "https://gateway.example.com")

    def test_accepts_http_only_for_local_gateways(self):
        self.assertEqual(custom_endpoint_url("http://127.0.0.1:8000/v1"), "http://127.0.0.1:8000/v1")
        self.assertEqual(custom_endpoint_url("http://localhost:8000/v1"), "http://localhost:8000/v1")
        for remote in ("http://api.haimaker.ai/v1", "http://10.0.0.5/v1", "http://gateway.example.com/v1"):
            with self.subTest(url=remote):
                self.assertRaises(DataError, custom_endpoint_url, remote)

    def test_rejects_missing_or_unsupported_schemes_and_credentials(self):
        for invalid in ("", "ftp://example.com/v1", "example.com/v1", "//example.com/v1",
                        "https://user:pass@example.com/v1", "https://example.com/v1#fragment",
                        "  ", 5, None):
            with self.subTest(value=invalid):
                self.assertRaises(DataError, custom_endpoint_url, invalid)

    def test_blank_is_allowed_when_not_required(self):
        self.assertEqual(custom_endpoint_url("", required=False), "")


class CustomConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.credentials = ConnectionCredentials(self.directory, environment={}, protector=fake_protector)

    def test_save_read_and_switch_roundtrip(self):
        self.credentials.save_ai("custom", "glm-4.7", "fixture-custom-key", base_url="https://api.haimaker.ai/v1")
        config = self.credentials.read("ai")
        self.assertEqual(config, {"provider": "custom", "api_key": "fixture-custom-key", "model": "glm-4.7",
                                  "base_url": "https://api.haimaker.ai/v1", "prompt": DEFAULT_MARKET_PROMPT})
        status = self.credentials.status("ai")
        self.assertTrue(status["configured"])
        self.assertEqual(status["profiles"]["custom"]["base_url"], "https://api.haimaker.ai/v1")
        serialized = json.dumps(status)
        self.assertNotIn("fixture-custom-key", serialized)
        encrypted = self.credentials.path("ai").read_bytes()
        self.assertNotIn(b"fixture-custom-key", encrypted)
        self.assertNotIn(b"https://api.haimaker.ai/v1", encrypted)

    def test_save_requires_endpoint_for_custom(self):
        with self.assertRaisesRegex(DataError, "endpoint"):
            self.credentials.save_ai("custom", "glm-4.7", "fixture-custom-key")
        self.credentials.save_ai("custom", "glm-4.7", "fixture-custom-key", base_url="https://api.haimaker.ai/v1")
        # A blank endpoint keeps the saved one, mirroring blank-key behaviour.
        self.credentials.save_ai("custom", "glm-4.7-flash", "", base_url="")
        self.assertEqual(self.credentials.read("ai")["base_url"], "https://api.haimaker.ai/v1")
        self.assertEqual(self.credentials.read("ai")["model"], "glm-4.7-flash")

    def test_rejects_remote_plain_http_endpoint(self):
        with self.assertRaisesRegex(DataError, "https"):
            self.credentials.save_ai("custom", "glm-4.7", "fixture-custom-key", base_url="http://api.haimaker.ai/v1")

    def test_disable_and_reenable_retain_endpoint(self):
        self.credentials.save_ai("custom", "glm-4.7", "fixture-custom-key", "Custom prompt",
                                 base_url="https://api.haimaker.ai/v1")
        self.credentials.disable("ai")
        self.assertIsNone(self.credentials.read("ai"))
        self.credentials.save_ai("custom", "glm-4.7", "", base_url="")
        config = self.credentials.read("ai")
        self.assertEqual(config["base_url"], "https://api.haimaker.ai/v1")
        self.assertEqual(config["prompt"], "Custom prompt")

    def test_environment_custom_profile(self):
        environment = {"AI_PROVIDER": "custom", "CUSTOM_API_KEY": "fixture-custom-key",
                       "CUSTOM_MODEL": "glm-4.7", "CUSTOM_BASE_URL": "https://api.haimaker.ai/v1/"}
        document = environment_ai(environment)
        self.assertEqual(document["provider"], "custom")
        self.assertEqual(document["profiles"]["custom"]["base_url"], "https://api.haimaker.ai/v1/")
        credentials = ConnectionCredentials(self.directory, environment=environment, protector=fake_protector)
        self.assertEqual(credentials.read("ai")["base_url"], "https://api.haimaker.ai/v1")

    def test_no_preselection_of_existing_providers(self):
        environment = {"AI_PROVIDER": "custom", "CUSTOM_API_KEY": "fixture-custom-key",
                        "CUSTOM_BASE_URL": "https://api.haimaker.ai/v1"}
        credentials = ConnectionCredentials(self.directory, environment=environment, protector=fake_protector)
        credentials.save_ai("custom", "glm-4.7", "", base_url="")
        # Saving the custom profile must not fabricate OpenAI/Gemini/DeepSeek profiles.
        document = json.loads(fake_protector(self.credentials.path("ai").read_bytes(), True))
        self.assertEqual(set(document["profiles"]), {"custom"})
        status = credentials.status("ai")
        self.assertFalse(status["profiles"]["openai"]["has_key"])


class CustomProviderRequestTests(unittest.TestCase):
    @patch("adaptive_crypto.ai_providers.request_json")
    def test_commentary_uses_openai_compatible_chat_completions(self, request):
        request.return_value = completion()
        self.assertEqual(ai_request(CONFIG, {"asset": "BTC"}), completion()["choices"][0]["message"]["content"])
        args, kwargs = request.call_args
        self.assertEqual(args, ("POST", "https://api.haimaker.ai/v1/chat/completions"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer "+CONFIG["api_key"])
        payload = kwargs["payload"]
        self.assertEqual(payload["model"], "glm-4.7")
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["max_tokens"], 1600)
        self.assertNotIn("thinking", payload)
        self.assertNotIn("tools", payload)

    @patch("adaptive_crypto.ai_providers.request_json")
    def test_check_reaches_models_endpoint_without_generating(self, request):
        request.return_value = {"object": "list", "data": []}
        result = ai_request(CONFIG, check=True)
        self.assertIn("generation has not been tested", result)
        self.assertEqual(request.call_args.args, ("GET", "https://api.haimaker.ai/v1/models"))
        self.assertNotIn("payload", request.call_args.kwargs)
        request.assert_called_once()

    @patch("adaptive_crypto.ai_providers.request_json")
    def test_truncated_or_malformed_completions_fail_closed(self, request):
        for body in ({}, {"choices": []}, {"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]},
                      {"choices": [{"finish_reason": "stop", "message": {"tool_calls": [{}]}}]},
                      {"choices": [{"finish_reason": "stop", "message": {}}]}):
            with self.subTest(body=body):
                request.return_value = body
                self.assertRaises(ProviderError, ai_request, CONFIG, {})

    @patch("adaptive_crypto.ai_providers.request_json")
    def test_missing_endpoint_config_fails_without_network_access(self, request):
        self.assertRaises(ProviderError, ai_request, {**CONFIG, "base_url": ""}, {})
        self.assertRaises(ProviderError, ai_request, {**CONFIG, "base_url": "http://api.haimaker.ai/v1"}, {})
        request.assert_not_called()

    def test_home_web_researched_brief_fails_closed_for_custom(self):
        self.assertRaises(ProviderError, grounded_brief, CONFIG, {})


class CustomUITests(unittest.TestCase):
    def test_template_and_scripts_expose_custom_endpoint(self):
        root = Path(__file__).resolve().parents[1]
        template = (root/"adaptive_crypto/templates/connection_settings.html").read_text(encoding="utf-8")
        self.assertIn('<option value="custom">Custom (OpenAI-compatible endpoint)</option>', template)
        self.assertIn('name="base_url"', template)
        self.assertIn("https://api.haimaker.ai/v1", template)
        script = (root/"adaptive_crypto/static/connection_settings.js").read_text(encoding="utf-8")
        self.assertIn("base_url", script)
        self.assertIn("custom", script)


if __name__ == "__main__":
    unittest.main()