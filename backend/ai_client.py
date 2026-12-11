"""AI client for System Helper — calls an OpenAI-compatible model with tool calling.

Reads configuration from environment variables:
  MODEL_API_KEY    - API key for the local llama.cpp server
  MODEL_BASE_URL   - Base URL shared by both local models
  DEEPSEEK_MODEL   - Preset name for the DeepSeek coder
  QWEN_MODEL       - Preset name for the Qwen coder
  MODEL_NAME       - Whichever local model is active
  MODEL_PROVIDER   - deepseek, qwen, or gemini

Supports OpenAI-style tool calling so the AI can decide which PC repair
tools to execute.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any

from activity import console

def _load_env_file() -> None:
    """Load .env files without overriding variables already set in the shell."""
    paths = [os.path.join(os.path.dirname(__file__), "..", ".env")]
    home = os.environ.get("SYSTEM_HELPER_HOME", "").strip()
    if home:
        paths.append(os.path.join(home, ".env"))
    try:
        from dotenv import load_dotenv
        for path in paths:
            if os.path.isfile(path):
                load_dotenv(path, override=False)
        return
    except ImportError:
        pass
    for path in paths:
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text or text.startswith("#") or "=" not in text:
                    continue
                key, value = text.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


_load_env_file()


DEEPSEEK = "deepseek"
QWEN = "qwen"
GEMINI = "gemini"
# Older configs stored one local model under MODEL_PROVIDER=local.
_LEGACY_LOCAL = "local"


def _providers() -> dict[str, dict[str, Any]]:
    """Both local llama.cpp models and live Gemini. Keys stay in the environment."""
    local_key = os.getenv("MODEL_API_KEY", "")
    local_url = os.getenv("MODEL_BASE_URL", "http://127.0.0.1:8081/v1").rstrip("/")
    deepseek = os.getenv("DEEPSEEK_MODEL", "DeepSeek-Coder-V2-Lite") or "DeepSeek-Coder-V2-Lite"
    qwen = os.getenv("QWEN_MODEL", "Qwen2.5-Coder-14B") or "Qwen2.5-Coder-14B"
    return {
        DEEPSEEK: {
            "id": DEEPSEEK,
            "label": deepseek,
            "kind": "local",
            "api_key": local_key,
            "base_url": local_url,
            "model": deepseek,
            "no_thinking": True,
        },
        QWEN: {
            "id": QWEN,
            "label": qwen,
            "kind": "local",
            "api_key": local_key,
            "base_url": local_url,
            "model": qwen,
            "no_thinking": True,
        },
        GEMINI: {
            "id": GEMINI,
            "label": "Gemini",
            "kind": "live",
            "api_key": os.getenv("GEMINI_API_KEY", ""),
            "base_url": os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/"),
            "model": os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
            "no_thinking": False,
        },
    }


def active_provider() -> str:
    choice = os.getenv("MODEL_PROVIDER", "").strip().lower()
    providers = _providers()
    if choice in providers:
        return choice
    if choice in ("", _LEGACY_LOCAL):
        name = os.getenv("MODEL_NAME", "")
        if name.lower().startswith("deepseek"):
            return DEEPSEEK
        return QWEN
    return QWEN


def model_choices() -> dict[str, Any]:
    """Names and which one is active. The API key is not included."""
    current = active_provider()
    models = []
    for item in _providers().values():
        models.append({
            "id": item["id"],
            "label": item["label"],
            "kind": item["kind"],
            "model": item["model"],
            "active": item["id"] == current,
            "configured": bool(item["api_key"] and item["base_url"] and item["model"]),
        })
    return {"active": current, "models": models}


def select_model(provider: str, persist: bool = True) -> dict[str, Any]:
    """Use DeepSeek, Qwen, or live Gemini for the next agent call."""
    choice = str(provider or "").strip().lower()
    if choice == _LEGACY_LOCAL:
        choice = QWEN
    providers = _providers()
    if choice not in providers:
        raise ValueError("model must be deepseek, qwen, or gemini")
    if not providers[choice]["api_key"]:
        raise ValueError(f"{providers[choice]['label']} is not configured")
    os.environ["MODEL_PROVIDER"] = choice
    if providers[choice]["kind"] == "local":
        os.environ["MODEL_NAME"] = providers[choice]["model"]
    if persist:
        _persist_provider(choice, providers[choice])
    return model_choices()


def _persist_provider(choice: str, item: dict[str, Any]) -> None:
    path = os.path.join(os.path.dirname(__file__), "..", ".env")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        lines = handle.readlines()
    written = False
    name_written = item["kind"] != "local"
    updated = []
    for line in lines:
        if line.strip().startswith("MODEL_PROVIDER="):
            updated.append(f"MODEL_PROVIDER={choice}\n")
            written = True
        elif item["kind"] == "local" and line.strip().startswith("MODEL_NAME="):
            updated.append(f"MODEL_NAME={item['model']}\n")
            name_written = True
        else:
            updated.append(line)
    if updated and not updated[-1].endswith("\n"):
        updated[-1] = updated[-1] + "\n"
    if not written:
        updated.append(f"MODEL_PROVIDER={choice}\n")
    if not name_written:
        updated.append(f"MODEL_NAME={item['model']}\n")
    with open(path, "w", encoding="utf-8") as handle:
        handle.writelines(updated)


@dataclass
class AIConfig:
    api_key: str
    base_url: str
    model: str
    no_thinking: bool = True

    @classmethod
    def from_env(cls) -> "AIConfig":
        item = _providers()[active_provider()]
        return cls(
            api_key=item["api_key"],
            base_url=item["base_url"],
            model=item["model"],
            no_thinking=bool(item["no_thinking"]),
        )


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    call_id: str | None = None


@dataclass
class AIResponse:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)


class AIClient:
    """Thin wrapper over an OpenAI-compatible chat/completions API."""

    def __init__(self, config: AIConfig | None = None):
        self.config = config or AIConfig.from_env()
        import requests  # imported here so missing package fails with clear message
        self._requests = requests
        # Local Qwen spends its answer budget thinking and returns empty content.
        # Live Gemini does not use that field.
        if os.getenv("MODEL_NO_THINKING"):
            self._no_thinking = os.getenv("MODEL_NO_THINKING", "true").lower() == "true"
        else:
            self._no_thinking = self.config.no_thinking

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

    def chat(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.3,
        max_tokens: int = 1200,
        timeout: float = 180,
    ) -> AIResponse:
        """Send a chat request and return text + optional tool calls."""
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if self._no_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        url = f"{self.config.base_url}/chat/completions"
        console(
            "AI",
            f"request model={self.config.model} url={url} messages={len(messages)} tools={len(tools or [])} max_tokens={max_tokens}",
        )
        response = self._post(url, payload, timeout)
        if response.status_code == 400 and self._no_thinking:
            # The provider does not know chat_template_kwargs. Remember that
            # and retry once without it.
            console("AI", f"response status=400 from {url}; retrying without chat_template_kwargs")
            self._no_thinking = False
            payload.pop("chat_template_kwargs", None)
            response = self._post(url, payload, timeout)
        if response.status_code >= 400:
            console("AI", f"response error status={response.status_code} url={url} body={response.text[:800]!r}")
        response.raise_for_status()
        data = response.json()

        choice = data["choices"][0]
        message = choice.get("message", {})
        text = message.get("content", "") or ""
        used_reasoning = False
        if not text.strip():
            # Some servers put the whole answer in reasoning_content when the
            # content budget is exhausted. Use it so a JSON block is still found.
            text = message.get("reasoning_content", "") or message.get("reasoning", "") or ""
            used_reasoning = bool(text.strip())

        tool_calls: list[ToolCall] = []
        for call in message.get("tool_calls", []) or []:
            function = call.get("function", {})
            name = function.get("name", "")
            arguments_raw = function.get("arguments", "{}")
            try:
                arguments = json.loads(arguments_raw) if isinstance(arguments_raw, str) else arguments_raw
            except json.JSONDecodeError:
                arguments = {}
            tool_calls.append(ToolCall(name=name, arguments=arguments, call_id=call.get("id")))

        console(
            "AI",
            f"response status={response.status_code} model={self.config.model} url={url} "
            f"from_reasoning={used_reasoning} text={text!r}",
        )
        if tool_calls:
            for call in tool_calls:
                console("AI", f"response tool_call name={call.name} args={call.arguments}")
        else:
            console("AI", f"response had no tool calls model={self.config.model}")
        return AIResponse(text=text, tool_calls=tool_calls)

    def _post(self, url: str, payload: dict[str, Any], timeout: float):
        """Send one request. Stop returns here instead of waiting out the model timeout."""
        from runs import TaskStopped, cancelled

        if cancelled():
            raise TaskStopped()
        box: dict[str, Any] = {}

        def send() -> None:
            try:
                box["response"] = self._requests.post(
                    url,
                    headers=self._headers(),
                    json=payload,
                    timeout=(10, timeout),
                )
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc

        worker = threading.Thread(target=send, daemon=True)
        worker.start()
        while worker.is_alive():
            if cancelled():
                raise TaskStopped()
            worker.join(0.05)
        if cancelled():
            raise TaskStopped()
        if "error" in box:
            raise box["error"]
        return box["response"]

    def is_configured(self) -> bool:
        return bool(self.config.api_key) and self.is_enabled()

    def is_enabled(self) -> bool:
        """AI is only used when AI_ENABLED=true is set in environment."""
        return os.getenv("AI_ENABLED", "false").lower() == "true"
