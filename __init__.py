from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.components import assist_pipeline
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

_LOGGER = logging.getLogger(__name__)

DOMAIN = "voice_assistant_announcement"
NON_ASCII_RE = re.compile(r"[^\x00-\x7F]")

DEFAULT_PROMPT = (
    "Say the following message in your own words and style. '{message}.'"
)
DEFAULT_NOTIFY_TARGETS = []
DEFAULT_FALLBACK_TTS = ""

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("message"): cv.string,
        vol.Optional("assistant", default=""): vol.Any(None, cv.string),
        vol.Required("media_players"): vol.All(cv.ensure_list, [cv.entity_id]),
        vol.Optional("volume_level", default=0.7): vol.All(
            vol.Coerce(float), vol.Range(min=0.0, max=1.0)
        ),
        vol.Optional("rewrite_with_assistant", default=True): cv.boolean,
        vol.Optional("rewrite_prompt_template", default=DEFAULT_PROMPT): cv.string,
        vol.Optional("send_notification", default=False): cv.boolean,
        vol.Optional("notify_targets", default=DEFAULT_NOTIFY_TARGETS): vol.All(
            cv.ensure_list, [cv.string]
        ),
        vol.Optional("fallback_tts_entity", default=DEFAULT_FALLBACK_TTS): cv.entity_id,
        vol.Optional("response_message_variable", default=""): vol.Any(None, cv.string),
    }
)


def _clean_ascii(text: str) -> str:
    """Strip non-ASCII characters and normalize whitespace."""
    return NON_ASCII_RE.sub("", text).strip()


def _field(item: Any, *names: str) -> Any:
    """Read a field from an object attribute or mapping across possible names."""
    for name in names:
        if isinstance(item, dict) and name in item:
            val = item[name]
            if val is not None:
                return val
        val = getattr(item, name, None)
        if val is not None:
            return val
    return None


async def _async_get_pipelines(hass: HomeAssistant) -> list[Any]:
    """Retrieve all Assist pipelines."""
    pipelines: list[Any] = []

    if hasattr(assist_pipeline, "async_get_pipelines"):
        try:
            pipelines.extend(list(assist_pipeline.async_get_pipelines(hass)))
        except Exception as err:
            _LOGGER.debug("async_get_pipelines failed: %s", err)

    data = hass.data.get(assist_pipeline.DATA_CONFIG)
    if data is not None:
        store = getattr(data, "pipeline_store", None)
        if store is not None:
            data_dict = getattr(store, "data", None)
            if isinstance(data_dict, dict):
                pipelines.extend(list(data_dict.values()))
            elif hasattr(store, "async_list"):
                try:
                    res = store.async_list()
                    pipelines.extend(list(await res if hasattr(res, "__await__") else res))
                except Exception as err:
                    _LOGGER.debug("pipeline_store.async_list failed: %s", err)

        raw = getattr(data, "pipelines", None)
        if isinstance(raw, dict):
            pipelines.extend(list(raw.values()))
        elif isinstance(raw, (list, tuple)):
            pipelines.extend(list(raw))

    seen: set[str] = set()
    unique: list[Any] = []
    for p in pipelines:
        pid = str(_field(p, "id") or id(p))
        if pid not in seen:
            seen.add(pid)
            unique.append(p)
    return unique


async def _async_find_pipeline(hass: HomeAssistant, assistant_ref: str | None) -> Any | None:
    """Resolve Preferred pipeline (when blank/'preferred') or match by ID/name/conversation_engine."""
    ref = (assistant_ref or "").strip()
    is_preferred = ref == "" or ref.lower() == "preferred"

    # 1. Native HA helper: async_get_pipeline(hass, None) returns the Preferred pipeline directly
    if hasattr(assist_pipeline, "async_get_pipeline"):
        try:
            pipeline = assist_pipeline.async_get_pipeline(
                hass, None if is_preferred else ref
            )
            if pipeline is not None:
                return pipeline
        except Exception as err:
            _LOGGER.debug("assist_pipeline.async_get_pipeline failed: %s", err)

    pipelines = await _async_get_pipelines(hass)
    if not pipelines:
        return None

    # 2. Preferred fallback via pipeline_store.preferred_item
    if is_preferred:
        data = hass.data.get(assist_pipeline.DATA_CONFIG)
        store = getattr(data, "pipeline_store", None) if data is not None else None
        pref_id = getattr(store, "preferred_item", None) if store is not None else None
        if pref_id:
            pref_lower = str(pref_id).strip().lower()
            for pipeline in pipelines:
                if str(_field(pipeline, "id") or "").strip().lower() == pref_lower:
                    return pipeline
        return None

    # 3. Explicit match by ID, name, or conversation_engine
    ref_lower = ref.lower()
    for pipeline in pipelines:
        pid = str(_field(pipeline, "id") or "").strip().lower()
        name = str(_field(pipeline, "name") or "").strip().lower()
        conv_engine = str(
            _field(pipeline, "conversation_engine", "conversation_entity") or ""
        ).strip().lower()
        if ref_lower in (pid, name, conv_engine):
            return pipeline

    return None


def _extract_rewritten_text(response: Any) -> str | None:
    """Extract plain speech text; return None if missing or JSON-formatted."""
    if not isinstance(response, dict):
        return None
    speech = (
        response.get("response", {})
        .get("speech", {})
        .get("plain", {})
        .get("speech")
    )
    if not isinstance(speech, str):
        return None
    text = speech.strip()
    if not text:
        return None
    if text[0] in ("{", "["):
        return None
    return text

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the voice_assistant_announcement.speak action."""

    async def handle_speak(call: ServiceCall) -> ServiceResponse:
        raw_message: str = call.data["message"]
        if not raw_message or not raw_message.strip():
            return {"response_message": ""}

        assistant_raw = call.data.get("assistant")
        assistant_ref = "" if assistant_raw is None else str(assistant_raw).strip()
        is_preferred = assistant_ref == "" or assistant_ref.lower() == "preferred"

        media_players: list[str] = call.data["media_players"]
        volume_level: float = call.data["volume_level"]
        rewrite_enabled: bool = call.data["rewrite_with_assistant"]
        prompt_template: str = call.data["rewrite_prompt_template"]
        send_notification: bool = call.data["send_notification"]
        notify_targets: list[str] = call.data["notify_targets"]
        fallback_tts_entity: str = call.data["fallback_tts_entity"]
        response_var_name: str = str(call.data.get("response_message_variable") or "").strip()

        clean_text = _clean_ascii(raw_message)
        if not clean_text:
            clean_text = "Honey, you didn't define a message."

        pipeline = await _async_find_pipeline(
            hass, None if is_preferred else assistant_ref
        )
        if pipeline is None:
            raise ServiceValidationError(
                f"No Voice Assistant pipeline found for '{'Preferred' if is_preferred else assistant_ref}'."
            )

        conv_engine: str | None = (
            str(_field(pipeline, "conversation_engine", "conversation_entity") or "").strip() or None
        )
        tts_entity: str = (
            str(_field(pipeline, "tts_engine", "tts_entity") or "").strip() or fallback_tts_entity
        )
        tts_voice: str | None = (
            str(_field(pipeline, "tts_voice") or "").strip() or None
        )

        _LOGGER.debug(
            "Resolved pipeline '%s' (id=%s): conv=%s, tts=%s, voice=%s",
            _field(pipeline, "name"),
            _field(pipeline, "id"),
            conv_engine,
            tts_entity,
            tts_voice,
        )

        original_text = clean_text
        if rewrite_enabled and conv_engine:
            try:
                prompt_text = prompt_template.format(message=original_text)
            except Exception:
                prompt_text = DEFAULT_PROMPT.format(message=original_text)

            conv_result = await hass.services.async_call(
                "conversation",
                "process",
                {
                    "text": prompt_text,
                    "agent_id": conv_engine,
                },
                blocking=True,
                return_response=True,
            )
            _LOGGER.debug("Assistants Response: %s", conv_result)

            rewritten = _extract_rewritten_text(conv_result)
            if rewritten:
                cleaned_rewritten = _clean_ascii(rewritten)
                clean_text = cleaned_rewritten if cleaned_rewritten else original_text
            else:
                clean_text = original_text
                
        await hass.services.async_call(
            "media_player",
            "volume_set",
            {"volume_level": volume_level},
            target={"entity_id": media_players},
            blocking=True,
        )

        tts_data: dict[str, Any] = {
            "media_player_entity_id": media_players,
            "message": clean_text,
            "cache": False,
        }
        if tts_voice:
            tts_data["options"] = {"voice": tts_voice}

        await hass.services.async_call(
            "tts",
            "speak",
            tts_data,
            target={"entity_id": tts_entity},
            blocking=True,
        )

        if send_notification and notify_targets:
            await hass.services.async_call(
                "notify",
                "send_message",
                {"message": clean_text},
                target={"entity_id": notify_targets},
                blocking=True,
            )

        response_payload: dict[str, Any] = {
            "response_message": clean_text,
            "assistant_name": str(_field(pipeline, "name") or ""),
            "tts_entity": tts_entity,
            "tts_voice": tts_voice or "",
            "conversation_engine": conv_engine or "",
        }

        if response_var_name:
            response_payload[response_var_name] = clean_text
            if response_var_name.startswith("input_text.") and hass.states.get(response_var_name) is not None:
                await hass.services.async_call(
                    "input_text",
                    "set_value",
                    {"value": clean_text[:255]},
                    target={"entity_id": response_var_name},
                    blocking=True,
                )

        return response_payload

    hass.services.async_register(
        DOMAIN,
        "speak",
        handle_speak,
        schema=SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True