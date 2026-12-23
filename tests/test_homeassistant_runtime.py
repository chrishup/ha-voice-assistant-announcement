"""Contracts against a real HA runtime, exercised by the Linux compatibility CI job."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

HAS_HA = importlib.util.find_spec("homeassistant") is not None
if HAS_HA:
    from homeassistant.components.assist_pipeline.models import Pipeline
    from homeassistant.components.assist_pipeline.pipeline import KEY_ASSIST_PIPELINE
    from homeassistant.core import Context, HomeAssistant, SupportsResponse
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError


@unittest.skipUnless(HAS_HA, "Real Home Assistant runtime is installed in compatibility CI")
class HomeAssistantContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.hass = HomeAssistant(self.directory.name)
        spec = importlib.util.spec_from_file_location(
            "announcement_runtime", Path(__file__).resolve().parents[1] / "__init__.py"
        )
        self.integration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.integration)
        self.context = Context(user_id="test-user")
        self.calls = []
        self.conversation_result = {
            "response": {"speech": {"plain": {"speech": "Well, honey, dîner is ready!"}}}
        }
        self.fail_tts = False
        self.selected = Pipeline(
            id="blanche-id",
            name="Blanche",
            language="fr",
            conversation_engine="conversation.blanche",
            conversation_language="fr",
            stt_engine=None,
            stt_language=None,
            tts_engine="tts.example",
            tts_language="fr-FR",
            tts_voice="southern_belle",
            wake_word_entity=None,
            wake_word_id=None,
        )
        other = Pipeline(
            id="other-id",
            name="Home Assistant",
            language="en",
            conversation_engine="homeassistant",
            conversation_language="en",
            stt_engine=None,
            stt_language=None,
            tts_engine="tts.example",
            tts_language="en",
            tts_voice=None,
            wake_word_entity=None,
            wake_word_id=None,
        )
        self.hass.data[KEY_ASSIST_PIPELINE] = SimpleNamespace(
            pipeline_store=SimpleNamespace(
                data={other.id: other, self.selected.id: self.selected},
                async_get_preferred_item=lambda: self.selected.id,
            )
        )

        async def record(call):
            self.calls.append(call)
            if call.domain == "tts" and self.fail_tts:
                raise HomeAssistantError("Simulated TTS outage")
            if call.domain == "input_text":
                self.hass.states.async_set(call.data["entity_id"], call.data["value"])
            if call.domain == "conversation":
                return self.conversation_result
            return None

        for domain, service in (
            ("media_player", "volume_set"),
            ("tts", "speak"),
            ("notify", "send_message"),
            ("notify", "mobile_app_phone"),
            ("input_text", "set_value"),
            ("conversation", "process"),
        ):
            self.hass.services.async_register(
                domain,
                service,
                record,
                supports_response=SupportsResponse.OPTIONAL
                if domain == "conversation"
                else SupportsResponse.NONE,
            )
        self.hass.states.async_set("notify.email", "unknown")
        self.hass.states.async_set("input_text.last_announcement", "", {"min": 0, "max": 20})
        await self.integration.async_setup(self.hass, {})

    async def asyncTearDown(self):
        await self.hass.async_stop(force=True)

    async def speak(self, **data):
        return await self.hass.services.async_call(
            self.integration.DOMAIN,
            "speak",
            {"message": "Dinner is ready.", "media_players": ["media_player.kitchen"], **data},
            blocking=True,
            return_response=True,
            context=self.context,
        )

    async def test_real_preferred_helper_and_service_response(self):
        result = await self.speak()
        self.assertEqual(result["assistant_name"], "Blanche")
        self.assertEqual(result["tts_voice"], "southern_belle")
        self.assertEqual(result["response_message"], "Well, honey, dîner is ready!")
        for call in self.calls:
            self.assertIs(call.context, self.context)
        conversation = next(call for call in self.calls if call.domain == "conversation")
        self.assertEqual(conversation.data["language"], "fr")
        tts = next(call for call in self.calls if call.domain == "tts")
        self.assertEqual(tts.data["language"], "fr-FR")

    async def test_real_explicit_name_alias(self):
        result = await self.speak(assistant="Blanche")
        self.assertEqual(result["conversation_engine"], "conversation.blanche")

    async def test_real_schema_rejects_invalid_domain(self):
        with self.assertRaises(self.integration.vol.Invalid) as error:
            await self.speak(media_players=["light.kitchen"])
        self.assertIn("domain", str(error.exception).lower())
        self.assertEqual(self.calls, [])

    async def test_real_missing_tts_validation_before_side_effects(self):
        self.selected = replace(self.selected, tts_engine=None)
        self.hass.data[KEY_ASSIST_PIPELINE].pipeline_store.data[self.selected.id] = self.selected
        with self.assertRaises(ServiceValidationError):
            await self.speak()
        self.assertEqual(self.calls, [])

    async def test_real_failure_still_delivers_notifications_and_helper(self):
        self.fail_tts = True
        with self.assertRaisesRegex(HomeAssistantError, "audio"):
            await self.speak(
                send_notification=True,
                notify_targets=["notify.email", "notify.mobile_app_phone"],
                response_message_variable="input_text.last_announcement",
            )
        self.assertEqual(
            [call.service for call in self.calls if call.domain == "notify"],
            ["send_message", "mobile_app_phone"],
        )
        self.assertEqual(
            self.hass.states.get("input_text.last_announcement").state,
            "Well, honey, dîner is ready!"[:20],
        )

    async def test_real_optional_response_is_usable_without_response_variable(self):
        result = await self.hass.services.async_call(
            self.integration.DOMAIN,
            "speak",
            {"message": "Hello", "media_players": ["media_player.kitchen"]},
            blocking=True,
            context=self.context,
        )
        self.assertIsNone(result)
