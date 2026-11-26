"""OpenAI provider through an optional Responses API gateway: validated persistence,
gateway-routed web-search briefs, and unchanged citation verification."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from adaptive_crypto.ai_providers import ProviderError, ai_request
from adaptive_crypto.ai_prompts import DEFAULT_MARKET_PROMPT
from adaptive_crypto.connection_credentials import ConnectionCredentials, environment_ai, model_id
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


CONFIG = {"provider": "openai", "model": "openai/gpt-5.5-pro", "api_key": "fixture-openai-key",
          "base_url": "https://api.haimaker.ai/v1", "prompt": None}

SOURCE = "https://www.reuters.com/markets/crypto/news"


def brief_response(text="BTC steadied as markets digested fresh data.", *, end_index=11):
    return {"status": "completed", "output": [
        {"type": "web_search_call", "id": "ws_1", "status": "completed"},
        {"type": "message", "content": [{"type": "output_text", "text": text,
         "annotations": [{"type": "url_citation", "url": SOURCE, "title": "Reuters",
                          "start_index": 0, "end_index": end_index}]}]}]}


def commentary_response():
    return {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": "signal steady"}]}]}


class GatewayModelIdTests(unittest.TestCase):
    def test_gateway_namespaced_model_ids_are_accepted(self):
        self.assertEqual(model_id("openai/gpt-5.5-pro", "openai"), "openai/gpt-5.5-pro")
        self.assertEqual(model_id(" google/gemini-3.1-pro-preview ", "gemini"), "google/gemini-3.1-pro-preview")

    def test_invalid_model_ids_are_still_rejected(self):
        for invalid in ("bad model", "-leading", "", None, "a"*300):
            with self.subTest(value=invalid):
                self.assertRaises(DataError, model_id, invalid, "openai")


class GatewayConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.credentials = ConnectionCredentials(self.directory, environment={}, protector=fake_protector)

    def test_save_read_roundtrip_with_gateway_endpoint(self):
        self.credentials.save_ai("openai", "openai/gpt-5.5-pro", "fixture-openai-key",
                                 base_url="https://api.haimaker.ai/v1")
        config = self.credentials.read("ai")
        self.assertEqual(config, {"provider": "openai", "api_key": "fixture-openai-key",
                                  "model": "openai/gpt-5.5-pro", "prompt": DEFAULT_MARKET_PROMPT,
                                  "base_url": "https://api.haimaker.ai/v1"})
        status = self.credentials.status("ai")
        self.assertTrue(status["configured"])
        self.assertEqual(status["profiles"]["openai"]["base_url"], "https://api.haimaker.ai/v1")
        serialized = json.dumps(status)
        self.assertNotIn("fixture-openai-key", serialized)
        encrypted = self.credentials.path("ai").read_bytes()
        self.assertNotIn(b"fixture-openai-key", encrypted)
        self.assertNotIn(b"https://api.haimaker.ai/v1", encrypted)

    def test_blank_endpoint_clears_back_to_official_openai(self):
        self.credentials.save_ai("openai", "openai/gpt-5.5-pro", "fixture-openai-key",
                                 base_url="https://api.haimaker.ai/v1")
        # A blank key keeps the saved one; a blank endpoint clears to official.
        self.credentials.save_ai("openai", "openai/gpt-5.4-mini", "", base_url="")
        config = self.credentials.read("ai")
        self.assertEqual(config["model"], "openai/gpt-5.4-mini")
        self.assertNotIn("base_url", config)

    def test_remote_plain_http_endpoint_rejected(self):
        with self.assertRaisesRegex(DataError, "https"):
            self.credentials.save_ai("openai", "openai/gpt-5.5-pro", "fixture-openai-key",
                                     base_url="http://api.haimaker.ai/v1")

    def test_disable_and_reenable_retain_endpoint(self):
        self.credentials.save_ai("openai", "openai/gpt-5.5-pro", "fixture-openai-key", "Gateway prompt",
                                 base_url="https://api.haimaker.ai/v1")
        self.credentials.disable("ai")
        self.assertIsNone(self.credentials.read("ai"))
        # Disabling keeps the profile, and the form re-fills the saved endpoint
        # on re-enable; a resave without it would select official OpenAI.
        document = json.loads(fake_protector(self.credentials.path("ai").read_bytes(), True))
        self.assertEqual(document["profiles"]["openai"]["base_url"], "https://api.haimaker.ai/v1")
        self.credentials.save_ai("openai", "openai/gpt-5.5-pro", "",
                                 base_url="https://api.haimaker.ai/v1")
        config = self.credentials.read("ai")
        self.assertEqual(config["base_url"], "https://api.haimaker.ai/v1")
        self.assertEqual(config["model"], "openai/gpt-5.5-pro")
        self.assertEqual(config["prompt"], "Gateway prompt")

    def test_switching_providers_retains_each_gateway_profile(self):
        self.credentials.save_ai("openai", "openai/gpt-5.5-pro", "fixture-openai-key",
                                 base_url="https://api.haimaker.ai/v1")
        self.credentials.save_ai("custom", "glm-4.7", "fixture-custom-key",
                                 base_url="https://api.haimaker.ai/v1")
        config = self.credentials.read("ai")
        self.assertEqual(config["provider"], "custom")
        document = json.loads(fake_protector(self.credentials.path("ai").read_bytes(), True))
        self.assertEqual(document["profiles"]["openai"]["base_url"], "https://api.haimaker.ai/v1")
        self.assertEqual(document["profiles"]["custom"]["base_url"], "https://api.haimaker.ai/v1")
        # Switching back to OpenAI keeps its saved gateway and key.
        self.credentials.save_ai("openai", "openai/gpt-5.5-pro", "",
                                 base_url="https://api.haimaker.ai/v1")
        config = self.credentials.read("ai")
        self.assertEqual(config["provider"], "openai")
        self.assertEqual(config["base_url"], "https://api.haimaker.ai/v1")

    def test_environment_openai_base_url(self):
        environment = {"AI_PROVIDER": "openai", "OPENAI_API_KEY": "fixture-openai-key",
                       "OPENAI_MODEL": "openai/gpt-5.5-pro", "OPENAI_BASE_URL": "https://api.haimaker.ai/v1/"}
        document = environment_ai(environment)
        self.assertEqual(document["profiles"]["openai"]["base_url"], "https://api.haimaker.ai/v1/")
        credentials = ConnectionCredentials(self.directory, environment=environment, protector=fake_protector)
        self.assertEqual(credentials.read("ai")["base_url"], "https://api.haimaker.ai/v1")

    def test_environment_without_base_url_uses_official(self):
        environment = {"AI_PROVIDER": "openai", "OPENAI_API_KEY": "fixture-openai-key",
                       "OPENAI_MODEL": "openai/gpt-5.5-pro"}
        credentials = ConnectionCredentials(self.directory, environment=environment, protector=fake_protector)
        self.assertNotIn("base_url", credentials.read("ai"))


class GatewayBriefTests(unittest.TestCase):
    @patch("adaptive_crypto.market_brief_provider.request_json")
    def test_brief_posts_responses_to_gateway_and_verifies_native_citations(self, request):
        request.return_value = brief_response()
        result = grounded_brief(CONFIG, {"prices": [{"asset": "BTC", "price": 100.}]})
        self.assertEqual(result["research_mode"], "web_search")
        args, kwargs = request.call_args
        self.assertEqual(args, ("POST", "https://api.haimaker.ai/v1/responses"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer "+CONFIG["api_key"])
        self.assertEqual(kwargs["payload"]["model"], "openai/gpt-5.5-pro")
        self.assertEqual(kwargs["payload"]["tools"], [{"type": "web_search", "search_context_size": "medium"}])
        self.assertEqual(kwargs["payload"]["tool_choice"], "required")
        self.assertEqual(kwargs["timeout"], 90)
        self.assertTrue(any("url" in fragment for block in result["blocks"] for fragment in block))

    @patch("adaptive_crypto.market_brief_provider.request_json")
    def test_brief_without_saved_endpoint_uses_official_openai(self, request):
        request.return_value = brief_response()
        grounded_brief({"provider": "openai", "model": "gpt-5.4-mini", "api_key": "fixture-openai-key",
                        "prompt": None}, {})
        self.assertEqual(request.call_args.args, ("POST", "https://api.openai.com/v1/responses"))

    @patch("adaptive_crypto.market_brief_provider.request_json")
    def test_gateway_without_native_search_citations_fails_closed(self, request):
        without_search = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "A summary.",
                                             "annotations": []}]}]}
        without_annotations = {"status": "completed", "output": [
            {"type": "web_search_call", "id": "ws_1", "status": "completed"},
            {"type": "message", "content": [{"type": "output_text", "text": "A summary without citations.",
                                             "annotations": []}]}]}
        for body in (without_search, without_annotations, {}, {"status": "failed", "output": []}):
            with self.subTest():
                request.return_value = body
                self.assertRaises(ProviderError, grounded_brief, CONFIG, {})


class GatewayCommentaryTests(unittest.TestCase):
    @patch("adaptive_crypto.ai_providers.request_json")
    def test_commentary_uses_gateway_responses_endpoint(self, request):
        request.return_value = commentary_response()
        self.assertEqual(ai_request(CONFIG, {"asset": "BTC"}), "signal steady")
        args, kwargs = request.call_args
        self.assertEqual(args, ("POST", "https://api.haimaker.ai/v1/responses"))
        self.assertEqual(kwargs["payload"]["model"], "openai/gpt-5.5-pro")
        self.assertNotIn("tools", kwargs["payload"])

    @patch("adaptive_crypto.ai_providers.request_json")
    def test_check_reaches_gateway_models_endpoint_without_generating(self, request):
        request.return_value = {"object": "list", "data": []}
        result = ai_request(CONFIG, check=True)
        self.assertIn("generation has not been tested", result)
        self.assertEqual(request.call_args.args, ("GET", "https://api.haimaker.ai/v1/models"))
        self.assertNotIn("payload", request.call_args.kwargs)
        request.assert_called_once()

    @patch("adaptive_crypto.ai_providers.request_json")
    def test_check_without_endpoint_verifies_official_model(self, request):
        request.return_value = {"id": "gpt-5.4-mini"}
        result = ai_request({"provider": "openai", "model": "gpt-5.4-mini",
                             "api_key": "fixture-openai-key"}, check=True)
        self.assertIn("generation has not been tested", result)
        self.assertEqual(request.call_args.args, ("GET", "https://api.openai.com/v1/models/gpt-5.4-mini"))


if __name__ == "__main__":
    unittest.main()
