"""OpenAI-compatible fallback client and agent backend (for FreeLLMAPI / Groq / OpenRouter)."""

import asyncio
import base64
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def _normalize_base_url(base_url: str) -> str:
    return base_url.strip().rstrip("/")


def _extract_json_object(raw: str) -> dict[str, Any]:
    cleaned = raw.strip()
    if "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 2:
            cleaned = parts[1].strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object in completion response.")
    return data


def _to_openai_tools(declarations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": decl["name"],
                "description": decl.get("description", ""),
                "parameters": decl.get("parameters", {"type": "object", "properties": {}}),
            },
        }
        for decl in declarations
    ]


class OpenAICompatClient:
    """Async/sync HTTP client targeting OpenAI-compatible `/chat/completions` gateways."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "auto",
        timeout_seconds: float = 45.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = _normalize_base_url(base_url)
        self._api_key = api_key.strip()
        self._model = model.strip() or "auto"
        self._timeout = timeout_seconds
        self._transport = transport

    @property
    def model(self) -> str:
        return self._model

    async def chat_completions(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(
            timeout=self._timeout,
            transport=self._transport,
        ) as client:
            resp = await client.post(
                f"{self._base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("Gateway returned non-object JSON payload.")
            return data

    async def complete_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        temperature: float = 0.4,
    ) -> str:
        messages: list[dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        data = await self.chat_completions(messages=messages, temperature=temperature)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI-compatible gateway returned no choices.")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if not content:
            raise RuntimeError("OpenAI-compatible gateway returned empty content.")
        return str(content).strip()

    async def complete_json(self, prompt: str) -> dict[str, Any]:
        raw = await self.complete_text(prompt, temperature=0.2)
        return _extract_json_object(raw)

    async def generate_image(
        self,
        prompt: str,
        *,
        size: str = "1024x1024",
        model: str = "auto",
    ) -> bytes:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": size,
        }
        async with httpx.AsyncClient(
            timeout=max(self._timeout, 60.0),
            transport=self._transport,
        ) as client:
            resp = await client.post(
                f"{self._base_url}/images/generations",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get("data") or []
            if not items:
                raise RuntimeError("OpenAI-compatible image gateway returned no data.")
            first = items[0]
            b64 = first.get("b64_json")
            if b64:
                return base64.b64decode(b64)
            url = first.get("url")
            if url:
                img_resp = await client.get(str(url))
                img_resp.raise_for_status()
                return img_resp.content
            raise RuntimeError("OpenAI-compatible image response lacked b64_json and url.")


class OpenAICompatAgentBackend:
    """Messenger agent backend using an OpenAI-compatible gateway (e.g. FreeLLMAPI) with tools."""

    def __init__(
        self,
        *,
        client: OpenAICompatClient,
        instructions_loader: Callable[[str], str],
        tool_declarations_builder: Callable[[], list[dict[str, Any]]],
        launch_mode: str = "prelaunch",
        mode_resolver: Callable[[], str] | None = None,
    ) -> None:
        self._client = client
        self._instructions_loader = instructions_loader
        self._tool_declarations_builder = tool_declarations_builder
        self._launch_mode = launch_mode
        self._mode_resolver = mode_resolver

    async def generate_turn(
        self,
        *,
        user_message: str,
        history: list[dict[str, str]],
        previous_interaction_id: str | None,
        toolkit: Any,
    ) -> tuple[Any, str | None]:
        from app.schemas.order import AgentTurnOutput

        mode = self._mode_resolver() if self._mode_resolver else self._launch_mode
        system_prompt = self._instructions_loader(mode)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for item in history[-8:]:
            role = "assistant" if item.get("role") in {"assistant", "model"} else "user"
            text = str(item.get("text", "")).strip()
            if text:
                messages.append({"role": role, "content": text})
        messages.append({"role": "user", "content": user_message})

        tools = _to_openai_tools(self._tool_declarations_builder())
        reply_text = ""

        for _ in range(5):
            data = await self._client.chat_completions(messages=messages, tools=tools)
            choices = data.get("choices") or []
            if not choices:
                break
            msg = choices[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply_text = str(msg.get("content") or "").strip()
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                tc_id = str(tc.get("id") or "call_0")
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                if isinstance(raw_args, str):
                    try:
                        args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        args = {}
                elif isinstance(raw_args, dict):
                    args = raw_args
                else:
                    args = {}
                result = await toolkit.execute(name, args)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        if not reply_text:
            reply_text = (
                "দুঃখিত, এই মুহূর্তে উত্তর তৈরি করতে সমস্যা হচ্ছে। "
                "অনুগ্রহ করে +880 1764-764129 নম্বরে যোগাযোগ করুন।"
            )
        handoff = toolkit.handoff_reason is not None
        output = AgentTurnOutput(
            reply_text=reply_text,
            intent="human_handoff" if handoff else "retail_inquiry",
            requires_human_handoff=handoff,
            handoff_reason=toolkit.handoff_reason,
            confirmed_order_ids=list(toolkit.confirmed_order_ids),
            session_status="HUMAN_HANDOFF" if handoff else "BROWSING",
            tool_calls_executed=list(toolkit.executed_tools),
        )
        return output, None


class FallbackAgentBackend:
    """Tries primary backend first and falls back transparently to secondary backend on errors."""

    def __init__(self, *, primary: Any, fallback: Any) -> None:
        self._primary = primary
        self._fallback = fallback

    async def generate_turn(
        self,
        *,
        user_message: str,
        history: list[dict[str, str]],
        previous_interaction_id: str | None,
        toolkit: Any,
    ) -> tuple[Any, str | None]:
        try:
            return await self._primary.generate_turn(
                user_message=user_message,
                history=history,
                previous_interaction_id=previous_interaction_id,
                toolkit=toolkit,
            )
        except Exception as exc:
            logger.warning("Primary LLM backend failed (%s); switching to fallback gateway.", exc)
            return await self._fallback.generate_turn(
                user_message=user_message,
                history=history,
                previous_interaction_id=previous_interaction_id,
                toolkit=toolkit,
            )


def run_coro_sync(coro_fn: Callable[[], Any]) -> Any:
    """Run an async coroutine cleanly from a sync thread."""
    return asyncio.run(coro_fn())
