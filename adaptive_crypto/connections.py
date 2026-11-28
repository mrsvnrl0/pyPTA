"""Live credential selection and secret-free status shared by every notification worker."""
from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from .ai_providers import ProviderError, ai_request, check_telegram, check_webhook
from .connection_credentials import PROVIDER_SPECS, ConnectionCredentials
from .core import DataError


class Connections:
    def __init__(self, directory: str | Path, *, credentials: ConnectionCredentials | None = None) -> None:
        self.credentials = credentials or ConnectionCredentials(directory)
        self.locks = {kind: threading.RLock() for kind in ("ai", "telegram", "webhook")}
        self.state_lock = threading.Lock()
        self.observations = {kind: {} for kind in self.locks}

    def status(self, kind: str) -> dict[str, Any]:
        metadata = self.credentials.status(kind)
        with self.state_lock:
            observed = dict(self.observations[kind])
        state = ("error" if metadata["error"] else "off" if not metadata["enabled"] else
                 "configured" if metadata["configured"] else "not_configured")
        if metadata["configured"]:
            state = observed.get("state", state)
        return {**metadata, "state": state, "last_success_ms": observed.get("last_success_ms"),
                "last_check_ms": observed.get("last_check_ms"),
                "error": metadata["error"] or observed.get("error"), "detail": observed.get("detail")}

    def ai_configuration(self) -> dict[str, Any]:
        status = self.credentials.status("ai")
        provider = status.get("provider", "openai")
        profile = status.get("profiles", {}).get(provider, {})
        missing = (["connection settings"] if status["error"] else ["enabled connection"] if not status["enabled"] else
                   (["API key"] if not profile.get("has_key") else [])+(["model"] if not profile.get("model") else [])
                   + (["endpoint URL"] if PROVIDER_SPECS[provider].endpoint == "required"
                      and not profile.get("base_url") else []))
        return {"ready": status["configured"], "status": "ready" if status["configured"] else "off",
                "missing": missing, "model": profile.get("model") or None, "provider": provider}

    def change(self, kind: str, values: Mapping[str, Any] | None = None, *, disable: bool = False) -> None:
        # A delivery admitted with old credentials finishes before replacement.
        # No market/runtime lock is held while waiting for that bounded request.
        with self.locks[kind]:
            if disable:
                self.credentials.disable(kind)
            elif kind == "ai":
                self.credentials.save_ai(**dict(values or {}))
            elif kind == "webhook":
                self.credentials.save_webhook(**dict(values or {}))
            else:
                self.credentials.save_telegram(**dict(values or {}))
            with self.state_lock:
                self.observations[kind] = {}

    def check(self, kind: str) -> dict[str, Any]:
        with self.locks[kind]:
            try:
                config = self.credentials.read(kind)
                if config is None:
                    raise DataError("Save an enabled connection before checking it.")
                if kind == "ai":
                    detail = ai_request(config, check=True)
                elif kind == "webhook":
                    detail = check_webhook(config)
                else:
                    detail = check_telegram(config)
                result = {"state": "verified", "detail": detail, "error": None}
            except (DataError, ProviderError) as exc:
                result = {"state": "error", "error": str(exc), "detail": None}
            except Exception:
                result = {"state": "error", "error": "Connection check failed. Check the saved settings and try again.", "detail": None}
            with self.state_lock:
                self.observations[kind].update(result, last_check_ms=int(time.time()*1000))
        return self.status(kind)

    def dispatch(self, store: Any, kind: str, now: int | None = None) -> bool:
        from .notifications import _dispatch_once, telegram_send, ai_comment, webhook_send
        gate = getattr(store, "activity_gate", None)
        # Activity admission precedes the connection lock, matching route order.
        with gate.activity() if gate else nullcontext():
            with self.locks[kind]:
                try:
                    config = self.credentials.read(kind)
                except DataError:
                    return False
                if config is None:
                    return False
                def send(event):
                    if kind == "ai":
                        result = ai_comment(event, config=config)
                    elif kind == "webhook":
                        result = webhook_send(event, config=config)
                    else:
                        result = telegram_send(event, config=config)
                    with self.state_lock:
                        if result["status"] in {"sent", "done"}:
                            self.observations[kind].update(state="working", error=None, detail="Latest delivery completed.",
                                                           last_success_ms=int(time.time()*1000))
                        else:
                            self.observations[kind].update(state="error", error=result.get("error"), detail=None)
                    return result
                return _dispatch_once(store, kind, send, now)