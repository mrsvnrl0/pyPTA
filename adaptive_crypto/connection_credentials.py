"""Encrypted local AI and Telegram configuration, with environment compatibility."""
from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
import re
import tempfile
import threading
from typing import Any
from urllib.parse import urlsplit

from .core import DataError
from .deribit_settings import protect_credentials
from .ai_prompts import DEFAULT_MARKET_PROMPT, effective_prompt, validate_prompt


@dataclass(frozen=True)
class ProviderSpec:
    """Static provider capabilities; endpoint policy is required, optional or none."""
    label: str
    web_search: bool
    endpoint: str


PROVIDER_SPECS = {
    "openai": ProviderSpec("OpenAI", True, "optional"),
    "gemini": ProviderSpec("Google Gemini", True, "none"),
    "deepseek": ProviderSpec("DeepSeek", True, "none"),
    "custom": ProviderSpec("Custom (OpenAI-compatible)", False, "required"),
}
PROVIDERS = {name: spec.label for name, spec in PROVIDER_SPECS.items()}
DEFAULT_MODELS = {"deepseek": "deepseek-flash"}


def secret(value: Any, label: str, *, required: bool = True) -> str:
    if not isinstance(value, str):
        raise DataError(f"Enter {label} as text.")
    value = value.strip()
    if (required and not value) or len(value) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise DataError(f"Enter a valid {label} without spaces.")
    return value


_secret_field = secret


def model_id(value: Any, provider: str) -> str:
    if not isinstance(value, str):
        raise DataError("Enter a model ID.")
    value = value.strip()
    if provider == "gemini":
        value = value.removeprefix("models/")
    # Gateways such as haimaker name models vendor/name, so a slash is allowed.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,199}", value):
        raise DataError("Enter a valid text model ID from your provider account.")
    return value


def custom_endpoint_url(value: Any, *, required: bool = True) -> str:
    """Base URL for OpenAI-compatible requests; blank keeps a saved endpoint."""
    if not isinstance(value, str):
        raise DataError("Enter the endpoint URL as text.")
    value = value.strip().rstrip("/")
    if not value:
        if required:
            raise DataError("Enter the OpenAI-compatible endpoint base URL.")
        return ""
    if len(value) > 2048 or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise DataError("Enter a valid endpoint URL without spaces.")
    parts = urlsplit(value)
    host = parts.hostname
    if not host or parts.username or parts.password or parts.fragment:
        raise DataError("Enter a valid endpoint URL.")
    if parts.scheme.lower() not in {"http", "https"}:
        raise DataError("The endpoint URL must start with https:// (or http:// for a local gateway).")
    # Plain HTTP is acceptable only for loopback gateways; never for remote hosts.
    if parts.scheme.lower() == "http" and not (host == "localhost" or host == "::1" or host.startswith("127.")):
        raise DataError("Use https:// for remote endpoints; plain http:// is allowed only for a local gateway.")
    return value


def webhook_url(value: Any, *, required: bool = True) -> str:
    """Webhook endpoint URL; https required except for plain http:// loopback endpoints."""
    if not isinstance(value, str):
        raise DataError("Enter the webhook URL as text.")
    value = value.strip()
    if not value:
        if required:
            raise DataError("Enter the webhook URL.")
        return ""
    if len(value) > 2048 or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise DataError("Enter a valid webhook URL without spaces.")
    parts = urlsplit(value)
    host = parts.hostname
    if not host or parts.username or parts.password or parts.fragment:
        raise DataError("Enter a valid webhook URL.")
    if parts.scheme.lower() not in {"http", "https"}:
        raise DataError("The webhook URL must start with https:// (or http:// for a local endpoint).")
    if parts.scheme.lower() == "http" and not (host == "localhost" or host == "::1" or host.startswith("127.")):
        raise DataError("Use https:// for remote webhooks; plain http:// is allowed only for a local endpoint.")
    return value


def validate_telegram(token: Any, chat: Any) -> tuple[str, str]:
    token, chat = secret(token, "Telegram bot token"), secret(chat, "Telegram chat ID")
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)?", token):
        raise DataError("Enter a valid Telegram bot token.")
    if not re.fullmatch(r"-?[0-9]+|@[A-Za-z0-9_]{5,}", chat):
        raise DataError("Enter a numeric Telegram chat ID or an @channel username.")
    return token, chat


def environment_ai(environ: Mapping[str, str]) -> dict[str, Any]:
    provider = (environ.get("AI_PROVIDER") or "openai").strip().lower()
    profiles = {}
    for name, prefix in (("openai", "OPENAI"), ("gemini", "GEMINI"), ("deepseek", "DEEPSEEK"),
                         ("custom", "CUSTOM")):
        key = (environ.get(prefix+"_API_KEY") or "").strip()
        model = (environ.get(prefix+"_MODEL") or "").strip()
        profile = {"api_key": key, "model": model or (DEFAULT_MODELS.get(name, "") if key else "")}
        if name == "custom":
            profile["base_url"] = (environ.get("CUSTOM_BASE_URL") or "").strip()
        elif name == "openai" and environ.get("OPENAI_BASE_URL"):
            profile["base_url"] = environ["OPENAI_BASE_URL"].strip()
        profiles[name] = profile
    return {"enabled": True, "provider": provider, "profiles": profiles}


class ConnectionCredentials:
    def __init__(self, directory: str | Path, *, environment: Mapping[str, str] | None = None,
                 protector: Callable[..., bytes] | None = None) -> None:
        self.directory = Path(directory)
        self.environment = os.environ if environment is None else environment
        self.protector = protector or protect_credentials
        self.lock = threading.RLock()

    def path(self, kind: str) -> Path:
        if kind not in {"ai", "telegram", "webhook"}:
            raise DataError("Unknown connection.")
        return self.directory/(kind+"-credentials.dat")

    def _load(self, kind: str) -> tuple[dict[str, Any], str]:
        try:
            with self.path(kind).open("rb") as stream:
                encrypted = stream.read(65537)
        except FileNotFoundError:
            if kind == "ai":
                return environment_ai(self.environment), "environment"
            if kind == "telegram":
                token = (self.environment.get("TELEGRAM_BOT_TOKEN") or "").strip()
                chat = (self.environment.get("TELEGRAM_CHAT_ID") or "").strip()
                source = "environment"
                if not token and not chat:
                    from .project_keys import read_project_key
                    token = read_project_key(self.directory, "TELEGRAM_BOT_TOKEN.md")
                    chat = read_project_key(self.directory, "TELEGRAM_CHAT_ID.md")
                    source = "project keys" if token or chat else "environment"
                return {"enabled": True, "bot_token": token, "chat_id": chat}, source
            url = (self.environment.get("WEBHOOK_URL") or "").strip()
            webhook_secret = (self.environment.get("WEBHOOK_SECRET") or "").strip()
            return {"enabled": True, "url": url, "secret": webhook_secret}, "environment"
        except OSError:
            raise DataError("Saved connection cannot be read. Check access to the settings folder.") from None
        try:
            if not encrypted or len(encrypted) > 65536:
                raise ValueError()
            doc = json.loads(self.protector(encrypted, True))
            if type(doc.get("version")) is not int or doc["version"] != 1 or type(doc.get("enabled")) is not bool:
                raise ValueError()
            if kind == "ai":
                if set(doc) != {"version", "enabled", "provider", "profiles"} or doc["provider"] not in PROVIDERS:
                    raise ValueError()
                if not isinstance(doc["profiles"], dict) or set(doc["profiles"])-set(PROVIDERS):
                    raise ValueError()
                for provider, profile in doc["profiles"].items():
                    if not isinstance(profile, dict) or not {"api_key", "model"}.issubset(profile) or set(profile)-{"api_key", "model", "prompt", "base_url"}:
                        raise ValueError()
                    endpoint_policy = PROVIDER_SPECS[provider].endpoint
                    if endpoint_policy == "required":
                        custom_endpoint_url(profile.get("base_url"))
                    elif endpoint_policy == "optional" and profile.get("base_url"):
                        # Optional Responses API gateway; blank keeps official OpenAI.
                        custom_endpoint_url(profile["base_url"])
                    secret(profile["api_key"], "API key")
                    model_id(profile["model"], provider)
                    if "prompt" in profile:
                        validate_prompt(profile["prompt"])
            elif kind == "webhook":
                if set(doc) - {"version", "enabled", "url", "secret"} or "url" not in doc or not isinstance(doc["url"], str):
                    raise ValueError()
                webhook_secret = doc.get("secret", "")
                if not isinstance(webhook_secret, str):
                    raise ValueError()
                if doc["enabled"] or doc["url"] or webhook_secret:
                    webhook_url(doc["url"])
                    _secret_field(webhook_secret, "webhook secret", required=False)
                doc["secret"] = webhook_secret
            else:
                if set(doc) != {"version", "enabled", "bot_token", "chat_id"}:
                    raise ValueError()
                if doc["enabled"] or doc["bot_token"] or doc["chat_id"]:
                    validate_telegram(doc["bot_token"], doc["chat_id"])
            doc.pop("version")
            return doc, "saved"
        except Exception:
            raise DataError("Saved connection cannot be unlocked. Re-enter its complete credentials to replace it.") from None

    def read(self, kind: str) -> dict[str, Any] | None:
        with self.lock:
            doc, _ = self._load(kind)
            if not doc["enabled"]:
                return None
            if kind == "ai":
                provider = doc["provider"]
                if provider not in PROVIDERS:
                    raise DataError("Choose OpenAI, Google Gemini, DeepSeek or Custom as the AI provider.")
                profile = doc["profiles"].get(provider, {})
                key, model = profile.get("api_key", ""), profile.get("model", "")
                if not key and not model:
                    return None
                if not key or not model:
                    raise DataError("AI connection is incomplete. Save both the API key and model.")
                config = {"provider": provider, "api_key": secret(key, "AI API key"), "model": model_id(model, provider),
                          "prompt": effective_prompt(profile.get("prompt"))}
                endpoint_policy = PROVIDER_SPECS[provider].endpoint
                if endpoint_policy == "required":
                    config["base_url"] = custom_endpoint_url(profile.get("base_url"))
                elif endpoint_policy == "optional" and profile.get("base_url"):
                    config["base_url"] = custom_endpoint_url(profile["base_url"])
                return config
            if kind == "webhook":
                url = doc["url"]
                if not url:
                    return None
                url = webhook_url(url)
                webhook_secret = doc.get("secret", "")
                webhook_secret = _secret_field(webhook_secret, "webhook secret", required=False) if webhook_secret else ""
                return {"url": url, "secret": webhook_secret}
            token, chat = doc["bot_token"], doc["chat_id"]
            if not token and not chat:
                return None
            token, chat = validate_telegram(token, chat)
            return {"bot_token": token, "chat_id": chat}

    def status(self, kind: str) -> dict[str, Any]:
        with self.lock:
            try:
                doc, source = self._load(kind)
                error = None
                try:
                    configured = self.read(kind) is not None
                except DataError as exc:
                    configured, error = False, str(exc)
                result = {"configured": configured, "enabled": doc["enabled"], "source": source, "error": error}
                if kind == "ai":
                    result.update(provider=doc["provider"] if doc["provider"] in PROVIDERS else "openai",
                                  default_prompt=DEFAULT_MARKET_PROMPT,
                                  profiles={p: {"has_key": bool(doc["profiles"].get(p, {}).get("api_key")),
                                                "model": doc["profiles"].get(p, {}).get("model", ""),
                                                "prompt": effective_prompt(doc["profiles"].get(p, {}).get("prompt")),
                                                **({"base_url": doc["profiles"].get(p, {}).get("base_url", "")} if PROVIDER_SPECS[p].endpoint != "none" else {})}
                                            for p in PROVIDERS})
                elif kind == "webhook":
                    result.update(has_url=bool(doc["url"]), has_secret=bool(doc.get("secret")))
                else:
                    result.update(has_token=bool(doc["bot_token"]), has_chat=bool(doc["chat_id"]))
                return result
            except DataError as exc:
                return {"configured": False, "enabled": False, "source": "error", "error": str(exc),
                        **({"default_prompt": DEFAULT_MARKET_PROMPT} if kind == "ai" else {})}

    def _write(self, kind: str, doc: Mapping[str, Any]) -> None:
        temporary = None
        try:
            plaintext = json.dumps({"version": 1, **doc}, allow_nan=False, ensure_ascii=False).encode("utf-8")
            if len(plaintext) > 65536:
                raise ValueError("Connection configuration is too large")
            encrypted = self.protector(plaintext)
            if not encrypted or len(encrypted) > 65536:
                raise ValueError("Encrypted connection configuration is too large")
            self.directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".connection-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path(kind))
        except Exception:
            raise DataError("Connection could not be saved securely. Check access to the settings folder and Windows credential protection.") from None
        finally:
            if temporary:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def save_ai(self, provider: str, model: str, api_key: str = "", prompt: str | None = None,
                base_url: str = "") -> None:
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise DataError("Choose OpenAI, Google Gemini, DeepSeek or Custom as the AI provider.")
        model, api_key = model_id(model, provider), secret(api_key, "AI API key", required=False)
        if prompt is not None:
            prompt = validate_prompt(prompt)
        with self.lock:
            try:
                doc, _ = self._load("ai")
            except DataError:
                if not api_key:
                    raise
                doc = {"profiles": {}}
            profiles = copy.deepcopy(doc["profiles"])
            key = api_key or profiles.get(provider, {}).get("api_key", "")
            key = secret(key, "AI API key")
            # A blank endpoint keeps the saved one where it is required; for an
            # optional gateway a blank endpoint clears back to the official API.
            endpoint = base_url.strip() if isinstance(base_url, str) else ""
            policy = PROVIDER_SPECS[provider].endpoint
            if policy == "required":
                if not endpoint:
                    endpoint = profiles.get(provider, {}).get("base_url", "")
                endpoint = custom_endpoint_url(endpoint)
            elif policy == "optional":
                # Optional Responses API gateway; blank clears back to official.
                endpoint = custom_endpoint_url(endpoint, required=False)
            else:
                endpoint = ""
            # Do not persist incomplete environment profiles for other providers.
            profiles = {p: v for p, v in profiles.items()
                        if p in PROVIDERS and v.get("api_key") and v.get("model")
                        and (PROVIDER_SPECS[p].endpoint != "required" or v.get("base_url"))}
            for p, profile in profiles.items():
                profile["model"] = model_id(profile["model"], p)
                profile["api_key"] = secret(profile["api_key"], "AI API key")
                endpoint_policy = PROVIDER_SPECS[p].endpoint
                if endpoint_policy == "required":
                    profile["base_url"] = custom_endpoint_url(profile.get("base_url"))
                elif endpoint_policy == "optional" and profile.get("base_url"):
                    profile["base_url"] = custom_endpoint_url(profile["base_url"])
                elif "base_url" in profile:
                    del profile["base_url"]
            previous_prompt = profiles.get(provider, {}).get("prompt")
            profiles[provider] = {"api_key": key, "model": model}
            if policy == "required" or (policy == "optional" and endpoint):
                profiles[provider]["base_url"] = endpoint
            chosen_prompt = previous_prompt if prompt is None else prompt
            if chosen_prompt:
                profiles[provider]["prompt"] = validate_prompt(chosen_prompt)
            self._write("ai", {"enabled": True, "provider": provider, "profiles": profiles})

    def save_telegram(self, bot_token: str = "", chat_id: str = "") -> None:
        token, chat = secret(bot_token, "bot token", required=False), secret(chat_id, "chat ID", required=False)
        with self.lock:
            if not token or not chat:
                previous, _ = self._load("telegram")
                token, chat = token or previous["bot_token"], chat or previous["chat_id"]
            token, chat = validate_telegram(token, chat)
            self._write("telegram", {"enabled": True, "bot_token": token, "chat_id": chat})

    def save_webhook(self, url: str = "", secret: str = "") -> None:
        url = webhook_url(url)
        raw_secret = "" if secret is None else secret
        raw_secret = _secret_field(raw_secret, "webhook secret", required=False)
        with self.lock:
            self._write("webhook", {"enabled": True, "url": url, "secret": raw_secret})

    def disable(self, kind: str) -> None:
        with self.lock:
            # An explicit off marker also disables environment fallback after restart.
            empty = ({"enabled": False, "provider": "openai", "profiles": {}} if kind == "ai" else
                     {"enabled": False, "url": "", "secret": ""} if kind == "webhook" else
                     {"enabled": False, "bot_token": "", "chat_id": ""})
            try:
                doc, _ = self._load(kind)
                if kind == "ai":
                    if doc["provider"] not in PROVIDERS:
                        doc["provider"] = "openai"
                    profiles = {}
                    for provider, profile in doc["profiles"].items():
                        if profile.get("api_key") and profile.get("model") and (
                                PROVIDER_SPECS[provider].endpoint != "required" or profile.get("base_url")):
                            row = {"api_key": secret(profile["api_key"], "API key"),
                                   "model": model_id(profile["model"], provider)}
                            endpoint_policy = PROVIDER_SPECS[provider].endpoint
                            if endpoint_policy == "required":
                                row["base_url"] = custom_endpoint_url(profile["base_url"])
                            elif endpoint_policy == "optional" and profile.get("base_url"):
                                row["base_url"] = custom_endpoint_url(profile["base_url"])
                            profiles[provider] = row
                            if profile.get("prompt"):
                                profiles[provider]["prompt"] = validate_prompt(profile["prompt"])
                    doc["profiles"] = profiles
                elif kind == "telegram" and (doc["bot_token"] or doc["chat_id"]):
                    validate_telegram(doc["bot_token"], doc["chat_id"])
                elif kind == "webhook" and (doc["url"] or doc.get("secret")):
                    webhook_url(doc["url"])
                    _secret_field(doc.get("secret", ""), "webhook secret", required=False)
            except DataError:
                doc = empty
            self._write(kind, {**doc, "enabled": False})
