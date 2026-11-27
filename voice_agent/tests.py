import base64
import io
import json
import wave
from unittest.mock import patch

import httpx
from django.test import RequestFactory, SimpleTestCase
from voice_agent.views import api_tts


class CancelDetectionTests(SimpleTestCase):
    def test_typos_still_cancel_but_lookalike_words_and_long_no_sentences_do_not(self):
        from voice_agent.ai.session_manager import Session
        from voice_agent.utils.helpers import is_cancel_submit
        session = Session()
        for text in ("cancel", "cancl", "cencil", "kansal", "cancel karo", "કેન્સલ કરો", "कैंसिल करो"):
            self.assertTrue(is_cancel_submit(text, session), text)
        for text in ("No funciona una que vive cerca de casa.", "Is it oral cancer?", "I need a root canal"):
            self.assertFalse(is_cancel_submit(text, session), text)
        session.consultation_agreed = True  # booking in progress: a short "no" declines, a long sentence does not
        self.assertTrue(is_cancel_submit("no thanks", session))
        self.assertFalse(is_cancel_submit("no problem, please go ahead with the booking", session))


class SpeechEndpointTests(SimpleTestCase):
    def test_pcm_is_decoded_once_and_returned_as_playable_wav(self):
        pcm = bytes(range(256))
        result = {"candidates": [{"content": {"parts": [
            {"text": "metadata"}, {"inlineData": {"mimeType": "audio/L16;rate=24000",
                                                 "data": base64.b64encode(pcm).decode()}},
        ]}}]}
        request = RequestFactory().post("/voice-agent/api/tts/", {"text": "आप किस देश में रहते हैं?"}, content_type="application/json")
        with patch.dict("os.environ", {"GEMINI_API_KEY_NEW": "test"}), patch(
            "voice_agent.views.httpx.post", return_value=httpx.Response(200, json=result)
        ):
            response = api_tts(request)
        self.assertEqual(response.status_code, 200)
        with wave.open(io.BytesIO(base64.b64decode(json.loads(response.content)["audioBase64"]))) as wav:
            self.assertEqual(wav.getframerate(), 24000)
            self.assertEqual(wav.readframes(wav.getnframes()), pcm)

    def test_38_tts_wav_is_returned_once_and_then_served_from_cache(self):
        from voice_agent import views
        pcm = bytes(range(64))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(pcm)
        result = {"steps": [{"type": "model_output", "content": [
            {"type": "audio", "data": base64.b64encode(buf.getvalue()).decode()}]}]}
        text = "Welcome back. (cache test)"
        views._TTS_CACHE.clear()
        with patch.dict("os.environ", {"GEMINI_API_KEY_NEW": "test"}), patch(
            "voice_agent.views.httpx.post", return_value=httpx.Response(200, json=result)
        ) as post:
            first = views.synthesize_speech(text)
            second = views.synthesize_speech(text)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(first, second)
        self.assertTrue(post.call_args.args[0].endswith("/v1beta/interactions"))
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["model"], views.TTS_MODEL)
        part = body["input"][0]["content"][0]
        self.assertEqual(part["text"], text)  # verbatim: the style goes in speech_metadata, never into the text
        self.assertEqual(part["annotations"][0]["type"], "speech_metadata")
        with wave.open(io.BytesIO(base64.b64decode(first[0]))) as wav:
            self.assertEqual(wav.readframes(wav.getnframes()), pcm)  # the WAV header is not played as audio

    def test_failed_38_request_falls_back_to_the_legacy_model(self):
        from voice_agent import views
        pcm = bytes(range(32))
        legacy = {"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "audio/L16;rate=24000", "data": base64.b64encode(pcm).decode()}}]}}]}
        views._TTS_CACHE.clear()
        with patch.dict("os.environ", {"GEMINI_API_KEY_NEW": "test"}), patch(
            "voice_agent.views.httpx.post", side_effect=[httpx.Response(400, json={}), httpx.Response(200, json=legacy)]
        ) as post:
            wav, error, status = views.synthesize_speech("Fallback test")
        self.assertEqual(status, 200)
        self.assertIn(views.LEGACY_TTS_MODEL, post.call_args.args[0])

    def test_tts_prices_double_from_2027(self):
        import datetime
        from voice_agent import views
        self.assertEqual(views.tts_price("gemini-3.8-flash-lite-tts", datetime.date(2026, 12, 31))["out_audio"], 6.00)
        self.assertEqual(views.tts_price("gemini-3.8-flash-lite-tts", datetime.date(2027, 1, 1))["out_audio"], 12.00)
